# -*- coding: utf-8 -*-
"""2026-12-09 重试错误分类、读超时未知态防重发、熔断隔离与 OCR 退避防重专项单测。"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.channels.wecom import WecomClient, WecomNotifier
from app.channels.zdxlz import SendResult, ZdxlzChannel
from app.config import SHANGHAI_TZ, format_dt
from app.kb.management import _find_recent_uploaded_document
from app.kb.ocr import VisionOcrClient, _parse_retry_after, _retry_delay, make_probe_jpeg
from app.kb.ocr_store import OcrJob, OcrJobStore, ocr_job_dir
from app.scheduler import FakeNotifier, Scheduler
from app.state import StateStore
from app.throttle import CircuitBreaker


@pytest.fixture
def sched_ctx(tmp_path):
    store = StateStore(data_dir=tmp_path)
    notifier = FakeNotifier()
    now_box = [datetime(2026, 12, 9, 9, 0, 0, tzinfo=SHANGHAI_TZ)]
    scheduler = Scheduler(store, notifier, now_fn=lambda: now_box[0])
    try:
        yield store, scheduler, now_box
    finally:
        store.close()


def test_non_retryable_failure_persists_marker_and_never_retries(sched_ctx):
    store, scheduler, now_box = sched_ctx
    stats = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    idem = "idem-non-retry-403"
    task = {
        "template_id": "tpl-1", "instance_id": None, "phone": "13800001111",
        "kind": "notice", "planned_str": format_dt(now_box[0]),
        "retry_no": 0, "idem_key": idem,
    }
    res = SendResult(ok=False, result="failed", status_code=403, retryable=False, error="HTTP_403_FORBIDDEN")
    assert scheduler._record_delivery(task, res, format_dt(now_box[0]), stats) is False

    attempts = store.list_reminder_attempts(idem)
    assert len(attempts) == 1
    assert attempts[0]["error"] == "NON_RETRYABLE:HTTP_403_FORBIDDEN"
    # 即使过了 30s / 120s / 300s 退避窗口，也绝不放行重试
    assert scheduler._resolve_retry_slot(idem, cur_dt=now_box[0] + timedelta(seconds=600)) is None


def test_timeout_unknown_never_retries(sched_ctx):
    store, scheduler, now_box = sched_ctx
    stats = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    idem = "idem-timeout-unknown"
    task = {
        "template_id": "tpl-1", "instance_id": None, "phone": "13800001112",
        "kind": "notice", "planned_str": format_dt(now_box[0]),
        "retry_no": 0, "idem_key": idem,
    }
    res = SendResult(ok=False, result="failed", status_code=None, retryable=False, error="SEND_TIMEOUT_UNKNOWN: read timed out")
    scheduler._record_delivery(task, res, format_dt(now_box[0]), stats)

    attempts = store.list_reminder_attempts(idem)
    assert attempts[0]["error"].startswith("SEND_TIMEOUT_UNKNOWN:")
    assert not attempts[0]["error"].startswith("NON_RETRYABLE:")
    assert scheduler._resolve_retry_slot(idem, cur_dt=now_box[0] + timedelta(seconds=600)) is None


def test_non_retryable_4xx_does_not_trip_circuit_breaker_while_timeouts_do(sched_ctx, monkeypatch):
    store, scheduler, now_box = sched_ctx
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    monkeypatch.setenv("IMT_DELIVERY_QPS", "1000")

    # 1. 连续 12 个不可重试 4xx/离职账号失败后，第 13 个正常账号仍正常送达，不触发熔断
    stats1 = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    breaker1 = CircuitBreaker(fail_threshold=10)
    tasks1 = []
    for i in range(13):
        def _mk_send(idx=i):
            def _send(_ext, _msg, _idem):
                if idx < 12:
                    return SendResult(False, "failed", 400, retryable=False, error="INVALIDUSER")
                return SendResult(True, "sent", 200)
            return _send
        tasks1.append({
            "template_id": "tpl-cb1", "instance_id": None, "phone": f"138000020{i:02d}",
            "external_id": f"u-{i}", "kind": "notice", "planned_str": format_dt(now_box[0]),
            "idem_key": f"cb-4xx-{i}", "retry_no": 0, "msg_text": "hi",
            "send_fn": _mk_send(),
        })
    flags1 = scheduler._deliver_batch_concurrent(tasks1, stats1, retry_breaker=breaker1)
    assert flags1 == [False] * 12 + [True]
    assert stats1["sent"] == 1 and stats1["failed"] == 12
    assert breaker1.is_open() is False

    # 2. 连续 10 个读超时（SEND_TIMEOUT_UNKNOWN）仍会触发熔断，短路后续任务保护线程池
    stats2 = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0}
    breaker2 = CircuitBreaker(fail_threshold=10)
    calls2 = 0
    tasks2 = []
    for i in range(15):
        def _send_timeout(_ext, _msg, _idem):
            nonlocal calls2
            calls2 += 1
            return SendResult(False, "failed", None, retryable=False, error="SEND_TIMEOUT_UNKNOWN: read timed out")
        tasks2.append({
            "template_id": "tpl-cb2", "instance_id": None, "phone": f"138000030{i:02d}",
            "external_id": f"t-{i}", "kind": "notice", "planned_str": format_dt(now_box[0]),
            "idem_key": f"cb-to-{i}", "retry_no": 0, "msg_text": "hi",
            "send_fn": _send_timeout,
        })
    scheduler._deliver_batch_concurrent(tasks2, stats2, retry_breaker=breaker2)
    assert breaker2.is_open() is True
    assert 10 <= calls2 <= 11
    circuit_rows = store.conn.execute(
        "SELECT COUNT(1) AS c FROM reminder_log WHERE template_id = 'tpl-cb2' AND error = 'CIRCUIT_OPEN'"
    ).fetchone()["c"]
    assert circuit_rows == 15 - calls2 and circuit_rows >= 4


@pytest.mark.parametrize("kind", ["text", "image"])
def test_zdxlz_distinguishes_connect_timeout_and_read_timeout(monkeypatch, kind):
    cfg = SimpleNamespace(channel_configured=True, api_base="http://fixture", app_id="fixture")

    def call_with(exc):
        def respond(_req):
            raise exc
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            ch = ZdxlzChannel(cfg, client)
            monkeypatch.setattr(ch, "get_access_token", lambda **_: "tok")
            if kind == "text":
                return ch.send_text("u1", "测试", "k1")
            return ch._send_media_message("u1", "image", {"file_key": "fk"}, "k1", "user", "图")

    r_conn = call_with(httpx.ConnectTimeout("connect timed out"))
    assert r_conn.ok is False and r_conn.retryable is True
    assert (r_conn.error or "").startswith("NETWORK_ERROR:")

    r_read = call_with(httpx.ReadTimeout("read timed out"))
    assert r_read.ok is False and r_read.retryable is False
    assert (r_read.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")


def test_wecom_adapter_distinguishes_connect_timeout_and_read_timeout(monkeypatch):
    def make_adapter(exc):
        def respond(_req):
            raise exc
        http = httpx.Client(transport=httpx.MockTransport(respond))
        cli = WecomClient("corp", "1000001", "sec", http_client=http)
        monkeypatch.setattr(cli, "get_token", lambda force=False: "tok")
        return WecomNotifier(SimpleNamespace(), client=cli), http

    ad1, h1 = make_adapter(httpx.ConnectTimeout("connect timed out"))
    try:
        res1 = ad1.send_text("u1", "hi", "k1")
        assert res1.ok is False and res1.retryable is True
    finally:
        h1.close()

    ad2, h2 = make_adapter(httpx.ReadTimeout("read timed out"))
    try:
        res2 = ad2.send_text("u1", "hi", "k2")
        assert res2.ok is False and res2.retryable is False
        assert (res2.error or "").startswith("SEND_TIMEOUT_UNKNOWN:")
    finally:
        h2.close()


def test_ocr_exponential_backoff_jitter_and_retry_after(monkeypatch):
    # 1. 纯函数校验：Retry-After 优先、安全钳位、无头走指数退避 + jitter
    assert _parse_retry_after("3") == 3.0
    assert _parse_retry_after("999") == 30.0
    assert _parse_retry_after("0") == 0.1
    monkeypatch.setattr("app.kb.ocr.random.uniform", lambda _a, b: b)
    assert _retry_delay(0) == 1.5
    assert _retry_delay(1) == 2.5
    assert _retry_delay(2) == 4.5
    assert _retry_delay(0, "5") == 5.3

    # 2. VisionOcrClient 遇到 429(Retry-After=4) -> 503(无头) -> 200 时，sleep 严格按 Retry-After 与指数退避执行
    slept: list[float] = []
    monkeypatch.setattr("app.kb.ocr.time.sleep", lambda s: slept.append(s))
    calls = 0

    def respond(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "4"}, json={"error": "rate limit"})
        if calls == 2:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "# 识别成功"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = VisionOcrClient("https://ocr.example.com/v1", "qwen3.5-ocr", "k", http=http, max_retries=2)
        text = client.recognize_jpeg(make_probe_jpeg(), mode="ocr")
    assert text == "# 识别成功"
    assert slept == [4.3, 2.5]


def test_find_recent_uploaded_document_ignores_old_same_name_and_picks_recent():
    old_doc = {
        "id": "doc-old", "filename": "通知.md", "size_bytes": 120,
        "status": "ready", "created_at": "2026-12-01T08:00:00+08:00",
    }
    new_doc = {
        "id": "doc-new", "filename": "通知.md", "size_bytes": 120,
        "status": "pending", "created_at": "2026-12-09T09:00:12+08:00",
    }
    assert _find_recent_uploaded_document(
        [old_doc], filename="通知.md", size_bytes=120, exclude_id="", created_at="2026-12-09 09:00:00",
    ) is None
    matched = _find_recent_uploaded_document(
        [old_doc, new_doc], filename="通知.md", size_bytes=120, exclude_id="", created_at="2026-12-09 09:00:00",
    )
    assert matched is not None and matched["id"] == "doc-new"


def test_ocr_retry_recovers_timed_out_sag_upload_without_duplicate(tmp_path, monkeypatch):
    """验证 OCR 推 SAG 超时（服务端实际已建文档）且重试时，前置核查直接接管，不重复调 upload_document。"""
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
    upload_calls = 0
    list_calls = 0
    sag_docs: dict[str, dict] = {}
    phase = {"fail_list_on_timeout": True}

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal upload_calls, list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            upload_calls += 1
            # 模拟 SAG 服务端实际已落库，但返回给客户端时 ReadTimeout
            sag_docs["doc-timed-out"] = {
                "id": "doc-timed-out", "source_id": "s1", "filename": "扫描件.md",
                "status": "pending", "chunk_count": 0, "event_count": 0,
                "size_bytes": len(request.content),
                "created_at": store.now_str(),
            }
            raise httpx.ReadTimeout("SAG upload read timed out")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            list_calls += 1
            if phase["fail_list_on_timeout"]:
                raise httpx.ConnectError("transient disconnect")
            return httpx.Response(200, json=list(sag_docs.values()))
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    try:
        monkeypatch.setattr(VisionOcrClient, "recognize_jpeg", lambda self, jpeg, *, mode="ocr": "# 正文内容")
        with _managed_sag(cfg, store, monkeypatch, respond) as (client, headers, manager):
            engine = manager.engine_key(manager.config())
            resp = client.post(
                ADMIN + "/sources/s1/documents",
                headers=headers,
                files=[("files", ("扫描件.png", _png_bytes(), "image/png"))],
            )
            assert resp.status_code == 201, resp.text
            vid = resp.json()["results"][0]["document"]["id"]
            job_id = vid.removeprefix("ocr_")

            # 首次上传超时且当场查列表也失败 -> 任务落 failed 且 progress 停在 95
            _wait_for(lambda: (j := manager.ocr_store.get(engine, "s1", job_id)) is not None and j.status == "failed")
            failed_job = manager.ocr_store.get(engine, "s1", job_id)
            assert failed_job is not None and failed_job.progress == 95
            assert upload_calls == 1

            # 网络恢复后点击重试解析：前置核查直接接管 doc-timed-out，不再第二次 POST /documents！
            phase["fail_list_on_timeout"] = False
            retry = client.post(ADMIN + f"/sources/s1/documents/{vid}/reprocess", headers=headers)
            assert retry.status_code == 202, retry.text
            _wait_for(lambda: manager.ocr_store.get(engine, "s1", job_id) is None)
            assert upload_calls == 1
            assert list_calls >= 2
    finally:
        store.close()
