# -*- coding: utf-8 -*-
"""2026-12-09 重试错误分类、读超时未知态防重发、熔断隔离与 OCR 退避防重专项单测。"""
from __future__ import annotations

from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from app.channels.wecom import WecomClient, WecomNotifier
from app.channels.wecom_aibot import AibotBridge
from app.channels.zdxlz import SendResult, ZdxlzChannel
from app.config import SHANGHAI_TZ, format_dt
from app.kb.management import _match_uploaded_document
from app.kb.ocr import (
    OcrProcessingError,
    VisionOcrClient,
    _parse_retry_after,
    _retry_delay,
    assemble_markdown,
    make_probe_jpeg,
)
from app.kb.ocr_store import OcrJob, ocr_job_dir
from app.scheduler import FakeNotifier, Scheduler
from app.state import StateStore
from app.throttle import CircuitBreaker


@pytest.fixture
def sched_ctx(tmp_path):
    now_box = [datetime(2026, 12, 9, 8, 0, 0, tzinfo=SHANGHAI_TZ)]
    store = StateStore(data_dir=tmp_path, now_fn=lambda: now_box[0])
    owner_id = store.upsert_admin_user("owner1", "Owner-Pass-2026")
    notifier = FakeNotifier(now_fn=lambda: now_box[0])
    scheduler = Scheduler(store, notifier, now_fn=lambda: now_box[0], notifiers={"zdxlz": notifier})
    try:
        yield store, scheduler, notifier, now_box, owner_id
    finally:
        store.close()


def _create_periodic_notice_and_members(store: StateStore, owner_id: int, phones_and_exts: list[tuple[str, str]], *, has_image: bool = False):
    import io
    from app.notice_media import store_asset

    role = store.create_role("重试测试组", platform="zdxlz", owner_id=owner_id)
    for phone, ext in phones_and_exts:
        store.add_role_member(role["role_id"], phone, f"成员{ext}", owner_id=owner_id)
        store.upsert_delivery_target(phone, ext, platform="zdxlz", external_type="user", activated_at="2026-12-01 08:00:00")
    payload = {
        "name": "定时通知测试",
        "kind": "notice",
        "period": "day",
        "role_ids": [role["role_id"]],
        "notice_times": ["09:00"],
        "text_tpl": "请查阅通知",
        "platform": "zdxlz",
    }
    if has_image:
        jpg = make_probe_jpeg()
        asset = store_asset(store, owner_id, "image", "通知图.jpg", io.BytesIO(jpg), len(jpg))
        payload["spec"] = {"notice_items": [{"format": "image", "asset_id": asset["asset_id"]}]}
    return store.create_template(payload, owner_id=owner_id)


def test_real_three_ticks_respect_non_retryable_timeout_unknown_and_429_recovery(sched_ctx, monkeypatch):
    """通过真实 scheduler.run_once() 连续跑 >=3 个 tick，验收 403/读超时只发 1 次、429 可补发。"""
    store, scheduler, notifier, now_box, owner_id = sched_ctx
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    monkeypatch.setenv("IMT_DELIVERY_QPS", "1000")
    _create_periodic_notice_and_members(store, owner_id, [
        ("13800001101", "ext-403"),
        ("13800001102", "ext-read-to"),
        ("13800001103", "ext-429"),
    ])

    calls: dict[str, int] = {}

    def fake_send(receive_id, text, idem_key, receive_type="user"):
        calls[receive_id] = calls.get(receive_id, 0) + 1
        if receive_id == "ext-403":
            return SendResult(False, "failed", 403, retryable=False, error="HTTP_403_FORBIDDEN")
        if receive_id == "ext-read-to":
            return SendResult(False, "failed", None, retryable=False, error="SEND_TIMEOUT_UNKNOWN: read timed out")
        if receive_id == "ext-429":
            if calls[receive_id] == 1:
                return SendResult(False, "failed", 429, retryable=True, error="HTTP_429: too many requests")
            return SendResult(True, "sent", 200)
        return SendResult(True, "sent", 200)

    monkeypatch.setattr(notifier, "send_text", fake_send)

    # Tick 1 (09:00:00) -> 全部发第 1 次
    now_box[0] = datetime(2026, 12, 9, 9, 0, 0, tzinfo=SHANGHAI_TZ)
    scheduler.run_once(now_box[0])
    # Tick 2 (09:00:45，超过 30s 退避) -> 仅 429 补发并成功；403 与 SEND_TIMEOUT_UNKNOWN 绝不重试
    now_box[0] += timedelta(seconds=45)
    scheduler.run_once(now_box[0])
    # Tick 3 (09:05:00) & Tick 4 (09:12:00) -> 均不再发出任何多余消息
    now_box[0] += timedelta(seconds=255)
    scheduler.run_once(now_box[0])
    now_box[0] += timedelta(seconds=420)
    scheduler.run_once(now_box[0])

    assert calls == {"ext-403": 1, "ext-read-to": 1, "ext-429": 2}
    rows = {
        r["phone"]: r["error"]
        for r in store.conn.execute("SELECT phone, error FROM reminder_log WHERE retry = 0").fetchall()
    }
    assert rows["13800001101"] == "NON_RETRYABLE:HTTP_403_FORBIDDEN"
    assert rows["13800001102"].startswith("SEND_TIMEOUT_UNKNOWN:")


