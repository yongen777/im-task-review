from collections import Counter
from datetime import timedelta
from threading import Barrier

from app.channels.zdxlz import SendResult
from test_20261116_stats_panel import PK_DAY, _mk_form_tpl, _seed_main
from test_20261117_manual_mark_submitted import NOW, ctx
from test_20261119_notice_media import NativeNoticeTester, fixture_video, make_template, upload
from test_20261124_variable_notice import SECOND, add_second, payload, preflight


def test_super_admin_stats_scope_and_adhoc_flow():
    context = _seed_main("global")
    try:
        admin, owner, other = (context[key] for key in ("admin", "sa1", "sa2"))
        own_task = context["tpl_id"]
        adhoc = _mk_form_tpl(owner, context["rid"], "自主上报", is_adhoc=True)
        role = other.post("/api/admin/roles", json={"name": "第二组"}).json()["role_id"]
        receipt = make_template(other, {"role_ids": [role]}, [], False, text="通知正文", receipt=True)
        base = "/api/admin/stats-panel/"

        def tasks(reader, **params):
            response = reader.get(base + "tasks", params=params)
            assert response.status_code == 200, response.text
            return {row["template_id"]: row for row in response.json()["items"]}

        catalog = tasks(admin)
        assert set(catalog) == {own_task, adhoc, receipt}
        assert catalog[adhoc]["is_adhoc"] and catalog[receipt]["is_receipt"]
        assert set(tasks(admin, owner_id=context["aid1"])) == {own_task, adhoc}
        assert set(tasks(admin, owner_id=context["aid2"])) == {receipt}
        assert not tasks(admin, owner_id=0)
        assert set(tasks(other, owner_id=context["aid1"])) == {receipt}
        for endpoint in ("overview", "instances", "submissions-day", "export", "batches"):
            template = adhoc if endpoint == "submissions-day" else own_task
            params = {"template_id": template, "period_key": PK_DAY, "date": PK_DAY}
            result = admin.get(base + endpoint, params=params)
            assert result.status_code == 200, result.text
            assert other.get(base + endpoint, params=params).status_code == 403
        assert admin.get(base + "overview", params={"template_id": "missing", "period_key": PK_DAY}).status_code == 404
    finally:
        context["store"].close()


def test_super_admin_catalog_includes_variable_notice_without_receipt(ctx):
    _, _, _, admin, owner, _, _, _ = ctx
    add_second(ctx)
    check = preflight(owner)
    assert check.status_code == 200, check.text
    response = owner.post("/api/admin/templates", json=payload(check.json()["config"], mode="none"))
    assert response.status_code == 200, response.text
    template_id = response.json()["template_id"]
    base = "/api/admin/stats-panel/"
    catalog = admin.get(base + "tasks", params={"platform": "zdxlz"})
    assert catalog.status_code == 200, catalog.text
    assert template_id in {row["template_id"] for row in catalog.json()["items"]}
    response = owner.post(f"/api/admin/templates/{template_id}/push-now")
    assert response.status_code == 200, response.text
    params = {"template_id": template_id, "period_key": "once", "date": NOW.date().isoformat()}
    overview = admin.get(base + "overview", params=params)
    assert overview.status_code == 200, overview.text
    assert overview.json()["kpis"]["delivered"] == 2
    for endpoint in ("instances", "submissions-day", "export", "batches"):
        result = admin.get(base + endpoint, params=params)
        assert result.status_code == 200, result.text


def test_media_workers_share_preparation_and_fallback_once_across_three_ticks(ctx):
    store, scheduler, _, _, owner, _, template, member = ctx
    store.update_template(template["template_id"], {"enabled": False})
    add_second(ctx)
    asset = upload(owner, "video", "测试视频.mp4", fixture_video(), "video/mp4")
    template_id = make_template(owner, template, [asset], False, text="通知正文", receipt=True)
    both_workers = Barrier(2, timeout=3)
    prepared = []
    native = []

    class ConcurrentNotifier(NativeNoticeTester):
        def prepare_notice_attachment(self, source, attachment):
            fields = {"source": source}
            prepared.append(fields)
            return fields

        def send_prepared_notice(self, receive_id, kind, fields, idem, receive_type):
            native.append((receive_id, fields))
            both_workers.wait()
            if receive_id == "second-union":
                return SendResult(False, "failed", retryable=False, error="TEST_REJECTED")
            return SendResult(True, "sent", 200)

    notifier = ConcurrentNotifier()
    scheduler.notifiers = {"zdxlz": notifier}
    for tick in range(3):
        scheduler.run_once(NOW + timedelta(seconds=tick * 30))

    assert len(prepared) == 1
    assert len(native) == 2 and all(fields is prepared[0] for _, fields in native)
    links = [message for message in notifier.sent_messages if "/h5/notice-media?token=" in message.text]
    assert len(links) == 1 and links[0].receive_id == "second-union"
    prompts = [message.receive_id for message in notifier.sent_messages if "直接回复「好的」" in message.text]
    assert len(prompts) == 2 and "second-union" in prompts
    logs = store.list_reminder_logs(template_id=template_id)
    assert Counter(row["phone"] for row in logs if row["kind"] in ("notice_video", "notice_vid_link")
                   and row["result"] == "sent") == {member["phone"]: 1, SECOND: 1}
