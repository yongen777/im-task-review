from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import Mock

import pytest

from app.channel_config import ChannelConfigStore
from app.channels.zdxlz import SendResult
from app.scheduler import FakeNotifier, Scheduler
from app.state import StateStore
from app.throttle import CircuitBreaker
from mysql_testbank import mysql_test_cfg


PHONE = "13900003001"
TICK = datetime(2026, 12, 3, 9)
NOW_STR = "2026-12-03 09:00:00"
FIRST_ACTIVATION = "2026-12-03 08:00:00"


@pytest.fixture
def store(tmp_path):
    state = StateStore(mysql_cfg=mysql_test_cfg(), data_dir=tmp_path, now_fn=lambda: TICK)
    try:
        yield state
    finally:
        state.close()


@pytest.fixture
def reminder(store):
    role = store.create_role("提醒测试", platform="zdxlz")
    store.add_role_member(role["role_id"], PHONE, "测试成员")
    store.upsert_delivery_target(PHONE, "fake-recipient", "zdxlz", activated_at=FIRST_ACTIVATION)
    template = store.create_template({
        "name": "定时提醒测试", "kind": "upload", "role_ids": [role["role_id"]],
        "period": "day", "remind_at": "09:00", "text_tpl": "请提交",
        "enabled": True, "has_deadline": False, "spec": {"upload_modules": ["image"]},
    })
    notifier = FakeNotifier(now_fn=lambda: TICK)
    scheduler = Scheduler(store, "http://imtask.test", notifier, now_fn=lambda: TICK)
    return scheduler, notifier, template["template_id"]


def test_tick_claim_is_committed_before_send_and_three_ticks_send_once(store, reminder, monkeypatch):
    scheduler, notifier, template_id = reminder

    def send_text(_recipient, _message, idem_key, **_kwargs):
        # Worker 从它自己的连接读取，只有准备阶段已经提交才能看见占位。
        attempts = store.list_reminder_attempts(idem_key)
        assert [row["result"] for row in attempts] == ["pending"]
        assert attempts[0]["sent_at"] is None
        return SendResult(True, "sent")

    send = Mock(side_effect=send_text)
    monkeypatch.setattr(notifier, "send_text", send)
    ticks = [scheduler.run_once(TICK + timedelta(seconds=30 * i)) for i in range(3)]
    assert [tick["sent"] for tick in ticks] == [1, 0, 0]
    send.assert_called_once()
    logs = store.list_reminder_logs(template_id)
    assert [(row["result"], row["retry"]) for row in logs] == [("sent", 0)]


def test_batch_commits_first_hundred_before_next_chunk_and_preserves_order(store, reminder):
    scheduler, _, template_id = reminder
    scheduler._delivery_bucket = Mock()
    scheduler._delivery_breaker = CircuitBreaker(fail_threshold=120)
    results = [
        SendResult(False, "failed", status_code=500, retryable=True, error="HTTP_500:test")
        if i in (1, 99, 101) else SendResult(True, "sent")
        for i in range(120)
    ]

    def send_text(recipient, _message, _idem_key):
        index = int(recipient)
        if index >= 100:
            logs = store.list_reminder_logs(template_id)
            recorded = {row["idem_key"] for row in logs if row["result"] != "pending"}
            assert {f"batch-{i}" for i in range(100)} <= recorded
        return results[index]

    tasks = []
    with store.lock, store.conn:
        for i in range(120):
            task = dict(template_id=template_id, instance_id=None, phone=PHONE, kind="remind",
                        planned_str=NOW_STR, retry_no=0, idem_key=f"batch-{i}", external_id=str(i),
                        msg_text="测试", send_fn=send_text, manual_retry_target=True)
            task["claim_id"] = store.record_reminder_log(
                template_id=template_id, instance_id=None, phone=PHONE, kind="remind",
                planned_at=NOW_STR, sent_at=None, result="pending", error=None, idem_key=task["idem_key"],
            )
            assert task["claim_id"] is not None
            tasks.append(task)

    stats = dict(sent=0, failed=0, skipped=0)
    outcomes, http500_failures = [], []
    flags = scheduler._deliver_batch_concurrent(
        tasks, stats, outcomes=outcomes, http500_failures=http500_failures,
    )
    assert flags == [result.ok for result in results]
    assert outcomes == results
    assert http500_failures == [tasks[i] for i in (1, 99, 101)]
    assert stats == dict(sent=117, failed=3, skipped=0)
    assert {row["idem_key"]: row["result"] for row in store.list_reminder_logs(template_id)} == {
        task["idem_key"]: result.result for task, result in zip(tasks, results)
    }


