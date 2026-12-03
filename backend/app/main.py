# -*- coding: utf-8 -*-
"""IMTask 双端口同进程启动入口（严格对齐规格书 §0.3、§6.1、§9.9、§10、§12、v1.2 §16 P2/P3/P7/P8~P11）。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import signal
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Optional, Tuple

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api.admin import create_admin_router, register_admin_guard
from .api.events import create_events_router, handle_inbound_text
from .api.wecom_callback import create_wecom_router
from .h5log import H5AccessLogMiddleware
from .api.h5 import create_h5_router
from .channels.zdxlz import ZdxlzChannel
from .channel_config import ChannelConfigStore, apply_db_channel_config
from .config import Config, NowFn, default_now
from .scheduler import NotifierProtocol, Scheduler, ZdxlzImageSender, fail_interrupted_reminders, run_upload_cleanup_loop
from .state import StateStore

logger = logging.getLogger(__name__)

SCHEDULER_TICK_SECONDS = 30
ADMIN_STATIC_DIR = Path(__file__).resolve().parent / "admin_static"


def load_admin_index_html() -> str:
    target = ADMIN_STATIC_DIR / "index.html"
    if target.is_file():
        return target.read_text(encoding="utf-8")
    return "<!DOCTYPE html><html><body><h1>IMTask Admin</h1></body></html>"


class SensitiveLogFilter(logging.Filter):
    _query_secret = re.compile(
        r"""(?i)(\b(?:corpsecret|access_token|apikey|client_secret|token)=)[^&#\s"'<>]+"""
    )

    @classmethod
    def redact(cls, text: str) -> str:
        return cls._query_secret.sub(r"\g<1>***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = self.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self.redact(record.stack_info)
        return True


def setup_logging(config: Config) -> None:
    """§12 结构化日志，按天切分到 data/logs/im_task.log。"""
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = config.logs_dir / "im_task.log"
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    root = logging.getLogger()
    redactor = next((f for f in root.filters if isinstance(f, SensitiveLogFilter)), None)
    if redactor is None:
        redactor = SensitiveLogFilter()
        root.addFilter(redactor)
    if root.handlers:
        # 子 logger 的记录传播时会直接交给 handler。
        for handler in root.handlers:
            handler.addFilter(redactor)
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    file_handler = TimedRotatingFileHandler(
        filename=str(log_file),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)

    for handler in (file_handler, stream_handler):
        handler.addFilter(redactor)
        root.addHandler(handler)


def _register_healthz(
    app: FastAPI, state: StateStore, channel: ZdxlzChannel, config: Config
) -> None:
    @app.get("/healthz")
    async def healthz():
        db_ok = state.ping()
        status = "ok" if db_ok else "degraded"
        code = 200 if db_ok else 503
        return JSONResponse(
            status_code=code,
            content={
                "status": status,
                "db": "ok" if db_ok else "error",
                "channel": "ok" if channel.configured else "unconfigured",
                "crypto": config.crypto_status,
            },
        )


def _register_admin_spa_pages(admin_app: FastAPI) -> None:
    """托管管理后台页面外壳（/、/login、/templates、/roles、/instances、/logs）。

    2026-10-27：后台换成 AI Studio 复刻版（Vite 构建产物），
    JS/CSS 在 admin_static/assets/ 下，需要挂静态目录，否则页面白屏。
    """
    assets_dir = ADMIN_STATIC_DIR / "assets"
    if assets_dir.is_dir():
        admin_app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="admin_assets")

    @admin_app.get("/", response_class=HTMLResponse)
    @admin_app.get("/login", response_class=HTMLResponse)
    @admin_app.get("/change-password", response_class=HTMLResponse)
    @admin_app.get("/templates", response_class=HTMLResponse)
    @admin_app.get("/roles", response_class=HTMLResponse)
    @admin_app.get("/instances", response_class=HTMLResponse)
    @admin_app.get("/logs", response_class=HTMLResponse)
    async def serve_admin_spa():
        return HTMLResponse(content=load_admin_index_html())


