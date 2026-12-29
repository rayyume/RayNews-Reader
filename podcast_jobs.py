"""Durable daily podcast queue and release lifecycle."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from ai_service import validate_ai_endpoint_base_url
from network_safety import assert_ai_endpoint_url
from auth_validation import is_valid_email
from daily_summary_config import scheduled_ai_retry_delay
from podcast_audio import (
    NEWS_STORY_GAP, AudioError, PodcastAudio, SegmentError, choose_background, estimate_episode_seconds,
    estimate_speech_seconds, inspect_audio,
)
from podcast_feed import rss_feed, rss_owner_email, uses_admin_email
from podcast_review import review_snapshot
from podcast_script import (
    MAX_SECONDS, MIN_SECONDS, TARGET_SECONDS, _CALIBRATION, compose, digest_headlines_by_section, queues,
    episode_summary, episode_title, request_script, selection, speech_units, story_copy,
)
from podcast_storage import (
    PodcastStorageError, R2_FIELDS, delete_replaced_episode, r2_configured, r2_destination, r2_feed_url,
    upload_episode, upload_rss, validate_r2_config,
)
from public_urls import safe_absolute_http_url


logger = logging.getLogger(__name__)
DEFAULT_SETTINGS = {
    "enabled": False, "generate_at": None, "auto_publish": False, "wait_minutes": 180,
    "title": "RayNews全球每日新闻总结", "description": "每日回顾全球政经、科技与商业新闻。",
    "author": "RayNews", "cover_url": "", "owner_email": "", "use_admin_email": None, "model": "",
    "section_order": ["News", "Tech", "Biz", "Info"], "category_map": {},
    "section_weights": {"News": 4, "Tech": 3, "Biz": 3, "Info": 1},
    "lexicon": {}, "assets": {}, "number_mode": "expand",
    "background_music": True, "background_volume": 12, "speech_tuning": False,
}
MAX_ATTEMPTS = 3
MAX_REVISIONS_PER_RUN = 5
MAX_STORY_LOSS_PERCENT = 30
R2_RELEASE_RETRY_SECONDS = 600
_SCHEDULE_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


class PodcastError(RuntimeError):
    pass


def generate_at(settings=None):
    if settings and settings.get("generate_at"):
        return settings["generate_at"]
    value = os.environ.get("PODCAST_GENERATE_AT", "07:00").strip()
    return value if _SCHEDULE_TIME.fullmatch(value) else "07:00"


def _dump(data):
    return json.dumps(data, ensure_ascii=False)


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise PodcastError("节目设置含无效文本")
    return value.strip()


def _mapping(value, keys, limit=40):
    if not isinstance(value, dict) or len(value) > limit:
        raise PodcastError("节目设置含无效映射")
    return {_text(key, 60): keys(item) for key, item in value.items() if _text(key, 60)}


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise PodcastError("节目设置超出允许范围")
    return value


def _asset_name(value):
    name = _text(value, 120)
    if name and not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:mp3|wav)", name):
        raise PodcastError("音效文件名必须为 MP3 或 WAV")
    return name


def validate_settings(data):
    if not isinstance(data, dict) or set(data) - set(DEFAULT_SETTINGS):
        raise PodcastError("节目设置包含无效字段")
    settings = {**DEFAULT_SETTINGS, **data}
    for key in ("enabled", "auto_publish", "background_music", "speech_tuning"):
        if type(settings[key]) is not bool:
            raise PodcastError("启用选项需要布尔值")
    if settings["use_admin_email"] is not None and type(settings["use_admin_email"]) is not bool:
        raise PodcastError("认领邮箱选项格式无效")
    schedule = settings["generate_at"]
    if schedule is not None and (not isinstance(schedule, str) or not _SCHEDULE_TIME.fullmatch(schedule)):
        raise PodcastError("生成时间须为 24 小时制的 HH:MM")
    for key, low, high in (("wait_minutes", 15, 360), ("background_volume", 1, 35)):
        _integer(settings[key], low, high)
    for key, limit in (("title", 100), ("description", 600), ("author", 100),
                       ("cover_url", 1000), ("owner_email", 254), ("model", 150)):
        settings[key] = _text(settings[key], limit)
    if not all(settings[key] for key in ("title", "description", "author")):
        raise PodcastError("请填写节目名称、简介和作者")
    cover = settings["cover_url"]
    if cover and not safe_absolute_http_url(cover):
        raise PodcastError("封面地址必须为 HTTP 或 HTTPS")
    if settings["owner_email"] and not is_valid_email(settings["owner_email"]):
        raise PodcastError("公开认领邮箱格式无效")
    order = settings["section_order"]
    if not isinstance(order, list) or len(order) > 30:
        raise PodcastError("栏目顺序格式无效")
    settings["section_order"] = list(dict.fromkeys(_text(key, 60) for key in order))
    settings["category_map"] = _mapping(settings["category_map"], lambda item: _text(item, 60))
    settings["section_weights"] = _mapping(settings["section_weights"], lambda item: _integer(item, 1, 50))
    if settings["number_mode"] not in ("expand", "native"):
        raise PodcastError("数字朗读模式无效")
    settings["lexicon"] = _mapping(settings["lexicon"], lambda item: _text(item, 100), limit=100)
    settings["assets"] = _mapping(settings["assets"], _asset_name, limit=4)
    if set(settings["assets"]) - {"intro", "transition", "outro", "brand"}:
        raise PodcastError("音效类型无效")
    return settings


class AIWorkflowPaused(PodcastError):
    """The shared system AI incident is still open."""


class ScriptGenerationError(PodcastError):
    """Retry on the daily summary schedule without consuming the audio retry budget."""


class SupersededEpisode(Exception):
    """A newer manual request owns this broadcast date."""


class PodcastJobs:
    def __init__(self, root, settings_timezone, read_digest, ai_service, tts_config,
                 *, audio_class=PodcastAudio, clock=time.time, ai_unavailable=lambda: False,
                 check_recovery=None, recover_digest=None, ai_configured=lambda: True):
        self.root = Path(root).resolve()
        self.settings_timezone = settings_timezone
        self.read_digest = read_digest
        self.ai_service = ai_service
        self.tts_config = tts_config
        self.audio_class = audio_class
        self.clock = clock
        self.ai_unavailable = ai_unavailable
        self.ai_configured = ai_configured
        self.check_recovery = check_recovery
        self.recover_digest = recover_digest

    @contextmanager
    def database(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.root / "podcast.db", timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS asr_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    endpoint TEXT NOT NULL, api_key TEXT NOT NULL, model TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS r2_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    digest_date TEXT PRIMARY KEY,
                    guid TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    scheduled_at INTEGER NOT NULL,
                    deadline INTEGER,
                    next_attempt INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 1,
                    draft TEXT NOT NULL DEFAULT '{}',
                    published TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_samples (
                    voice TEXT NOT NULL,
                    digest_date TEXT NOT NULL,
                    units REAL NOT NULL,
                    seconds REAL NOT NULL,
                    PRIMARY KEY (voice, digest_date)
                );
                CREATE TABLE IF NOT EXISTS releases (
                    digest_date TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    published TEXT NOT NULL,
                    PRIMARY KEY (digest_date, revision)
                );
                CREATE TABLE IF NOT EXISTS retired_audio (
                    digest_date TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    audio_url TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    retry_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (digest_date, revision)
                );
                CREATE TABLE IF NOT EXISTS r2_local_cleanup (
                    digest_date TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    PRIMARY KEY (digest_date, revision)
                );
                CREATE TABLE IF NOT EXISTS r2_feed_sync (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    url TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    error TEXT NOT NULL,
                    retry_at INTEGER NOT NULL
                );
            """)
            if "model" not in {row["name"] for row in db.execute("PRAGMA table_info(asr_settings)")}:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if "model" not in {row["name"] for row in db.execute("PRAGMA table_info(asr_settings)")}:
                        db.execute("ALTER TABLE asr_settings ADD COLUMN model TEXT NOT NULL DEFAULT 'sensevoice'")
            with db:
                yield db

    @contextmanager
    def worker_lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def settings(self, data=None, *, partial=False):
        with self.database() as db:
            if data is not None:
                db.execute("BEGIN IMMEDIATE")
            previous = self._saved_settings(db)
            if data is None:
                return validate_settings(previous)
            config = validate_settings({**previous, **data} if partial else data)
            if config["speech_tuning"] and not db.execute("SELECT 1 FROM asr_settings").fetchone():
                raise PodcastError("请先保存 ASR 服务地址和 API 密钥")
            db.execute("INSERT INTO settings VALUES (1, ?) ON CONFLICT(singleton) "
                       "DO UPDATE SET value=excluded.value", (_dump(config),))
            return config

    @staticmethod
    def _saved_settings(db):
        row = db.execute("SELECT value FROM settings WHERE singleton=1").fetchone()
        settings = json.loads(row[0]) if row else {}
        if settings.get("speech_tuning") and not db.execute("SELECT 1 FROM asr_settings").fetchone():
            settings["speech_tuning"] = False
        return settings

    def _asr_config(self):
        # Credentials stay out of episode drafts and TTS cache keys.
        with self.database() as db:
            row = db.execute("SELECT endpoint, api_key, model FROM asr_settings WHERE singleton=1").fetchone()
        if row:
            return {"endpoint": row["endpoint"], "model": row["model"], "auth_type": "authorization",
                    "authorization": "Bearer " + row["api_key"]}

    def asr_settings(self, data=None):
        if data is None:
            config = self._asr_config()
            return {"endpoint": config["endpoint"] if config else "", "has_api_key": bool(config),
                    "model": config["model"] if config else ""}
        if data == {"clear": True} and data["clear"] is True:
            with self.database() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM asr_settings")
                settings = self._saved_settings(db)
                if settings:
                    settings["speech_tuning"] = False
                    db.execute("UPDATE settings SET value=? WHERE singleton=1", (_dump(settings),))
            return {"endpoint": "", "model": "", "has_api_key": False}
        endpoint, key, model = self.validate_asr_settings(data)
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            key = self._resolve_asr_key(db, endpoint, key)
            db.execute("INSERT OR REPLACE INTO asr_settings (singleton, endpoint, api_key, model) "
                       "VALUES (1, ?, ?, ?)", (endpoint, key, model))
        return {"endpoint": endpoint, "model": model, "has_api_key": True}

    @classmethod
    def validate_asr_settings(cls, data):
        endpoint, key = cls._asr_credentials(data)
        model = data.get("model", "").strip()
        if not model or len(model) > 256 or re.search(r"[\x00-\x1f\x7f]", model):
            raise PodcastError("请填写有效的 ASR 模型名称")
        return endpoint, key, model

    @staticmethod
    def _asr_credentials(data):
        if (not isinstance(data, dict) or set(data) - {"endpoint", "api_key", "model"}
                or not all(isinstance(value, str) for value in data.values())):
            raise PodcastError("语音识别设置格式无效")
        endpoint = data.get("endpoint", "").strip().rstrip("/").removesuffix("/audio/transcriptions")
        key = data.get("api_key", "").strip()
        if key.lower().startswith("bearer "):
            key = key[7:].strip()
        if len(key) > 4096 or key.lower() == "bearer" or re.search(r"[^!-~]", key):
            raise PodcastError("ASR API 密钥格式无效")
        if not endpoint or len(endpoint) > 2048:
            raise PodcastError("请填写 ASR 服务地址")
        try:
            endpoint = assert_ai_endpoint_url(validate_ai_endpoint_base_url(endpoint)).rstrip("/")
        except ValueError:
            raise PodcastError("ASR 服务地址无效或无法访问") from None
        return endpoint, key

    @staticmethod
    def _resolve_asr_key(db, endpoint, key):
        if key:
            return key
        row = db.execute("SELECT api_key FROM asr_settings WHERE endpoint=?", (endpoint,)).fetchone()
        if not row:
            raise PodcastError("首次设置或更换 ASR 地址时，请填写 API 密钥")
        return row["api_key"]

    def asr_models(self, data):
        from model_catalog import fetch_models
        endpoint, key = self._asr_credentials(data)
        with self.database() as db:
            key = self._resolve_asr_key(db, endpoint, key)
        return fetch_models(endpoint, {"Authorization": "Bearer " + key})

    def distribution(self, data=None):
        channel_fields = ("cover_url", "owner_email", "use_admin_email")
        with self.database() as db:
            if data is not None:
                if (not isinstance(data, dict) or set(data) - {*R2_FIELDS, *channel_fields, "clear_credentials"}
                        or type(data.get("clear_credentials", False)) is not bool):
                    raise PodcastError("发布设置格式无效")
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM r2_settings WHERE singleton=1").fetchone()
            storage = {**dict.fromkeys(R2_FIELDS, ""), **(json.loads(row[0]) if row else {})}
            settings = self._saved_settings(db)
            if data is not None:
                for key in R2_FIELDS:
                    if key not in data:
                        continue
                    value = _text(data[key], 512)
                    if value or key not in {"access_key_id", "secret_access_key"}:
                        storage[key] = value
                if data.get("clear_credentials"):
                    storage.update(access_key_id="", secret_access_key="")
                storage = validate_r2_config(storage)
                settings = validate_settings({**settings, **{key: data[key] for key in channel_fields if key in data}})
                db.execute("INSERT INTO r2_settings VALUES (1, ?) ON CONFLICT(singleton) "
                           "DO UPDATE SET value=excluded.value", (_dump(storage),))
                db.execute("INSERT INTO settings VALUES (1, ?) ON CONFLICT(singleton) "
                           "DO UPDATE SET value=excluded.value", (_dump(settings),))
            return {**storage, "cover_url": settings.get("cover_url", ""),
                    "owner_email": settings.get("owner_email", ""), "use_admin_email": uses_admin_email(settings)}

    def latest_scheduled_status(self):
        with self.database() as db:
            row = db.execute(
                "SELECT digest_date, state, error FROM episodes WHERE deadline IS NOT NULL ORDER BY digest_date DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def r2_feed_status(self, url):
        with self.database() as db:
            state = db.execute("SELECT error FROM r2_feed_sync WHERE url=?", (url,)).fetchone()
        if state is None:
            return {"state": "pending"}
        return {"state": "retry" if state["error"] else "synced", "error": state["error"]}

    def latest_digest_day(self):
        local = datetime.fromtimestamp(self.clock(), ZoneInfo(self.settings_timezone()))
        return (local.date() - timedelta(days=1)).isoformat()

    def _scheduled_at(self, digest_date, settings):
        day = date.fromisoformat(digest_date) + timedelta(days=1)
        hour, minute = map(int, generate_at(settings).split(":"))
        return int(datetime(day.year, day.month, day.day, hour, minute,
                            tzinfo=ZoneInfo(self.settings_timezone())).timestamp())

    def enqueue(self, digest_date, *, scheduled=False, settings=None):
        settings = settings if settings is not None else self.settings()
        when = self._scheduled_at(digest_date, settings)
        now = int(self.clock())
        deadline = when + settings["wait_minutes"] * 60 if scheduled else None
        with self.database() as db:
            db.execute("INSERT OR IGNORE INTO episodes "
                       "(digest_date,guid,state,scheduled_at,deadline,next_attempt,updated_at) "
                       "VALUES (?, ?, 'queued', ?, ?, ?, ?)",
                       (digest_date, f"urn:uuid:{uuid4()}", when, deadline, now, now))
        return self.get(digest_date)

    def generate_today(self, expected_day):
        """Replace only the draft. The last published revision stays live until success."""
        self._require_ai()
        day = self.latest_digest_day()
        if day != expected_day:
            raise PodcastError("节目日期已变化，请刷新后重试")
        if not self.read_digest(day):
            raise PodcastError(f"{day} 的每日总结尚未定稿，请稍后再试")
        self.tts_config()
        settings = self.settings()
        when = self._scheduled_at(day, settings)
        now = int(self.clock())
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT published FROM episodes WHERE digest_date=?", (day,)).fetchone()
            previous = json.loads(row[0]) if row and row[0] else None
            draft = {"manual_today": True}
            if previous:
                # Never silently change a published R2 episode to local delivery.
                draft["replace_release"] = "r2" if previous.get("audio_url") else "local"
            deadline = now + settings["wait_minutes"] * 60
            db.execute("""
                INSERT INTO episodes (digest_date,guid,state,scheduled_at,deadline,next_attempt,updated_at,draft)
                VALUES (?,?,'queued',?,?,?,?,?)
                ON CONFLICT(digest_date) DO UPDATE SET
                    state='queued', revision=episodes.revision+1, attempts=0, error='',
                    scheduled_at=excluded.scheduled_at, deadline=excluded.deadline,
                    next_attempt=excluded.next_attempt, updated_at=excluded.updated_at, draft=excluded.draft
            """, (day, f"urn:uuid:{uuid4()}", when, deadline, now, now, _dump(draft)))
            return self._decode(db.execute("SELECT * FROM episodes WHERE digest_date=?", (day,)).fetchone())

    def retry(self, digest_date, *, revision=False, note=""):
        self._require_ai()
        note = _text(note, 600)
        with self.database() as db:
            now = int(self.clock())
            if revision:
                if not note:
                    raise PodcastError("修订时请填写更正说明")
                current = db.execute("SELECT draft FROM episodes WHERE digest_date=?", (digest_date,)).fetchone()
                revision_draft = {"revision_note": note}
                if current:
                    old = json.loads(current["draft"])
                    for key in ("background", "title", "publication_day"):
                        if key in old:
                            revision_draft[key] = old[key]
                changed = db.execute("UPDATE episodes SET state='queued', revision=revision+1, "
                                     "draft=?, attempts=0, deadline=NULL, next_attempt=?, updated_at=?, error='' "
                                     "WHERE digest_date=? AND state IN ('published','ready','needs_review','failed')",
                                     (_dump(revision_draft), now, now, digest_date)).rowcount
            else:
                changed = db.execute("UPDATE episodes SET state='queued', attempts=0, deadline=NULL, "
                                     "draft=CASE WHEN json_type(draft,'$.tts_omitted') IS NOT NULL THEN "
                                     "json_remove(draft,'$.tts_omitted','$.section_counts','$.audio','$.media') "
                                     "ELSE draft END, "
                                     "next_attempt=?, updated_at=?, error='' WHERE digest_date=? "
                                     "AND state IN ('failed','needs_review','waiting','retry')",
                                     (now, now, digest_date)).rowcount
        if not changed:
            raise PodcastError("当前状态无法执行该操作")
        return self.get(digest_date)

    @staticmethod
    def _decode(row):
        if not row:
            return None
        item = dict(row)
        item["draft"] = json.loads(item["draft"])
        item["published"] = json.loads(item["published"]) if item["published"] else None
        return item

    def get(self, digest_date):
        with self.database() as db:
            return self._decode(db.execute("SELECT * FROM episodes WHERE digest_date=?", (digest_date,)).fetchone())

    def list(self, *, released=False):
        with self.database() as db:
            if released:
                return [{"digest_date": day, "guid": guid, "published": json.loads(encoded)}
                        for day, guid, encoded in db.execute(
                            "SELECT digest_date, guid, published FROM episodes WHERE published IS NOT NULL "
                            "ORDER BY digest_date DESC"
                        )]
            return [self._decode(row) for row in db.execute(
                "SELECT * FROM episodes ORDER BY digest_date DESC LIMIT 60"
            )]

    def release(self, digest_date, revision, *, allow_newer=False):
        with self.database() as db:
            row = db.execute("SELECT published FROM releases WHERE digest_date=? AND revision=?",
                             (digest_date, revision)).fetchone()
            if not row and allow_newer and revision > 0:
                # Clients may still have an older feed cached. Never serve a draft.
                row = db.execute("SELECT published FROM releases WHERE digest_date=? AND revision>? "
                                 "ORDER BY revision DESC LIMIT 1", (digest_date, revision)).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, episode, state, *, error="", delay=0):
        now = int(self.clock())
        with self.database() as db:
            changed = db.execute("UPDATE episodes SET state=?, draft=?, attempts=?, next_attempt=?, error=?, updated_at=? "
                       "WHERE digest_date=? AND revision=?",
                       (state, _dump(episode["draft"]), episode["attempts"], now + delay, error, now,
                        episode["digest_date"], episode["revision"])).rowcount
            if not changed:
                raise SupersededEpisode()
        episode.update(state=state, error=error, next_attempt=now + delay, updated_at=now)

    def _schedule(self, settings):
        if not settings["enabled"]:
            return
        now = datetime.fromtimestamp(self.clock(), ZoneInfo(self.settings_timezone()))
        digest_day = now.date() - timedelta(days=1)
        scheduled_at = self._scheduled_at(digest_day.isoformat(), settings)
        if scheduled_at > now.timestamp():
            digest_day -= timedelta(days=1)
            scheduled_at = self._scheduled_at(digest_day.isoformat(), settings)
        if 0 <= now.timestamp() - scheduled_at <= settings["wait_minutes"] * 60:
            self.enqueue(digest_day.isoformat(), scheduled=True, settings=settings)

    def _require_ai(self):
        if self.ai_unavailable():
            raise AIWorkflowPaused("服务端 AI 故障，播客生成和发布已暂停")
        if not self.ai_configured():
            raise AIWorkflowPaused("系统 AI 未配置或未启用，配置后自动恢复")

    def _pause_pending(self, reason):
        # The worker lock excludes publication. Never touch completed releases or
        # manual previews already waiting for their owner's publish decision.
        with self.database() as db:
            db.execute("UPDATE episodes SET state='ai_paused', error=?, updated_at=? "
                       "WHERE state IN ('queued','waiting','retry','running') "
                       "OR (state='ready' AND deadline IS NOT NULL)",
                       (reason, int(self.clock())))
            pending = db.execute("SELECT 1 FROM episodes WHERE state='ai_paused' LIMIT 1").fetchone()
        if pending and self.check_recovery and self.ai_configured():
            self.check_recovery()

    def _resume_paused(self, settings):
        now = int(self.clock())
        with self.database() as db:
            rows = db.execute("SELECT digest_date, deadline, draft FROM episodes WHERE state='ai_paused' "
                              "AND (deadline IS NULL OR ? OR json_extract(draft,'$.manual_today')=1)",
                              (settings["enabled"],)).fetchall()
            for day, deadline, raw in rows:
                old = json.loads(raw)
                # Re-read the finalized digest and regenerate the script. Keep the
                # same GUID, revision and original broadcast date across outages.
                draft = {key: old[key] for key in ("publication_day", "revision_note", "background",
                                                  "manual_today", "replace_release") if key in old}
                if deadline is not None:
                    draft["recover_digest"] = True
                    deadline = max(deadline, now + settings["wait_minutes"] * 60)
                db.execute("UPDATE episodes SET state='queued', draft=?, attempts=0, deadline=?, "
                           "next_attempt=?, updated_at=?, error='' WHERE digest_date=? AND state='ai_paused'",
                           (_dump(draft), deadline, now, now, day))
                logger.info("Podcast %s requeued after system AI recovery", day)

    def tick(self, *, public_origin=None):
        settings = self.settings()
        self._schedule(settings)
        with self.worker_lock() as acquired:
            if not acquired:
                return
            try:
                self._require_ai()
                self._resume_paused(settings)
                self._run_pending(settings, public_origin)
            except AIWorkflowPaused as exc:
                self._pause_pending(str(exc))
            except SupersededEpisode:
                logger.info("Podcast draft superseded by a newer request")

    def _run_pending(self, settings, public_origin):
        distribution = self.distribution()
        self._clean_retired_audio(distribution)
        self._sync_r2_feed(distribution, public_origin)
        auto_r2 = settings["enabled"] and r2_configured(distribution)
        # Claim rows atomically with respect to admin requests. A stale
        # running row is resumable because this process owns the file lock.
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM episodes WHERE state='running' OR "
                "(state IN ('queued','waiting','retry') AND next_attempt <= ?) "
                "ORDER BY CASE WHEN state='running' THEN 0 ELSE 1 END, digest_date DESC LIMIT 1",
                (int(self.clock()),),
            ).fetchone()
            episode = self._decode(row)
            if episode:
                db.execute("UPDATE episodes SET state='running' WHERE digest_date=?", (episode["digest_date"],))
            else:
                # A restart can fall between committing ready audio and
                # publishing it. Pending automatic releases remain durable.
                row = db.execute(
                    "SELECT * FROM episodes WHERE state='ready' AND deadline IS NOT NULL AND "
                    "((json_extract(draft,'$.replace_release') IS NOT NULL AND next_attempt <= ?) OR "
                    "(? AND json_extract(draft, '$.r2_auto_publish')=1 AND next_attempt <= ?) OR "
                    "(? AND COALESCE(json_extract(draft, '$.r2_auto_publish'), 0)=0 AND next_attempt <= ? "
                    "AND json_extract(draft, '$.settings.auto_publish')=1)) ORDER BY digest_date DESC LIMIT 1",
                    (int(self.clock()), auto_r2, int(self.clock()), settings["auto_publish"], int(self.clock())),
                ).fetchone()
                episode = self._decode(row)
        if not episode:
            return
        if episode["state"] != "ready":
            previous_attempts = episode["attempts"]
            try:
                self._generate(episode, settings, auto_r2=auto_r2)
            except (AIWorkflowPaused, SupersededEpisode):
                raise
            except ScriptGenerationError as exc:
                self._require_ai()
                episode["attempts"] = max(episode["attempts"], previous_attempts + 1)
                draft = episode["draft"]
                failures = draft["script_failures"] = draft.get("script_failures", 0) + 1
                delay = scheduled_ai_retry_delay(failures)
                self._save(episode, "failed" if delay is None else "retry", error=str(exc), delay=delay or 0)
                logger.warning("Podcast %s script attempt %s failed: %s", episode["digest_date"], failures, exc)
                return
            except Exception as exc:
                self._require_ai()
                episode["attempts"] = max(episode["attempts"], previous_attempts + 1)
                terminal = episode["attempts"] - episode["draft"].get("script_failures", 0) >= MAX_ATTEMPTS
                error = str(exc) if isinstance(exc, (AudioError, PodcastError)) else type(exc).__name__
                self._save(episode, "failed" if terminal else "retry", error=error, delay=60)
                logger.warning("Podcast %s revision %s attempt %s failed: %s", episode["digest_date"],
                               episode["revision"], episode["attempts"], error)
                return
        r2_release = episode["draft"].get("r2_auto_publish", False)
        replace = episode["draft"].get("replace_release")
        if replace:
            r2_release = replace == "r2"
        legacy_release = settings["auto_publish"] and episode["draft"].get("settings", {}).get("auto_publish")
        if (episode["state"] == "ready" and episode["deadline"] is not None
                and (replace or (auto_r2 if r2_release else legacy_release))):
            try:
                self._publish(episode, distribution, public_origin, upload=r2_release)
            except AIWorkflowPaused:
                raise
            except (PodcastError, PodcastStorageError, AudioError, OSError) as exc:
                error = "节目文件读取失败" if isinstance(exc, OSError) else str(exc)
                self._save(episode, "ready", error=error, delay=R2_RELEASE_RETRY_SECONDS)
                logger.warning("Podcast %s release pending: %s", episode["digest_date"], error)

    def _generate(self, episode, settings, *, auto_r2=False):
        draft = episode["draft"]
        if episode["attempts"] == 0:
            draft.pop("script_failures", None)
        snapshot = draft.get("snapshot") or self.read_digest(episode["digest_date"])
        now = int(self.clock())
        if not snapshot and draft.get("recover_digest") and self.recover_digest:
            self._require_ai()
            try:
                snapshot = self.recover_digest(episode["digest_date"])
            except Exception as exc:
                raise ScriptGenerationError("恢复播客所需的当期日报生成失败") from exc
            self._require_ai()
        if not snapshot:
            expired = episode["deadline"] is not None and now >= episode["deadline"]
            if episode["deadline"] is None:
                episode["attempts"] += 1
                expired = episode["attempts"] >= MAX_ATTEMPTS
            self._save(episode, "failed" if expired else "waiting",
                       error="指定日期的结构化日报尚未定稿", delay=60)
            return
        episode["attempts"] += 1
        draft.pop("recover_digest", None)
        if "podcast_review" not in draft and not draft.get("script"):
            self._require_ai()
            snapshot, review = review_snapshot(snapshot, lambda: self.ai_service(settings["model"]))
            self._require_ai()
            draft["podcast_review"] = review
        draft["snapshot"] = snapshot
        if episode["deadline"] is not None and auto_r2 and not draft.get("replace_release"):
            draft["r2_auto_publish"] = True
        publication_at = episode["scheduled_at"] if episode["deadline"] is not None else now
        local_day = datetime.fromtimestamp(publication_at, ZoneInfo(self.settings_timezone())).date()
        publication_day = date.fromisoformat(draft.setdefault("publication_day", local_day.isoformat()))
        draft.setdefault("title", episode_title(publication_day))
        draft.setdefault("settings", settings)
        settings = draft["settings"]
        if "background" not in draft:
            draft["background"] = choose_background(self.root) if settings["background_music"] else ""
        self._save(episode, "running")
        ordered = queues(snapshot, settings)
        if not ordered:
            draft.pop("snapshot", None)
            raise PodcastError("本期日报没有可用事件")
        self._require_ai()
        tts_config = self.tts_config()
        audio = self.audio_class(self.root, settings, tts_config)
        if isinstance(audio, PodcastAudio):
            if settings.get("speech_tuning"):
                asr = self._asr_config()
                if asr:
                    audio.enable_review(asr)

            def checkpoint():
                self._require_ai()
                with self.database() as db:
                    if not db.execute("SELECT 1 FROM episodes WHERE digest_date=? AND revision=?",
                                      (episode["digest_date"], episode["revision"])).fetchone():
                        raise SupersededEpisode()
            audio.check_workflow = checkpoint
        draft["tts_speed"] = tts_config.get("speed")
        directory = self.root / "segments" / episode["digest_date"]
        target_dir = self.root / "episodes" / episode["digest_date"]
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"revision-{episode['revision']}.mp3"
        profile = draft.get("voice_profile")
        if profile != audio.voice_key:
            draft["rate"] = self._calibrated_rate(audio)
            draft["voice_profile"] = audio.voice_key
            draft["segments"] = []
            # A resumed job may have been sized for a slower or faster voice.
            for field in ("section_counts", "shortened", "tts_omitted", "audio", "media"):
                draft.pop(field, None)
        rate = draft["rate"]
        count, estimated = selection(ordered, settings, rate)
        if not draft.get("script") or not draft.get("description"):
            digest_sections = digest_headlines_by_section(snapshot)
            summaries = {}
            if not draft.get("script"):
                self._require_ai()
                try:
                    # The same editorial call can guide long-request splitting
                    # even when sending audio to an ASR service is disabled.
                    hints = {} if (settings.get("speech_tuning") or
                                   (tts_config.get("model") == "kokoro" and tts_config.get("lang_code") == "z")) else None
                    raw, validated, summaries = request_script(
                        self.ai_service(settings["model"]), ordered, count, estimated, rate, digest_sections,
                        phrasing=hints)
                    if hints is not None:
                        draft["phrasing"] = hints
                except Exception as exc:
                    raise ScriptGenerationError(f"播客 AI 写稿失败（{type(exc).__name__}）") from exc
                self._require_ai()
                draft["original_script"] = raw
                if not any(row["event_id"] in validated for key, section in ordered.items()
                           for row in section["events"][:count[key]]):
                    raise ScriptGenerationError("播客 AI 未返回有效的入选新闻稿")
                draft["script"] = validated
                draft.pop("script_error", None)
            draft["description"] = episode_summary(episode["digest_date"], digest_sections, summaries)
            draft["description_review"] = {
                "headlines": sum(len(s["headlines"]) for s in digest_sections.values()),
                "valid_ai_items": len(summaries),
            }
        section_leads = {section["events"][0]["event_id"] for key, section in ordered.items() if count[key]}
        planned_stories = sum(count.values())
        planned_ids = {row["event_id"] for key, section in ordered.items() for row in section["events"][:count[key]]}
        count = draft.get("section_counts", count)
        shortened = set(draft.get("shortened", []))
        omitted = set(draft.get("tts_omitted", []))
        skipped = []
        for key, section in ordered.items():
            playable = []
            for event in section["events"]:
                if event["event_id"] in omitted:
                    continue
                if story_copy(event, draft["script"], shortened)[0]:
                    playable.append(event)
                else:
                    skipped.append({"event_id": event["event_id"], "reason": "no_chinese_copy",
                                    "planned": event["event_id"] in planned_ids})
            section["events"] = playable
            count[key] = min(count[key], len(playable))
        draft["skipped"] = skipped
        missing = {row["event_id"] for row in skipped if row["planned"]}
        available = sum(len(section["events"]) for section in ordered.values())
        lost = max(0, planned_stories - available - len(omitted))
        if (lost + len(omitted)) * 100 > max(planned_stories, available + len(omitted)) * MAX_STORY_LOSS_PERCENT:
            raise PodcastError("可播中文新闻严重不足")
        # Redistribute unfilled slots before checking actual coverage, even for
        # a long edition where duration-based backfill would not run.
        while sum(count.values()) < min(available, planned_stories - len(omitted)):
            choices = [key for key, section in ordered.items() if count[key] < len(section["events"])]
            key = max(choices, key=lambda k: ordered[k]["events"][count[k]]["score"])
            count[key] += 1
        if not any(count.values()):
            raise PodcastError("本期日报没有足够的中文新闻正文")

        segment_records = {}

        def progress(key, files):
            segment_records[key].update(state="done", files=files)
            self._save(episode, "running")

        phrasing = draft.get("phrasing")
        for attempt in range(MAX_REVISIONS_PER_RUN + 1):
            segments, selected = compose(ordered, count, draft["script"], publication_day,
                                         settings["lexicon"], shortened, number_mode=settings["number_mode"],
                                         phrasing=phrasing)
            previous = {part["key"]: part for part in draft.get("segments", [])}
            segment_records = {}
            for position, segment in enumerate(segments, 1):
                key = segment["key"]
                cached = previous.get(key, {})
                if cached.get("input") != segment["spoken"]:
                    cached = {}
                segment_records[key] = {"key": key, "position": position, "input": segment["spoken"],
                                        "state": cached.get("state", "pending"), "files": cached.get("files", [])}
            background = draft["background"] if settings["background_music"] else ""
            draft["estimated_seconds"] = estimate_episode_seconds(segments, rate, background)
            draft.update(section_counts=count.copy(), shortened=sorted(shortened), selected=selected,
                         transcript="\n\n".join(segment["text"] for segment in segments),
                         segments=list(segment_records.values()))
            self._save(episode, "running")
            self._require_ai()
            try:
                paths = audio.segments(directory, segments, progress)
            except SegmentError as exc:
                # After normal retries, drop only failed news items. Recompose so that
                # empty sections, transitions, transcript and chapters remain aligned.
                ids = {row["event_id"] for row in selected}
                if (episode["attempts"] - draft.get("script_failures", 0) < MAX_ATTEMPTS
                        or omitted or not exc.keys or not exc.keys <= ids
                        or (len(exc.keys) + lost) * 100 > (len(ids) + lost) * MAX_STORY_LOSS_PERCENT):
                    raise
                omitted = exc.keys
                for key, section in ordered.items():
                    count[key] -= sum(row["event_id"] in omitted for row in section["events"][:count[key]])
                    section["events"] = [row for row in section["events"] if row["event_id"] not in omitted]
                draft["tts_omitted"] = sorted(omitted)
                logger.warning("Podcast %s omitting failed news items %s", episode["digest_date"], sorted(omitted))
                continue
            self._require_ai()
            metadata = audio.assemble(directory, target, segments, paths, background=background)
            self._require_ai()
            draft.update(audio=metadata, media=target.name)
            self._save(episode, "running")
            seconds = metadata["duration"]
            logger.info("Podcast %s snapshot=%s revision=%s sections=%s estimated=%s actual=%.2f",
                        episode["digest_date"], snapshot["generation_id"], episode["revision"],
                        count, draft["estimated_seconds"], seconds)
            # Duration guides selection. Never discard a finished story to meet a clock target.
            if omitted or seconds >= MIN_SECONDS or attempt + 1 >= MAX_REVISIONS_PER_RUN:
                break
            if all(count[key] == len(section["events"]) for key, section in ordered.items()):
                break
            # Reprice the remaining queue using the actual spoken copy and this episode's voice.
            spoken = metadata.get("speech_seconds", {})
            measured = [row for row in segments if row["key"].startswith("article-") and spoken.get(row["key"], 0) > 0]
            if measured:
                units = sum(speech_units(row["spoken"]) for row in measured)
                actual_rate = units / sum(spoken[row["key"]] for row in measured)
                if .5 <= actual_rate <= 18:
                    rate = actual_rate
            full_count = {key: len(section["events"]) for key, section in ordered.items()}
            pool, _ = compose(ordered, full_count, draft["script"], publication_day, settings["lexicon"],
                              shortened, number_mode=settings["number_mode"], phrasing=phrasing)
            estimates = {row["key"]: estimate_speech_seconds(row, rate) + NEWS_STORY_GAP
                         for row in pool if row["key"] in estimated}
            if not self._adjust(ordered, count, settings, estimates, metadata):
                break
        metrics = dict.fromkeys(("strict", "lenient", "source", "shortened", "skipped"), 0)
        for row in selected:
            metrics[row["copy_method"]] += 1
        metrics["skipped"] = sum(row["planned"] for row in skipped)
        scored_titles = [row["title_coverage"] for row in selected if row["title_coverage"] is not None]
        eligible = sum(metrics.values()) - metrics["shortened"]
        fallback_rate = (metrics["lenient"] + metrics["skipped"]) / max(1, eligible)
        final_ids = {row["event_id"] for row in selected}
        unavailable = (missing | omitted) & planned_ids
        unfilled = max(0, planned_stories - len(final_ids))
        draft["coverage"] = {
            "planned": planned_stories, "selected": len(final_ids),
            "missing_planned_ids": sorted(unavailable),
            "missing_section_leads": sorted(section_leads & unavailable),
            "digest_visible": len(snapshot["visible_event_ids"]) if "visible_event_ids" in snapshot else None,
            "planned_loss_rate": round(len(unavailable) / max(1, planned_stories), 3),
            "backfilled": min(len(unavailable), len(final_ids - planned_ids)),
            "tts_omitted": len(omitted), "unfilled": unfilled,
            "unfilled_rate": round(unfilled / max(1, planned_stories), 3),
        }
        if len(unavailable) * 100 > planned_stories * MAX_STORY_LOSS_PERCENT:
            logger.warning("Podcast %s lost %s/%s original stories before backfill",
                           episode["digest_date"], len(unavailable), planned_stories)
        draft["copy_review"] = {
            "counts": metrics, "lenient_or_skipped_rate": round(fallback_rate, 3),
            "event_review": draft.get("podcast_review", {}),
            "description_review": draft.get("description_review", {}),
            "titles_unavailable": sum(not row["headline"] for row in selected),
            "titles_checked": len(scored_titles),
            "titles_below_threshold": sum(score < .6 for score in scored_titles),
        }
        # Keep source headlines in the admin audit, outside routine logs.
        summary = {k: v for k, v in draft["copy_review"]["event_review"].items() if k != "groups"}
        logger.info("Podcast %s copy review %s", episode["digest_date"],
                    {**draft["copy_review"], "event_review": summary})
        if fallback_rate > .2:
            logger.warning("Podcast %s lenient or skipped copy exceeds 20%%", episode["digest_date"])
        self._check_stories(draft)
        if not MIN_SECONDS <= seconds <= MAX_SECONDS:
            logger.info("Podcast %s outside target duration, retaining all stories", episode["digest_date"])
        self._remember_rate(audio, episode["digest_date"], segments, metadata)
        self._save(episode, "ready")

    @staticmethod
    def _check_stories(draft):
        selected = draft.get("selected") or []
        audio = draft["audio"]
        durations = audio.get("speech_seconds", audio.get("segments", {}))
        planned = draft.get("coverage", {}).get("planned", 0)
        if (planned - len(selected)) * 100 > planned * MAX_STORY_LOSS_PERCENT:
            raise PodcastError("节目补位后仍缺少过多新闻")
        if not selected or not draft.get("transcript", "").strip():
            raise PodcastError("节目缺少新闻正文")
        if any(not durations.get(row["event_id"], 0) > 0 for row in selected):
            raise PodcastError("节目缺少已选新闻的音频段落")

    def _remember_rate(self, audio, day, segments, metadata):
        spoken = metadata.get("speech_seconds", {})
        units, seconds = 0.0, 0.0
        for segment in segments:
            if segment["key"].startswith("article-") and segment["key"] in spoken:
                units += speech_units(segment["spoken"])
                seconds += spoken[segment["key"]]
        if seconds > 0 and .5 <= units / seconds <= 18:
            with self.database() as db:
                db.execute("INSERT OR REPLACE INTO voice_samples VALUES (?, ?, ?, ?)",
                           (audio.voice_key, day, units, seconds))

    def _calibrated_rate(self, audio):
        with self.database() as db:
            units, elapsed = db.execute(
                "SELECT SUM(units), SUM(seconds) FROM (SELECT units, seconds FROM voice_samples "
                "WHERE voice=? ORDER BY digest_date DESC LIMIT 7)", (audio.voice_key,)
            ).fetchone()
        if elapsed:
            return units / elapsed
        duration = audio.calibrate(self.root / "segments" / "calibration", _CALIBRATION)
        rate = speech_units(_CALIBRATION) / duration
        if not .5 <= rate <= 18:
            raise AudioError("音色实测语速超出有效范围")
        return rate

    @staticmethod
    def _adjust(ordered, count, settings, estimated, metadata):
        seconds = metadata["duration"]
        if seconds < MIN_SECONDS:
            selected_ids = [event["event_id"] for key in count for event in ordered[key]["events"][:count[key]]]
            already_estimated = sum(estimated[key] for key in selected_ids)
            already_measured = sum(metadata["segments"].get(key, 0) for key in selected_ids)
            ratio = max(.25, min(2, already_measured / already_estimated)) if already_measured else 1
            active = [key for key in count if count[key] < len(ordered[key]["events"])]
            changed = False
            while active and seconds < TARGET_SECONDS:
                key = min(active, key=lambda k: count[k] / settings["section_weights"].get(k, 1))
                event = ordered[key]["events"][count[key]]
                seconds += estimated[event["event_id"]] * ratio
                count[key] += 1
                changed = True
                if count[key] == len(ordered[key]["events"]):
                    active.remove(key)
            return changed
        return False

    def media_file(self, digest_date, record):
        name = record.get("media") or ""
        if not re.fullmatch(r"revision-[1-9][0-9]*\.mp3", name):
            return None
        path = self.root / "episodes" / digest_date / name
        return path if path.is_file() else None

    def publish(self, digest_date, public_origin):
        with self.worker_lock() as acquired:
            if not acquired:
                raise PodcastError("节目任务正在运行，请稍后再试")
            episode = self.get(digest_date)
            if not episode:
                raise PodcastError("节目不存在")
            distribution = self.distribution()
            replace = episode["draft"].get("replace_release")
            upload = replace == "r2" if replace else r2_configured(distribution) or episode["draft"].get("r2_auto_publish", False)
            self._publish(episode, distribution, public_origin, upload=upload)
        return self.get(digest_date)

    def _publish(self, episode, distribution, public_origin, *, upload=False):
        if episode["state"] == "published":
            return
        self._require_ai()
        if episode["state"] != "ready":
            raise PodcastError("节目需通过正文和音频校验后发布")
        if not public_origin or not distribution["cover_url"]:
            raise PodcastError("请先配置站点对外地址和节目封面")
        if upload and not (r2_configured(distribution) and rss_owner_email(distribution)):
            raise PodcastError("请先保存完整的 R2 发布设置和 RSS 认领邮箱")
        draft = episode["draft"]
        path = self.media_file(episode["digest_date"], draft)
        if path is None:
            raise PodcastError("已合成的节目文件缺失，请重新生成")
        audio = inspect_audio(path, decode=True)
        self._check_stories(draft)
        if audio["duration"] != draft["audio"]["duration"] or audio["size"] != draft["audio"]["size"]:
            raise PodcastError("节目文件与已校验的音频记录不一致")
        previous = episode.get("published")
        published = {key: draft[key] for key in ("title", "transcript", "selected", "media")}
        if draft.get("description"):
            published["description"] = draft["description"]
        self._require_ai()
        if upload:
            published["audio_url"] = upload_episode(distribution, episode, path, audio["size"])
            published["r2_destination"] = r2_destination(distribution)
        published.update(revision_note=draft.get("revision_note", ""),
                         audio={**draft["audio"], **audio}, revision=episode["revision"],
                         digest_snapshot={key: draft["snapshot"].get(key) for key in (
                             "digest_date", "generation_id", "version", "window_start", "window_end", "timezone"
                         )},
                         published_at=previous["published_at"] if previous else int(self.clock()))
        self._require_ai()
        with self.database() as db:
            encoded = _dump(published)
            changed = db.execute("UPDATE episodes SET state='published', published=?, error='', updated_at=? "
                                 "WHERE digest_date=? AND revision=? AND state='ready'",
                                 (encoded, int(self.clock()), episode["digest_date"], episode["revision"])).rowcount
            if not changed:
                raise PodcastError("节目状态已变更，请刷新后重试")
            db.execute("INSERT INTO releases VALUES (?, ?, ?)",
                       (episode["digest_date"], episode["revision"], encoded))
            if upload:
                db.execute("INSERT INTO r2_local_cleanup VALUES (?, ?)", (episode["digest_date"], episode["revision"]))
            else:
                # Local RSS reads the new publication in this same transaction.
                self._retire_releases(db, episode["digest_date"], episode["revision"])
        if upload:
            self._sync_r2_feed(distribution, public_origin)
        else:
            self._clean_retired_audio(distribution)

    def _sync_r2_feed(self, distribution, public_origin):
        """Called under the worker lock so an older feed cannot overwrite a newer one."""
        if not public_origin or not r2_configured(distribution):
            return
        releases = self.list(released=True)
        if not releases:
            return
        url = r2_feed_url(distribution)
        settings = self.settings()
        settings.update({key: distribution[key] for key in ("cover_url", "owner_email", "use_admin_email")})
        body = rss_feed(settings, releases, public_origin, feed_url=url)
        destination = r2_destination(distribution).encode()
        digest = hashlib.sha256(destination + b"\n" + body).hexdigest()
        with self.database() as db:
            previous = db.execute("SELECT digest, error, retry_at FROM r2_feed_sync WHERE singleton=1").fetchone()
        if previous and previous["digest"] == digest:
            if not previous["error"]:
                self._clean_uploaded_audio()
                return
            if previous["retry_at"] > int(self.clock()):
                return
        error = ""
        if self.ai_unavailable():
            return
        try:
            upload_rss(distribution, body)
        except PodcastStorageError as exc:
            error = str(exc)
            logger.warning("Podcast RSS synchronization pending: %s", error)
        with self.database() as db:
            db.execute("INSERT INTO r2_feed_sync VALUES (1, ?, ?, ?, ?) ON CONFLICT(singleton) DO UPDATE SET "
                       "url=excluded.url, digest=excluded.digest, error=excluded.error, retry_at=excluded.retry_at",
                       (url, digest, error, int(self.clock()) + R2_RELEASE_RETRY_SECONDS if error else 0))
            if not error:
                # Only retire revisions superseded by a verified RSS upload.
                # The pending cleanup rows survive restarts and failed feed checks.
                pending = db.execute("SELECT digest_date, MAX(revision) FROM r2_local_cleanup "
                                     "GROUP BY digest_date").fetchall()
                for day, revision in pending:
                    self._retire_releases(db, day, revision)
        if not error:
            self._clean_uploaded_audio()
            self._clean_retired_audio(distribution)

    @staticmethod
    def _retire_releases(db, day, revision):
        # Enqueue in the publication transaction. Only touch files after commit.
        db.execute("""
            INSERT OR IGNORE INTO retired_audio (digest_date, revision, audio_url, destination)
            SELECT digest_date, revision, COALESCE(json_extract(published, '$.audio_url'), ''),
                   COALESCE(json_extract(published, '$.r2_destination'), '')
            FROM releases WHERE digest_date=? AND revision<?
        """, (day, revision))
        db.execute("DELETE FROM releases WHERE digest_date=? AND revision<?", (day, revision))

    def _clean_retired_audio(self, distribution):
        # Do not hold a database write lock during R2 I/O.
        with self.database() as db:
            rows = db.execute("""
                SELECT r.*, e.guid FROM retired_audio r JOIN episodes e USING (digest_date)
                WHERE r.retry_at<=? AND r.revision < json_extract(e.published, '$.revision')
                ORDER BY r.retry_at, r.digest_date LIMIT 10
            """, (int(self.clock()),)).fetchall()
        for row in rows:
            day, revision = row["digest_date"], row["revision"]
            try:
                if date.fromisoformat(day).isoformat() != day or revision < 1:
                    raise ValueError("invalid revision")
                folder = self.root / "episodes" / day
                if folder.is_symlink():
                    raise OSError("unsafe episode directory")
                (folder / f"revision-{revision}.mp3").unlink(missing_ok=True)
                if row["audio_url"]:
                    delete_replaced_episode(distribution, row["guid"], revision,
                                            row["audio_url"], row["destination"])
            except (OSError, PodcastStorageError, ValueError) as error:
                logger.warning("Podcast %s revision %s cleanup pending: %s", day, revision, error)
                with self.database() as db:
                    db.execute("UPDATE retired_audio SET retry_at=? WHERE digest_date=? AND revision=?",
                               (int(self.clock()) + R2_RELEASE_RETRY_SECONDS, day, revision))
            else:
                with self.database() as db:
                    db.execute("DELETE FROM retired_audio WHERE digest_date=? AND revision=?", (day, revision))

    def _clean_uploaded_audio(self):
        with self.database() as db:
            rows = db.execute("SELECT digest_date, revision FROM r2_local_cleanup ORDER BY digest_date LIMIT 10").fetchall()
            for day, revision in rows:
                try:
                    (self.root / "episodes" / day / f"revision-{revision}.mp3").unlink(missing_ok=True)
                    segments = self.root / "segments" / day
                    current = db.execute("SELECT revision, state FROM episodes WHERE digest_date=?", (day,)).fetchone()
                    if current and tuple(current) == (revision, "published") and segments.is_dir():
                        shutil.rmtree(segments)
                except OSError:
                    logger.warning("Podcast %s revision %s local cleanup pending", day, revision)
                    continue
                db.execute("DELETE FROM r2_local_cleanup WHERE digest_date=? AND revision=?", (day, revision))
