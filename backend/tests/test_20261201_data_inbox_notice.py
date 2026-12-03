import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, Lock, RLock
from time import monotonic
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.data_inbox import create_data_inbox_router
from app.config import format_dt
from app.data_inbox_notice import MAX_MEDIA_BYTES, cleanup_media_batches
from app.notice_media import LIMITS, cleanup_inbox_assets, get_asset, store_asset
from app.scheduler import SendResult
from test_20261117_manual_mark_submitted import NOW, PHONE, ctx
from test_20261127_data_inbox_personal_token import issue


SOURCE = "demo_notice"
SECOND = "13900009402"
UNACTIVATED = "13900009403"


@pytest.mark.parametrize("source_key", [None, SOURCE])
def test_dispatch_queued_locks_fetch_only(monkeypatch, source_key):
    from app import data_inbox_notice

    lock = Lock()
    calls = []
    jobs = [
        {"template_id": "waiting", "planned_at": format_dt(NOW), "status": "media_waiting"},
        {"template_id": "staged", "planned_at": format_dt(NOW), "status": "media_staged"},
    ]

    def fetchall():
        assert lock.locked()
        calls.append("fetch")
        return jobs

    def execute(sql, params):
        assert lock.locked()
        assert params == (() if source_key is None else (SOURCE, 7))
        calls.append("query")
        return SimpleNamespace(fetchall=fetchall)

    def prepare(scheduler, template_id, now, **kwargs):
        assert not lock.locked()
        calls.append(("prepare", template_id))
        return {"template_id": template_id}

    def deliver(scheduler, template_id, prep, now, stats):
        assert not lock.locked()
        assert prep["template_id"] == template_id
        calls.append(("deliver", template_id))

    scheduler = SimpleNamespace(state=SimpleNamespace(lock=lock, conn=SimpleNamespace(execute=execute)))
    monkeypatch.setattr(data_inbox_notice, "prepare_push", prepare)
    monkeypatch.setattr(data_inbox_notice, "_deliver_prepared", deliver)
    data_inbox_notice.dispatch_queued(scheduler, NOW, {}, source_key=source_key, owner_id=7)
    assert calls == ["query", "fetch", ("prepare", "waiting"), ("deliver", "waiting"),
                     ("prepare", "staged"), ("deliver", "staged")]
    assert not lock.locked()


def image_data(format_name):
    stream = BytesIO()
    Image.new("RGB", (16, 12), "blue").save(stream, format_name)
    return stream.getvalue()


class RecordingNotice:
    def __init__(self):
        self.events = {}
        self.lock = Lock()
        self.media_failure = None
        self.before_media = None

    def send_text(self, receive_id, text, idem_key, receive_type):
        with self.lock:
            self.events.setdefault(receive_id, []).append(("text", text, idem_key, receive_type))
        return SendResult(True, "sent")

    def prepare_notice_attachment(self, filename, asset):
        assert Path(filename).read_bytes()
        return {"name": asset["file_name"]}

    def send_prepared_notice(self, receive_id, kind, asset, idem_key, receive_type):
        if self.before_media:
            self.before_media()
        with self.lock:
            self.events.setdefault(receive_id, []).append((kind, asset["name"], idem_key, receive_type))
        if self.media_failure and kind == self.media_failure[0]:
            return self.media_failure[1]
        return SendResult(True, "sent")


@pytest.fixture
def notice_client(ctx, monkeypatch):
    state, scheduler, _, _, _, _, tpl, _ = ctx
    state.update_template(tpl["template_id"], {"enabled": False})
    clock = [NOW - timedelta(minutes=1)]
    monkeypatch.setattr(state, "_now_fn", lambda: clock[0])
    monkeypatch.setattr(scheduler, "_now_fn", lambda: clock[0])
    recorder = RecordingNotice()
    scheduler.notifiers = {"zdxlz": recorder}
    root = state.data_dir / "notice-inbox"
    monkeypatch.setenv("IMT_DATA_INBOX_DIR", str(root))
    app = FastAPI()
    app.state.scheduler = scheduler
    app.include_router(create_data_inbox_router(state))
    with TestClient(app) as client:
        yield client, recorder, root, clock