def test_notice_media_read_timeout_never_falls_back_to_link_and_never_retries(sched_ctx, monkeypatch):
    """P1-1 回归测试：密信附件发生 SEND_TIMEOUT_UNKNOWN 时禁止降级发 H5 直链，且后续 tick 不再重发。"""
    store, scheduler, notifier, now_box, owner_id = sched_ctx
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    monkeypatch.setenv("IMT_DELIVERY_QPS", "1000")
    scheduler.public_base_url = "https://tasks.example.com"
    _create_periodic_notice_and_members(store, owner_id, [("13800001199", "ext-media")], has_image=True)

    text_calls: list[str] = []
    media_calls = 0

    def fake_send_text(receive_id, text, idem_key, receive_type="user"):
        text_calls.append(text)
        return SendResult(True, "sent", 200)

    def fake_prepare_notice_attachment(source, asset):
        return asset

    def fake_send_prepared_notice(receive_id, kind, asset, idem, receive_type):
        nonlocal media_calls
        media_calls += 1
        return SendResult(False, "failed", None, retryable=False, error="SEND_TIMEOUT_UNKNOWN: read timed out")

    monkeypatch.setattr(notifier, "send_text", fake_send_text)
    monkeypatch.setattr(notifier, "prepare_notice_attachment", fake_prepare_notice_attachment, raising=False)
    monkeypatch.setattr(notifier, "send_prepared_notice", fake_send_prepared_notice, raising=False)

    # 连续跑 3 个 tick（09:00 / 09:01 / 09:08）
    now_box[0] = datetime(2026, 12, 9, 9, 0, 0, tzinfo=SHANGHAI_TZ)
    for delta in (0, 60, 420):
        now_box[0] += timedelta(seconds=delta)
        scheduler.run_once(now_box[0])

    assert media_calls == 1
    # 只有 1 条通知正文，绝不能出现 H5 直链降级文本
    assert len(text_calls) == 1
    assert "/h5/" not in text_calls[0]
    media_rows = store.conn.execute(
        "SELECT result, error FROM reminder_log WHERE phone = '13800001199' AND error LIKE '%SEND_TIMEOUT_UNKNOWN%'"
    ).fetchall()
    assert len(media_rows) == 1
    assert media_rows[0]["error"].startswith("SEND_TIMEOUT_UNKNOWN:")
    assert not media_rows[0]["error"].startswith("MEDIA_LINK_FALLBACK:")