def _channel_notifier(notifiers: Optional[dict], platform: str, fallback) -> Any:
    """按平台取对应通道的通知器。

    2026-11-03 修复（实锤：errcode=93006 invalid chatid）：回调回复/回执必须走
    「事件来源平台」的通道。此前密信回调的回复跟随 active 通道（当时=企微 bot），
    拿密信 userId 去企微发消息必然失败，用户侧表现为机器人完全不回话。
    该平台未装配时才退回传入的 fallback（单通道部署/测试兼容）。
    """
    return (notifiers or {}).get(platform) or fallback


def create_apps(
    config: Optional[Config] = None,
    state: Optional[StateStore] = None,
    channel: Optional[ZdxlzChannel] = None,
    notifier: Optional[NotifierProtocol] = None,
    now_fn: NowFn = default_now,
    *,
    manage_kb_lifespan: bool = True,
) -> Tuple[FastAPI, FastAPI, StateStore, ZdxlzChannel]:
    """创建同进程共享状态的双 FastAPI 实例：(public_app, admin_app, state, channel)。"""
    cfg = config or Config.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.uploads_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg)

    store = state or StateStore(now_fn=now_fn, data_dir=cfg.data_dir)
    # 2026-10-30 通道配置向导：DB 里配过就用 DB（加密存储），没配过照样用 env —— 现网零变化。
    # ⛔ 只在这里合并一次：配置改动重启后生效，不做热更新（避免运行中换凭证导致半截状态）。
    if channel is None and state is None:
        try:
            cfg = apply_db_channel_config(cfg, store)
        except Exception:
            with contextlib.suppress(Exception):
                store.close()
            raise
    chan = channel or ZdxlzChannel(cfg)
    # 2026-11-10 方案A（导入即激活）：装配官方通讯录客户端（phone→union_id 反查）。
    # ⛔ 只在**生产引导路径**（未注入 state/channel）装配，避免测试/联调环境意外发起真实网络请求；
    #    通道未配置时 contacts=None —— 导入/加人/首条消息识别全部静默回退旧行为（H5 登记兜底）。
    contacts = None
    if channel is None and state is None and chan.configured:
        from .channels.zdxlz_contacts import ZdxlzContacts  # noqa: PLC0415

        contacts = ZdxlzContacts(cfg, chan)
    store.contacts = contacts
    _channel = str(getattr(cfg, "channel", "zdxlz") or "zdxlz").strip().lower()
    wecom_bot_configured = bool(cfg.wecom_bot_id.strip() and cfg.wecom_bot_secret.strip())
    wecom_bot_mode = wecom_bot_configured or _channel == "wecom_aibot"
    # 机器人模式使用独立的 MCP 通讯录授权，旧自建应用凭证不参与查询。
    wecom_contacts = None
    if channel is None and state is None and (
        cfg.wecom_mcp_apikey.strip() or (not wecom_bot_mode and cfg.wecom_corpid.strip() and cfg.wecom_secret.strip())
    ):
        from .channels.wecom_contacts import WecomContacts  # noqa: PLC0415

        wecom_contacts = WecomContacts(cfg, mcp_only=wecom_bot_mode)
    store.wecom_contacts = wecom_contacts

    # 2026-11-02 多通道并行（用户拍板 B：双绑定双发）：
    # 构建 platform -> notifier 注册表；enabled_channels 决定实际投递哪些平台。
    # 单通道测试注入 notifier 时 registry 为空，Scheduler 退回旧逻辑，历史用例不受影响。
    notifiers: dict = {}
    channel_clients: dict = {}
    if notifier is not None:
        active_notifier: NotifierProtocol = notifier
    else:
        if chan.configured:
            notifiers["zdxlz"] = chan
        if wecom_bot_configured:
            from .channels.wecom_aibot import WecomAibotNotifier

            def _aibot_inbound(user_id: str, msg_text: str, send) -> None:
                handle_inbound_text(
                    state=store, user_id=user_id, msg_text=msg_text, send=send,
                    platform="wecom", base_url=cfg.public_base_url,
                    event_id=getattr(send, "event_id", ""),
                )

            notifiers["wecom"] = WecomAibotNotifier(cfg, on_text=_aibot_inbound)
            logger.info(
                "企业微信智能机器人已装配（长连接 bot_id=%s；同一机器人只能一条连接）",
                cfg.wecom_bot_id[:12],
            )
        # 旧自建应用仅保留 env 显式选择且没有 aibot 时的兼容路径（向导已移除该通道）。
        if _channel == "wecom" and "wecom" not in notifiers and cfg.wecom_corpid.strip() and cfg.wecom_secret.strip():
            from .channels.wecom import WecomNotifier

            notifiers["wecom"] = WecomNotifier(cfg)
            logger.info("企业微信自建应用已装配（agentid=%s）", cfg.wecom_agentid)

        enabled_channels = None
        try:
            enabled_channels = ChannelConfigStore(store.conn, store.lock, cfg.data_dir).read_enabled_channels()
        except Exception as exc:  # noqa: BLE001 - 配置读失败不拖垮启动
            logger.warning("读取多通道启用列表失败，回退当前通道：%s", exc)
        if enabled_channels is None:
            enabled_channels = [_channel]
        enabled_platforms = []
        for ch in enabled_channels:
            platform = "wecom" if ch in ("wecom", "wecom_aibot") else ch
            if platform in notifiers and platform not in enabled_platforms:
                enabled_platforms.append(platform)
        if not enabled_platforms:
            fallback = ["wecom"] if _channel in ("wecom", "wecom_aibot") else ["zdxlz"]
            enabled_platforms = [p for p in fallback if p in notifiers]
        if not enabled_platforms and notifiers:
            enabled_platforms = list(notifiers.keys())
        channel_clients = dict(notifiers)
        notifiers = {p: notifiers[p] for p in enabled_platforms}
        active_platform = "wecom" if _channel in ("wecom", "wecom_aibot") else _channel
        active_notifier = notifiers.get(active_platform) or (next(iter(notifiers.values())) if notifiers else chan)
        logger.info(
            "多通道投递已启用：%s（2026-11-03 用户口径：任务按所属办公软件投递，不串通道）",
            ", ".join(enabled_platforms) if enabled_platforms else "无（回退默认通道）",
        )

    # 投递绑定默认平台：保持旧行为（跟随当前通道），仅影响成员增改等历史路径；
    # 实际发送/回调全部显式按平台路由，多通道下不依赖这个默认值。
    store.platform = "wecom" if _channel in ("wecom", "wecom_aibot") else _channel

    # §16 P7：IMT_PUBLIC_BASE_URL 仍为 127.0.0.1/localhost 且通道已配置时，启动打 WARN
    if chan.configured and cfg.is_loopback_public_url:
        logger.warning(
            "IMT_PUBLIC_BASE_URL (%s) 仍为 127.0.0.1/localhost 且通道已配置；"
            "阶段二要用它拼 H5 链接，必须公网可访问。",
            cfg.public_base_url,
        )

    # 2026-10-27 春促数据看板：通道已配置时装配图片投递链路（upload_media + send_image）
    image_sender = ZdxlzImageSender(chan) if chan.configured else None

    scheduler = Scheduler(
        state=store,
        public_base_url=cfg.public_base_url,
        notifier=active_notifier,
        now_fn=now_fn,
        image_sender=image_sender,
        notifiers=notifiers,
    )

    from .kb.bot import configure_knowledge_bot
    from .kb.management import KnowledgeManagement
    from .kb.routes import create_knowledge_admin, create_knowledge_callback
    from .kb.settings import KnowledgeSettings
    from .kb.storage import KnowledgeBotStore

    kb_settings = KnowledgeSettings(store, cfg, chan)
    kb_repository = KnowledgeBotStore(store)
    try:
        kb_config = kb_settings.read()
    except Exception:
        logger.warning("读取知识库机器人配置失败，回退环境变量")
        kb_config = cfg.kb
    kb_bot = configure_knowledge_bot(kb_settings, kb_config, kb_repository) if kb_config.enabled else None
    kb_management = KnowledgeManagement(kb_settings, kb_repository, kb_bot, kb_config)

    public_app = FastAPI(
        title="IMTask Public Service", version="1.2.0",
        lifespan=kb_bot.lifespan if kb_bot is not None and manage_kb_lifespan else None,
    )
    admin_app = FastAPI(title="IMTask Admin Service", version="1.2.0", lifespan=kb_management.lifespan)
    admin_app.state.kb_management = kb_management

    # 2026-11-13 冲刺模块二：H5 入口纯净单行访问日志（logs/h5_access-YYYYMMDD.log 按天切割；
    # 毫秒时间戳 | IP | 方法 路径 | 状态码 | 耗时 | SLOW | 敏感参数脱敏）。
    # 只挂业务端口；管理端口不记录（后台有 admin_audit 体系）。
    public_app.add_middleware(H5AccessLogMiddleware)

    public_app.state.config = cfg
    public_app.state.store = store
    public_app.state.channel = chan
    public_app.state.scheduler = scheduler
    public_app.state.channel_clients = channel_clients
    public_app.state.kb_bot = kb_bot

    admin_app.state.config = cfg
    admin_app.state.store = store
    admin_app.state.channel = chan
    admin_app.state.scheduler = scheduler

    _register_healthz(public_app, store, chan, cfg)
    _register_healthz(admin_app, store, chan, cfg)

    from .api.data_inbox import create_data_inbox_router

    public_app.include_router(create_data_inbox_router(store))

    # 业务端口挂载：POST /api/app-events 与 H5 提交/绑定路由
    # 2026-11-03 修复：回调回复/回执必须走**来源平台**的通道，不能跟 active 通道走。
    # 线上实锤：密信回调的回复被发给企微 bot（errcode=93006 invalid chatid），用户侧表现为“完全不回话”。
    public_app.include_router(
        create_events_router(
            state=store,
            channel=chan,
            public_base_url=cfg.public_base_url,
            notifier=_channel_notifier(notifiers, "zdxlz", chan),
        )
    )
    public_app.include_router(
        create_h5_router(
            state=store,
            uploads_dir=cfg.uploads_dir,
            contacts=contacts,
            scheduler=scheduler,
        )
    )
    # 2026-10-30 企业微信自建应用接收回调（独立于量子密信的 /api/app-events）：
    # 未配置 Token/AESKey 时路由仍在，但一律 503，便于部署后一眼看出「路由在、配置没填」。
    public_app.include_router(
        create_wecom_router(
            store,
            _channel_notifier(notifiers, "wecom", active_notifier),
            token="" if wecom_bot_mode else cfg.wecom_token,
            aes_key="" if wecom_bot_mode else cfg.wecom_aes_key,
            corpid=getattr(cfg, "wecom_corpid", ""),
            public_base_url=cfg.public_base_url,
        )
    )

    # 管理后台端口挂载：权限守卫 + /api/admin/* + 静态托管外壳 (/login 与 4 个管理页面)
    register_admin_guard(admin_app, store)
    admin_app.include_router(
        create_admin_router(
            store, notifier=active_notifier, public_base_url=cfg.public_base_url, notifiers=notifiers,
            require_directory=True, knowledge_bot_enabled=True,
        )
    )
    if kb_bot is not None:
        public_app.include_router(create_knowledge_callback(
            kb_bot, callback_app_id=kb_config.callback_app_id, main_app_id=chan.config.app_id,
        ))
    admin_app.include_router(create_knowledge_admin(kb_management))
    _register_admin_spa_pages(admin_app)

    return public_app, admin_app, store, chan