def template(admin, roles, key=SOURCE, *, name="媒体通知示例", enabled=True, times=None, hours=24, **settings):
    return admin.post("/api/admin/templates", json={
        "name": name, "kind": "notice", "period": "day", "role_ids": roles, "enabled": enabled,
        "notice_times": times or ["10:00"], "text_tpl": "",
        "spec": {"data_source_key": key, "max_file_age_hours": hours, **settings},
    })


def stage(client, token, *, key=SOURCE, files=None, items=None, collection="items", endpoint="stage-media"):
    if files is None:
        files = [("table.png", image_data("PNG")), ("attachment.pdf", b"%PDF-1.4\n")]
    if items is None:
        items = [{"name": "表格", "caption": "本次导语", "file_field": "part0"},
                 {"name": "附件", "kind": "file", "file_field": "part1"}]
    return client.post(f"/api/data-inbox/{key}/{endpoint}", headers={"Authorization": f"Bearer {token}"},
                       data={"manifest": json.dumps({collection: items}, ensure_ascii=False)},
                       files=[(f"part{index}", item) for index, item in enumerate(files)])


def push(owner, template_id, confirmed=True):
    return owner.post(f"/api/admin/templates/{template_id}/push-now",
                      params={"confirmed": int(confirmed)}, json={})


def details(owner, template_id):
    return owner.get(f"/api/admin/templates/{template_id}").json()


def timed_jobs(state, template_id):
    return state.conn.execute(
        "SELECT * FROM data_inbox_log WHERE template_id=? AND CHAR_LENGTH(planned_at)=19 ORDER BY planned_at",
        (template_id,),
    ).fetchall()


def test_stage_replace_only_updates_latest_and_preserves_old_snapshot(ctx, notice_client, monkeypatch):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, root, clock = notice_client
    saved = template(owner, existing["role_ids"])
    assert saved.status_code == 200, saved.text
    template_id = saved.json()["template_id"]
    assert saved.json()["template"]["notice_times"] == ["10:00"]
    token = issue(owner)
    first = stage(client, token)
    assert first.status_code == 201, first.text
    first = first.json()
    assert first["stored"] and first["media_count"] == 2 and first["media_types"] == {"image": 1, "file": 1}
    assert first["items"][0]["caption_summary"] == "本次导语" and len(first["sha256"]) == 64
    old_path = details(owner, template_id)["data_inbox_media"]["items"][1]["preview_url"]
    assert owner.get(old_path).content == b"%PDF-1.4\n"

    clock[0] += timedelta(seconds=10)
    original_write = Path.write_bytes

    def fail_pdf(path, contents):
        if path.suffix == ".pdf":
            raise OSError("test storage failure")
        return original_write(path, contents)

    with monkeypatch.context() as probe:
        probe.setattr(Path, "write_bytes", fail_pdf)
        assert stage(client, token).status_code == 503
    assert details(owner, template_id)["data_inbox_media"]["batch_id"] == first["batch_id"]
    assert len(list(root.rglob("*.png"))) == 1

    replacement = stage(client, token, files=[("table.png", image_data("PNG")), ("new.pdf", b"%PDF-1.7\n")],
                        collection="images", endpoint="push-notice")
    assert replacement.status_code == 201 and replacement.json()["batch_id"] != first["batch_id"]
    latest = details(owner, template_id)["data_inbox_media"]
    assert latest["batch_id"] == replacement.json()["batch_id"] and latest["stored_at"] != first["stored_at"]
    assert latest["sha256"] != first["sha256"]
    assert owner.get(latest["items"][1]["preview_url"]).content == b"%PDF-1.7\n"
    assert owner.get(old_path).content == b"%PDF-1.4\n"
    assert scheduler.run_once()["sent"] == 0
    assert not recorder.events and not state.list_reminder_logs(template_id=template_id)
    assert not state.conn.execute("SELECT 1 FROM task_instance WHERE template_id=?", (template_id,)).fetchone()