def test_circuit_breaker_isolates_4xx_but_trips_on_401_and_timeout_unknown(sched_ctx, monkeypatch):
    store, scheduler, _notifier, now_box, _owner_id = sched_ctx
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    monkeypatch.setenv("IMT_DELIVERY_QPS", "1000")

    # 1. 连续 12 个接收人级 400/INVALIDUSER 绝不打爆熔断器，第 13 个正常成员送达
    stats1 = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    breaker1 = CircuitBreaker(fail_threshold=10)
    tasks1 = [
        {
            "template_id": "tpl-cb1", "instance_id": None, "phone": f"138000020{i:02d}",
            "external_id": f"u-{i}", "kind": "notice", "planned_str": format_dt(now_box[0]),
            "idem_key": f"cb-4xx-{i}", "retry_no": 0, "msg_text": "hi",
            "send_fn": (lambda _e, _m, _k, idx=i: (
                SendResult(False, "failed", 400, retryable=False, error="INVALIDUSER")
                if idx < 12 else SendResult(True, "sent", 200)
            )),
        }
        for i in range(13)
    ]
    flags1 = scheduler._deliver_batch_concurrent(tasks1, stats1, retry_breaker=breaker1)
    assert flags1 == [False] * 12 + [True]
    assert breaker1.is_open() is False

    # 2. 连续 10 次通道级 401 鉴权失败（虽单条不重试）仍触发熔断，避免空打整批
    stats_auth = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    breaker_auth = CircuitBreaker(fail_threshold=10)
    auth_calls = 0
    tasks_auth = []
    for i in range(15):
        def _send_401(_e, _m, _k):
            nonlocal auth_calls
            auth_calls += 1
            return SendResult(False, "failed", 401, retryable=False, error="UNAUTHORIZED_AFTER_TOKEN_REFRESH")
        tasks_auth.append({
            "template_id": "tpl-cb-401", "instance_id": None, "phone": f"138000025{i:02d}",
            "external_id": f"a-{i}", "kind": "notice", "planned_str": format_dt(now_box[0]),
            "idem_key": f"cb-401-{i}", "retry_no": 0, "msg_text": "hi", "send_fn": _send_401,
        })
    scheduler._deliver_batch_concurrent(tasks_auth, stats_auth, retry_breaker=breaker_auth)
    assert breaker_auth.is_open() is True and 10 <= auth_calls <= 11

    # 3. 连续 10 次带 allow_media_fallback 的附件 401 鉴权失败仍触发熔断，不降级直链
    stats_media_401 = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    breaker_media_401 = CircuitBreaker(fail_threshold=10)
    media_401_calls = 0
    tasks_media_401 = []
    for i in range(15):
        def _send_m401(_e, _m, _k):
            nonlocal media_401_calls
            media_401_calls += 1
            return SendResult(False, "failed", 401, retryable=False, error="UNAUTHORIZED_AFTER_TOKEN_REFRESH")
        tasks_media_401.append({
            "template_id": "tpl-cb-m401", "instance_id": None, "phone": f"138000028{i:02d}",
            "external_id": f"m-{i}", "kind": "notice_media", "planned_str": format_dt(now_box[0]),
            "idem_key": f"cb-m401-{i}", "retry_no": 0, "msg_text": "hi",
            "allow_media_fallback": True, "send_fn": _send_m401,
        })
    scheduler._deliver_batch_concurrent(tasks_media_401, stats_media_401, retry_breaker=breaker_media_401)
    assert breaker_media_401.is_open() is True and 10 <= media_401_calls <= 11

    # 4. 连续 10 个读超时（SEND_TIMEOUT_UNKNOWN）触发熔断短路
    stats2 = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    breaker2 = CircuitBreaker(fail_threshold=10)
    calls2 = 0
    tasks2 = []
    for i in range(15):
        def _send_timeout(_e, _m, _k):
            nonlocal calls2
            calls2 += 1
            return SendResult(False, "failed", None, retryable=False, error="SEND_TIMEOUT_UNKNOWN: read timed out")
        tasks2.append({
            "template_id": "tpl-cb2", "instance_id": None, "phone": f"138000030{i:02d}",
            "external_id": f"t-{i}", "kind": "notice", "planned_str": format_dt(now_box[0]),
            "idem_key": f"cb-to-{i}", "retry_no": 0, "msg_text": "hi", "send_fn": _send_timeout,
        })
    scheduler._deliver_batch_concurrent(tasks2, stats2, retry_breaker=breaker2)
    assert breaker2.is_open() is True
    assert 10 <= calls2 <= 11


@pytest.mark.parametrize("kind", ["text", "image"])
def test_zdxlz_classifies_429_connect_and_post_unknown_errors(monkeypatch, kind):
    cfg = SimpleNamespace(channel_configured=True, api_base="http://fixture", app_id="fixture")

    def call_with(handler):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            ch = ZdxlzChannel(cfg, client)
            monkeypatch.setattr(ch, "get_access_token", lambda **_: "tok")
            if kind == "text":
                return ch.send_text("u1", "测试", "k1")
            return ch._send_media_message("u1", "image", {"file_key": "fk"}, "k1", "user", "图")

    # HTTP 429 必须可重试
    r_429 = call_with(lambda _req: httpx.Response(429, text="rate limited"))
    assert r_429.ok is False and r_429.status_code == 429 and r_429.retryable is True

    # ConnectTimeout 未发出请求，可安全重试
    r_conn = call_with(lambda _req: (_ for _ in ()).throw(httpx.ConnectTimeout("connect timed out")))
    assert r_conn.ok is False and r_conn.retryable is True and (r_conn.error or "").startswith("NETWORK_ERROR:")

    # ReadTimeout / WriteTimeout / ReadError / RemoteProtocolError 均为未知态禁止自动重发
    for exc in (
        httpx.ReadTimeout("read timed out"),
        httpx.WriteTimeout("write timed out"),
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("server disconnected"),
    ):
        r_unk = call_with(lambda _req, e=exc: (_ for _ in ()).throw(e))
        assert r_unk.ok is False and r_unk.retryable is False
        assert (r_unk.error or "").startswith("SEND_TIMEOUT_UNKNOWN:"), exc


