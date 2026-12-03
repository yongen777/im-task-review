"""独立知识库机器人的加密配置。"""
from __future__ import annotations

from dataclasses import replace
from threading import Lock
from urllib.parse import urlsplit

from ..channel_config import ChannelConfigStore, mask_value
from ..channels.zdxlz import ZdxlzChannel
from ..config import Config, KnowledgeBotConfig
from ..state import StateStore
from .sag import SagClient

CONFIG_KEY = "kb"
_CALLBACK_WITHOUT_OVERRIDE = "signed"
FIELDS = [
    {"key": "app_id", "label": "发信 AppID", "secret": True, "required": True},
    {"key": "app_secret", "label": "发信 AppSecret", "secret": True, "required": True},
    {"key": "verify_token", "label": "回调 Token", "secret": True, "required": True},
    {"key": "encrypt_key", "label": "回调 EncryptKey", "secret": True, "required": True},
    {"key": "api_url", "label": "SAG API 地址", "secret": False, "required": False},
    {"key": "sag_user", "label": "SAG 固定登录名", "secret": False, "required": True},
]
_CONFIG_KEYS = {field["key"] for field in FIELDS} | {"callback_app_id", "api_base"}


def valid_api_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError:
        return False
    return bool(url.scheme in {"http", "https"} and url.hostname and not (
        url.username is not None or url.password is not None or url.query or url.fragment
        or any(character.isspace() for character in value)
    ))


def conflicts(kb: KnowledgeBotConfig, main: dict[str, str]) -> bool:
    main_id = main.get("app_id")
    return bool(main_id and main_id in (kb.app_id, kb.callback_app_id)) or any(
        main.get(key) and main[key] == getattr(kb, key)
        for key in ("app_secret", "verify_token", "encrypt_key")
    )


def channel_config(config: Config, kb: KnowledgeBotConfig) -> Config:
    return Config(
        public_port=config.public_port, admin_port=config.admin_port, public_base_url=config.public_base_url,
        app_id=kb.app_id, app_secret=kb.app_secret, verify_token=kb.verify_token,
        encrypt_key=kb.encrypt_key, api_base=kb.api_base,
    )


class KnowledgeSettings:
    def __init__(self, state: StateStore, config: Config, main_channel: ZdxlzChannel) -> None:
        self.state = state
        self.config = config
        self.main_channel = main_channel
        self.store = ChannelConfigStore(state.conn, state.lock, state.data_dir)
        self._save_lock = Lock()

    def read(self, *, for_update: bool = False) -> KnowledgeBotConfig:
        saved = self.store.read(CONFIG_KEY, for_update=for_update) or {}
        changes = {key: saved[key] for key in _CONFIG_KEYS if key in saved}
        if changes.get("callback_app_id") == _CALLBACK_WITHOUT_OVERRIDE:
            changes["callback_app_id"] = ""
        if saved.get("enabled") in {"0", "1"}:
            changes["enabled"] = saved["enabled"] == "1"
        return replace(self.config.kb, **changes)

    def view(self, kb: KnowledgeBotConfig, startup: KnowledgeBotConfig, running: bool) -> dict:
        return {
            "enabled": kb.enabled, "running": running, "restart_required": kb != startup,
            "fields": FIELDS,
            "values": {
                field["key"]: mask_value(getattr(kb, field["key"])) if field["secret"]
                else getattr(kb, field["key"])
                for field in FIELDS
            },
        }

    def conflicts_with_main(self, kb: KnowledgeBotConfig, *, include_saved: bool = False) -> bool:
        credentials = [vars(self.config), vars(self.main_channel.config)]
        if include_saved:
            credentials.append(self.store.read("zdxlz") or {})
        return any(conflicts(kb, main) for main in credentials)

    def candidate(self, existing: KnowledgeBotConfig, changes: dict[str, str], enabled: bool | None,
                  *, probe: bool = False) -> KnowledgeBotConfig:
        updates = {key: value.strip() for key, value in changes.items() if key in _CONFIG_KEYS and value.strip()}
        for key in ("api_url", "api_base"):
            if key in updates:
                updates[key] = updates[key].rstrip("/")
        kb = replace(existing, **updates)
        if kb.app_id != existing.app_id and "callback_app_id" not in updates:
            kb = replace(kb, callback_app_id="")
        if enabled is not None:
            kb = replace(kb, enabled=enabled)
        if self.conflicts_with_main(kb, include_saved=True):
            raise ValueError("知识库机器人凭据与主任务机器人冲突，请填写独立凭据")
        for key, label in (("api_url", "SAG API 地址"), ("api_base", "量子密信 API 地址")):
            if not valid_api_url(getattr(kb, key)):
                raise ValueError(f"{label}必须是有效的 HTTP 或 HTTPS 地址")
        for field in FIELDS:
            required = field["required"] and (kb.enabled or probe)
            if required and not getattr(kb, field["key"]).strip():
                raise ValueError(f"缺少必填项：{field['label']}")
        return kb

    def save(self, changes: dict[str, str], enabled: bool | None, actor: str) -> KnowledgeBotConfig:
        conn = self.state.conn
        with self._save_lock, self.state.lock, conn:
            existing = self.read(for_update=True)
            kb = self.candidate(existing, changes, enabled)
            payload = {key: getattr(kb, key) for key in _CONFIG_KEYS if getattr(kb, key)}
            payload["callback_app_id"] = kb.callback_app_id or _CALLBACK_WITHOUT_OVERRIDE
            payload["enabled"] = "1" if kb.enabled else "0"
            self.store.write_payload(CONFIG_KEY, payload, now_str=self.state.now_str())
            self.state._insert_audit_unlocked(
                actor, "kb.config.save", "channel", CONFIG_KEY,
                {"fields": sorted(payload), "enabled": kb.enabled},
            )
            conn.commit()
        return kb

    def probe(self, changes: dict[str, str]) -> dict:
        kb = self.candidate(self.read(), changes, None, probe=True)
        sag = SagClient(kb.api_url, kb.sag_user)
        channel = ZdxlzChannel(channel_config(self.config, kb))
        try:
            try:
                token_ok = bool(channel.get_access_token())
            except Exception:
                token_ok = False
            try:
                sag.sources()
                sag_ok = True
            except Exception:
                sag_ok = False
        finally:
            channel.close()
            sag.close()
        return {"zdxlz": token_ok, "sag": sag_ok}