def test_scheduled_sends_latest_to_roles_once_per_hash(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    owner_id, roles = existing["owner_id"], existing["role_ids"]
    role2 = state.create_role("第二角色", owner_id=owner_id)["role_id"]
    for role, phone in ((roles[0], SECOND), (roles[0], UNACTIVATED), (role2, PHONE)):
        state.add_role_member(role, phone, "测试成员", owner_id=owner_id)
    state.upsert_delivery_target(SECOND, "another_recipient", external_type="union_id",
                                 activated_at="2026-11-16 08:00:00")
    template_id = template(owner, [*roles, role2], times=["10:00", "10:01", "10:02"]).json()["template_id"]
    token = issue(owner)
    first = stage(client, token).json()
    assert scheduler.run_once()["sent"] == 0
    clock[0] = NOW
    assert scheduler.run_once()["sent"] == 6
    clock[0] += timedelta(seconds=30)
    assert scheduler.run_once()["sent"] == 0
    clock[0] += timedelta(seconds=30)
    repeated = stage(client, token).json()
    assert repeated["batch_id"] != first["batch_id"] and repeated["sha256"] == first["sha256"]
    assert scheduler.run_once()["sent"] == 0
    assert set(recorder.events) == {"test_recipient", "another_recipient"}
    for receiver, id_kind in (("test_recipient", "user"), ("another_recipient", "union_id")):
        assert [event[:2] for event in recorder.events[receiver]] == [
            ("text", "本次导语"), ("image", "表格.png"), ("file", "附件.pdf"),
        ]
        assert all(event[3] == id_kind for event in recorder.events[receiver])
    logs = timed_jobs(state, template_id)
    assert [job["status"] for job in logs] == ["success", "media_waiting"]
    assert "已发送" in logs[1]["error_msg"]
    clock[0] += timedelta(minutes=1)
    new = stage(client, token, files=[("table.png", image_data("PNG")), ("new.pdf", b"%PDF-1.7\n")]).json()
    assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, template_id)[1]["sha256"] == new["sha256"]
    assert timed_jobs(state, template_id)[2]["status"] == "media_waiting"
    assert len([log for log in state.list_reminder_logs(template_id=template_id) if log["result"] == "sent"]) == 12


def test_manual_push_sends_immediately_and_allows_replay(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"], times=["19:00"]).json()["template_id"]
    empty = push(owner, template_id)
    assert empty.status_code == 409 and "尚未入库" in empty.json()["message"]
    assert not state.list_reminder_logs(template_id=template_id)
    token = issue(owner)
    staged = stage(client, token).json()
    assert not recorder.events and scheduler.run_once()["sent"] == 0
    first = push(owner, template_id, confirmed=False)
    assert first.status_code == 200 and first.json()["queued"]
    assert push(owner, template_id).status_code == 429
    clock[0] += timedelta(seconds=4)
    assert push(owner, template_id, confirmed=False).json()["needs_confirm"]
    second = push(owner, template_id)
    assert second.status_code == 200 and second.json()["queued"]
    events = recorder.events["test_recipient"]
    assert [event[:2] for event in events] == [
        ("text", "本次导语"), ("image", "表格.png"), ("file", "附件.pdf"),
    ] * 2
    assert len({event[2] for event in events}) == 6
    assert first.json()["period_key"] != second.json()["period_key"]
    jobs = state.conn.execute("SELECT * FROM data_inbox_log WHERE template_id=?", (template_id,)).fetchall()
    assert len(jobs) == 2 and all(job["sha256"] == staged["sha256"] and job["status"] == "success" for job in jobs)
    clock[0] = NOW.replace(hour=19)
    assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, template_id)[0]["status"] == "media_waiting"