def test_wecom_separates_token_timeout_from_message_post_unknown_and_http_errors():
    """P1-4 & P1-5：get_token 读超时可重试；message/send 读/写/断连为未知态；HTTP 500 非 JSON 可重试、非 200 无 errcode 不算成功。"""
    def run_case(handler):
        http = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            cli = WecomClient("corp", "1000001", "sec", http_client=http)
            return WecomNotifier(SimpleNamespace(), client=cli).send_text("u1", "hi", "k1")
        finally:
            http.close()

    # 1. gettoken 读超时 -> 尚未发信，必须保持 retryable=True（不能误判为 SEND_TIMEOUT_UNKNOWN）
    r_tok_to = run_case(lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("token read timeout")))
    assert r_tok_to.ok is False and r_tok_to.retryable is True
    assert not (r_tok_to.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")

    # 2. message/send 读超时 / 写超时 / ReadError / 协议中断 -> SEND_TIMEOUT_UNKNOWN + retryable=False
    for exc in (
        httpx.ReadTimeout("msg read timeout"),
        httpx.WriteTimeout("msg write timeout"),
        httpx.ReadError("msg read reset"),
        httpx.RemoteProtocolError("eof"),
    ):
        def _handler(req, e=exc):
            if "/gettoken" in req.url.path:
                return httpx.Response(200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200})
            raise e
        r_unk = run_case(_handler)
        assert r_unk.ok is False and r_unk.retryable is False
        assert (r_unk.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")

    # 3. HTTP 429/502 即便正文带 {"errcode": 0} 或非 JSON，都绝不能算 sent，且保留原状态码可重试
    for status, body_kwargs in (
        (429, {"json": {"errcode": 0}}),
        (429, {"text": "Too Many Requests"}),
        (502, {"json": {"errcode": 0}}),
        (502, {"text": "<html>Bad Gateway</html>"}),
    ):
        r_err = run_case(lambda req, st=status, kw=body_kwargs: (
            httpx.Response(200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200})
            if "/gettoken" in req.url.path else httpx.Response(st, **kw)
        ))
        assert r_err.ok is False and r_err.retryable is True and r_err.status_code == status

    # 4. 非 200（401）JSON 与 200 非对象 JSON 均不可算成功
    r_401_no_code = run_case(lambda req: (
        httpx.Response(200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200})
        if "/gettoken" in req.url.path else httpx.Response(401, json={"errcode": 0})
    ))
    assert r_401_no_code.ok is False and r_401_no_code.retryable is False and r_401_no_code.status_code == 401

    r_list_json = run_case(lambda req: (
        httpx.Response(200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200})
        if "/gettoken" in req.url.path else httpx.Response(200, json=["unexpected"])
    ))
    assert r_list_json.ok is False and r_list_json.retryable is False


