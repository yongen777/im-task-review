import asyncio
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app import dashboard, h5log, main, scheduler
from app.api import h5
from app.api.admin import COOKIE_NAME
from app.channels.wecom_aibot import AibotBridge
from app.config import Config, SHANGHAI_TZ, format_dt
from app.state import StateStore


@pytest.fixture
def apps(tmp_path):
    config = Config(9020, 9013, "http://imtask.test", data_dir=tmp_path)
    with closing(StateStore(data_dir=tmp_path)) as store:
        public, admin, _, channel = main.create_apps(config, state=store, notifier=scheduler.FakeNotifier())
        try:
            yield config, store, public, admin, channel
        finally:
            channel.close()
            layer = public.middleware_stack
            while layer is not None:
                if isinstance(layer, h5log.H5AccessLogMiddleware):
                    layer.close()
                    break
                layer = getattr(layer, "app", None)


def test_probe_routes_and_admin_permissions(apps, monkeypatch):
    cfg, store, public, admin, channel = apps
    path = "/api/admin/system/health"
    public_client, admin_client = TestClient(public), TestClient(admin)
    ping = Mock(return_value=True)
    monkeypatch.setattr(store, "ping", ping)
    for client in (public_client, admin_client):
        response = client.get("/livez")
        assert response.status_code == 200 and response.json() == {"status": "ok"}
    ping.assert_not_called()
    expected = {"status": "ok", "db": "ok", "channel": "ok" if channel.configured else "unconfigured",
                "crypto": cfg.crypto_status}
    for client in (public_client, admin_client):
        response = client.get("/healthz")
        assert response.status_code == 200 and response.json() == expected
    assert public_client.get("/readyz").status_code == 404
    ready = admin_client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["db"]["ok"] is True
    assert isinstance(ready.json()["db"]["latency_ms"], float)
    ping.return_value = False
    assert admin_client.get("/readyz").status_code == 503
    response = public_client.get("/healthz")
    assert response.status_code == 503
    assert response.json() == expected | {"status": "degraded", "db": "error"}
    unauthenticated = admin_client.get(path)
    assert unauthenticated.status_code == 401 and unauthenticated.headers["cache-control"] == "no-store"

    root_id = store.upsert_admin_user("admin", "Test-Admin-2026")
    root = store.create_admin_session(root_id)
    owner_id = store.upsert_admin_user("test_owner", "Test-Owner-2026")
    owner = store.create_admin_session(owner_id)
    admin_client.cookies.set(COOKIE_NAME, owner["sid"])
    forbidden = admin_client.get(path)
    assert forbidden.status_code == 403 and forbidden.headers["cache-control"] == "no-store"
    admin_client.cookies.set(COOKIE_NAME, root["sid"])
    report = admin_client.get(path)
    assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
    assert set(report.json()) == {"status", "db", "scheduler", "cleanup_loop", "disk", "kb_bot", "wecom_ws", "version"}
    assert report.json()["kb_bot"] == report.json()["wecom_ws"] == {"enabled": False}
    assert report.json()["cleanup_loop"] == {"running": False}
    assert report.json()["db"]["ok"] is False


def test_runtime_diagnostics(apps, tmp_path, monkeypatch):
    config, _, _, admin, _ = apps
    tick = admin.state.scheduler
    tick.running = True
    tick.last_tick_at = time.monotonic() - 121
    tick.cleanup_task = SimpleNamespace(done=lambda: False)
    version = tmp_path / "VERSION"
    version.write_text("1.3.5\n", encoding="utf-8")
    monkeypatch.setattr(main, "VERSION_FILE", version)
    monkeypatch.setattr(main.shutil, "disk_usage", lambda path: SimpleNamespace(total=100 * 2**20, free=9 * 2**20))
    probe = FastAPI()
    main._register_readyz(probe, config, tick, SimpleNamespace(queue_depth=lambda: 4),
                          SimpleNamespace(is_ready=lambda: False))
    response = TestClient(probe).get("/readyz")
    assert response.status_code == 200
    report = response.json()
    assert report["status"] == report["scheduler"]["status"] == report["disk"]["status"] == "degraded"
    assert report["scheduler"]["last_tick_age_sec"] > 120
    assert report["scheduler"]["running"] is True
    assert report["cleanup_loop"] == {"running": True}
    assert report["disk"] == {"free_mb": 9.0, "total_mb": 100.0, "free_percent": 9.0, "status": "degraded"}
    assert report["kb_bot"] == {"enabled": True, "queue_depth": 4}
    assert report["wecom_ws"] == {"enabled": True, "ready": False}
    assert report["version"] == "1.3.5"
    monkeypatch.setattr(main, "VERSION_FILE", tmp_path / "missing")
    fallback = FastAPI()
    main._register_readyz(fallback, config, tick, None, None)
    assert TestClient(fallback).get("/readyz").json()["version"] == "1.3.0"


