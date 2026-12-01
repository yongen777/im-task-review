import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Lock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.data_inbox import create_data_inbox_router
from app.data_inbox_notice import MAX_IMAGE_BYTES, dispatch_notice
from app.scheduler import SendResult
from test_20261117_manual_mark_submitted import PHONE, ctx
from test_20261127_data_inbox_personal_token import issue


SOURCE = "demo_notice"
SECOND = "13900009402"
UNACTIVATED = "13900009403"


def image_data(format_name):
    stream = BytesIO()
    Image.new("RGB", (16, 12), "blue").save(stream, format_name)
    return stream.getvalue()


class RecordingNotice:
    def __init__(self):
        self.events = {}
        self.prepared = []
        self.lock = Lock()
        self.fail_image_for = None

    def send_text(self, receive_id, text, idem_key, receive_type):
        with self.lock:
            self.events.setdefault(receive_id, []).append(("text", text, idem_key, receive_type))
        return SendResult(True, "sent")

    def prepare_notice_attachment(self, filename, asset):
        assert Path(filename).read_bytes()
        self.prepared.append(asset["file_name"])
        return {"name": asset["file_name"]}

    def send_prepared_notice(self, receive_id, kind, asset, idem_key, receive_type):
        assert kind == "image"
        with self.lock:
            self.events.setdefault(receive_id, []).append(("image", asset["name"], idem_key, receive_type))
        if receive_id == self.fail_image_for:
            return SendResult(False, "failed", error="test_failure")
        return SendResult(True, "sent")


@pytest.fixture
def notice_client(ctx, monkeypatch):
    state, scheduler, _, _, _, _, tpl, _ = ctx
    state.update_template(tpl["template_id"], {"enabled": False})
    recorder = RecordingNotice()
    scheduler.notifiers = {"zdxlz": recorder}
    root = state.data_dir / "notice-inbox"
    monkeypatch.setenv("IMT_DATA_INBOX_DIR", str(root))
    app = FastAPI()
    app.state.scheduler = scheduler
    app.include_router(create_data_inbox_router(state))
    with TestClient(app) as client:
        yield client, recorder, root


def template(admin, roles, key=SOURCE, *, name="图文示例", enabled=True):
    response = admin.post("/api/admin/templates", json={
        "name": name, "kind": "notice", "period": "day", "role_ids": roles, "enabled": enabled,
        "notice_times": [], "text_tpl": "", "spec": {"data_source_key": key},
    })
    return response


def push(client, token, *, key=SOURCE, images=None, groups=None):
    images = images or [("chart.png", image_data("PNG")), ("chart.jpg", image_data("JPEG"))]
    if groups is None:
        groups = [{"name": f"图表{index}", "caption": f"导语{index}", "file_field": f"part{index}"}
                  for index in range(len(images))]
    return client.post(f"/api/data-inbox/{key}/push-notice", headers={"Authorization": f"Bearer {token}"},
                       data={"manifest": json.dumps({"images": groups}, ensure_ascii=False)},
                       files=[(f"part{index}", image) for index, image in enumerate(images)])


def test_notice_personal_token_order_debounce_and_log(ctx, notice_client):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, root = notice_client
    roles = existing["role_ids"]
    for phone in (SECOND, UNACTIVATED):
        state.add_role_member(roles[0], phone, "测试成员", owner_id=existing["owner_id"])
    state.upsert_delivery_target(SECOND, "another_recipient", external_type="union_id",
                                 activated_at="2026-11-16 08:00:00")
    saved = template(owner, roles)
    assert saved.status_code == 200, saved.text
    template_id = saved.json()["template_id"]
    assert saved.json()["template"]["role_ids"] == roles
    assert template(owner, roles, name="同源重叠角色").status_code == 200
    assert template(owner, roles, name="已停用图文", enabled=False).status_code == 200
    token = issue(owner)

    with ThreadPoolExecutor(2) as pool:
        first, second = list(pool.map(lambda _: push(client, token), range(2)))
    assert first.status_code == second.status_code == 202, (first.text, second.text)
    receipts = [response.json() for response in (first, second)]
    assert [receipt["duplicate"] for receipt in receipts].count(False) == 1
    assert all(receipt["queued"] == 2 and receipt["templates"] == 2 for receipt in receipts)
    assert receipts[0]["log_id"] == receipts[1]["log_id"]
    assert not recorder.events
    assert scheduler.run_once()["sent"] == 0

    assert dispatch_notice(scheduler)
    assert not dispatch_notice(scheduler)
    assert not dispatch_notice(scheduler)
    assert set(recorder.events) == {"test_recipient", "another_recipient"}
    for recipient, receive_type in (("test_recipient", "user"), ("another_recipient", "union_id")):
        events = recorder.events[recipient]
        assert [(kind, body) for kind, body, _, _ in events] == [
            ("text", "导语0"), ("image", "图表0.png"), ("text", "导语1"), ("image", "图表1.jpg"),
        ]
        assert len({event[2] for event in events}) == 4
        assert all(event[3] == receive_type for event in events)
    assert recorder.prepared == ["图表0.png", "图表1.jpg"]
    replay = push(client, token)
    assert replay.status_code == 200 and replay.json()["delivered"] == 2 and replay.json()["duplicate"]
    assert sum(map(len, recorder.events.values())) == 8
    assert not list(root.rglob("*.png"))

    jobs = state.conn.execute("SELECT * FROM data_inbox_log WHERE source_key=? ORDER BY template_id", (SOURCE,)).fetchall()
    assert len(jobs) == 2 and sorted(job["row_count"] for job in jobs) == [0, 2]
    for job in jobs:
        assert job["file_name"] == f"notice-{receipts[0]['log_id']}.json" and len(job["sha256"]) == 64
        assert job["status"] == "success"
        instances = state.list_instances_for_period(job["template_id"], job["batch_key"])
        assert len(instances) == job["row_count"]
        assert all(inst["status"] == "sent" and inst["first_sent_at"] and not inst["receipt_mode"] for inst in instances)
        assert {inst["phone"] for inst in instances}.issubset({PHONE, SECOND})
    logs = state.conn.execute("SELECT * FROM reminder_log WHERE kind IN ('notice','notice_img','inbox_image_end')").fetchall()
    assert len(logs) == 8 and all(log["result"] == "sent" and log["sent_at"] for log in logs)
    latest = owner.get(f"/api/admin/templates/{template_id}").json()["data_inbox_latest"]
    assert latest["status"] == "success"