def test_wecom_aibot_catches_builtin_timeout_and_disconnect_after_send():
    """P1-6：模拟生产 Python 3.10 下 SDK 抛内建 TimeoutError、发帧后断线 RuntimeError 与明确 ack errcode。"""
    import asyncio
    from test_wecom_aibot import _make_ready_bridge

    class _SdkClient:
        def __init__(self, exc):
            self.exc = exc
        async def send_message(self, chatid, body):
            raise self.exc

    # 1. SDK 回执超时（builtins.TimeoutError）-> SEND_TIMEOUT_UNKNOWN + retryable=False
    b1 = _make_ready_bridge(_SdkClient(TimeoutError("Reply ack timeout (5s) for reqId: r1")))
    r1 = b1.send_markdown("u1", "hi")
    assert r1.ok is False and r1.retryable is False and (r1.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")

    # 2. 发帧等待回执期间断线清理 -> SEND_TIMEOUT_UNKNOWN + retryable=False
    b2 = _make_ready_bridge(_SdkClient(RuntimeError("WebSocket disconnected, reply for reqId: r2 cancelled")))
    r2 = b2.send_markdown("u1", "hi")
    assert r2.ok is False and r2.retryable is False and (r2.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")

    # 3. SDK 收到明确非零 errcode -> 不可重试业务错（非超时未知态）
    b3 = _make_ready_bridge(_SdkClient(RuntimeError("Reply ack error: errcode=40003, errmsg=invalid userid")))
    r3 = b3.send_markdown("u1", "hi")
    assert r3.ok is False and r3.retryable is False and "40003" in (r3.error or "")
    assert not (r3.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")
    assert asyncio is not None


def test_ocr_retry_after_validation_and_stop_event_cancellation(monkeypatch):
    """P2-1 & P2-2：拒绝 NaN/inf/负数/过期日期，钳位上限 <= 30s，且 stop_event 可立即取消退避等待。"""
    assert _parse_retry_after("3") == 3.0
    assert _parse_retry_after("999") == 30.0
    assert _parse_retry_after("0") == 0.1
    for bad in ("nan", "NaN", "inf", "-inf", "-5", "Wed, 21 Oct 2015 07:28:00 GMT", "not-a-date"):
        assert _parse_retry_after(bad) is None

    monkeypatch.setattr("app.kb.ocr.random.uniform", lambda _a, b: b)
    assert _retry_delay(0) == 1.5
    assert _retry_delay(1) == 2.5
    assert _retry_delay(0, "30") == 30.0  # 加完抖动后严格钳位 <= 30.0
    assert _retry_delay(0, "NaN") == 1.5   # 非法值回落指数退避

    # 停机信号在真正进入 Event.wait 之后由另一线程置位，应立即唤醒取消且不再发起第二次 POST
    import threading
    import time as _time

    stop = Event()
    entered_wait = Event()
    orig_wait = stop.wait

    def tracked_wait(timeout=None):
        entered_wait.set()
        return orig_wait(timeout)

    monkeypatch.setattr(stop, "wait", tracked_wait)
    calls = 0

    def respond(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "rate limit"})

    def trigger_stop():
        assert entered_wait.wait(2.0)
        stop.set()

    stopper = threading.Thread(target=trigger_stop, daemon=True)
    stopper.start()
    t0 = _time.monotonic()
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = VisionOcrClient(
            "https://ocr.example.com/v1", "qwen3.5-ocr", "k",
            http=http, max_retries=2, stop_event=stop,
        )
        with pytest.raises(OcrProcessingError, match="服务重启导致 OCR 转换中断"):
            client.recognize_jpeg(make_probe_jpeg(), mode="ocr")
    elapsed = _time.monotonic() - t0
    stopper.join(timeout=2.0)
    assert calls == 1 and elapsed < 2.0


def test_match_uploaded_document_strict_size_timestamp_and_uniqueness():
    now_dt = datetime(2026, 12, 9, 9, 1, 0, tzinfo=SHANGHAI_TZ)
    started = "2026-12-09 09:00:10"
    exact = {"id": "d1", "filename": "通知.md", "size_bytes": 120, "status": "pending", "created_at": "2026-12-09T09:00:12+08:00"}
    wrong_size = {"id": "d2", "filename": "通知.md", "size_bytes": 999, "status": "pending", "created_at": "2026-12-09T09:00:12+08:00"}
    no_created = {"id": "d3", "filename": "通知.md", "size_bytes": 120, "status": "ready", "updated_at": "2026-12-09T09:00:12+08:00"}
    old_doc = {"id": "d0", "filename": "通知.md", "size_bytes": 120, "status": "ready", "created_at": "2026-12-01T08:00:00+08:00"}

    assert _match_uploaded_document([old_doc, wrong_size], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("missing", None)
    assert _match_uploaded_document([old_doc, exact], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("matched", exact)
    # 缺少 created_at 不可凭 updated_at 误认，必须返回 ambiguous 拦截盲目重传
    assert _match_uploaded_document([no_created], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)
    # 非列表响应对象（如 {"error":"unavailable"}）、浮点 size_bytes=120.9、Unicode 数字 "²"、
    # 同名缺 id 与非法 status=[] 均不可判 missing/matched，必须返回 ambiguous
    assert _match_uploaded_document({"error": "unavailable"}, filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)
    assert _match_uploaded_document([dict(exact, size_bytes=120.9)], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)
    assert _match_uploaded_document([dict(exact, size_bytes="²")], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)
    assert _match_uploaded_document([dict(exact, id="")], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)
    assert _match_uploaded_document([dict(exact, status=[])], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)
    # 多条相同大小和时间的同名文档 -> ambiguous
    dup = dict(exact, id="d4")
    assert _match_uploaded_document([exact, dup], filename="通知.md", size_bytes=120, exclude_id="", started_at=started, now_dt=now_dt) == ("ambiguous", None)


def test_ocr_upload_timeout_reconciliation_protects_replace_and_survives_interrupted_retry(tmp_path, monkeypatch):
    """P1-7 & P1-8：
    1. 查列表持续失败时绝不二次 POST；
    2. 第二次重试中途 progress 回写 90 后再失败，upload_started_at 仍持久化，第三次重试成功接管零重传；
    3. 替换场景超时检测到同名新文档时，暂停自动替换绝不误删原文档。
    """
    from test_20261208_kb_ocr_pipeline import _managed_sag, _png_bytes, _wait_for, ADMIN
    from app.config import Config, KnowledgeBotConfig

    cfg = Config(
        public_port=9020, admin_port=9013, public_base_url="http://localhost:9020", data_dir=tmp_path,
        app_id="101", app_secret="main-secret", verify_token="main-token", encrypt_key="m" * 32,
        kb=KnowledgeBotConfig(
            enabled=True, api_url="http://sag.local:8000", sag_user="kb-admin",
            app_id="202", app_secret="kb-secret", verify_token="kb-token", encrypt_key="k" * 32,
            api_base="https://kb.example.invalid",
            ocr_base_url="https://ocr.example.com/v1", ocr_model="qwen3.5-ocr", ocr_api_key="ocr-key",
        ),
    )
    store = StateStore(data_dir=tmp_path)
    expected_md_bytes = assemble_markdown("扫描件.png", [(1, "# 正文内容")], is_pdf=False).encode("utf-8")
    upload_calls = 0
    delete_calls = 0
    sag_docs: dict[str, dict] = {
        "old-doc-1": {
            "id": "old-doc-1", "source_id": "s1", "filename": "旧政策.md",
            "status": "ready", "chunk_count": 2, "event_count": 1,
            "size_bytes": 50, "created_at": "2026-12-01T08:00:00+08:00",
        }
    }
    phase = {"list_available": False}

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal upload_calls, delete_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            upload_calls += 1
            raw_body = request.content.decode("utf-8", errors="ignore")
            is_replace = 'filename="新替换.md"' in raw_body
            fname = "新替换.md" if is_replace else "扫描件.md"
            exact_size = len(assemble_markdown("新替换.png", [(1, "# 正文内容")], is_pdf=False).encode("utf-8")) if is_replace else len(expected_md_bytes)
            doc_id = "doc-rep-timed-out" if is_replace else "doc-timed-out"
            sag_docs[doc_id] = {
                "id": doc_id, "source_id": "s1", "filename": fname,
                "status": "ready", "chunk_count": 1, "event_count": 1,
                "size_bytes": exact_size,
                "created_at": store.now_str(),
            }
            raise httpx.ReadTimeout("SAG upload read timed out")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            if not phase["list_available"]:
                raise httpx.ConnectError("SAG list temporarily down")
            return httpx.Response(200, json=list(sag_docs.values()))
        if request.method == "GET" and path.startswith("/sources/s1/documents/"):
            did = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=sag_docs[did])
        if request.method == "DELETE" and path.startswith("/sources/s1/documents/"):
            delete_calls += 1
            return httpx.Response(202, json={"id": "del-1", "status": "succeeded"})
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    try:
        monkeypatch.setattr(VisionOcrClient, "recognize_jpeg", lambda self, jpeg, *, mode="ocr": "# 正文内容")
        with _managed_sag(cfg, store, monkeypatch, respond) as (client, headers, manager):
            engine = manager.engine_key(manager.config())

            # A. 普通上传超时且列表不可用 -> 落 failed 且持久化 upload_started_at
            resp = client.post(
                ADMIN + "/sources/s1/documents",
                headers=headers,
                files=[("files", ("扫描件.png", _png_bytes(), "image/png"))],
            )
            assert resp.status_code == 201, resp.text
            vid = resp.json()["results"][0]["document"]["id"]
            job_id = vid.removeprefix("ocr_")
            _wait_for(lambda: (j := manager.ocr_store.get(engine, "s1", job_id)) is not None and j.status == "failed")
            j1 = manager.ocr_store.get(engine, "s1", job_id)
            assert j1 is not None and j1.upload_started_at
            assert upload_calls == 1

            # B. 第二次重试时列表依然不可用 -> 绝不二次 POST，且即使 progress 被回写过 90，upload_started_at 仍保留！
            r_retry1 = client.post(ADMIN + f"/sources/s1/documents/{vid}/reprocess", headers=headers)
            assert r_retry1.status_code == 202
            _wait_for(lambda: (j := manager.ocr_store.get(engine, "s1", job_id)) is not None and j.status == "failed")
            assert upload_calls == 1
            # 模拟第二次重试期间 progress 被写回 90 后中断的场景
            manager.ocr_store.update_state(job_id, status="failed", progress=90, error="模拟中断")
            j2 = manager.ocr_store.get(engine, "s1", job_id)
            assert j2 is not None and j2.progress == 90 and j2.upload_started_at

            # C. 第三次重试时 SAG 列表恢复 -> 精确匹配字节数+时间，直接接管 doc-timed-out，全程只 POST 过 1 次！
            phase["list_available"] = True
            r_retry2 = client.post(ADMIN + f"/sources/s1/documents/{vid}/reprocess", headers=headers)
            assert r_retry2.status_code == 202
            _wait_for(lambda: manager.ocr_store.get(engine, "s1", job_id) is None)
            assert upload_calls == 1

            # D. 替换上传超时且 SAG 出现同名新文档 -> 必须暂停自动替换，且连续两次点重试仍不二次 POST、不删除 old-doc-1！
            rep = client.post(
                ADMIN + "/sources/s1/documents/old-doc-1/replace",
                headers=headers,
                files={"file": ("新替换.png", _png_bytes(), "image/png")},
            )
            assert rep.status_code == 202, rep.text
            rep_vid = rep.json()["document"]["id"]
            rep_jid = rep_vid.removeprefix("ocr_")
            _wait_for(lambda: (j := manager.ocr_store.get(engine, "s1", rep_jid)) is not None and j.status == "failed")
            rep_job = manager.ocr_store.get(engine, "s1", rep_jid)
            assert rep_job is not None and "防误删原文档" in (rep_job.error or "")
            uploads_after_rep = upload_calls
            for _ in range(2):
                rep_retry = client.post(ADMIN + f"/sources/s1/documents/{rep_vid}/reprocess", headers=headers)
                assert rep_retry.status_code == 202
                _wait_for(lambda: (j := manager.ocr_store.get(engine, "s1", rep_jid)) is not None and j.status == "failed")
            assert upload_calls == uploads_after_rep
            assert delete_calls == 0
            assert "old-doc-1" in sag_docs
    finally:
        store.close()


def test_legacy_notice_wrapped_timeout_unknown_blocks_fallback_even_without_native(sched_ctx, monkeypatch):
    """二审 P1-1：历史 MEDIA_LINK_FALLBACK:SEND_TIMEOUT_UNKNOWN: 即使在无原生发送器时也必须被拦截。"""
    from app.notice_media import MEDIA_DELIVERY
    from app.scheduler import make_idem_key

    store, scheduler, notifier, now_box, owner_id = sched_ctx
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    scheduler.public_base_url = "https://tasks.example.com"
    tpl = _create_periodic_notice_and_members(store, owner_id, [("13800001888", "ext-legacy")], has_image=True)
    # 预先写入历史包装前缀记录
    now_box[0] = datetime(2026, 12, 9, 9, 0, 0, tzinfo=SHANGHAI_TZ)
    planned = format_dt(now_box[0])
    period = now_box[0].date().isoformat()
    inst = store.ensure_instance(tpl["template_id"], "13800001888", "成员ext-legacy", None, period, "2026-12-09 23:59:59")
    asset_id = tpl["spec_json"]["notice_items"][0]["asset_id"]
    media_kind = MEDIA_DELIVERY["image"][0]
    media_idem = scheduler._idem_for(
        make_idem_key(tpl["template_id"], "13800001888", period, media_kind, 1, f"{planned}|{asset_id}"),
        "zdxlz",
    )
    store.record_reminder_log(
        template_id=tpl["template_id"], instance_id=int(inst["id"]), phone="13800001888",
        kind=media_kind, planned_at=planned, attempted_at=planned, sent_at=None,
        result="failed", retry=0, error="MEDIA_LINK_FALLBACK:SEND_TIMEOUT_UNKNOWN: legacy", idem_key=media_idem,
    )
    texts: list[str] = []
    monkeypatch.setattr(notifier, "send_text", lambda _r, text, _k, receive_type="user": texts.append(text) or SendResult(True, "sent", 200))
    # 即使 notifier 没有原生附件发送能力（not native 分支），也绝不能发 H5 直链！
    scheduler.run_once(now_box[0])
    assert not any("/h5/" in t for t in texts)


def test_legacy_ocr_table_fail_interrupted_migrates_column_and_backfills_upload_started(tmp_path):
    """二审 P1-4：旧版 kb_ocr_job 表先执行 fail_interrupted_jobs 时必须完成列迁移并回填 progress>=95 旧行。"""
    from app.kb.ocr_store import OcrJobStore
    from app.kb.storage import KnowledgeBotStore

    store = StateStore(data_dir=tmp_path)
    try:
        # 模拟升级前缺少 upload_started_at 的旧表与一条已走到上传阶段（progress=95）的旧中断行
        with store.lock, store.conn:
            store.conn.execute("DROP TABLE IF EXISTS kb_ocr_job")
            store.conn.execute(
                "CREATE TABLE kb_ocr_job ("
                "job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY, "
                "engine_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL, "
                "source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL, "
                "actor VARCHAR(128) NOT NULL, orig_filename VARCHAR(255) NOT NULL, "
                "target_filename VARCHAR(255) NOT NULL, ocr_mode VARCHAR(16) NOT NULL, "
                "replace_document_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '', "
                "uploaded_document_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '', "
                "status VARCHAR(32) NOT NULL, total_pages INT NOT NULL DEFAULT 0, "
                "done_pages INT NOT NULL DEFAULT 0, progress TINYINT UNSIGNED NOT NULL DEFAULT 0, "
                "error VARCHAR(512) DEFAULT NULL, created_at VARCHAR(32) NOT NULL, updated_at VARCHAR(32) NOT NULL"
                ") ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
            )
            store.conn.execute(
                "INSERT INTO kb_ocr_job VALUES "
                "('oldjob01', 'eng1', 's1', 'admin', 'a.png', 'a.md', 'ocr', '', '', "
                "'ocr_processing', 1, 1, 95, NULL, '2026-12-09 08:00:00', '2026-12-09 08:01:00')"
            )
            store.conn.commit()
        ocr_store = OcrJobStore(KnowledgeBotStore(store))
        assert ocr_store.fail_interrupted_jobs("eng1") == 1
        jobs = ocr_store.list_jobs("eng1", "s1")
        assert len(jobs) == 1
        assert jobs[0].status == "failed"
        assert jobs[0].upload_started_at == "2026-12-09 08:00:00"
        # 保留最早未确认上传时间：重复 mark_upload_started 不覆盖更早时间
        assert ocr_store.mark_upload_started("oldjob01") == "2026-12-09 08:00:00"
        # 模拟加列后回填前中断：即使列已存在，新 OcrJobStore 初始化仍会幂等回填
        with store.lock, store.conn:
            store.conn.execute("UPDATE kb_ocr_job SET upload_started_at = '' WHERE job_id = 'oldjob01'")
            store.conn.commit()
        ocr_store2 = OcrJobStore(KnowledgeBotStore(store))
        jobs2 = ocr_store2.list_jobs("eng1", "s1")
        assert jobs2[0].upload_started_at == "2026-12-09 08:00:00"
    finally:
        store.close()


def test_sag_401_refresh_timeout_does_not_adopt_same_name_document(tmp_path, monkeypatch):
    """二审 P1-6：上传遇 401 后刷新登录令牌读超时，应作为鉴权刷新失败并清除 upload_started_at，不误接管同名文档。"""
    from test_20261208_kb_ocr_pipeline import _managed_sag, _png_bytes, _wait_for, ADMIN
    from app.config import Config, KnowledgeBotConfig
    from app.kb.sag import SagClient

    cfg = Config(
        public_port=9020, admin_port=9013, public_base_url="http://localhost:9020", data_dir=tmp_path,
        app_id="101", app_secret="main-secret", verify_token="main-token", encrypt_key="m" * 32,
        kb=KnowledgeBotConfig(
            enabled=True, api_url="http://sag.local:8000", sag_user="kb-admin",
            app_id="202", app_secret="kb-secret", verify_token="kb-token", encrypt_key="k" * 32,
            api_base="https://kb.example.invalid",
            ocr_base_url="https://ocr.example.com/v1", ocr_model="qwen3.5-ocr", ocr_api_key="ocr-key",
        ),
    )
    store = StateStore(data_dir=tmp_path)
    exact_size = len(assemble_markdown("同鉴权.png", [(1, "# 内容")], is_pdf=False).encode("utf-8"))
    list_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            return httpx.Response(401, json={"error": {"message": "token expired"}})
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            list_calls += 1
            return httpx.Response(200, json=[{
                "id": "other-doc", "source_id": "s1", "filename": "同鉴权.md",
                "status": "ready", "size_bytes": exact_size, "created_at": store.now_str(),
            }])
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    def fake_access_token(self, rejected=None):
        if rejected is not None:
            raise httpx.ReadTimeout("refresh login read timeout")
        return "tok-1"

    try:
        monkeypatch.setattr(VisionOcrClient, "recognize_jpeg", lambda self, jpeg, *, mode="ocr": "# 内容")
        monkeypatch.setattr(SagClient, "_access_token", fake_access_token)
        with _managed_sag(cfg, store, monkeypatch, respond) as (client, headers, manager):
            engine = manager.engine_key(manager.config())
            resp = client.post(
                ADMIN + "/sources/s1/documents",
                headers=headers,
                files=[("files", ("同鉴权.png", _png_bytes(), "image/png"))],
            )
            assert resp.status_code == 201
            jid = resp.json()["results"][0]["document"]["id"].removeprefix("ocr_")
            _wait_for(lambda: (j := manager.ocr_store.get(engine, "s1", jid)) is not None and j.status == "failed")
            job = manager.ocr_store.get(engine, "s1", jid)
            assert job is not None
            assert "鉴权" in (job.error or "")
            assert job.upload_started_at == ""
            assert job.uploaded_document_id == ""
            assert list_calls == 0
            from app.kb.sag import SagAuthError
            assert issubclass(SagAuthError, httpx.HTTPError)
    finally:
        store.close()


def test_notice_media_prepare_401_blocks_fallback_while_500_keeps_fallback(sched_ctx, monkeypatch):
    """三审 P1-1：附件上传准备阶段 401 保留 status_code=401 禁止直链降级；500 仍保留直链降级。"""
    from app.channels.zdxlz import ChannelError

    store, scheduler, notifier, now_box, owner_id = sched_ctx
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    scheduler.public_base_url = "https://tasks.example.com"
    _create_periodic_notice_and_members(store, owner_id, [("13800001777", "ext-prep")], has_image=True)

    # 1. 准备阶段 401 -> 零直链降级
    texts_401: list[str] = []
    monkeypatch.setattr(notifier, "send_text", lambda _r, text, _k, receive_type="user": texts_401.append(text) or SendResult(True, "sent", 200))
    monkeypatch.setattr(
        notifier, "prepare_notice_attachment",
        lambda _s, _a: (_ for _ in ()).throw(ChannelError("upload init 失败: HTTP 401", status_code=401)),
        raising=False,
    )
    monkeypatch.setattr(notifier, "send_prepared_notice", lambda *a, **kw: pytest.fail("should not send"), raising=False)
    now_box[0] = datetime(2026, 12, 9, 9, 0, 0, tzinfo=SHANGHAI_TZ)
    scheduler.run_once(now_box[0])
    assert len(texts_401) == 1 and "/h5/" not in texts_401[0]

    # 2. 准备阶段 500 -> 仍可正常触发直链降级
    res_500 = scheduler._prepare_notice_native(
        lambda _s, _a: (_ for _ in ()).throw(ChannelError("upload init 失败: HTTP 500", status_code=500)),
        "src", {},
    )
    assert res_500.status_code == 500 and scheduler._can_fallback_notice_media(res_500) is True
