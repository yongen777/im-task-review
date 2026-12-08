"""独立知识库机器人的加密配置。"""
from __future__ import annotations

from dataclasses import replace
from threading import Lock

import httpx

from ..channel_config import ChannelConfigStore, mask_value
from ..channels.zdxlz import ZdxlzChannel
from ..config import Config, KnowledgeBotConfig
from ..state import StateStore
from .ocr import VisionOcrClient
from .pipeline import ChatLlmClient, RerankClient, SafeHttpTransport, valid_api_url, validate_api_key
from .sag import SagClient

CONFIG_KEY = "kb"
_CALLBACK_WITHOUT_OVERRIDE = "signed"
FIELDS = [
    {"key": "app_id", "label": "发信 AppID", "secret": True, "required": True, "group": "channel"},
    {"key": "app_secret", "label": "发信 AppSecret", "secret": True, "required": True, "group": "channel"},
    {"key": "verify_token", "label": "回调 Token", "secret": True, "required": True, "group": "channel"},
    {"key": "encrypt_key", "label": "回调 EncryptKey", "secret": True, "required": True, "group": "channel"},
    {"key": "sag_user", "label": "SAG 固定登录名", "secret": False, "required": True, "group": "channel"},
]
_REQUIRED_TEXT = {field["key"]: field["label"] for field in FIELDS if field["required"] and not field["secret"]}
_CONFIG_KEYS = {field["key"] for field in FIELDS} | {"callback_app_id", "api_base", "api_url"}


# 保留现有探测传输层的导入名。
_ProbeTransport = SafeHttpTransport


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

    def read(self, *, for_update: bool = False, for_candidate: bool = False) -> KnowledgeBotConfig:
        saved = self.store.read(CONFIG_KEY, for_update=for_update) or {}
        changes = {}
        # 模型（问答 / 精排 / OCR）统一收口到 .env（self.config.kb），数据库仅覆写通道与 SAG 凭据。
        for key in _CONFIG_KEYS:
            if key not in saved:
                continue
            changes[key] = saved[key]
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
        updates: dict[str, str] = {}
        for key, value in changes.items():
            if key not in _CONFIG_KEYS:
                continue
            cleaned = value.strip()
            if not cleaned and key in _REQUIRED_TEXT:
                raise ValueError(f"缺少必填项：{_REQUIRED_TEXT[key]}")
            if cleaned:
                updates[key] = cleaned
        for key in ("api_url", "api_base"):
            if key in updates:
                updates[key] = updates[key].rstrip("/")
        for address, credential, message in (
            ("api_base", "app_secret", "修改量子密信 API 地址时须重新填写 AppSecret"),
            ("api_url", "sag_user", "修改 SAG API 地址时须重新填写 SAG 固定登录名"),
        ):
            if address in updates and updates[address] != getattr(existing, address).rstrip("/") and not updates.get(credential):
                raise ValueError(message)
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
            existing = self.read(for_update=True, for_candidate=True)
            kb = self.candidate(existing, changes, enabled)
            payload: dict[str, str] = {}
            for key in _CONFIG_KEYS:
                val = getattr(kb, key)
                if val:
                    payload[key] = val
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
        kb = self.candidate(self.read(for_candidate=True), changes, None, probe=True)
        with (
            httpx.Client(transport=_ProbeTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=10.0) as channel_http,
            httpx.Client(transport=_ProbeTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=httpx.Timeout(30.0, connect=3.0)) as sag_http,
            httpx.Client(transport=_ProbeTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=httpx.Timeout(12.0, connect=3.0)) as llm_http,
            httpx.Client(transport=SafeHttpTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=httpx.Timeout(12.0, connect=3.0)) as rerank_http,
            httpx.Client(transport=SafeHttpTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=httpx.Timeout(25.0, connect=3.0)) as ocr_http,
        ):
            sag = SagClient(kb.api_url, kb.sag_user, http=sag_http)
            channel = ZdxlzChannel(channel_config(self.config, kb), http_client=channel_http)
            try:
                token_ok = bool(channel.get_access_token())
            except Exception:
                token_ok = False
            try:
                sag.sources()
                sag_ok = True
            except Exception:
                sag_ok = False
            checks: dict[str, bool] = {"zdxlz": token_ok, "sag": sag_ok}
            if kb.has_direct_llm:
                try:
                    validate_api_key(kb.llm_api_key)
                    if not valid_api_url(kb.llm_base_url):
                        raise ValueError("invalid llm url")
                    llm_client = ChatLlmClient(kb.llm_base_url, kb.llm_model, kb.llm_api_key, http=llm_http)
                    checks["llm"] = llm_client.ping()
                except Exception:
                    checks["llm"] = False
            elif kb.llm_base_url.strip() or kb.llm_model.strip():
                checks["llm"] = False
            if kb.has_rerank:
                try:
                    validate_api_key(kb.rerank_api_key)
                    if not valid_api_url(kb.rerank_url):
                        raise ValueError("invalid rerank url")
                    rerank_client = RerankClient(kb.rerank_url, kb.rerank_model, kb.rerank_api_key, http=rerank_http)
                    checks["rerank"] = bool(rerank_client.rerank("测试", ["测试文档"], top_n=1))
                except Exception:
                    checks["rerank"] = False
            elif kb.rerank_url.strip() or kb.rerank_model.strip():
                checks["rerank"] = False
            if kb.has_ocr:
                models = list(dict.fromkeys(m for m in (kb.ocr_model, kb.ocr_vl_model) if m))
                ocr_ok = True
                try:
                    validate_api_key(kb.effective_ocr_api_key)
                    if not valid_api_url(kb.effective_ocr_base_url):
                        raise ValueError("invalid ocr url")
                except Exception:
                    ocr_ok = False
                if ocr_ok:
                    for model_name in models:
                        try:
                            ocr_client = VisionOcrClient(
                                kb.effective_ocr_base_url, model_name, kb.effective_ocr_api_key,
                                max_retries=0, http=ocr_http,
                            )
                            if not ocr_client.ping():
                                ocr_ok = False
                                break
                        except Exception:
                            ocr_ok = False
                            break
                checks["ocr"] = ocr_ok
            elif kb.ocr_base_url.strip() or kb.ocr_model.strip() or kb.ocr_vl_model.strip():
                checks["ocr"] = False
        return checks
