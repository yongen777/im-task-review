"""事务、密钥、会话和双端口生命周期专项回归。"""
from __future__ import annotations

import asyncio
import os
import signal
import stat
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pymysql
import pytest

from app import channel_config, db, main
from app.config import Config, KnowledgeBotConfig, format_dt, parse_dt
from app.state import StateStore
from mysql_testbank import TEST_CFG_BASE, mysql_test_cfg


def proxy_for(conn):
    return db.MySQLConnProxy({"pool": SimpleNamespace(connection=lambda: conn)})


def test_commit_failure_propagates_and_discards_connection(caplog):
    conn = Mock()
    failure = OSError("commit failed")
    conn.commit.side_effect = failure
    with pytest.raises(OSError) as raised:
        with proxy_for(conn):
            pass
    assert raised.value is failure
    assert [call[0] for call in conn.method_calls] == ["commit", "_close", "close"]
    assert "MySQL 事务提交失败" in caplog.text


def test_rollback_failure_preserves_business_exception(caplog):
    conn = Mock()
    conn.rollback.side_effect = OSError("rollback failed")
    failure = ValueError("business failed")
    with pytest.raises(ValueError) as raised:
        with proxy_for(conn):
            raise failure
    assert raised.value is failure
    assert [call[0] for call in conn.method_calls] == ["rollback", "_close", "close"]
    assert "MySQL 事务回滚失败" in caplog.text


def test_caught_nested_exception_rolls_back_entire_transaction():
    conn = Mock()
    proxy = proxy_for(conn)
    with proxy:
        try:
            with proxy:
                raise ValueError("inner failure")
        except ValueError:
            proxy.commit()
    assert [call[0] for call in conn.method_calls] == ["rollback", "close"]
    with proxy:
        pass
    conn.commit.assert_called_once_with()


def test_buffered_results_survive_cursor_close_and_keep_row_semantics():
    conn = Mock()
    cursor = conn.cursor.return_value
    cursor.description = (("id",), ("name",))
    cursor.fetchall.return_value = [{"id": 1, "name": "one"}, {"id": 2, "name": "two"}]
    cursor.rowcount = 2
    cursor.lastrowid = 17
    proxy = proxy_for(conn)
    with proxy:
        result = proxy.execute("SELECT id, name FROM sample")
        cursor.close.assert_called_once_with()
        assert result.rowcount == 2 and result.lastrowid == 17
        row = result.fetchone()
        assert row[0] == row["id"] == 1
        assert tuple(row) == (1, "one")
        assert result.fetchall() == [{"id": 2, "name": "two"}]
        assert result.fetchone() is None

        cursor.description = None
        batch = proxy.executemany("INSERT INTO sample(id) VALUES (?)", [(1,), (2,)])
        cursor.executemany.assert_called_once_with("INSERT INTO sample(id) VALUES (%s)", [(1,), (2,)])
        assert cursor.close.call_count == 2
        assert batch.rowcount == 2 and batch.lastrowid == 17
        assert batch.fetchall() == []

        empty_batch = proxy.executemany("INSERT INTO sample(id) VALUES (?)", [])
        assert cursor.executemany.call_count == 1
        assert cursor.close.call_count == 3
        with pytest.raises(pymysql.err.ProgrammingError, match=r"execute\(\) first"):
            empty_batch.fetchall()


def test_mysql_pool_timeout_defaults_and_overrides(monkeypatch):
    pool = Mock()
    monkeypatch.setattr("dbutils.pooled_db.PooledDB", pool)
    expected = {"connect_timeout": 5, "read_timeout": 30, "write_timeout": 30}
    for name in expected:
        monkeypatch.delenv(f"IMT_MYSQL_{name.upper()}", raising=False)
    db.MySQLConnProxy(TEST_CFG_BASE)
    assert {name: pool.call_args.kwargs[name] for name in expected} == expected
    for name, value in expected.items():
        monkeypatch.setenv(f"IMT_MYSQL_{name.upper()}", str(value + 1))
    db.MySQLConnProxy(TEST_CFG_BASE)
    assert {name: pool.call_args.kwargs[name] for name in expected} == {
        name: value + 1 for name, value in expected.items()
    }