def test_source_tokens_owner_isolation_and_disabled_template(ctx, notice_client):
    state, _, _, root_admin, owner, sub, existing, _ = ctx
    client, recorder, _ = notice_client
    other_id, other = sub("other_notice_owner")
    other_role = state.create_role("另一组", owner_id=other_id)["role_id"]
    assert template(owner, existing["role_ids"]).status_code == 200
    denied = template(other, [other_role])
    assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN_OWNER"
    assert template(other, [other_role], key="foreign_notice", enabled=False).status_code == 200
    for key, token in ((SOURCE, issue(other)), ("foreign_notice", issue(owner)), (SOURCE, issue(root_admin))):
        assert push(client, token, key=key).status_code == 403
    assert push(client, issue(other), key="foreign_notice").status_code == 409
    assert not recorder.events
    source_token = owner.post(f"/api/admin/data-inbox/{SOURCE}/token").json()["token"]
    assert other.post("/api/admin/data-inbox/foreign_notice/token").status_code == 200
    assert push(client, source_token).status_code == 202
    assert push(client, source_token, key="foreign_notice").status_code == 403


@pytest.mark.parametrize(("files", "expected"), [
    ([("bad.png", b"not an image")], 400),
    ([("bad.png", b"\x89PNG\r\n\x1a\n")], 400),
    ([("../wrong.png", image_data("PNG"))], 400),
    ([("huge.png", b"z" * (MAX_IMAGE_BYTES + 1))], 413),
    ([("huge.png", b"z" * MAX_IMAGE_BYTES)] * 2, 413),
])
def test_rejects_invalid_images_paths_and_limits(ctx, notice_client, files, expected):
    state, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, root = notice_client
    assert template(owner, existing["role_ids"]).status_code == 200
    response = push(client, issue(owner), images=files)
    assert response.status_code == expected, response.text
    assert not dispatch_notice(scheduler) and not recorder.events
    assert not root.exists()
    assert not state.conn.execute("SELECT 1 FROM data_inbox_log WHERE source_key=?", (SOURCE,)).fetchone()


def test_failed_image_stops_later_parts_without_replaying(ctx, notice_client):
    _, scheduler, _, _, owner, _, existing, _ = ctx
    client, recorder, _ = notice_client
    assert template(owner, existing["role_ids"]).status_code == 200
    token = issue(owner)
    recorder.fail_image_for = "test_recipient"
    accepted = push(client, token, images=[("demo.webp", image_data("WEBP")), ("demo.png", image_data("PNG"))])
    assert accepted.status_code == 202
    for _ in range(3):
        dispatch_notice(scheduler)
    assert [event[:2] for event in recorder.events["test_recipient"]] == [("text", "导语0"), ("image", "图表0.webp")]
    replay = push(client, token, images=[("demo.webp", image_data("WEBP")), ("demo.png", image_data("PNG"))])
    assert replay.status_code == 200 and replay.json()["failed"] == 1 and replay.json()["duplicate"]


def test_rebinding_source_never_reuses_previous_owners_log(ctx, notice_client):
    state, scheduler, _, _, owner, sub, existing, _ = ctx
    client, recorder, _ = notice_client
    saved = template(owner, existing["role_ids"]).json()["template_id"]
    original = push(client, issue(owner))
    assert original.status_code == 202
    assert dispatch_notice(scheduler)
    state.update_template(saved, {"text_tpl": "常规通知", "notice_times": ["09:00"], "spec": {}})

    other_id, other = sub("rebound_notice_owner")
    new_role = state.create_role("新接收组", owner_id=other_id)["role_id"]
    state.add_role_member(new_role, SECOND, "测试成员", owner_id=other_id)
    state.upsert_delivery_target(SECOND, "new_recipient", activated_at="2026-11-16 08:00:00")
    assert template(other, [new_role]).status_code == 200
    new = push(client, issue(other))
    assert new.status_code == 202 and new.json()["queued"] == 1
    assert not new.json()["duplicate"] and new.json()["log_id"] != original.json()["log_id"]
    assert dispatch_notice(scheduler)
    assert set(recorder.events) == {"test_recipient", "new_recipient"}