def test_missing_or_expired_data_enters_waiting(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"], times=["10:00", "11:17"], hours=1).json()["template_id"]
    clock[0] = NOW
    assert scheduler.run_once()["sent"] == 0
    waiting = timed_jobs(state, template_id)[0]
    assert waiting["status"] == "media_waiting" and "尚未入库" in waiting["error_msg"]
    assert waiting["wait_until"] == "2026-11-17 10:15:00"
    clock[0] = NOW + timedelta(minutes=16)
    assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, template_id)[0]["error_msg"] == "超过 15 分钟等待窗口仍未收到新媒体包"
    token = issue(owner)
    assert stage(client, token).status_code == 201
    clock[0] = NOW + timedelta(hours=1, minutes=17)
    result = push(owner, template_id)
    assert result.status_code == 409 and "已超过 1 小时有效期" in result.json()["message"]
    assert scheduler.run_once()["sent"] == 0
    stale = timed_jobs(state, template_id)[1]
    assert stale["status"] == "media_waiting" and "有效期" in stale["error_msg"]
    clock[0] += timedelta(minutes=16)
    assert stage(client, token, files=[("table.png", image_data("PNG")), ("new.pdf", b"%PDF-1.7\n")]).status_code == 201
    logs = timed_jobs(state, template_id)
    assert len(logs) == 2 and all(job["status"] == "skipped" for job in logs)
    assert "等待窗口" in logs[1]["error_msg"]
    assert not recorder.events


@pytest.mark.parametrize("setting", [{"media_wait_minutes": 0}, {"media_wait_minutes": 61},
                                    {"media_wait_minutes": True}, {"auto_push_on_stage": "true"}])
def test_dynamic_media_settings_validation(ctx, setting):
    _, _, _, _, owner, _, existing, _ = ctx
    assert template(owner, existing["role_ids"], **setting).status_code == 400


def test_stage_wakes_waiting_template_within_a_second(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"], media_wait_minutes=3).json()["template_id"]
    token = issue(owner)
    clock[0] = NOW
    assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, template_id)[0]["wait_until"] == "2026-11-17 10:03:00"
    clock[0] += timedelta(minutes=1)
    started, sending = monotonic(), []
    recorder.before_media = lambda: sending.append(monotonic())
    staged = stage(client, token, endpoint="push-notice")
    assert staged.status_code == 201 and sending and sending[0] - started < 1
    assert timed_jobs(state, template_id)[0]["status"] == "success"
    for _ in range(3):
        clock[0] += timedelta(seconds=30)
        assert scheduler.run_once()["sent"] == 0
    assert len(recorder.events["test_recipient"]) == 3


@pytest.mark.parametrize("change", [{"enabled": False}, {"spec": {"data_source_key": "other_source"}}])
def test_template_change_closes_waiting_job(ctx, notice_client, change):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    _, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"]).json()["template_id"]
    clock[0] = NOW
    scheduler.run_once()
    state.update_template(template_id, change)
    closed = timed_jobs(state, template_id)[0]
    assert closed["status"] == "skipped" and "模板" in closed["error_msg"]
    assert not recorder.events


def test_stage_and_tick_claim_same_waiting_hash_once(ctx, notice_client, monkeypatch):
    from app import data_inbox_notice as media

    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"], auto_push_on_stage=True).json()["template_id"]
    token = issue(owner)
    clock[0] = NOW
    scheduler.run_once()
    clock[0] += timedelta(minutes=1)
    published, claim = Event(), Barrier(2, timeout=5)
    original_prepare = media.prepare_push

    def race(*args, **kwargs):
        if kwargs.get("resume_waiting") and format_dt(kwargs["scheduled_at"]) == format_dt(NOW):
            published.set()
            claim.wait()
        return original_prepare(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(media, "prepare_push", race)
        with ThreadPoolExecutor(2) as pool:
            upload = pool.submit(stage, client, token)
            assert published.wait(5)
            tick = pool.submit(scheduler.run_once)
            assert upload.result(10).status_code == 201
            tick.result(10)
    for _ in range(3):
        clock[0] += timedelta(seconds=30)
        assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, template_id)[0]["status"] == "success"
    assert len(recorder.events["test_recipient"]) == 3


