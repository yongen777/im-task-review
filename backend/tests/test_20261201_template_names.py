from concurrent.futures import ThreadPoolExecutor

from test_20261117_manual_mark_submitted import ctx


def test_template_names_are_unique_per_owner(ctx):
    store, _, _, _, owner, sub, original, _ = ctx
    payload = {"name": "每日报数 ABC", "kind": "form", "period": "day",
               "role_ids": original["role_ids"], "is_manual": True, "text_tpl": "请提交"}
    created = owner.post("/api/admin/templates", json=payload)
    assert created.status_code == 200, created.text
    template_id = created.json()["template_id"]

    duplicate = owner.post("/api/admin/templates", json={**payload, "name": " 每日报数 abc "})
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "TEMPLATE_NAME_CONFLICT"

    update_path = f"/api/admin/templates/{original['template_id']}"
    rename = owner.put(update_path, json={"name": payload["name"]})
    assert rename.status_code == 409, rename.text
    assert rename.json()["code"] == "TEMPLATE_NAME_CONFLICT"

    # 模拟升级前留下的同名模板，验证该模板仍能编辑其他设置或改名。
    store.conn.execute("UPDATE task_template SET name=? WHERE template_id=?",
                       (payload["name"], original["template_id"]))
    edit = owner.put(update_path, json={"name": payload["name"], "allow_note": False})
    assert edit.status_code == 200, edit.text
    assert not edit.json()["template"]["allow_note"]
    renamed = owner.put(update_path, json={"name": "代交任务（归档）"})
    assert renamed.status_code == 200, renamed.text

    other_id, other = sub("other_template_owner")
    other_role = store.create_role("独立名册", owner_id=other_id)["role_id"]
    same_name = other.post("/api/admin/templates", json={**payload, "role_ids": [other_role]})
    assert same_name.status_code == 200, same_name.text
    assert owner.delete(f"/api/admin/templates/{template_id}").status_code == 200
    recreated = owner.post("/api/admin/templates", json=payload)
    assert recreated.status_code == 200, recreated.text


def test_concurrent_template_creates_reject_duplicate_name(ctx):
    _, _, _, _, owner, _, original, _ = ctx
    payload = {"name": "并发创建同名任务", "kind": "form", "period": "day",
               "role_ids": original["role_ids"], "is_manual": True, "text_tpl": "请提交"}

    def create(index):
        return owner.post("/api/admin/templates", json={**payload, "request_id": f"{index:032x}"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = sorted(pool.map(create, range(2)), key=lambda response: response.status_code)
    assert [response.status_code for response in responses] == [200, 409], [r.text for r in responses]
    assert responses[1].json()["code"] == "TEMPLATE_NAME_CONFLICT"


def test_statistics_task_catalog_includes_entries_past_first_page(ctx):
    store, _, _, _, owner, _, original, _ = ctx
    store.conn.executemany(
        "INSERT INTO task_template(template_id, name, kind, role_ids, text_tpl, period, "
        "created_by, created_at, updated_at, owner_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(f"t_catalog_{i:03d}", f"新增通知 {i}", "notice", "[]", "通知", "day", "test",
          "2026-11-19 08:00:00", "2026-11-19 08:00:00", original["owner_id"]) for i in range(200)],
    )
    catalog = owner.get("/api/admin/stats-panel/tasks?platform=zdxlz")
    assert catalog.status_code == 200, catalog.text
    assert [task["template_id"] for task in catalog.json()["items"]] == [original["template_id"]]
