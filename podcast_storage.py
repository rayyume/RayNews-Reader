"""Publish immutable podcast audio to Cloudflare R2."""

from contextlib import closing, contextmanager
import hashlib
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
import requests

from network_safety import safe_get
from public_urls import safe_absolute_http_url


R2_FIELDS = ("endpoint", "bucket", "public_origin", "access_key_id", "secret_access_key")
R2_FEED_KEY = "podcast/feed.xml"
_R2_ENDPOINT = re.compile(r"https://[0-9a-f]{32}(?:\.(?:eu|fedramp|us))?\.r2\.cloudflarestorage\.com")


class PodcastStorageError(RuntimeError):
    pass


def r2_configured(config):
    return r2_credentials_configured(config) and bool(config.get("public_origin"))


def r2_credentials_configured(config):
    return all(config.get(key) for key in ("endpoint", "bucket", "access_key_id", "secret_access_key"))


def r2_feed_url(config):
    return f"{config['public_origin']}/{R2_FEED_KEY}" if config.get("public_origin") else ""


def validate_r2_config(config):
    endpoint = config["endpoint"].rstrip("/")
    if endpoint and not _R2_ENDPOINT.fullmatch(endpoint):
        raise PodcastStorageError("请填写 Cloudflare R2 控制台中的 S3 API 地址")
    bucket = config["bucket"]
    if bucket and not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        raise PodcastStorageError("R2 存储桶名称格式无效")
    origin = config["public_origin"]
    if origin:
        safe_url = safe_absolute_http_url(origin)
        parsed = urlsplit(safe_url) if safe_url else None
        if (not parsed or parsed.scheme != "https" or parsed.path not in {"", "/"}
                or parsed.port not in (None, 443) or parsed.query or parsed.fragment
                or parsed.hostname.endswith(".r2.dev")):
            raise PodcastStorageError("请填写 R2 的 HTTPS 自定义域名，例如 https://audio.example.com")
        origin = f"https://{parsed.hostname}"
    return {**config, "endpoint": endpoint, "public_origin": origin}


@contextmanager
def _r2_client(config, failure_message, *, read_timeout=30):
    try:
        with closing(boto3.client(
            "s3", endpoint_url=config["endpoint"], region_name="auto",
            aws_access_key_id=config["access_key_id"], aws_secret_access_key=config["secret_access_key"],
            config=Config(
                s3={"addressing_style": "path"}, connect_timeout=8, read_timeout=read_timeout,
                retries={"total_max_attempts": 2, "mode": "standard"},
                request_checksum_calculation="when_required", response_checksum_validation="when_required",
                ignore_configured_endpoint_urls=True,
            ),
        )) as client:
            yield client
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        detail = f"（HTTP {status}）" if type(status) is int else ""
        raise PodcastStorageError(failure_message + detail) from None
    except BotoCoreError:
        raise PodcastStorageError("暂时无法连接 Cloudflare R2") from None


def _verify_public_audio(url, prefix, size):
    try:
        with safe_get(url, headers={"Range": "bytes=0-63", "Accept-Encoding": "identity"},
                      stream=True, timeout=(5, 8), max_redirects=0) as response:
            if (response.status_code == 206 and response.headers.get("Content-Range") == f"bytes 0-63/{size}"
                    and response.headers.get("Content-Type", "").split(";", 1)[0].lower() == "audio/mpeg"
                    and next(response.iter_content(64), b"") == prefix):
                return url
    except (requests.RequestException, OSError, ValueError):
        pass
    raise PodcastStorageError("R2 音频的公开地址校验失败，请检查自定义域名和公开访问设置")


def upload_episode(config, episode, path, size):
    """Return the permanent URL only after the public domain serves the uploaded bytes."""
    episode_id = UUID(episode["guid"].removeprefix("urn:uuid:")).hex
    with path.open("rb") as audio:
        digest = hashlib.file_digest(audio, "sha256").hexdigest()
        audio.seek(0)
        prefix = audio.read(64)
        audio.seek(0)
        key = f"podcast/{episode_id}/{episode['revision']}-{digest}.mp3"
        with _r2_client(config, "R2 上传失败") as client:
            client.put_object(
                Bucket=config["bucket"], Key=key, Body=audio, ContentLength=size, ContentType="audio/mpeg",
                CacheControl="public, max-age=31536000, immutable",
            )
    return _verify_public_audio(f"{config['public_origin']}/{key}", prefix, size)


def r2_destination(config):
    return f"{config['endpoint']}/{config['bucket']}"


def delete_replaced_episode(config, guid, revision, url, destination):
    """Only delete the versioned MP3 for this item in the original bucket."""
    if not r2_credentials_configured(config):
        raise PodcastStorageError("R2 清理缺少凭据")
    if destination:
        if destination != r2_destination(config):
            raise PodcastStorageError("R2 存储桶已更换，旧版音频等待清理")
    elif not config.get("public_origin") or not url.startswith(config["public_origin"] + "/"):
        # Legacy releases recorded only the public URL.
        raise PodcastStorageError("无法确认旧版音频的公开域名")
    episode_id = UUID(guid.removeprefix("urn:uuid:")).hex
    key = urlsplit(url).path.removeprefix("/")
    if not re.fullmatch(rf"podcast/{episode_id}/{revision}-[0-9a-f]{{64}}\.mp3", key):
        raise PodcastStorageError("旧版音频路径与节目版本不符")
    with _r2_client(config, "R2 旧版音频删除失败", read_timeout=8) as client:
        client.delete_object(Bucket=config["bucket"], Key=key)


def upload_rss(config, body):
    url = r2_feed_url(config)
    with _r2_client(config, "R2 RSS 上传失败") as client:
        client.put_object(
            Bucket=config["bucket"], Key=R2_FEED_KEY, Body=body, ContentLength=len(body),
            ContentType="application/rss+xml; charset=utf-8", CacheControl="no-store",
        )
    try:
        with safe_get(url, stream=True, timeout=(5, 8), max_redirects=0) as response:
            if (response.ok and response.status_code == 200
                    and response.headers.get("Content-Type", "").split(";", 1)[0] == "application/rss+xml"):
                received = bytearray()
                for chunk in response.iter_content(65536):
                    received.extend(chunk)
                    if len(received) > len(body):
                        break
                if received == body:
                    return
    except (requests.RequestException, OSError, ValueError):
        pass
    raise PodcastStorageError("R2 RSS 公开读取验证失败，请检查防火墙规则和缓存")


def test_bucket(config, audio):
    """Check credentials and, when set, the public hostname using a disposable object."""
    key = f"podcast-test/{uuid4().hex}.mp3"
    target = {"Bucket": config["bucket"], "Key": key}
    with _r2_client(config, "R2 测试失败", read_timeout=8) as client:
        uploaded = False
        try:
            client.put_object(**target, Body=audio, ContentType="audio/mpeg", CacheControl="no-store")
            uploaded = True
            with closing(client.get_object(**target)["Body"]) as source:
                if source.read(len(audio) + 1) != audio:
                    raise PodcastStorageError("从 R2 读取的测试音频与上传文件不符")
            if config["public_origin"]:
                _verify_public_audio(f"{config['public_origin']}/{key}", audio[:64], len(audio))
        finally:
            try:
                client.delete_object(**target)
            except (ClientError, BotoCoreError):
                if uploaded:
                    raise PodcastStorageError(f"测试文件未能清理，请在 R2 中检查 {key}") from None
    return bool(config["public_origin"])