def test_livez_stays_responsive_while_healthz_waits_for_db(apps, monkeypatch):
    _, store, public, _, _ = apps
    release = threading.Event()

    async def exercise():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def ping():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return False

        monkeypatch.setattr(store, "ping", ping)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=public),
                                     base_url="http://imtask.test") as client:
            health = asyncio.create_task(client.get("/healthz"))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                response = await asyncio.wait_for(client.get("/livez"), timeout=2)
                assert response.json() == {"status": "ok"} and not health.done()
            finally:
                release.set()
                assert (await health).status_code == 503

    asyncio.run(exercise())


def test_logging_json_redaction_and_stderr(tmp_path, monkeypatch, capsys):
    config = Config(9020, 9013, "http://imtask.test", data_dir=tmp_path)
    root = logging.getLogger()
    original_level, original_handlers, original_filters = root.level, root.handlers, root.filters
    noisy = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [logger.level for logger in noisy]
    root.handlers, root.filters = [], []
    monkeypatch.setenv("IMT_LOG_FORMAT", "json")
    monkeypatch.setenv("IMT_LOG_STDERR", "0")
    monkeypatch.setenv("IMT_LOG_LEVEL", "invalid-test-level")
    try:
        main.setup_logging(config)
        assert root.level == logging.INFO
        assert len(root.handlers) == 1 and isinstance(root.handlers[0], TimedRotatingFileHandler)
        logger = logging.getLogger("imtask.test.observability")
        logger.info("中文消息 token=%s\n下一行", "fixture-secret")
        try:
            raise ValueError("apikey=fixture-secret")
        except ValueError:
            logger.exception("调用异常 client_secret=fixture-secret")
        lines = (config.logs_dir / "im_task.log").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        first, second = map(json.loads, lines)
        assert set(first) == {"ts", "level", "logger", "message"}
        assert datetime.fromisoformat(first["ts"]).tzinfo is not None
        assert first["message"] == "中文消息 token=***\n下一行"
        assert second["level"] == "ERROR" and "apikey=***" in second["message"]
        assert "fixture-secret" not in "".join(lines)
        assert not capsys.readouterr().err
        monkeypatch.setenv("IMT_LOG_LEVEL", "WARNING")
        monkeypatch.setenv("IMT_LOG_STDERR", "1")
        main.setup_logging(config)
        assert root.level == logging.WARNING and len(root.handlers) == 2
        assert type(root.handlers[1]) is logging.StreamHandler
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers, root.filters = original_handlers, original_filters
        root.setLevel(original_level)
        for logger, level in zip(noisy, levels):
            logger.setLevel(level)


@pytest.mark.parametrize(
    "trusted,peer,expected",
    [("", "192.0.2.11", "192.0.2.11"),
     ("192.0.2.0/24, 2001:db8::10", "192.0.2.11", "198.51.100.23"),
     ("192.0.2.0/24", "203.0.113.12", "203.0.113.12")],
)
def test_h5_access_log_location_and_proxy_chain(apps, monkeypatch, trusted, peer, expected):
    cfg, _, public, _, _ = apps
    monkeypatch.setenv("IMT_TRUSTED_PROXIES", trusted)
    monkeypatch.setenv("IMT_H5_LOG_DIR", str(cfg.data_dir / "unused"))
    client = TestClient(public, client=(peer, 12345))
    response = client.get("/livez", headers={"X-Forwarded-For": "203.0.113.55, 198.51.100.23, 2001:db8::10"})
    assert response.status_code == 200
    [log] = cfg.logs_dir.glob("h5_access-*.log")
    assert log.read_text(encoding="utf-8").split(" | ")[1] == expected
    assert not (cfg.data_dir / "unused").exists()