@pytest.mark.parametrize("bad_env", ["invalid", " "])
def test_invalid_env_key_refuses_startup_without_using_file(tmp_path, monkeypatch, bad_env):
    saved = b"11" * 32
    key_file = tmp_path / "config_key.hex"
    key_file.write_bytes(saved)
    monkeypatch.setenv("IMT_ENC_KEY", bad_env)
    with pytest.raises(RuntimeError, match="IMT_ENC_KEY"):
        channel_config.load_or_create_key(tmp_path)
    with pytest.raises(RuntimeError, match="IMT_ENC_KEY"):
        channel_config.apply_db_channel_config(Config(9020, 9013, "http://imtask.test", data_dir=tmp_path))
    assert key_file.read_bytes() == saved


@pytest.mark.parametrize("damaged", [b"", b"invalid-key", b"\xff"])
def test_damaged_key_file_is_preserved(tmp_path, monkeypatch, damaged):
    monkeypatch.delenv("IMT_ENC_KEY", raising=False)
    key_file = tmp_path / "config_key.hex"
    key_file.write_bytes(damaged)
    with pytest.raises(RuntimeError, match="密钥文件"):
        channel_config.load_or_create_key(tmp_path)
    assert key_file.read_bytes() == damaged


def test_key_creation_is_exclusive_with_private_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("IMT_ENC_KEY", raising=False)
    create = Mock(wraps=os.open)
    monkeypatch.setattr(channel_config.os, "open", create)
    key_file = tmp_path / "config_key.hex"
    key = channel_config.load_or_create_key(tmp_path)
    create.assert_called_once_with(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    assert len(key) == 32 and key_file.read_text() == key.hex()
    if os.name != "nt":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert channel_config.load_or_create_key(tmp_path) == key


def test_key_creation_race_reads_winning_key(tmp_path, monkeypatch):
    monkeypatch.delenv("IMT_ENC_KEY", raising=False)
    winner = b"22" * 32

    def concurrent_create(path, flags, mode):
        path.write_bytes(winner)
        raise FileExistsError

    monkeypatch.setattr(channel_config.os, "open", concurrent_create)
    assert channel_config.load_or_create_key(tmp_path) == bytes.fromhex(winner.decode())
    assert (tmp_path / "config_key.hex").read_bytes() == winner


def test_config_repr_excludes_all_credentials():
    names = ("app_secret", "encrypt_key", "verify_token", "wecom_secret", "wecom_token",
             "wecom_aes_key", "wecom_bot_secret", "wecom_mcp_apikey")
    credentials = {name: f"test-value-{name}" for name in names}
    config = Config(9020, 9013, "http://imtask.test", **credentials,
                    kb=KnowledgeBotConfig(app_secret="kb-secret", encrypt_key="kb-key",
                                          verify_token="kb-token"))
    rendered = repr(config)
    for name, value in credentials.items():
        assert getattr(config, name) == value
        assert value not in rendered
    assert all(value not in rendered for value in ("kb-secret", "kb-key", "kb-token"))


def test_managed_server_does_not_replace_or_reraise_signals(monkeypatch):
    install = Mock(side_effect=AssertionError("Uvicorn 尝试安装进程信号"))
    monkeypatch.setattr(signal, "signal", install)
    monkeypatch.setattr(signal, "raise_signal", install)
    server = main._ManagedUvicornServer(main.uvicorn.Config(main.FastAPI()))
    server.install_signal_handlers()
    with server.capture_signals():
        pass
    install.assert_not_called()


@pytest.mark.parametrize("use_loop_handler", [True, False])
def test_dual_ports_drain_scheduler_and_close_all_resources(monkeypatch, use_loop_handler):
    async def start_and_stop():
        loop = asyncio.get_running_loop()
        servers = []
        handlers = {}
        restored = []
        closed = []
        started = asyncio.Event()
        release_tick = threading.Event()

        def run_once():
            loop.call_soon_threadsafe(started.set)
            assert release_tick.wait(5)
            closed.append("scheduler")

        class Server(main._ManagedUvicornServer):
            def __init__(self, config):
                super().__init__(config)
                servers.append(self)

            async def serve(self):
                while not self.should_exit:
                    await asyncio.sleep(0)

        def resource(name, failing=False):
            def close():
                closed.append(name)
                if failing:
                    raise OSError("test cleanup failure")

            return SimpleNamespace(close=close)

        async def cleanup(_store, stop_event):
            await stop_event.wait()
            await asyncio.to_thread(release_tick.wait, 5)
            closed.append("cleanup")
            raise OSError("test cleanup failure")

        def add_handler(sig, handler):
            if not use_loop_handler:
                raise NotImplementedError
            handlers[sig] = handler

        def signal_handler(sig, handler):
            if handler == signal.SIG_DFL:
                restored.append(sig)
            else:
                handlers[sig] = lambda: handler(sig, None)

        chan = resource("chan")
        store = resource("store")
        public = SimpleNamespace(state=SimpleNamespace(
            scheduler=SimpleNamespace(run_once=run_once),
            channel_clients={"zdxlz": chan, "wecom": resource("wecom", failing=True),
                             "other": resource("other")},
            kb_bot=resource("kb", failing=True),
        ))
        monkeypatch.setattr(main, "create_apps", lambda cfg, **kwargs: (public, object(), store, chan))
        monkeypatch.setattr(main, "_ManagedUvicornServer", Server)
        monkeypatch.setattr(main, "run_upload_cleanup_loop", cleanup)
        startup = []
        monkeypatch.setattr("app.data_inbox_notice.fail_interrupted_pushes", lambda store: startup.append("pushes"))
        monkeypatch.setattr(main, "fail_interrupted_reminders", lambda store: startup.append("reminders"))
        monkeypatch.setattr(loop, "add_signal_handler", add_handler)
        monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: handlers.pop(sig))
        monkeypatch.setattr(signal, "getsignal", lambda sig: signal.SIG_DFL)
        monkeypatch.setattr(signal, "signal", signal_handler)

        task = asyncio.create_task(main.serve_dual_ports(Config(9020, 9013, "http://imtask.test")))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert startup == ["pushes", "reminders"]
            assert set(handlers) == {signal.SIGINT, signal.SIGTERM}
            assert [server.config.timeout_graceful_shutdown for server in servers] == [15, 15]
            handlers[signal.SIGTERM]()
            await asyncio.sleep(0)
            assert len(servers) == 2 and all(server.should_exit for server in servers)
            assert not task.done() and closed == []
        finally:
            release_tick.set()
            await asyncio.wait_for(task, timeout=5)
        assert sorted(closed[:2]) == ["cleanup", "scheduler"]
        assert closed[2:] == ["wecom", "other", "chan", "kb", "store"]
        assert restored == [signal.SIGTERM, signal.SIGINT]

    asyncio.run(start_and_stop())


