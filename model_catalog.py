"""Admin-only model discovery for configured AI and voice providers."""
import json
import os
import re

from ai_service import validate_ai_endpoint_base_url
from network_safety import safe_get
from tts_service import voice_authorization

_LIMIT = 512 * 1024


def _endpoint(data):
    if not isinstance(data, dict) or not all(isinstance(v, str) and len(v) <= 4096
                                             and not re.search(r"[\x00-\x1f\x7f]", v) for v in data.values()):
        raise ValueError("请求设置格式无效")
    endpoint = data.get("endpoint", "").strip().rstrip("/")
    if not endpoint:
        raise ValueError("请先填写服务地址")
    return validate_ai_endpoint_base_url(endpoint)


def ai_models(data, saved):
    endpoint = _endpoint(data)
    provider = data.get("provider_type", "openai")
    if provider not in ("openai", "claude"):
        raise ValueError("不支持的 API 格式")
    key = data.get("api_key", "").strip()
    if not key and endpoint == saved["endpoint"].rstrip("/"):
        key = saved["api_key"]
    if not key:
        raise ValueError("请填写当前地址的 API 密钥")
    headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if provider == "claude"
               else {"Authorization": "Bearer " + key})
    # Match the base path used by AIService for chat and messages.
    return fetch_models(endpoint if "/v1" in endpoint else endpoint + "/v1", headers)


def tts_models(data, saved):
    endpoint = _endpoint(data)
    auth = data.get("auth_type")
    if auth not in ("basic", "authorization"):
        raise ValueError("请选择鉴权方式")
    same_service = endpoint == saved["endpoint"].rstrip("/") and auth == saved["auth_type"]
    field = "password" if auth == "basic" else "authorization"
    user = data.get("username", "").strip()
    if auth == "basic" and (not user or ":" in user):
        raise ValueError("请填写有效的 Basic Auth 用户名")
    secret = data.get(field, "")
    if not secret and same_service and (auth != "basic" or user == saved["username"]):
        secret = saved[field]
    if not secret:
        raise ValueError("请填写当前服务的鉴权信息")
    value = voice_authorization({"auth_type": auth, "username": user, field: secret})
    return fetch_models(endpoint, {"Authorization": value})


def fetch_models(endpoint, headers):
    try:
        with safe_get(endpoint + "/models", headers=headers,
                      stream=True, max_redirects=0, timeout=(5, 10),
                      allow_private=os.getenv("AI_ALLOW_PRIVATE_ENDPOINTS", "").lower() in {"1", "true", "yes", "on"}) as response:
            if response.status_code in (401, 403):
                raise PermissionError
            response.raise_for_status()
            body = bytearray()
            for block in response.iter_content(16384):
                body.extend(block)
                if len(body) > _LIMIT:
                    raise ValueError
        rows = json.loads(body)["data"]
        if not isinstance(rows, list):
            raise ValueError
        models = sorted({row["id"].strip() for row in rows if isinstance(row, dict)
                         and isinstance(row.get("id"), str) and 0 < len(row["id"].strip()) <= 256
                         and not re.search(r"[\x00-\x1f\x7f]", row["id"])}, key=str.casefold)
        if not models:
            raise ValueError
        return models
    except PermissionError:
        raise ValueError("获取模型列表失败，请检查鉴权信息和权限") from None
    except Exception:
        raise ValueError("无法获取模型列表，可手动填写模型名称") from None
