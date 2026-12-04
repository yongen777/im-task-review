from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app import data_inbox_notice, db
from app.channels.zdxlz import SendResult
from app.kb.management import KnowledgeManagement
from app.scheduler import FakeNotifier, Scheduler
from app.state import StateStore
from app.throttle import CircuitBreaker, TokenBucket
from mysql_testbank import mysql_test_cfg


@pytest.fixture
def store(tmp_path):
    now = datetime(2026, 12, 4, 9)
    state = StateStore(mysql_cfg=mysql_test_cfg(), data_dir=tmp_path, now_fn=lambda: now)
    try:
        yield state
    finally:
        state.close()


def test_composite_indexes_created_and_upgraded_idempotently(store):
    indexes = {
        ("task_instance", "ix_inst_tpl_period_status"): [("template_id", None), ("period_key", None), ("status", None)],
        ("task_instance", "ix_inst_owner_period"): [("owner_id", None), ("period_key", None)],
        ("reminder_log", "ix_rem_tpl_kind_id"): [("template_id", None), ("kind", None), ("id", None)],
        ("admin_audit", "ix_audit_type_action_id"): [("target_type", 32), ("action", None), ("id", None)],
    }

    def check_indexes():
        for (table, name), expected in indexes.items():
            rows = store.conn.execute(
                "SELECT column_name AS col, sub_part AS prefix FROM information_schema.STATISTICS "
                "WHERE table_schema=DATABASE() AND table_name=? AND index_name=? ORDER BY seq_in_index",
                (table, name),
            ).fetchall()
            # MySQL may report a full-width prefix as NULL.
            assert [(row["col"], None if row["prefix"] == 64 else row["prefix"]) for row in rows] == expected

    with store.lock:
        check_indexes()
        try:
            for table, name in indexes:
                store.conn.execute(f"ALTER TABLE `{table}` DROP INDEX `{name}`")
            db._upgrade_mysql_schema(store.conn)
            check_indexes()
            db._upgrade_mysql_schema(store.conn)
            check_indexes()
        finally:
            db._upgrade_mysql_schema(store.conn)


def test_bulk_submissions_match_single_queries_across_chunks(store, monkeypatch):
    with store.lock, store.conn:
        store.conn.executemany(
            "INSERT INTO submission(instance_id, fields_json, refs_json, source, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, '{"value":"old"}', None, "user", "approved", store.now_str()),
                (1, '{"value":"new"}', '["ref"]', "admin", "submitted", store.now_str()),
                (1, '{"value":"rejected"}', None, "user", "rejected", store.now_str()),
                (2, None, None, "user", "rejected", store.now_str()),
                (501, None, None, "user", "approved", store.now_str()),
            ],
        )
        store.conn.commit()
    ids = list(range(1, 502)) + [1, 501]
    latest = {i: store.get_latest_valid_submission(i) for i in (1, 501)}
    histories = {i: [] for i in ids}
    histories.update({i: store.list_submissions_for_instance(i) for i in (1, 2, 3, 501)})
    assert store.get_latest_valid_submission(2) is None
    assert store.list_submissions_for_instance(3) == []
    calls = []
    execute = store.conn.execute

    def track(sql, params=()):
        calls.append(len(params))
        return execute(sql, params)

    monkeypatch.setattr(store.conn, "execute", track)
    assert store.get_latest_valid_submissions_bulk([]) == {}
    assert store.list_submissions_for_instances_bulk([]) == {}
    assert calls == []
    assert store.get_latest_valid_submissions_bulk(ids) == latest
    assert store.list_submissions_for_instances_bulk(ids) == histories
    assert calls == [500, 1, 500, 1]


@pytest.mark.parametrize("failure", [None, "disk", "insert", "commit", "commit_ack"])
def test_media_writes_outside_transaction_and_cleans_failed_batch(store, monkeypatch, failure):
    payload = b"%PDF-1.4\n"
    manifest = '{"items":[{"name":"test","kind":"file","file_field":"media"}]}'
    monkeypatch.setattr(store, "_active_inbox_token_admin", lambda *_: {})
    monkeypatch.setattr(store, "require_data_inbox_notice_owner", lambda *_: None)
    monkeypatch.setattr(data_inbox_notice, "_enqueue_on_stage", lambda *_: None)
    write_bytes = Path.write_bytes
    paths = []

    def check_write(path, payload):
        assert not getattr(store.conn._tls, "stack", None)
        paths.append(path)
        result = write_bytes(path, payload)
        if failure == "disk":
            raise OSError("disk")
        return result

    def fail(*_):
        assert paths[0].is_file()
        raise RuntimeError(failure)

    monkeypatch.setattr(Path, "write_bytes", check_write)
    execute = store.conn.execute
    commit = store.conn.commit
    if failure == "insert":
        monkeypatch.setattr(store.conn, "execute", lambda sql, args=(): (
            fail() if sql.startswith("INSERT INTO data_inbox_media_batch") else execute(sql, args)
        ))
    if failure == "commit":
        monkeypatch.setattr(store.conn, "commit", fail)

    if failure == "commit_ack":
        def commit_without_ack():
            commit()
            fail()

        monkeypatch.setattr(store.conn, "commit", commit_without_ack)

    def stage():
        return data_inbox_notice.store_notice(
            store, "perf_test", 1, manifest, {"media": ("test.pdf", BytesIO(payload))}
        )

    if failure in {"disk", "insert", "commit"}:
        with pytest.raises(OSError if failure == "disk" else RuntimeError, match=failure):
            stage()
        assert paths and not paths[0].parent.exists()
        assert not execute("SELECT 1 FROM data_inbox_media_batch").fetchall()
    else:
        receipt = stage()
        assert receipt["stored"] and paths[0].read_bytes() == payload
        assert execute("SELECT batch_id FROM data_inbox_media_batch").fetchone()[0] == receipt["batch_id"]


