from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.channels.zdxlz import SendResult, ZdxlzChannel
from test_20261117_manual_mark_submitted import NOW, PHONE, ctx  # noqa: F401
from test_20261119_manual_repush_batches import add_member, make_periodic_form


@pytest.mark.parametrize("kind", ["text", "image"])
def test_quantum_http500_never_disables_target_and_preserves_media_fallback(monkeypatch, kind):
    def respond(_request):
        return httpx.Response(500, json={"error": "INTERNAL_SERVER_ERROR"})

    cfg = SimpleNamespace(channel_configured=True, api_base="http://fixture", app_id="fixture")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        channel = ZdxlzChannel(cfg, client)
        monkeypatch.setattr(channel, "get_access_token", lambda **_: "fixture")
        result = (channel.send_text("test-recipient", "测试", "same-key") if kind == "text" else
                  channel._send_media_message("test-recipient", kind, {}, "same-key", "user", "测试"))

    assert result.status_code == 500 and not result.need_activate
    assert result.retryable is (kind == "text")
    assert result.error.startswith("HTTP_500:")


def test_manual_batch_retries_only_undelivered_http500_with_same_payload(ctx, monkeypatch):
    store, scheduler, notifier, _, owner, _, base, _ = ctx
    role = base["role_ids"][0]
    phones = {}
    targets = ("recovers", "persistent", "bad-request", "later-delivered", "cancelled", "other-batch-delivered")
    for suffix, target in enumerate(targets, 2):
        phone = f"1390000950{suffix}"
        add_member(store, role, phone, "测试成员", base["owner_id"], ext=target)
        phones[target] = phone
    template = make_periodic_form(owner, role)
    timers = []

    class FakeTimer:
        def __init__(self, delay, callback, args):
            self.delay, self.callback, self.args = delay, callback, args

        def start(self):
            timers.append(self)

        def fire(self):
            self.callback(*self.args)

    monkeypatch.setattr("app.scheduler.Timer", FakeTimer, raising=False)
    calls = {}

    def send(receive_id, text, idem_key, *, receive_type):
        attempts = calls.setdefault(receive_id, [])
        attempts.append((text, idem_key, receive_type))
        if receive_id == "bad-request":
            return SendResult(False, "failed", 400, error="BAD_REQUEST")
        if receive_id != "test_recipient" and (receive_id != "recovers" or len(attempts) == 1):
            return SendResult(False, "failed", 500, retryable=True, error="HTTP_500: fixture")
        return SendResult(True, "sent", 200)

    monkeypatch.setattr(notifier, "send_text", send)
    prep = scheduler.push_now_prepare(template)
    scheduler.push_now_deliver(template, prep)
    assert [timer.delay for timer in timers] == [30]
    instances = {row["phone"]: row for row in store.list_instances_for_period(template, prep["period_key"])}
    assert store.get_delivery_target(phones["recovers"]) is not None
    store.conn.execute("UPDATE task_instance SET first_sent_at=? WHERE id=?",
                       (store.now_str(), instances[phones["later-delivered"]]["id"]))
    store.conn.execute("UPDATE task_instance SET status='cancelled' WHERE id=?",
                       (instances[phones["cancelled"]]["id"],))
    another_batch = store.ensure_instance(
        template, phones["other-batch-delivered"], "测试成员", None,
        prep["period_key"] + "#20261117093000", prep["deadline_at"],
    )
    store.conn.execute("UPDATE task_instance SET first_sent_at=? WHERE id=?", (store.now_str(), another_batch["id"]))
    first = timers[0]
    first.fire()
    first.fire()  # 同一轮重入必须命中数据库占位。
    assert [timer.delay for timer in timers] == [30, 120]
    timers[1].fire()
    for _ in range(3):
        scheduler.push_now_deliver(template, prep)

    assert {target: len(attempts) for target, attempts in calls.items()} == {
        "test_recipient": 1, "recovers": 2, "persistent": 3, "bad-request": 1, "later-delivered": 1,
        "cancelled": 1, "other-batch-delivered": 1,
    }
    assert len(set(calls["recovers"])) == len(set(calls["persistent"])) == 1
    assert [timer.delay for timer in timers] == [30, 120]
    assert store.get_instance(instances[phones["recovers"]]["id"])["first_sent_at"] is not None
    assert store.get_instance(instances[phones["persistent"]]["id"])["first_sent_at"] is None
    for target, results in (("recovers", ["failed", "sent"]), ("persistent", ["failed", "failed", "failed"])):
        attempts = store.list_reminder_attempts(calls[target][0][1])
        assert [(row["retry"], row["result"]) for row in attempts] == list(enumerate(results))


@pytest.mark.parametrize("kind", ["form", "notice"])
@pytest.mark.parametrize("recovers", [False, True], ids=["retry-limit", "recovers"])
def test_scheduled_http500_respects_backoff_and_keeps_binding(ctx, monkeypatch, kind, recovers):
    store, scheduler, notifier, _, _, _, base, _ = ctx
    start = NOW
    template_id = base["template_id"]
    if kind == "notice":
        start = NOW.replace(hour=9)
        template = store.create_template({
            "name": "定时通知测试", "kind": "notice", "period": "day", "role_ids": base["role_ids"],
            "text_tpl": "测试通知", "notice_times": ["09:00"],
        }, owner_id=base["owner_id"])
        template_id = template["template_id"]

    keys = []

    def send(_receive_id, _text, idem_key, *, receive_type):
        keys.append(idem_key)
        if recovers and len(keys) == 2:
            return SendResult(True, "sent", 200)
        return SendResult(False, "failed", 500, retryable=True, error="HTTP_500: fixture")

    monkeypatch.setattr(notifier, "send_text", send)
    now = start
    monkeypatch.setattr(scheduler, "_now_fn", lambda: now)
    expected = {0: 1, 29: 1, 30: 2, 149: 2, 150: 2 if recovers else 3}
    expected.update({offset: expected[150] for offset in (450, 480, 510)})
    for offset, count in expected.items():
        now = start + timedelta(seconds=offset)
        scheduler.run_once(now)
        assert len(keys) == count, f"offset={offset}"
        assert store.get_delivery_target(PHONE)["usable"] == 1

    assert len(set(keys)) == 1
    attempts = store.list_reminder_attempts(keys[0])
    assert {row["template_id"] for row in attempts} == {template_id}
    assert [(row["retry"], row["result"]) for row in attempts] == (
        [(0, "failed"), (1, "sent")] if recovers else [(0, "failed"), (1, "failed"), (2, "failed")]
    )
    assert scheduler._resolve_retry_slot(keys[0], now) is None


@pytest.mark.parametrize("errors", [
    ("NO_SESSION_500: legacy",),
    ("HTTP_500: first failure", "NETWORK_ERROR: transient", "NETWORK_ERROR: transient"),
])
def test_scheduled_retry_respects_historical_http500_classification(ctx, errors):
    store, scheduler, _, _, _, _, base, instance = ctx
    stamp = NOW.strftime("%Y-%m-%d %H:%M:%S")
    for retry, error in enumerate(errors):
        store.record_reminder_log(
            template_id=base["template_id"], instance_id=instance["id"], phone=PHONE, kind="remind",
            planned_at=stamp, attempted_at=stamp, sent_at=None, result="failed",
            error=error, retry=retry, idem_key="historical-scheduled-failure",
        )
    assert scheduler._resolve_retry_slot("historical-scheduled-failure", NOW + timedelta(minutes=10)) is None