def test_startup_closes_pending_claim_and_future_ticks_never_resend(store, reminder, monkeypatch, caplog):
    from app.scheduler import fail_interrupted_reminders

    scheduler, notifier, template_id = reminder
    send = Mock(return_value=SendResult(True, "sent"))
    monkeypatch.setattr(notifier, "send_text", send)
    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "_deliver_batch_concurrent", Mock(return_value=[]))
        scheduler.run_once(TICK)

    logs = store.list_reminder_logs(template_id)
    assert [row["result"] for row in logs] == ["pending"]
    assert fail_interrupted_reminders(store) == 1
    assert fail_interrupted_reminders(store) == 0
    assert any(record.levelname == "WARNING" and record.name == "app.scheduler" for record in caplog.records)
    logs = store.list_reminder_logs(template_id)
    assert [(row["result"], row["error"]) for row in logs] == [
        ("failed", "INTERRUPTED_NO_RETRY:服务重启前投递中断"),
    ]
    for minutes in (1, 5, 10):
        assert scheduler.run_once(TICK + timedelta(minutes=minutes))["sent"] == 0
    send.assert_not_called()
    assert len(store.list_reminder_logs(template_id)) == 1


def _run_concurrently(*calls):
    start = Barrier(len(calls), timeout=10)

    def run(call):
        start.wait()
        return call()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(run, calls))


def _synchronize_unlocked_reads(conn, monkeypatch, prefix, workers):
    execute = conn.execute
    stale_reads = Barrier(workers, timeout=10)

    def execute_with_barrier(sql, params=()):
        cursor = execute(sql, params)
        if sql.startswith(prefix) and not sql.endswith("FOR UPDATE"):
            stale_reads.wait()
        return cursor

    monkeypatch.setattr(conn, "execute", execute_with_barrier)


def test_concurrent_delivery_target_upserts_keep_winning_activation(store, monkeypatch):
    timestamps = [f"2026-12-03 08:00:0{i}" for i in range(4)]

    def bind(index):
        return store.upsert_delivery_target(
            PHONE, f"fake-{index}", "zdxlz", activated_at=timestamps[index], external_type="union_id",
        )

    with monkeypatch.context() as patch:
        _synchronize_unlocked_reads(store.conn, patch, "SELECT activated_at FROM delivery_target", 4)
        rows = _run_concurrently(*(lambda i=i: bind(i) for i in range(4)))

    saved = store.get_delivery_target(PHONE, "zdxlz")
    winner = saved["activated_at"]
    assert winner in timestamps
    assert [row["activated_at"] for row in rows] == [winner] * 4
    assert [row["external_id"] for row in rows] == [f"fake-{i}" for i in range(4)]
    store.mark_delivery_target_unusable(PHONE, "zdxlz")
    updated = store.upsert_delivery_target(PHONE, "fake-final", "zdxlz", activated_at=NOW_STR)
    assert updated == {
        "platform": "zdxlz", "phone": PHONE, "external_id": "fake-final",
        "external_type": "user", "usable": 1, "activated_at": winner, "last_event_at": NOW_STR,
    }


def test_concurrent_channel_config_saves_preserve_disjoint_fields(store, tmp_path, monkeypatch):
    config = ChannelConfigStore(store.conn, store.lock, tmp_path, key=b"\x01" * 32)
    config.save("wecom_aibot", {"bot_id": "fake-id", "bot_secret": "fake-secret"}, now_str=NOW_STR)
    with monkeypatch.context() as patch:
        _synchronize_unlocked_reads(store.conn, patch, "SELECT channel, payload", 2)
        _run_concurrently(
            lambda: config.save("wecom_aibot", {"bot_id": "fake-new-id"}, now_str=NOW_STR),
            lambda: config.save("wecom_aibot", {"bot_secret": "fake-new-secret"}, now_str=NOW_STR),
        )
    assert config.read("wecom_aibot") == {"bot_id": "fake-new-id", "bot_secret": "fake-new-secret"}


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_channel_meta_saves_preserve_both_settings(store, tmp_path, monkeypatch, existing):
    config = ChannelConfigStore(store.conn, store.lock, tmp_path, key=b"\x02" * 32)
    if existing:
        config.save_enabled_channels(["zdxlz"], now_str=NOW_STR)
    with monkeypatch.context() as patch:
        _synchronize_unlocked_reads(store.conn, patch, "SELECT channel, payload", 2)
        _run_concurrently(
            lambda: config.save_active_channel("wecom_aibot", now_str=NOW_STR),
            lambda: config.save_enabled_channels(["zdxlz", "wecom_aibot"], now_str=NOW_STR),
        )
    assert config.read_active_channel() == "wecom_aibot"
    assert config.read_enabled_channels() == ["zdxlz", "wecom_aibot"]