class VirtualClock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_token_bucket_burst_and_backoff():
    clock = VirtualClock()
    bucket = TokenBucket(25, clock=clock, sleep=clock.sleep)
    assert bucket.capacity == 8
    assert all(bucket.try_acquire() for _ in range(8))
    assert not bucket.try_acquire()
    assert bucket.acquire() == pytest.approx(1 / 25)
    explicit = TokenBucket(25, burst=12, clock=clock, sleep=clock.sleep)
    assert explicit.capacity == 12
    assert explicit.try_acquire(12)

    bucket = TokenBucket(25, clock=clock, sleep=clock.sleep)
    bucket.backoff(2)
    assert not bucket.try_acquire()
    assert not bucket.try_acquire(timeout=1)
    bucket.backoff(2)
    bucket.backoff(0.5)
    assert bucket.acquire() == pytest.approx(2)


def test_delivery_429_backs_off_without_opening_breaker(store, monkeypatch, caplog):
    monkeypatch.setenv("IMT_DELIVERY_THREADS", "1")
    clock = VirtualClock()
    scheduler = Scheduler(state=store, public_base_url="http://test.invalid",
                          notifier=FakeNotifier(now_fn=store.now), now_fn=store.now)
    scheduler._delivery_bucket = TokenBucket(25, clock=clock, sleep=clock.sleep)
    scheduler._delivery_breaker = CircuitBreaker(fail_threshold=1)
    send_times = []

    def send(recipient, *_):
        send_times.append(clock())
        return SendResult(False, "failed", 429, retryable=True) if recipient == "limited" else SendResult(True, "sent")

    batch = [{"external_id": name, "msg_text": "test", "idem_key": name, "send_fn": send,
              "template_id": "test-template", "instance_id": None, "phone": name,
              "kind": "remind", "planned_str": store.now_str(), "retry_no": 0}
             for name in ("limited", "next", "last")]
    outcomes = []
    stats = {"sent": 0, "failed": 0, "skipped": 0}
    assert scheduler._deliver_batch_concurrent(batch, stats, outcomes=outcomes) == [False, True, True]
    assert stats == {"sent": 2, "failed": 1, "skipped": 0}
    assert send_times[0] == 0 and send_times[1] == pytest.approx(2)
    assert outcomes[0].status_code == 429 and outcomes[0].retryable
    assert not scheduler._delivery_breaker.is_open()
    assert any(record.levelname == "WARNING" and "429" in record.message for record in caplog.records)


def test_kb_upload_serializes_only_conflicting_source(store, monkeypatch):
    manager = KnowledgeManagement(None, SimpleNamespace(state=store), None, None)
    monkeypatch.setattr(manager, "audit", lambda *args, **kwargs: None)
    first_started = Event()
    release_first = Event()
    same_source_started = Event()

    def upload(source, filename, _stream):
        if filename == "first.txt":
            first_started.set()
            assert release_first.wait(5)
        elif filename == "same.txt":
            same_source_started.set()
        return {"id": filename, "source_id": source, "filename": filename, "status": "ready"}

    sag = SimpleNamespace(upload_document=upload)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(manager.upload, sag, "source-a", "first.txt", None, "test")
        try:
            assert first_started.wait(5)
            same = pool.submit(manager.upload, sag, "source-a", "same.txt", None, "test")
            other = pool.submit(manager.upload, sag, "source-b", "other.txt", None, "test")
            assert other.result(timeout=2)["id"] == "other.txt"
            assert not same_source_started.wait(0.1)
        finally:
            release_first.set()
        assert first.result(timeout=2)["id"] == "first.txt"
        assert same.result(timeout=2)["id"] == "same.txt"
