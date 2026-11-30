"""实例列表、状态统计和 CSV 共用归属周期筛选。"""

import csv
import io

import pytest

from test_20261117_manual_mark_submitted import PHONE, ctx  # noqa: F401


@pytest.mark.parametrize(
    "period, cycle, first_day, last_day, outside_day, outside_cycle",
    [
        ("week", "2026-W01", "2025-12-29", "2026-01-04", "2026-01-05", "2026-W02"),
        ("month", "2026-11", "2026-11-01", "2026-11-30", "2026-12-01", "2026-12"),
    ],
)
def test_period_filter_preserves_batches_and_legacy_keys(ctx, period, cycle, first_day, last_day, outside_day, outside_cycle):
    store, _, _, _, owner, sub, base, _ = ctx
    other_owner, other = sub("other_cycle_owner")
    role = base["role_ids"][0]
    other_role = store.create_role("另一管理员组", owner_id=other_owner)["role_id"]

    def create(role_id, owner_id):
        return store.create_template({
            "name": "周期任务", "kind": "form", "period": period, "role_ids": [role_id],
            "remind_at": "08:30", "deadline": "18:00", "text_tpl": "请提交",
        }, owner_id=owner_id)["template_id"]

    template = create(role, base["owner_id"])
    foreign_template = create(other_role, other_owner)

    def add(key, template_id=template, status="pending"):
        item = store.ensure_instance(template_id, PHONE, "测试成员", None, key, "2026-12-31 18:00:00")
        store.conn.execute("UPDATE task_instance SET status=?, created_at=? WHERE id=?",
                           (status, outside_day + " 08:30:00", item["id"]))
        return item["id"]

    matching_keys = [cycle, cycle + "#20261130163000", first_day, last_day + "#20261130170000"]
    expected = {add(key) for key in matching_keys}
    add(outside_day)
    add(outside_cycle)
    add(first_day + "#20261130180000", status="cancelled")
    add(cycle, foreign_template)

    query = {"template_id": template, "period_key": cycle, "role_id": role, "kind": "upload",
             "q": PHONE, "status": "push_pending", "owner_id": str(other_owner)}
    results = owner.get("/api/admin/instances", params=query)
    assert results.status_code == 200, results.text
    assert {row["id"] for row in results.json()["items"]} == expected
    counts = owner.get("/api/admin/stats", params=query)
    assert counts.status_code == 200, counts.text
    assert counts.json()["stats"]["refined"]["push_pending"] == len(expected)
    exported = owner.get("/api/admin/instances/export", params=query)
    assert exported.status_code == 200, exported.text
    rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert {int(row["实例ID"]) for row in rows} == expected

    batch = owner.get("/api/admin/instances", params={"template_id": template, "period_key": matching_keys[1]})
    assert [row["period_key"] for row in batch.json()["items"]] == [matching_keys[1]]
    assert other.get("/api/admin/instances", params=query).json()["total"] == 0
    foreign_export = other.get("/api/admin/instances/export", params=query)
    assert foreign_export.status_code == 200
    assert len(foreign_export.text.splitlines()) == 1


def test_period_export_includes_rows_beyond_list_page_limit(ctx):
    store, _, _, _, owner, _, tpl, _ = ctx
    cycle = "2026-11"
    store.conn.executemany(
        "INSERT INTO task_instance(template_id, phone, name_snap, period_key, status, deadline_at, created_at, owner_id) "
        "VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
        [(tpl["template_id"], f"1390000{index:04d}", "测试成员", cycle,
          "2026-11-30 18:00:00", "2026-11-01 08:30:00", tpl["owner_id"]) for index in range(201)],
    )
    query = {"template_id": tpl["template_id"], "period_key": cycle, "size": 1}
    listing = owner.get("/api/admin/instances", params=query)
    assert listing.json()["total"] == 202  # 包含已有的 11 月历史日键。
    exported = owner.get("/api/admin/instances/export", params=query)
    assert exported.status_code == 200, exported.text
    rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert len(rows) == len({row["实例ID"] for row in rows}) == listing.json()["total"]