async def _scheduler_loop(scheduler: Scheduler, stop_event: asyncio.Event) -> None:
    """§6.1 后台每 30 秒执行一轮调度扫描。"""
    while not stop_event.is_set():
        try:
            # 2026-10-29 P1-3：run_once 内含同步 HTTP 投递，直接在事件循环里跑会把
            # H5 / 后台接口一起卡住（最长数十秒）。丢到线程池，保持事件循环可响应。
            await asyncio.to_thread(scheduler.run_once)
        except Exception as exc:
            logger.exception("调度循环执行异常: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SCHEDULER_TICK_SECONDS)
        except asyncio.TimeoutError:
            pass


class _ManagedUvicornServer(uvicorn.Server):
    """信号由双端口启动协程统一接管，兼容不同版本的 Uvicorn。"""

    def install_signal_handlers(self) -> None:
        pass

    def capture_signals(self):
        return contextlib.nullcontext()


async def serve_dual_ports(config: Optional[Config] = None) -> None:
    """在同一事件循环内同时监听业务端口 (IMT_PUBLIC_PORT) 与管理后台端口 (IMT_ADMIN_PORT)，并启动 30s 调度循环。"""
    cfg = config or Config.from_env()
    public_app, admin_app, store, chan = create_apps(cfg, manage_kb_lifespan=False)
    scheduler: Scheduler = public_app.state.scheduler
    from .data_inbox_notice import fail_interrupted_pushes

    pub_cfg = uvicorn.Config(
        app=public_app,
        host="0.0.0.0",
        port=cfg.public_port,
        log_level="info",
        access_log=False,
        timeout_graceful_shutdown=15,
    )
    adm_cfg = uvicorn.Config(
        app=admin_app,
        host="0.0.0.0",
        port=cfg.admin_port,
        log_level="info",
        timeout_graceful_shutdown=15,
    )

    pub_server = _ManagedUvicornServer(pub_cfg)
    adm_server = _ManagedUvicornServer(adm_cfg)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    registered_signals = []
    sched_task = cleanup_task = None
    server_tasks = ()

    def request_stop() -> None:
        stop_event.set()
        pub_server.should_exit = adm_server.should_exit = True

    def fallback_signal_handler(_signum, _frame) -> None:
        loop.call_soon_threadsafe(request_stop)

    async def close_resource(name, resource) -> None:
        try:
            await asyncio.to_thread(resource.close)
        except Exception:
            logger.exception("停止服务时关闭 %s 失败", name)

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.getsignal(sig)
            try:
                loop.add_signal_handler(sig, request_stop)
            except NotImplementedError:
                signal.signal(sig, fallback_signal_handler)
                registered_signals.append((sig, previous, False))
            else:
                registered_signals.append((sig, previous, True))

        await asyncio.to_thread(fail_interrupted_pushes, store)
        await asyncio.to_thread(fail_interrupted_reminders, store)
        if not stop_event.is_set():
            sched_task = asyncio.create_task(_scheduler_loop(scheduler, stop_event))
            cleanup_task = asyncio.create_task(run_upload_cleanup_loop(store, stop_event))
            server_tasks = (
                asyncio.create_task(pub_server.serve()),
                asyncio.create_task(adm_server.serve()),
            )
            await asyncio.wait(server_tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        request_stop()
        server_results = await asyncio.gather(*server_tasks, return_exceptions=True)
        if sched_task is not None:
            try:
                done, _ = await asyncio.wait((sched_task,), timeout=30)
                if not done:
                    # 取消 to_thread 的协程无法停止实际投递线程，资源仍需保留到这一轮退出。
                    logger.warning("调度停机等待已超过 30 秒，继续等待当前轮次结束")
                await sched_task
            except (Exception, asyncio.CancelledError):
                logger.exception("等待调度停止失败")
        if cleanup_task is not None:
            try:
                await cleanup_task
            except (Exception, asyncio.CancelledError):
                logger.exception("等待附件清理停止失败")

        closed = {id(chan)}
        for platform, client in public_app.state.channel_clients.items():
            if id(client) not in closed:
                closed.add(id(client))
                await close_resource(platform, client)
        await close_resource("量子密信通道", chan)
        if public_app.state.kb_bot is not None:
            await close_resource("知识库机器人", public_app.state.kb_bot)
        await close_resource("数据库连接池", store)

        for sig, previous, via_loop in reversed(registered_signals):
            if via_loop:
                loop.remove_signal_handler(sig)
            signal.signal(sig, previous)

    for result in server_results:
        if isinstance(result, BaseException):
            raise result


if __name__ == "__main__":
    asyncio.run(serve_dual_ports())