def test_h5_log_retention_and_write_failure(tmp_path, caplog):
    today = datetime.now(SHANGHAI_TZ).date()
    old = tmp_path / f"h5_access-{today - timedelta(days=31):%Y%m%d}.log"
    boundary = tmp_path / f"h5_access-{today - timedelta(days=30):%Y%m%d}.log"
    unrelated = tmp_path / "h5_access-20260230.log"
    for path in (old, boundary, unrelated):
        path.touch()
    assert h5log.cleanup_old_h5_logs(tmp_path) == 1
    assert not old.exists() and boundary.exists() and unrelated.exists()
    blocked_dir = tmp_path / "file"
    blocked_dir.touch()
    middleware = h5log.H5AccessLogMiddleware(None, log_dir=blocked_dir)
    middleware._write_line("test")
    middleware._write_line("test")
    assert caplog.messages.count("写入 H5 访问日志失败") == 1


def test_bind_rate_expires_and_evicts_oldest(monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(h5, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(h5, "_BIND_RATE", {})
    monkeypatch.setattr(h5, "_BIND_RATE_MAX_KEYS", 2)
    monkeypatch.setenv("IMT_BIND_RATE_PER_MIN", "2")
    assert not h5._bind_rate_limited("a")
    assert not h5._bind_rate_limited("b")
    assert not h5._bind_rate_limited("a")
    assert h5._bind_rate_limited("a")
    assert not h5._bind_rate_limited("c")
    assert list(h5._BIND_RATE) == ["a", "c"]
    clock.return_value += 60
    assert not h5._bind_rate_limited("d")
    assert list(h5._BIND_RATE) == ["d"]


def test_media_cache_expires_and_evicts_oldest(tmp_path, monkeypatch):
    bridge = AibotBridge("", "")
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("app.channels.wecom_aibot.time", SimpleNamespace(time=clock))
    monkeypatch.setattr(bridge, "MEDIA_CACHE_MAX_KEYS", 2)
    paths = [str(tmp_path / str(index)) for index in range(4)]
    for file_path in paths:
        with open(file_path, "wb") as file:
            file.write(b"sample")
    for index, file_path in enumerate(paths[:3]):
        bridge._cache_put(file_path, str(index))
    assert list(bridge._media_cache) == paths[1:3]
    assert bridge._cache_get(paths[2]) == "2"
    clock.return_value += bridge.MEDIA_CACHE_TTL_SECONDS
    bridge._cache_put(paths[3], "3")
    assert list(bridge._media_cache) == paths[3:]


def test_dashboard_concurrent_snapshot_rendering(tmp_path):
    def render(index):
        return dashboard.render_snapshot_dashboard(
            title="Snapshot", subtitle="Test", note="Example",
            data_keys=[{"key": "count", "label": "Count"}], values={"count": index},
            out_path=str(tmp_path / f"{index}.png"),
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        for path in executor.map(render, range(8)):
            with Image.open(path) as image:
                assert image.format == "PNG" and image.size == (540, 960)
                image.load()


def test_retention_multiple_batches_and_only_expired_rows_and_files(tmp_path, monkeypatch):
    now = datetime.now(SHANGHAI_TZ).replace(microsecond=0)
    monkeypatch.setenv("IMT_RETAIN_EXPIRED_SESSIONS_DAYS", "5")
    monkeypatch.setenv("IMT_RETAIN_PORTAL_EVENTS_DAYS", "10")
    monkeypatch.setenv("IMT_RETAIN_DASHBOARDS_DAYS", "10")
    monkeypatch.setenv("IMT_RETAIN_INBOX_ARCHIVE_DAYS", "10")
    monkeypatch.setenv("IMT_RETAIN_H5_LOG_DAYS", "10")
    recent = format_dt(now - timedelta(days=2))
    expired_session = format_dt(now - timedelta(days=6))
    expired_event = format_dt(now - timedelta(days=11))
    with closing(StateStore(data_dir=tmp_path, now_fn=lambda: now)) as store:
        with store.lock, store.conn:
            store.conn.executemany(
                "INSERT INTO admin_session(sid,user_id,csrf,created_at,last_seen,expires_at) VALUES (?,?,?,?,?,?)",
                [("old", 1, "csrf", expired_session, expired_session, expired_session),
                 ("recent", 1, "csrf", recent, recent, recent)],
            )
            store.conn.executemany(
                "INSERT INTO portal_event(event_key,created_at) VALUES (?,?)",
                [(f"a{index:04}", expired_event) for index in range(1001)] + [("a0000-keep", recent)],
            )
        old_files = ("dashboards/old.png", "data_inbox/test/processed/2026-01-01/old.csv",
                     "data_inbox/test/failed/old.csv")
        kept_files = ("dashboards/new.png", "data_inbox/test/processed/new.csv",
                      "data_inbox/test/failed/new.csv", "data_inbox/test/incoming/old.csv", "dashboards/old.txt")
        for rel in old_files + kept_files:
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            age = 11 if path.stem == "old" else 2
            timestamp = (now - timedelta(days=age)).timestamp()
            os.utime(path, (timestamp, timestamp))
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        old_log = log_dir / f"h5_access-{now.date() - timedelta(days=11):%Y%m%d}.log"
        old_log.touch()
        assert scheduler.cleanup_retained_data(store) == {
            "admin_session": 1, "portal_event": 1001, "dashboards": 1,
            "inbox_archive": 2, "h5_access_logs": 1,
        }
        with store.lock:
            sessions = store.conn.execute("SELECT sid FROM admin_session").fetchall()
            events = store.conn.execute("SELECT event_key FROM portal_event").fetchall()
        assert [row["sid"] for row in sessions] == ["recent"]
        assert [row["event_key"] for row in events] == ["a0000-keep"]
        assert all(not (tmp_path / path).exists() for path in old_files)
        assert all((tmp_path / path).is_file() for path in kept_files)
        assert not old_log.exists()


def test_scheduler_heartbeat_tracks_three_ticks_without_duplicate_delivery(apps, monkeypatch):
    _, store, _, admin, _ = apps
    sched = admin.state.scheduler
    now = datetime(2026, 12, 4, 9, 0, tzinfo=SHANGHAI_TZ)
    phone = "19900000001"
    role = store.create_role("巡检测试")["role_id"]
    store.add_role_member(role, phone, "虚构测试成员")
    store.upsert_delivery_target(phone, "fake-recipient", activated_at="2026-12-03 09:00:00")
    store.create_template({"name": "巡检测试任务", "kind": "form", "role_ids": [role], "period": "day",
                           "remind_at": "09:00", "deadline": "18:00", "text_tpl": "模拟任务"})
    monkeypatch.setattr(store, "_now_fn", lambda: now)
    monkeypatch.setattr(main, "SCHEDULER_TICK_SECONDS", 0.001)

    async def run():
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        ticks = []
        run_once = sched.run_once

        def run_tick():
            assert sched.running
            ticks.append(run_once(now + timedelta(seconds=30 * len(ticks))))
            if len(ticks) == 3:
                loop.call_soon_threadsafe(stop.set)

        monkeypatch.setattr(sched, "run_once", run_tick)
        await asyncio.wait_for(main._scheduler_loop(sched, stop), timeout=10)
        assert len(ticks) == 3

    asyncio.run(run())
    assert sched.last_tick_at is not None and not sched.running
    assert [message.receive_id for message in sched.notifier.sent_messages] == ["fake-recipient"]


def test_cleanup_loop_schedules_retention_for_shanghai_0300(apps, monkeypatch):
    _, store, _, _, _ = apps
    now = datetime(2026, 12, 4, 3, 1, tzinfo=SHANGHAI_TZ)
    clock = Mock(return_value=now)
    monkeypatch.setattr(scheduler, "datetime", SimpleNamespace(now=clock))
    stop = asyncio.Event()
    calls = []

    async def wait_for(waiter, timeout):
        waiter.close()
        calls.append(timeout)
        raise asyncio.TimeoutError

    async def to_thread(func, *_args):
        if func is scheduler.cleanup_retained_data:
            calls.append("retention")
            stop.set()
        return 0

    monkeypatch.setattr(scheduler, "asyncio", SimpleNamespace(
        wait_for=wait_for, to_thread=to_thread, TimeoutError=asyncio.TimeoutError,
    ))
    asyncio.run(scheduler.run_upload_cleanup_loop(store, stop))
    clock.assert_called_once_with(SHANGHAI_TZ)
    assert calls == [24 * 3600 - 60, "retention"]