def test_admin_session_updates_last_seen_at_sixty_seconds(tmp_path, monkeypatch):
    initial = parse_dt("2026-12-03 09:00:00")
    clock = [initial]
    store = StateStore(now_fn=lambda: clock[0], mysql_cfg=mysql_test_cfg(), data_dir=tmp_path)
    try:
        admin_id = store.upsert_admin_user("session_test", "Test-Session-2026!")
        sid = store.create_admin_session(admin_id, ttl_hours=1)["sid"]
        execute = store.conn.execute
        writes = []

        def observe(sql, params=()):
            if sql.startswith("UPDATE admin_session SET last_seen"):
                writes.append(params[0])
            return execute(sql, params)

        monkeypatch.setattr(store.conn, "execute", observe)
        for seconds in (1, 15, 59, 60, 61, 119, 120):
            clock[0] = initial + timedelta(seconds=seconds)
            recorded = initial + timedelta(seconds=seconds // 60 * 60)
            assert store.get_admin_session(sid)["last_seen"] == format_dt(recorded)
        assert writes == [format_dt(initial + timedelta(seconds=value)) for value in (60, 120)]
        for old_value in ("", "invalid timestamp"):
            execute("UPDATE admin_session SET last_seen = ? WHERE sid = ?", (old_value, sid))
            assert store.get_admin_session(sid)["last_seen"] == format_dt(clock[0])
        assert len(writes) == 4
        clock[0] = initial + timedelta(hours=1, seconds=1)
        assert store.get_admin_session(sid) is None
        assert execute("SELECT sid FROM admin_session WHERE sid = ?", (sid,)).fetchone() is None
    finally:
        store.close()


def test_mysql_initialization_and_all_ddl_use_dynamic_row_format():
    statements = [stmt.strip() for stmt in db.MYSQL_DDL.split(";") if stmt.strip()]
    database = db.Database(lambda: "2026-12-03 09:00:00", mysql_cfg=mysql_test_cfg())
    try:
        assert database.get_schema_version() == db.SCHEMA_VERSION
        assert database.conn.execute("SELECT DATABASE()").fetchone()[0] == TEST_CFG_BASE["database"]
        with pymysql.connect(**TEST_CFG_BASE) as conn, conn.cursor() as cursor:
            for stmt in statements:
                assert "ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4" in stmt
                # 临时表强制执行实际建表，关闭独立连接后由 MySQL 清除。
                cursor.execute(stmt.replace("CREATE TABLE", "CREATE TEMPORARY TABLE", 1))
    finally:
        database.close()
