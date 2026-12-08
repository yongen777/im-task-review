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
_CLEARED_OPTIONAL = "__cleared__"
FIELDS = [
    {"key": "app_id", "label": "发信 AppID", "secret": True, "required": True, "group": "channel"},
    {"key": "app_secret", "label": "发信 AppSecret", "secret": True, "required": True, "group": "channel"},
    {"key": "verify_token", "label": "回调 Token", "secret": True, "required": True, "group": "channel"},
    {"key": "encrypt_key", "label": "回调 EncryptKey", "secret": True, "required": True, "group": "channel"},
    {"key": "sag_user", "label": "SAG 固定登录名", "secret": False, "required": True, "group": "channel"},
    {"key": "llm_base_url", "label": "问答模型接口地址（OpenAI 兼容，可选）", "secret": False, "required": False, "group": "model"},
    {"key": "llm_model", "label": "问答模型名称（如 qwen-plus，可选）", "secret": False, "required": False, "group": "model"},
    {"key": "llm_api_key", "label": "问答模型 API Key（可选）", "secret": True, "required": False, "group": "model"},
    {"key": "rerank_url", "label": "精排 Rerank 接口地址（可选）", "secret": False, "required": False, "group": "model"},
    {"key": "rerank_model", "label": "精排模型名称（如 qwen3.7-text-rerank，可选）", "secret": False, "required": False, "group": "model"},
    {"key": "rerank_api_key", "label": "精排模型 API Key（可选）", "secret": True, "required": False, "group": "model"},
    {"key": "rerank_min_score", "label": "精排拒答阈值（0~1，默认 0.25）", "secret": False, "required": False, "group": "model"},
    {"key": "ocr_base_url", "label": "OCR / 视觉接口地址（OpenAI 兼容，留空复用问答地址）", "secret": False, "required": False, "group": "ocr"},
    {"key": "ocr_model", "label": "默认 OCR 模型（扫描 PDF / 表格，如 qwen3.5-ocr）", "secret": False, "required": False, "group": "ocr"},
    {"key": "ocr_vl_model", "label": "视觉理解模型（流程图 / 海报，如 qwen3-vl-plus，可选）", "secret": False, "required": False, "group": "ocr"},
    {"key": "ocr_api_key", "label": "OCR 模型 API Key（复用问答地址时可留空）", "secret": True, "required": False, "group": "ocr"},
]
_MODEL_CONFIGS = (
    ("llm_base_url", "llm_model", "llm_api_key", "llm_key_bound_url", "问答模型"),
    ("rerank_url", "rerank_model", "rerank_api_key", "rerank_key_bound_url", "精排"),
)
_OCR_HOT_KEYS = {"ocr_base_url", "ocr_model", "ocr_vl_model", "ocr_api_key", "ocr_key_bound_url", "ocr_max_pages"}
_REQUIRED_TEXT = {field["key"]: field["label"] for field in FIELDS if field["required"] and not field["secret"]}
_BINDING_KEYS = {bound for _, _, _, bound, _ in _MODEL_CONFIGS} | {"ocr_key_bound_url"}
_OPTIONAL_CLEARABLE = {field["key"] for field in FIELDS if not field["required"]} | _BINDING_KEYS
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
        for key in _CONFIG_KEYS | _BINDING_KEYS:
            if key not in saved:
                continue
            val = saved[key]
            if key in _OPTIONAL_CLEARABLE and val == _CLEARED_OPTIONAL:
                changes[key] = "0.25" if key == "rerank_min_score" else ""
            else:
                changes[key] = val
        if changes.get("callback_app_id") == _CALLBACK_WITHOUT_OVERRIDE:
            changes["callback_app_id"] = ""
        if saved.get("enabled") in {"0", "1"}:
            changes["enabled"] = saved["enabled"] == "1"
        kb = replace(self.config.kb, **changes)
        for address, _, credential, bound, _ in _MODEL_CONFIGS:
            key = getattr(kb, credential)
            target = getattr(kb, address).rstrip("/")
            if not key:
                kb = replace(kb, **{bound: ""})
                continue
            # 旧库密钥沿用旧库地址，环境密钥始终以其环境地址为准。
            env_target = getattr(self.config.kb, address).rstrip("/")
            binding = env_target
            if credential in saved:
                binding = changes.get(bound, target if address in saved else env_target)
            kb = replace(kb, **{bound: binding})
            if not for_candidate and (not target or target != binding):
                kb = replace(kb, **{credential: "", bound: ""})
        # OCR 独立密钥同样按生效目标地址绑定，防修改地址后旧密钥泄漏。
        ocr_target = kb.effective_ocr_base_url
        if not kb.ocr_api_key:
            kb = replace(kb, ocr_key_bound_url="")
        else:
            env_ocr_target = self.config.kb.effective_ocr_base_url
            ocr_binding = env_ocr_target
            if "ocr_api_key" in saved:
                ocr_binding = changes.get(
                    "ocr_key_bound_url",
                    ocr_target if ("ocr_base_url" in saved or "llm_base_url" in saved) else env_ocr_target,
                )
            kb = replace(kb, ocr_key_bound_url=ocr_binding)
            if not for_candidate and (not ocr_target or ocr_target != ocr_binding):
                kb = replace(kb, ocr_api_key="", ocr_key_bound_url="")
        return kb

    @staticmethod
    def needs_restart(current: KnowledgeBotConfig, startup: KnowledgeBotConfig) -> bool:
        return any(
            getattr(current, key) != getattr(startup, key)
            for key in vars(startup)
            if key not in _OCR_HOT_KEYS
        )

    def view(self, kb: KnowledgeBotConfig, startup: KnowledgeBotConfig, running: bool) -> dict:
        return {
            "enabled": kb.enabled, "running": running, "restart_required": self.needs_restart(kb, startup),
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
            if key in {"llm_api_key", "rerank_api_key", "ocr_api_key"}:
                validate_api_key(value)
            cleaned = value.strip()
            if not cleaned and key in _REQUIRED_TEXT:
                raise ValueError(f"缺少必填项：{_REQUIRED_TEXT[key]}")
            if cleaned:
                updates[key] = cleaned
            elif key in _OPTIONAL_CLEARABLE:
                updates[key] = "0.25" if key == "rerank_min_score" else ""
        for key in ("api_url", "api_base", "llm_base_url", "rerank_url", "ocr_base_url"):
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
        for address, model, credential, bound, label in _MODEL_CONFIGS:
            target = getattr(kb, address)
            key = getattr(kb, credential)
            if not target and not getattr(kb, model):
                kb = replace(kb, **{credential: "", bound: ""})
                continue
            if target and key and credential not in updates and target != getattr(existing, bound):
                raise ValueError(f"修改{label}接口地址时须重新填写{label} API Key")
            validate_api_key(key)
            kb = replace(kb, **{bound: target if key else ""})
        ocr_target = kb.effective_ocr_base_url
        has_any_ocr_model = bool(kb.ocr_model or kb.ocr_vl_model)
        if not kb.ocr_base_url and not has_any_ocr_model:
            kb = replace(kb, ocr_api_key="", ocr_key_bound_url="")
        else:
            if kb.ocr_api_key and "ocr_api_key" not in updates and ocr_target != existing.ocr_key_bound_url:
                raise ValueError("修改 OCR 接口地址时须重新填写 OCR API Key")
            validate_api_key(kb.ocr_api_key)
            kb = replace(kb, ocr_key_bound_url=ocr_target if kb.ocr_api_key else "")
        if enabled is not None:
            kb = replace(kb, enabled=enabled)
        if self.conflicts_with_main(kb, include_saved=True):
            raise ValueError("知识库机器人凭据与主任务机器人冲突，请填写独立凭据")
        for key, label in (("api_url", "SAG API 地址"), ("api_base", "量子密信 API 地址")):
            if not valid_api_url(getattr(kb, key)):
                raise ValueError(f"{label}必须是有效的 HTTP 或 HTTPS 地址")
        if bool(kb.llm_base_url) != bool(kb.llm_model):
            raise ValueError("问答模型接口地址与模型名称需同时填写，或同时留空以使用默认 SAG 问答")
        if kb.llm_base_url and not valid_api_url(kb.llm_base_url):
            raise ValueError("问答模型接口地址必须是有效的 HTTP 或 HTTPS 地址")
        if bool(kb.rerank_url) != bool(kb.rerank_model):
            raise ValueError("精排接口地址与精排模型名称需同时填写，或同时留空以关闭精排")
        if kb.rerank_url and not valid_api_url(kb.rerank_url):
            raise ValueError("精排接口地址必须是有效的 HTTP 或 HTTPS 地址")
        if kb.ocr_base_url and not valid_api_url(kb.ocr_base_url):
            raise ValueError("OCR 接口地址必须是有效的 HTTP 或 HTTPS 地址")
        if kb.ocr_base_url and not has_any_ocr_model:
            raise ValueError("填写 OCR 接口地址时请至少填写一个 OCR 或视觉模型名称")
        if has_any_ocr_model and not ocr_target:
            raise ValueError("配置 OCR 模型前请填写 OCR 接口地址，或先配置问答模型接口地址")
        try:
            threshold = float(kb.rerank_min_score)
        except ValueError as exc:
            raise ValueError("精排拒答阈值必须是 0 到 1 之间的数字") from exc
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("精排拒答阈值必须在 0 到 1 之间")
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
            for key in _CONFIG_KEYS | _BINDING_KEYS:
                val = getattr(kb, key)
                if val:
                    payload[key] = val
                elif key in _OPTIONAL_CLEARABLE:
                    payload[key] = _CLEARED_OPTIONAL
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
                    llm_client = ChatLlmClient(kb.llm_base_url, kb.llm_model, kb.llm_api_key, http=llm_http)
                    checks["llm"] = llm_client.ping()
                except Exception:
                    checks["llm"] = False
            if kb.has_rerank:
                try:
                    rerank_client = RerankClient(kb.rerank_url, kb.rerank_model, kb.rerank_api_key, http=rerank_http)
                    checks["rerank"] = bool(rerank_client.rerank("测试", ["测试文档"], top_n=1))
                except Exception:
                    checks["rerank"] = False
            if kb.has_ocr:
                models = list(dict.fromkeys(m for m in (kb.ocr_model, kb.ocr_vl_model) if m))
                ocr_ok = True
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
        return checks