def test_tick_recovers_waiting_and_automatic_jobs_without_stage_wake(ctx, notice_client, monkeypatch):
    from app.api import data_inbox

    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    roles = existing["role_ids"]
    waiting_id = template(owner, roles, media_wait_minutes=60).json()["template_id"]
    automatic_id = template(owner, roles, name="入库触发", times=["19:00"],
                            auto_push_on_stage=True).json()["template_id"]
    monkeypatch.setattr(data_inbox, "wake_source", lambda *_: None)
    token = issue(owner)
    clock[0] = NOW + timedelta(minutes=31)
    assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, waiting_id)[0]["status"] == "media_waiting"
    assert stage(client, token).status_code == 201
    assert not recorder.events
    assert details(owner, automatic_id)["data_inbox_latest"]["status"] == "media_staged"
    clock[0] += timedelta(seconds=30)
    assert scheduler.run_once()["sent"] == 6
    assert timed_jobs(state, waiting_id)[0]["status"] == "success"
    assert details(owner, automatic_id)["data_inbox_latest"]["status"] == "success"


def test_fallback_tick_can_deliver_package_received_just_before_cutoff(ctx, notice_client, monkeypatch):
    from app.api import data_inbox

    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, _, _, clock = notice_client
    template_id = template(owner, existing["role_ids"], media_wait_minutes=1).json()["template_id"]
    monkeypatch.setattr(data_inbox, "wake_source", lambda *_: None)
    token = issue(owner)
    clock[0] = NOW
    assert scheduler.run_once()["sent"] == 0
    clock[0] += timedelta(seconds=59)
    assert stage(client, token).status_code == 201
    clock[0] += timedelta(seconds=2)
    assert scheduler.run_once()["sent"] == 3
    assert timed_jobs(state, template_id)[0]["status"] == "success"


