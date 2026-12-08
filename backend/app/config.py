# -*- coding: utf-8 -*-
"""IMTask 配置模块（严格对齐规格书 v1.2 §4.1、§7.4、§12、§16 P1/P3/P7/P8/P9/P10/P11）。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]

try:
    from zoneinfo import ZoneInfo

    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - Windows 无 tzdata 时回退固定东八区
    SHANGHAI_TZ = timezone(timedelta(hours=8))

TIME_FMT = "%Y-%m-%d %H:%M:%S"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MISSING_PORT_MSG = "未配置端口，请向运维申请后写入 env"
SAME_PORT_MSG = "业务端口与后台端口不能相同"


def load_project_dotenv(dotenv_path: Optional[Path] = None) -> bool:
    """§16 P1：启动时加载项目根 .env（python-dotenv）；文件不存在则只读系统环境变量。"""
    target = dotenv_path or (PROJECT_ROOT / ".env")
    if not target.is_file():
        return False
    if load_dotenv is not None:
        return bool(load_dotenv(dotenv_path=target, override=False))
    # 兜底解析（防极端环境未装 python-dotenv 时仍能读 .env）
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = val
    return True


def resolve_data_dir(dotenv_path: Optional[Path] = None) -> Path:
    """加载 .env 并解析数据目录（供 CLI 脚本在不依赖端口配置时读取数据库路径）。"""
    load_project_dotenv(dotenv_path=dotenv_path)
    data_dir_raw = os.environ.get("IMT_DATA_DIR", "").strip() or "data"
    return Path(data_dir_raw)


def resolve_data_inbox_dir(data_dir: Path) -> Path:
    configured = os.environ.get("IMT_DATA_INBOX_DIR", "").strip()
    return (Path(configured) if configured else data_dir / "data_inbox").resolve()


def resolve_logs_dir(data_dir: Path) -> Path:
    configured = os.getenv("IMT_LOGS_DIR", "").strip()
    return Path(configured) if configured else data_dir / "logs"


def default_now() -> datetime:
    """返回固定 Asia/Shanghai 时区的当前时间。"""
    return datetime.now(SHANGHAI_TZ)


def format_dt(dt: datetime) -> str:
    """将 datetime 转为规格书 §4.1 规定的本地时间字符串 YYYY-MM-DD HH:MM:SS。"""
    if dt.tzinfo is not None:
        dt = dt.astimezone(SHANGHAI_TZ)
    return dt.strftime(TIME_FMT)


def parse_dt(value: str) -> datetime:
    """解析 YYYY-MM-DD HH:MM:SS 为带 Asia/Shanghai 时区的 datetime。"""
    naive = datetime.strptime(value.strip(), TIME_FMT)
    return naive.replace(tzinfo=SHANGHAI_TZ)


def canonical_part(period_key: str) -> str:
    """实例/批次 period_key → 归属周期键（剥掉 `#YYYYMMDDHHMMSS[-N]` 重推批次后缀）。

    2026-11-20 切期改造：同一归属周期（含全部重推批次）在做「去重 / 幂等 / 完成同步」
    时以该键为准。无 `#` 的历史键原样返回（恒等）。
    放在 config（叶子模块）：state 与 scheduler 都要用，又不能互相 import。
    """
    return str(period_key or "").split("#", 1)[0]


def _abort_missing_port() -> None:
    """§16 P11：只保留 SystemExit，不额外 print，避免重复输出。"""
    raise SystemExit(MISSING_PORT_MSG)


def _abort_same_port() -> None:
    """§16 P10：业务端口与后台端口相同时启动失败退出。"""
    raise SystemExit(SAME_PORT_MSG)


def is_valid_public_base_url(url: str) -> bool:
    """§16 P9：校验 IMT_PUBLIC_BASE_URL 的 scheme ∈ {http, https} 且有非空 host。"""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip()
    return scheme in ("http", "https") and bool(host)


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, min(maximum, int(raw)))
    except ValueError:
        return default


def _parse_rerank_min_score(raw: str, default: float = 0.25) -> float:
    text = (raw or "").strip()
    if not text:
        return default
    try:
        val = float(text)
    except ValueError:
        return default
    return max(0.0, min(1.0, val))


@dataclass(frozen=True)
class KnowledgeBotConfig:
    enabled: bool = False
    api_url: str = "http://127.0.0.1:8000"
    sag_user: str = field(default="", repr=False)
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    encrypt_key: str = field(default="", repr=False)
    verify_token: str = field(default="", repr=False)
    api_base: str = "https://imtwo.zdxlz.com"
    callback_app_id: str = ""
    # 2026-12-04 企业级问答编排（私有化通用配置，留空自动平滑降级）
    llm_base_url: str = ""
    llm_api_key: str = field(default="", repr=False)
    llm_key_bound_url: str = ""
    llm_model: str = ""
    rerank_url: str = ""
    rerank_api_key: str = field(default="", repr=False)
    rerank_key_bound_url: str = ""
    rerank_model: str = ""
    rerank_min_score: str = "0.25"
    # 2026-12-08 扫描版 PDF 与图片 OCR/视觉预处理（通用 OpenAI 视觉兼容，留空可复用问答端点或自动降级）
    ocr_base_url: str = ""
    ocr_api_key: str = field(default="", repr=False)
    ocr_key_bound_url: str = ""
    ocr_model: str = ""
    ocr_vl_model: str = ""
    ocr_max_pages: int = 80
    max_workers: int = 16
    max_pending: int = 256
    cache_ttl_seconds: int = 600

    @property
    def has_direct_llm(self) -> bool:
        return bool(self.llm_base_url.strip() and self.llm_model.strip())

    @property
    def has_rerank(self) -> bool:
        return bool(self.rerank_url.strip() and self.rerank_model.strip())

    @property
    def effective_ocr_base_url(self) -> str:
        return self.ocr_base_url.strip().rstrip("/") or self.llm_base_url.strip().rstrip("/")

    @property
    def effective_ocr_api_key(self) -> str:
        if self.ocr_base_url.strip():
            return self.ocr_api_key.strip()
        return self.ocr_api_key.strip() or self.llm_api_key.strip()

    @property
    def effective_ocr_model(self) -> str:
        return self.ocr_model.strip() or self.ocr_vl_model.strip()

    @property
    def effective_ocr_vl_model(self) -> str:
        return self.ocr_vl_model.strip() or self.ocr_model.strip()

    @property
    def has_ocr(self) -> bool:
        return bool(self.effective_ocr_base_url and (self.ocr_model.strip() or self.ocr_vl_model.strip()))

    @property
    def has_ocr_vl(self) -> bool:
        return bool(self.effective_ocr_base_url and self.ocr_vl_model.strip())

    @property
    def rerank_min_score_value(self) -> float:
        return _parse_rerank_min_score(self.rerank_min_score, 0.25)

    @classmethod
    def from_env(cls) -> "KnowledgeBotConfig":
        return cls(
            enabled=os.environ.get("IMT_KB_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"},
            api_url=os.environ.get("IMT_KB_API_URL", "").strip().rstrip("/") or cls.api_url,
            sag_user=os.environ.get("IMT_KB_SAG_USER", ""),
            app_id=os.environ.get("IMT_KB_ZDXLZ_APP_ID", "").strip(),
            callback_app_id=os.environ.get("IMT_KB_ZDXLZ_CALLBACK_APP_ID", "").strip(),
            app_secret=os.environ.get("IMT_KB_ZDXLZ_APP_SECRET", "").strip(),
            encrypt_key=os.environ.get("IMT_KB_ZDXLZ_ENCRYPT_KEY", "").strip(),
            verify_token=os.environ.get("IMT_KB_ZDXLZ_VERIFY_TOKEN", "").strip(),
            api_base=os.environ.get("IMT_KB_ZDXLZ_API_BASE", "").strip().rstrip("/")
            or cls.api_base,
            llm_base_url=os.environ.get("IMT_KB_LLM_BASE_URL", "").strip().rstrip("/"),
            llm_api_key=os.environ.get("IMT_KB_LLM_API_KEY", ""),
            llm_model=os.environ.get("IMT_KB_LLM_MODEL", "").strip(),
            rerank_url=os.environ.get("IMT_KB_RERANK_URL", "").strip().rstrip("/"),
            rerank_api_key=os.environ.get("IMT_KB_RERANK_API_KEY", ""),
            rerank_model=os.environ.get("IMT_KB_RERANK_MODEL", "").strip(),
            rerank_min_score=os.environ.get("IMT_KB_RERANK_MIN_SCORE", "").strip() or cls.rerank_min_score,
            ocr_base_url=os.environ.get("IMT_KB_OCR_BASE_URL", "").strip().rstrip("/"),
            ocr_api_key=os.environ.get("IMT_KB_OCR_API_KEY", ""),
            ocr_model=os.environ.get("IMT_KB_OCR_MODEL", "").strip(),
            ocr_vl_model=os.environ.get("IMT_KB_OCR_VL_MODEL", "").strip(),
            ocr_max_pages=_env_int("IMT_KB_OCR_MAX_PAGES", cls.ocr_max_pages, minimum=1, maximum=300),
            max_workers=_env_int("IMT_KB_MAX_WORKERS", cls.max_workers, minimum=2, maximum=64),
            max_pending=_env_int("IMT_KB_MAX_PENDING", cls.max_pending, minimum=16, maximum=1024),
            cache_ttl_seconds=_env_int("IMT_KB_CACHE_TTL_SECONDS", cls.cache_ttl_seconds, minimum=0, maximum=86400),
        )


@dataclass(frozen=True)
class Config:
    # §16 P8：public_port / admin_port / public_base_url 不设默认值，必须由运维分配后写入 env
    public_port: int
    admin_port: int
    public_base_url: str
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    encrypt_key: str = field(default="", repr=False)
    verify_token: str = field(default="", repr=False)
    api_base: str = "https://imtwo.zdxlz.com"
    data_dir: Path = Path("data")
    # 2026-10-30 通道可切：zdxlz（量子密信，现状）| wecom（企业微信自建应用，迁移目标）
    channel: str = "zdxlz"
    # 企业微信自建应用三件套（由企业管理员创建应用后提供；缺任意一项则通道不可用）
    wecom_corpid: str = ""
    wecom_agentid: str = ""
    wecom_secret: str = field(default="", repr=False)
    # 2026-10-30 回调接收：管理后台「接收消息」里填的 Token / EncodingAESKey（43 位）
    wecom_token: str = field(default="", repr=False)
    wecom_aes_key: str = field(default="", repr=False)
    # OAuth2 网页授权回跳地址（P3 阶段用；可信域名未配前不启用）
    wecom_oauth_redirect: str = ""
    # 2026-10-30 企业微信「智能机器人」长连接（微信侧无域名/可信 IP 要求，绕开自建应用的回调域名死锁）：
    # 凭证只有 BotID + Secret 两样；同一机器人只能有一条长连接。
    wecom_bot_id: str = ""
    wecom_bot_secret: str = field(default="", repr=False)
    # 2026-11-10 企微「导入即激活」：智能机器人 MCP 通讯录 apikey（后台-机器人-MCP 配置；
    # 关联机器人+授权用户个人信息，只进 env，不落日志）。缺省时 MCP 反查关闭。
    wecom_mcp_apikey: str = field(default="", repr=False)
    # 密信组织架构选择器的根部门 id，可从任意部门的 dept/parents 链末尾取得。
    # 未配置时 /org/departments 返回明确提示。
    org_root_dept_id: str = ""
    kb: KnowledgeBotConfig = field(default_factory=KnowledgeBotConfig)
    brand_name: str = "IMTask"
    brand_subtitle: str = "办公任务调度平台"
    bot_name: str = "任务助手"
    brand_logo_url: str = ""
    export_watermark: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.public_port, int) or isinstance(self.public_port, bool):
            _abort_missing_port()
        if not isinstance(self.admin_port, int) or isinstance(self.admin_port, bool):
            _abort_missing_port()
        if not (1 <= self.public_port <= 65535 and 1 <= self.admin_port <= 65535):
            _abort_missing_port()
        if not is_valid_public_base_url(self.public_base_url):
            _abort_missing_port()
        if self.public_port == self.admin_port:
            _abort_same_port()

    # 2026-11-16 方案B：SQLite 单文件（db_path）随双引擎一并移除——库连接走 IMT_MYSQL_*。
    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def logs_dir(self) -> Path:
        return resolve_logs_dir(self.data_dir)

    @property
    def channel_configured(self) -> bool:
        """§7.4：核心通道凭证齐全才视为已配置；缺失时服务仍启动，但标记 unconfigured。"""
        return bool(self.app_id.strip() and self.app_secret.strip())

    @property
    def event_crypto_configured(self) -> bool:
        """§16 P3：事件回调验签与解密密钥是否已配置（取决于 IMT_ENCRYPT_KEY + IMT_VERIFY_TOKEN）。"""
        return bool(self.encrypt_key.strip() and self.verify_token.strip())

    @property
    def channel_status(self) -> str:
        return "ok" if self.channel_configured else "unconfigured"

    @property
    def crypto_status(self) -> str:
        """§16 P3：/healthz 的 crypto 字段（ok / unconfigured）。"""
        return "ok" if self.event_crypto_configured else "unconfigured"

    @property
    def is_loopback_public_url(self) -> bool:
        """§16 P7：判断 IMT_PUBLIC_BASE_URL 是否仍为 127.0.0.1 / localhost。"""
        try:
            host = (urlparse(self.public_base_url).hostname or "").strip().lower()
        except Exception:
            host = ""
        return host in ("127.0.0.1", "localhost", "::1", "")

    @classmethod
    def from_env(cls, dotenv_path: Optional[Path] = None) -> "Config":
        load_project_dotenv(dotenv_path=dotenv_path)
        pub_port_raw = os.environ.get("IMT_PUBLIC_PORT", "").strip()
        adm_port_raw = os.environ.get("IMT_ADMIN_PORT", "").strip()
        public_base = os.environ.get("IMT_PUBLIC_BASE_URL", "").strip().rstrip("/")

        if not pub_port_raw or not adm_port_raw or not is_valid_public_base_url(public_base):
            _abort_missing_port()

        try:
            public_port = int(pub_port_raw)
            admin_port = int(adm_port_raw)
        except ValueError:
            _abort_missing_port()

        if not (1 <= public_port <= 65535 and 1 <= admin_port <= 65535):
            _abort_missing_port()

        if public_port == admin_port:
            _abort_same_port()

        data_dir_raw = os.environ.get("IMT_DATA_DIR", "").strip() or "data"
        def zdxlz_setting(name: str) -> str:
            return os.getenv(f"IMT_{name}", "").strip() or os.getenv(f"IMT_ZDXLZ_{name}", "").strip()

        api_base_raw = (zdxlz_setting("API_BASE") or cls.api_base).rstrip("/")

        return cls(
            public_port=public_port,
            admin_port=admin_port,
            public_base_url=public_base,
            app_id=zdxlz_setting("APP_ID"),
            app_secret=zdxlz_setting("APP_SECRET"),
            # ⚠️ §7.3：encrypt_key 保留原始字符串，不做 base64 解码
            encrypt_key=zdxlz_setting("ENCRYPT_KEY"),
            verify_token=zdxlz_setting("VERIFY_TOKEN"),
            api_base=api_base_raw,
            data_dir=Path(data_dir_raw),
            channel=(os.environ.get("IMT_CHANNEL", "").strip().lower() or "zdxlz"),
            wecom_corpid=os.environ.get("IMT_WECOM_CORPID", "").strip(),
            wecom_agentid=os.environ.get("IMT_WECOM_AGENTID", "").strip(),
            wecom_secret=os.environ.get("IMT_WECOM_SECRET", "").strip(),
            wecom_token=os.environ.get("IMT_WECOM_TOKEN", "").strip(),
            wecom_aes_key=os.environ.get("IMT_WECOM_AES_KEY", "").strip(),
            wecom_oauth_redirect=os.environ.get("IMT_WECOM_OAUTH_REDIRECT", "").strip(),
            wecom_bot_id=os.environ.get("IMT_WECOM_BOT_ID", "").strip(),
            wecom_bot_secret=os.environ.get("IMT_WECOM_BOT_SECRET", "").strip(),
            wecom_mcp_apikey=os.environ.get("IMT_WECOM_MCP_APIKEY", "").strip(),
            org_root_dept_id=os.environ.get("IMT_ORG_ROOT_DEPT_ID", "").strip(),
            kb=KnowledgeBotConfig.from_env(),
            **_branding_settings(cls),
        )


def _safe_logo_url(url: str) -> str:
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url) or "\\" in url:
        return ""
    if url.startswith("/") and not url.startswith("//"):
        return url
    if url.lower().startswith(("http://", "https://")) and is_valid_public_base_url(url):
        return url
    return ""


def _branding_settings(defaults: Config | type[Config]) -> Dict[str, str]:
    def read(name: str) -> str:
        return os.getenv(f"IMT_{name.upper()}", getattr(defaults, name)).strip()

    return {
        "brand_name": read("brand_name") or Config.brand_name,
        "brand_subtitle": read("brand_subtitle") or Config.brand_subtitle,
        "bot_name": read("bot_name") or Config.bot_name,
        "brand_logo_url": _safe_logo_url(read("brand_logo_url")),
        "export_watermark": read("export_watermark"),
    }


def get_branding(config: Optional[Config] = None) -> Dict[str, Any]:
    """读取可公开的品牌字段，允许独立模块直接从当前环境取值。"""
    branding = _branding_settings(config if config is not None else Config)
    branding["logo_url"] = branding.pop("brand_logo_url")
    branding["export_watermark"] = branding["export_watermark"] or f"{branding['brand_name']} 任务数据统计"
    return branding


NowFn = Callable[[], datetime]
