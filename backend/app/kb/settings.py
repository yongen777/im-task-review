"""独立知识库机器人的加密配置。"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import replace
from threading import Lock
from urllib.parse import urlsplit

import httpx

from ..channel_config import ChannelConfigStore, mask_value
from ..channels.zdxlz import ZdxlzChannel
from ..config import Config, KnowledgeBotConfig
from ..state import StateStore
from .pipeline import ChatLlmClient, RerankClient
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
]
_OPTIONAL_CLEARABLE = {field["key"] for field in FIELDS if not field["required"] and not field["secret"]}
_CONFIG_KEYS = {field["key"] for field in FIELDS} | {"callback_app_id", "api_base", "api_url"}


_METADATA_HOSTS = {"metadata", "metadata.google.internal", "metadata.goog", "instance-data", "instance-data.ec2.internal"}
_METADATA_IPS = {ipaddress.ip_address(value) for value in ("100.100.100.200", "fd00:ec2::254")}


def _blocked_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        try:
            # 系统解析器也接受缩写、十六进制等 IPv4 写法。
            ip = ipaddress.IPv4Address(socket.inet_aton(address))
        except OSError:
            return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_link_local or ip in _METADATA_IPS


def valid_api_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError:
        return False
    host = (url.hostname or "").rstrip(".").lower()
    return bool(url.scheme in {"http", "https"} and host and not (
        url.username is not None or url.password is not None or url.query or url.fragment
        or any(character.isspace() for character in value)
        or "\\" in value or "%" in url.netloc
        or host in _METADATA_HOSTS or _blocked_address(host)
    ))


class _ProbeTransport(httpx.HTTPTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        original = request.url
        base = str(original.copy_with(path="/", query=None, fragment=None))
        if not valid_api_url(base):
            raise ValueError("探测目标地址不可用")
        addresses = socket.getaddrinfo(
            original.raw_host.decode("ascii"), original.port or (443 if original.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
        if not addresses or any(_blocked_address(info[4][0]) for info in addresses):
            raise ValueError("探测目标地址不可用")
        # 直接连接已校验的解析结果，保留 HTTP Host 和 HTTPS 证书校验主机名。
        if original.scheme == "https":
            request.extensions["sni_hostname"] = original.raw_host.decode("ascii")
        request.url = original.copy_with(host=addresses[0][4][0])
        try:
            return super().handle_request(request)
        finally:
            request.url = original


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
        changes = {}
        for key in _CONFIG_KEYS:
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
            if cleaned:
                updates[key] = cleaned
            elif key in _OPTIONAL_CLEARABLE:
                updates[key] = "0.25" if key == "rerank_min_score" else ""
        for key in ("api_url", "api_base", "llm_base_url", "rerank_url"):
            if key in updates:
                updates[key] = updates[key].rstrip("/")
        for address, credential, message in (
            ("api_base", "app_secret", "修改量子密信 API 地址时须重新填写 AppSecret"),
            ("api_url", "sag_user", "修改 SAG API 地址时须重新填写 SAG 固定登录名"),
        ):
            if address in updates and updates[address] != getattr(existing, address).rstrip("/") and not updates.get(credential):
                raise ValueError(message)
        for address, credential, message in (
            ("llm_base_url", "llm_api_key", "修改问答模型接口地址时须重新填写问答模型 API Key"),
            ("rerank_url", "rerank_api_key", "修改精排接口地址时须重新填写精排模型 API Key"),
        ):
            old_addr = getattr(existing, address).rstrip("/")
            if (address in updates and updates[address] and old_addr
                    and updates[address] != old_addr and getattr(existing, credential)
                    and not updates.get(credential)):
                raise ValueError(message)
        kb = replace(existing, **updates)
        if kb.app_id != existing.app_id and "callback_app_id" not in updates:
            kb = replace(kb, callback_app_id="")
        if not kb.llm_base_url and not kb.llm_model:
            kb = replace(kb, llm_api_key="")
        if not kb.rerank_url and not kb.rerank_model:
            kb = replace(kb, rerank_api_key="")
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
            existing = self.read(for_update=True)
            kb = self.candidate(existing, changes, enabled)
            payload: dict[str, str] = {}
            for key in _CONFIG_KEYS:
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
        kb = self.candidate(self.read(), changes, None, probe=True)
        with (
            httpx.Client(transport=_ProbeTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=10.0) as channel_http,
            httpx.Client(transport=_ProbeTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=httpx.Timeout(30.0, connect=3.0)) as sag_http,
            httpx.Client(transport=_ProbeTransport(trust_env=False), trust_env=False,
                         follow_redirects=False, timeout=httpx.Timeout(12.0, connect=3.0)) as model_http,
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
                    llm_client = ChatLlmClient(kb.llm_base_url, kb.llm_model, kb.llm_api_key, http=model_http)
                    checks["llm"] = llm_client.ping()
                except Exception:
                    checks["llm"] = False
            if kb.has_rerank:
                try:
                    rerank_client = RerankClient(kb.rerank_url, kb.rerank_model, kb.rerank_api_key, http=model_http)
                    checks["rerank"] = bool(rerank_client.rerank("测试", ["测试文档"], top_n=1))
                except Exception:
                    checks["rerank"] = False
        return checks