def test_auto_stage_sends_only_new_hashes_and_shares_timed_history(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"], auto_push_on_stage=True).json()["template_id"]
    token = issue(owner)
    first = stage(client, token).json()
    assert len(recorder.events["test_recipient"]) == 3
    assert stage(client, token).json()["sha256"] == first["sha256"]
    assert len(recorder.events["test_recipient"]) == 3
    clock[0] = NOW
    assert scheduler.run_once()["sent"] == 0
    assert timed_jobs(state, template_id)[0]["status"] == "media_waiting"
    newer = stage(client, token, files=[("table.png", image_data("PNG")), ("new.pdf", b"%PDF-1.7\n")]).json()
    assert newer["sha256"] != first["sha256"]
    assert timed_jobs(state, template_id)[0]["sha256"] == newer["sha256"]
    assert len(recorder.events["test_recipient"]) == 6
    state.update_template(template_id, {"enabled": False})
    assert stage(client, token, files=[("table.png", image_data("PNG")), ("third.pdf", b"%PDF-1.3\n")]).status_code == 201
    assert len(recorder.events["test_recipient"]) == 6


@pytest.mark.parametrize("failure", ["definite", "unconfirmed", None])
def test_media_order_and_native_fallback(ctx, notice_client, failure):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    template_id = template(owner, existing["role_ids"]).json()["template_id"]
    if failure == "definite":
        recorder.media_failure = ("file", SendResult(False, "failed", error="NATIVE_FILE_REJECTED" * 20))
    elif failure == "unconfirmed":
        recorder.media_failure = ("file", SendResult(False, "pending", retryable=True, error="UNCONFIRMED"))
    assert stage(client, issue(owner)).status_code == 201
    for second in (0, 10, 20):
        clock[0] = NOW.replace(second=second)
        scheduler.run_once()

    events = recorder.events["test_recipient"]
    assert [event[:2] for event in events[:3]] == [
        ("text", "本次导语"), ("image", "表格.png"), ("file", "附件.pdf"),
    ]
    job = timed_jobs(state, template_id)[0]
    if failure == "definite":
        assert len(events) == 4 and "点击下载" in events[3][1]
        response = owner.get(events[3][1].splitlines()[-1])
        assert response.status_code == 200 and response.content == b"%PDF-1.4\n"
        assert response.headers["content-disposition"].startswith("attachment")
        assert job["status"] == "success"
        error = state.conn.execute("SELECT error FROM reminder_log WHERE kind='inbox_media_end'").fetchone()["error"]
        assert error.startswith("MEDIA_LINK_FALLBACK:") and len(error) == 255
    else:
        assert len(events) == 3
        assert job["status"] == ("failed" if failure else "success")


def test_cleanup_preserves_pinned_batch_during_replacement_and_delivery(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, root, clock = notice_client
    template_id = template(owner, existing["role_ids"], hours=240).json()["template_id"]
    token = issue(owner)
    old = stage(client, token).json()
    state.conn.execute("UPDATE data_inbox_media_batch SET stored_at=? WHERE batch_id=?",
                       ((clock[0] - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S"), old["batch_id"]))
    prep = scheduler.push_now_prepare(template_id)
    staged = stage(client, token, files=[("table.png", image_data("PNG")), ("new.pdf", b"%PDF-1.7\n")]).json()
    assert prep["instance_count"] == 1 and cleanup_media_batches(state) == 0
    def verify_active():
        assert cleanup_media_batches(state) == 0

    recorder.before_media = verify_active
    assert scheduler.push_now_deliver(template_id, prep)["pushed_instances"] == 1
    assert scheduler.push_now_deliver(template_id, prep)["sent"] == 0
    assert cleanup_media_batches(state) == 1
    assert not list(root.rglob(old["batch_id"]))
    assert len(list(root.rglob(staged["batch_id"]))) == 1
    assert details(owner, template_id)["data_inbox_media"]["batch_id"] == staged["batch_id"]


def test_cleanup_locks_commits_before_unlink_and_rolls_back_on_commit_error(ctx, monkeypatch):
    state, _, _, _, _, _, existing, _ = ctx
    monkeypatch.setattr(state.db, "lock", RLock())
    saved = store_asset(state, existing["owner_id"], "file", "example.txt",
                        BytesIO(b"demo"), 4, inbox=True)
    asset_id = saved["asset_id"]
    asset = get_asset(state, asset_id)
    path = state.data_dir / "notice_assets" / asset["storage_name"]
    state.conn.execute("UPDATE notice_asset SET created_at='2000-01-01 00:00:00' WHERE asset_id=?", (asset_id,))
    execute, executemany, commit, unlink = state.conn.execute, state.conn.executemany, state.conn.commit, Path.unlink
    events = []
    fail_commit = [True]

    def checked_query(sql, params=()):
        if "FROM notice_asset a WHERE" in sql:
            assert state.lock._is_owned()
            events.append("query")
        return execute(sql, params)

    def checked_delete(sql, params):
        assert state.lock._is_owned()
        events.append("delete")
        return executemany(sql, params)

    def checked_commit():
        assert state.lock._is_owned() and path.exists()
        if fail_commit[0]:
            raise OSError("test commit failure")
        commit()
        events.append("commit")

    def checked_unlink(target, *args, **kwargs):
        if target == path:
            assert not state.lock._is_owned()
            assert not get_asset(state, asset_id)
            events.append("unlink")
        return unlink(target, *args, **kwargs)

    monkeypatch.setattr(state.conn, "execute", checked_query)
    monkeypatch.setattr(state.conn, "executemany", checked_delete)
    monkeypatch.setattr(state.conn, "commit", checked_commit)
    monkeypatch.setattr(Path, "unlink", checked_unlink)
    with ThreadPoolExecutor(1) as worker:
        with pytest.raises(OSError, match="test commit failure"):
            worker.submit(cleanup_inbox_assets, state).result()
        assert path.exists() and get_asset(state, asset_id) and events == ["query", "delete"]
        fail_commit[0] = False
        assert worker.submit(cleanup_inbox_assets, state).result() == 1
    assert events[-4:] == ["query", "delete", "commit", "unlink"] and not path.exists()


def test_owner_isolation_for_stage_preview_and_rebound_key(ctx, notice_client):
    state, _, _, root_admin, owner, sub, existing, _ = ctx
    client, recorder, _, _ = notice_client
    other_id, other = sub("other_notice_owner")
    other_role = state.create_role("另一组", owner_id=other_id)["role_id"]
    template_id = template(owner, existing["role_ids"]).json()["template_id"]
    assert template(other, [other_role]).status_code == 403
    other_tpl = template(other, [other_role], key="other_notice").json()["template_id"]
    owner_token, other_token = issue(owner), issue(other)
    assert stage(client, owner_token, key="other_notice").status_code == 403
    assert stage(client, other_token).status_code == 403
    assert stage(client, issue(root_admin)).status_code == 403
    accepted = stage(client, owner_token).json()
    preview = details(owner, template_id)["data_inbox_media"]["items"][0]["preview_url"]
    assert other.get(preview).status_code == 403
    assert push(other, template_id).status_code == 403
    assert other.get(f"/api/admin/templates/{other_tpl}/data-inbox-media/{accepted['batch_id']}/0").status_code == 404
    state.update_template(template_id, {"spec": {}, "text_tpl": "普通通知"})
    transferred = template(other, [other_role], name="接手模板").json()["template_id"]
    assert details(other, transferred)["data_inbox_media"] is None
    assert other.get(f"/api/admin/templates/{transferred}/data-inbox-media/{accepted['batch_id']}/0").status_code == 404
    source_token = other.post(f"/api/admin/data-inbox/{SOURCE}/token").json()["token"]
    assert stage(client, source_token).status_code == 201
    assert stage(client, owner_token).status_code == 403
    reserved_token = owner.post("/api/admin/data-inbox/reserved_media/token").json()["token"]
    assert stage(client, reserved_token, key="reserved_media").status_code == 201
    assert stage(client, other_token, key="reserved_media").status_code == 403
    assert not recorder.events


@pytest.mark.parametrize(("files", "kind", "status"), [
    ([("bad.png", b"not an image")], "image", 400),
    ([("bad.png", b"\x89PNG\r\n\x1a\n")], "image", 400),
    ([("../wrong.png", image_data("PNG"))], "image", 400),
    ([("bad.pdf", b"not PDF")], "file", 400),
    ([("bad.mp4", b"not MP4")], "video", 400),
    ([("huge.png", b"z" * (LIMITS["image"] + 1))], "image", 413),
    ([("huge.txt", b"z" * (MAX_MEDIA_BYTES + 1))], "file", 413),
    ([("huge.txt", b"z" * MAX_MEDIA_BYTES)] * 2, "file", 413),
])
def test_invalid_media_rejected_without_staging(ctx, notice_client, files, kind, status):
    state, _, _, _, owner, _, existing, _ = ctx
    client, recorder, root, _ = notice_client
    assert template(owner, existing["role_ids"]).status_code == 200
    items = [{"name": "附件", "kind": kind, "file_field": f"part{index}"} for index in range(len(files))]
    result = stage(client, issue(owner), files=files, items=items)
    assert result.status_code == status, result.text
    assert not recorder.events and not root.exists()
    assert not state.conn.execute("SELECT 1 FROM data_inbox_media_batch").fetchone()


def test_video_can_be_staged_and_sent_in_order(ctx, notice_client):
    _, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _, clock = notice_client
    assert template(owner, existing["role_ids"]).status_code == 200
    token = issue(owner)
    ftyp = b"\x00\x00\x00\x10ftypmp42\x00\x00\x00\x00"
    boxes = b"\x00\x00\x00\x09moovx\x00\x00\x00\x09mdatx"
    items = [{"name": "演示", "caption": "视频说明", "kind": "video", "file_field": "part0"}]
    assert stage(client, token, files=[("demo.mp4", ftyp)], items=items).status_code == 400
    assert stage(client, token, files=[("demo.mp4", ftyp + boxes)], items=items).status_code == 201
    assert not recorder.events
    clock[0] = NOW
    assert scheduler.run_once()["sent"] == 2
    assert [event[:2] for event in recorder.events["test_recipient"]] == [
        ("text", "视频说明"), ("video", "演示.mp4"),
    ]
