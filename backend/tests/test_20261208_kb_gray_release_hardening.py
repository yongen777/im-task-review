from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Config, KnowledgeBotConfig
from app.kb.management import KnowledgeManagement
from app.kb.pipeline import CachedAnswer
from app.kb.sag import SagClient
from app.kb.storage import KnowledgeBotStore
from app.main import create_apps
from app.state import StateStore

ADMIN = "/api/admin/channel-config/kb"
LOGIN = "SAG 固定联调账号"


@pytest.fixture
def config(tmp_path):
    return Config(
        public_port=9020,
        admin_port=9013,
        public_base_url="http://localhost:9020",
        data_dir=tmp_path,
        app_id="101",
        app_secret="main-secret",
        verify_token="main-token",
        encrypt_key="m" * 32,
        kb=KnowledgeBotConfig(
            enabled=True,
            api_url="http://sag.test:8000",
            sag_user=LOGIN,
            app_id="202",
            app_secret="kb-secret",
            verify_token="kb-token",
            encrypt_key="k" * 32,
            api_base="http://channel.test",
        ),
    )


@pytest.fixture
def store(tmp_path):
    state = StateStore(data_dir=tmp_path)
    yield state
    state.close()


def _add_member(store: StateStore, role_id: str, phone: str, external_id: str, dept_path: str = "公司/研发部") -> None:
    store.add_role_member(role_id, phone, "测试成员")
    store.conn.execute("UPDATE member SET dept_path = ? WHERE phone = ?", (dept_path, phone))
    store.conn.commit()
    store.upsert_delivery_target(phone, external_id, platform="zdxlz", external_type="user")


def _managed_sag(config: Config, store: StateStore, monkeypatch, respond):
    @contextmanager
    def _ctx():
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api/v1")
            if (request.method, path) == ("POST", "/auth/login"):
                return httpx.Response(200, json={"access_token": "tok"})
            return respond(request)

        transport = httpx.MockTransport(handler)
        real_init = SagClient.__init__

        def init_with_mock(self, api_url, user, *, http=None):
            real_init(self, api_url, user, http=http or httpx.Client(transport=transport))

        monkeypatch.setattr(SagClient, "__init__", init_with_mock)
        captured: list[KnowledgeManagement] = []
        real_lifespan = KnowledgeManagement.lifespan

        @contextmanager
        def capture(self, app):
            captured.append(self)
            yield

        # 避免测试进程中后台 4s 轮询干扰显式 reconcile() 断言
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def capture_async(self, app):
            captured.append(self)
            yield

        monkeypatch.setattr(KnowledgeManagement, "lifespan", capture_async)
        password = "Test-Password-2026"
        super_session = store.create_admin_session(store.upsert_admin_user("admin", password))
        sub_session = store.create_admin_session(store.upsert_admin_user("kb-sub", password))
        _, admin, _, channel = create_apps(config, store)
        try:
            with TestClient(admin) as client:
                client.cookies.set("sid", super_session["sid"])
                headers = {"X-CSRF-Token": super_session["csrf"]}
                yield client, headers, captured[0], sub_session
        finally:
            monkeypatch.setattr(KnowledgeManagement, "lifespan", real_lifespan)
            channel.close()

    return _ctx()


def test_default_minimal_scope_denies_unconfigured_and_new_sources(config, store, monkeypatch):
    role = store.create_role("研发角色")
    _add_member(store, role["role_id"], "13800000001", "u-dev", "公司/研发部")
    catalog = {
        "legacy-unconfigured": {
            "id": "legacy-unconfigured", "name": "未配置信源", "description": "",
            "document_count": 1, "status": "ready",
        },
    }

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources"):
            return httpx.Response(200, json=list(catalog.values()))
        if (request.method, path) == ("POST", "/sources"):
            body = json.loads(request.content)
            created = {
                "id": "new-policy", "name": body["name"], "description": body["description"],
                "document_count": 0, "status": "active",
            }
            catalog["new-policy"] = created
            return httpx.Response(201, json=created)
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    repo = KnowledgeBotStore(store)
    repo.init_schema()
    member = repo.member("u-dev", "")
    assert member is not None
    # 1. 未配置授权记录的信源默认返回 allow_only 空名单，且拒绝员工访问
    assert repo.scope("legacy-unconfigured") == {"mode": "allow_only", "departments": [], "roles": [], "members": []}
    assert repo.allowed_sources(member, ["legacy-unconfigured"]) == []

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, _manager, _sub):
        # 2. 新建信源自动落库 allow_only 空名单，任何员工默认不可查
        resp = client.post(
            ADMIN + "/sources",
            headers=headers,
            json={"name": "机密制度", "description": "新制度"},
        )
        assert resp.status_code == 201, resp.text
        assert repo.scope("new-policy") == {"mode": "allow_only", "departments": [], "roles": [], "members": []}
        assert repo.scopes()["new-policy"] == {"mode": "allow_only", "departments": [], "roles": [], "members": []}
        assert repo.allowed_sources(member, ["legacy-unconfigured", "new-policy"]) == []

        overview = client.get(ADMIN)
        assert overview.status_code == 200
        assert overview.json()["scopes"]["new-policy"] == {"mode": "allow_only", "departments": [], "roles": [], "members": []}

        # 3. 显式授权该成员后才允许访问
        grant = client.put(
            ADMIN + "/scope",
            headers=headers,
            json={"source_id": "new-policy", "mode": "allow_only", "department_ids": ["公司/研发部"], "members": []},
        )
        assert grant.status_code == 200, grant.text
        assert repo.allowed_sources(member, ["legacy-unconfigured", "new-policy"]) == ["new-policy"]


def test_plain_upload_ready_triggers_reconcile_cache_invalidation_without_page_polling(config, store, monkeypatch):
    docs: dict[str, dict] = {
        "d0": {
            "id": "d0", "source_id": "s1", "filename": "old.md", "status": "ready",
            "chunk_count": 3, "event_count": 1, "updated_at": "2026-12-08T01:00:00Z",
        },
    }
    doc_list_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal doc_list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            created = {
                "id": "d1", "source_id": "s1", "filename": "new-policy.md", "status": "pending",
                "chunk_count": 0, "event_count": 0, "updated_at": "2026-12-08T01:01:00Z",
            }
            docs["d1"] = created
            return httpx.Response(201, json=created)
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            doc_list_calls += 1
            return httpx.Response(200, json=list(docs.values()))
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, manager, _sub):
        bot = manager.bot
        assert bot is not None
        # 1. 管理员上传普通文档后直接关闭页面（不调用 GET /documents）
        resp = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("new-policy.md", b"# policy\ncontent", "text/markdown"))],
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["results"][0]["document"]["id"] == "d1"

        # 2. 首次 reconcile 时文档仍在解析中，保留监听
        docs["d1"]["status"] = "extracting"
        manager.reconcile()
        assert doc_list_calls == 1

        # 期间员工提问写入精确缓存
        rev_before_ready = bot.kb_revision()
        bot._cache.put(
            "差旅报销标准", ["s1"],
            CachedAnswer(marked_answer="旧答案", references=(), used_sources=("s1",)),
            expected_revision=rev_before_ready,
        )
        assert bot._cache.get("差旅报销标准", ["s1"]) is not None

        # 3. SAG 解析就绪后，后台 reconcile 自动递增 kb_revision 并失效旧缓存
        docs["d1"].update(status="ready", chunk_count=8, updated_at="2026-12-08T01:02:00Z")
        manager.reconcile()
        assert doc_list_calls == 2
        assert bot.kb_revision() > rev_before_ready
        assert bot._cache.get("差旅报销标准", ["s1"]) is None

        # 4. 就绪后自动解除监听，后续 reconcile 不再无谓轮询 SAG
        manager.reconcile()
        assert doc_list_calls == 2


def test_failed_document_reprocess_permissions_state_guard_and_cache_invalidation(config, store, monkeypatch):
    docs: dict[str, dict] = {
        "doc-ready": {
            "id": "doc-ready", "source_id": "s1", "filename": "ok.md", "status": "ready",
            "chunk_count": 4, "event_count": 2, "updated_at": "2026-12-08T01:00:00Z",
        },
        "doc-fail": {
            "id": "doc-fail", "source_id": "s1", "filename": "broken.pdf", "status": "failed",
            "chunk_count": 0, "event_count": 0, "error": "解析超时", "updated_at": "2026-12-08T01:00:30Z",
        },
    }
    reprocess_calls: list[str] = []
    doc_list_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal doc_list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            doc_list_calls += 1
            return httpx.Response(200, json=list(docs.values()))
        if request.method == "GET" and path.startswith("/sources/s1/documents/"):
            doc_id = path.rsplit("/", 1)[-1]
            if doc_id not in docs:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            return httpx.Response(200, json=docs[doc_id])
        if request.method == "POST" and path.endswith("/reprocess"):
            doc_id = path.split("/")[-2]
            reprocess_calls.append(doc_id)
            docs[doc_id].update(status="pending", error=None, updated_at="2026-12-08T01:01:00Z")
            return httpx.Response(200, json={"id": "job-reprocess-1", "status": "queued", "error": None})
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, manager, sub_session):
        bot = manager.bot
        assert bot is not None

        # 1. 无 CSRF 被拒
        assert client.post(ADMIN + "/sources/s1/documents/doc-fail/reprocess").status_code == 403

        # 2. 非超管被拒
        client.cookies.set("sid", sub_session["sid"])
        assert client.post(
            ADMIN + "/sources/s1/documents/doc-fail/reprocess",
            headers={"X-CSRF-Token": sub_session["csrf"]},
        ).status_code == 403

        # 切回超管
        super_session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
        client.cookies.set("sid", super_session["sid"])
        headers = {"X-CSRF-Token": super_session["csrf"]}

        # 3. 非 failed 状态拒绝重试解析
        non_failed = client.post(ADMIN + "/sources/s1/documents/doc-ready/reprocess", headers=headers)
        assert non_failed.status_code == 409
        assert non_failed.json()["code"] == "KB_DOCUMENT_NOT_FAILED"
        assert reprocess_calls == []

        # 4. failed 状态成功提交重试解析并写审计
        ok = client.post(ADMIN + "/sources/s1/documents/doc-fail/reprocess", headers=headers)
        assert ok.status_code == 202, ok.text
        assert ok.json()["job"] == {"id": "job-reprocess-1", "status": "queued", "error": None}
        assert reprocess_calls == ["doc-fail"]
        assert any(
            row["action"] == "kb.document.reprocess" and json.loads(row["detail"])["document_id"] == "doc-fail"
            for row in store.list_audit_logs()
        )

        # 5. 重试解析在同秒/相同 signature 下就绪时，后台 reconcile 仍保证递增 kb_revision 并清理监听
        rev_before = bot.kb_revision()
        bot._cache.put(
            "报销单据", ["s1"],
            CachedAnswer(marked_answer="旧结果", references=(), used_sources=("s1",)),
            expected_revision=rev_before,
        )
        docs["doc-fail"].update(status="ready", chunk_count=6, updated_at="2026-12-08T01:01:00Z")
        manager.reconcile()
        assert bot.kb_revision() > rev_before
        assert bot._cache.get("报销单据", ["s1"]) is None

        # 监听已清除，再次 reconcile 不再请求 SAG
        calls_after_ready = doc_list_calls
        manager.reconcile()
        assert doc_list_calls == calls_after_ready


def test_failed_plain_upload_stops_watching_without_spurious_invalidation(config, store, monkeypatch):
    docs: dict[str, dict] = {}
    doc_list_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal doc_list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            created = {
                "id": "d-err", "source_id": "s1", "filename": "scan.pdf", "status": "pending",
                "chunk_count": 0, "event_count": 0, "updated_at": "2026-12-08T01:00:00Z",
            }
            docs["d-err"] = created
            return httpx.Response(201, json=created)
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            doc_list_calls += 1
            return httpx.Response(200, json=list(docs.values()))
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, manager, _sub):
        bot = manager.bot
        assert bot is not None
        resp = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("scan.pdf", b"%PDF-1.4\n", "application/pdf"))],
        )
        assert resp.status_code == 201
        rev_after_upload = bot.kb_revision()
        docs["d-err"].update(status="failed", error="空文本")
        manager.reconcile()
        assert doc_list_calls == 1
        # 没有文档就绪，不无故刷新版本号，且已停止监听
        assert bot.kb_revision() == rev_after_upload
        manager.reconcile()
        assert doc_list_calls == 1


def test_failed_document_reprocess_handles_restart_confirmation_flow(config, store, monkeypatch):
    docs: dict[str, dict] = {
        "doc-confirm": {
            "id": "doc-confirm", "source_id": "s1", "filename": "legacy.docx", "status": "failed",
            "processing_stage": "failed", "chunk_count": 0, "event_count": 0,
            "error": "旧断点不兼容", "updated_at": "2026-12-08T02:00:00Z",
        },
        "doc-plain-paused": {
            "id": "doc-plain-paused", "source_id": "s1", "filename": "manual-pause.docx", "status": "paused",
            "processing_stage": "paused", "chunk_count": 0, "event_count": 0,
            "updated_at": "2026-12-08T02:00:00Z",
        },
    }
    received_tokens: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            return httpx.Response(200, json=list(docs.values()))
        if request.method == "GET" and path.startswith("/sources/s1/documents/"):
            doc_id = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=docs[doc_id])
        if (request.method, path) == ("POST", "/sources/s1/documents/doc-confirm/reprocess"):
            body = json.loads(request.content) if request.content else {}
            token = body.get("confirmation_token")
            received_tokens.append(token)
            if not token:
                docs["doc-confirm"].update(status="paused", processing_stage="waiting_confirmation")
                return httpx.Response(409, json={
                    "error": {
                        "code": "document_restart_required",
                        "message": "旧断点无法沿用，请确认重新处理文档",
                        "restart_reason": "operation_not_retryable",
                        "confirmation_token": "tok-confirm-123",
                    },
                })
            assert token == "tok-confirm-123"
            docs["doc-confirm"].update(status="pending", processing_stage="queued", error=None)
            return httpx.Response(200, json={"id": "job-confirmed", "status": "queued", "error": None})
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, manager, _sub):
        bot = manager.bot
        assert bot is not None

        # 普通 paused（非 waiting_confirmation）拒绝重试解析
        paused_resp = client.post(ADMIN + "/sources/s1/documents/doc-plain-paused/reprocess", headers=headers)
        assert paused_resp.status_code == 409
        assert paused_resp.json()["code"] == "KB_DOCUMENT_NOT_FAILED"

        # 首次点击返回 409 结构化确认令牌，文档变为 paused / waiting_confirmation
        first = client.post(ADMIN + "/sources/s1/documents/doc-confirm/reprocess", headers=headers)
        assert first.status_code == 409, first.text
        first_body = first.json()
        assert first_body["code"] == "KB_DOCUMENT_RESTART_REQUIRED"
        assert first_body["confirmation_token"] == "tok-confirm-123"
        assert first_body["restart_reason"] == "operation_not_retryable"

        # 携带确认令牌二次提交成功入队并写审计
        second = client.post(
            ADMIN + "/sources/s1/documents/doc-confirm/reprocess",
            headers=headers,
            json={"confirmation_token": "tok-confirm-123"},
        )
        assert second.status_code == 202, second.text
        assert second.json()["job"]["id"] == "job-confirmed"
        assert received_tokens == [None, "tok-confirm-123"]

        # SAG 解析就绪后后台 reconcile 自动递增版本号
        rev_before = bot.kb_revision()
        docs["doc-confirm"].update(status="ready", processing_stage="ready", chunk_count=9)
        manager.reconcile()
        assert bot.kb_revision() > rev_before


def test_same_signature_watched_document_still_invalidates_on_ready(config, store, monkeypatch):
    docs: dict[str, dict] = {
        "doc-same": {
            "id": "doc-same", "source_id": "s1", "filename": "same.md", "status": "ready",
            "chunk_count": 5, "event_count": 1, "updated_at": "2026-12-08T03:00:00Z",
        },
    }
    doc_list_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal doc_list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            doc_list_calls += 1
            return httpx.Response(200, json=list(docs.values()))
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, manager, _sub):
        bot = manager.bot
        assert bot is not None
        engine = manager.engine_key(manager.config())
        # 先预置与最终 ready 完全相同的签名，确保 _observe_ready_documents 返回 False
        assert client.get(ADMIN + "/sources/s1/documents", headers=headers).status_code == 200
        assert doc_list_calls == 1
        manager._watch_document(engine, "s1", "doc-same")
        rev_before = bot.kb_revision()
        manager.reconcile()
        assert doc_list_calls == 2
        # 即使 signature 完全未变化，ready_watched 兜底仍必须递增 kb_revision 并清理监听
        assert bot.kb_revision() > rev_before
        manager.reconcile()
        assert doc_list_calls == 2


def test_reconcile_clears_watch_when_sag_source_returns_404(config, store, monkeypatch):
    doc_list_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal doc_list_calls
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s-gone/documents"):
            doc_list_calls += 1
            return httpx.Response(404, json={"error": {"message": "source not found"}})
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (_client, _headers, manager, _sub):
        bot = manager.bot
        assert bot is not None
        engine = manager.engine_key(manager.config())
        manager._watch_document(engine, "s-gone", "doc-1")
        rev_before = bot.kb_revision()
        manager.reconcile()
        assert doc_list_calls == 1
        assert bot.kb_revision() > rev_before
        # 404 已清理监听，后续 reconcile 不再持续轮询已删除信源
        manager.reconcile()
        assert doc_list_calls == 1


def test_scope_role_groups_options_and_dynamic_membership(config, store, monkeypatch):
    # 两位分级管理员分别创建角色分组，外加一个企微角色验证平台隔离。
    sub_a_id = store.upsert_admin_user("sub_a", "Sub-A-Pass-2026")
    sub_b_id = store.upsert_admin_user("sub_b", "Sub-B-Pass-2026")
    store.conn.execute("UPDATE admin_user SET role_level = 'sub_admin', display_name = ? WHERE id = ?", ("张主管", sub_a_id))
    store.conn.execute("UPDATE admin_user SET role_level = 'sub_admin', display_name = ? WHERE id = ?", ("李经理", sub_b_id))
    store.conn.commit()
    role_a = store.create_role("装维一线组", platform="zdxlz", owner_id=sub_a_id)
    role_empty = store.create_role("预备试点组", platform="zdxlz", owner_id=sub_b_id)
    role_wecom = store.create_role("企微专属组", platform="wecom", owner_id=sub_a_id)

    # role_a 下 1 名激活成员 + 1 名停用成员 + 1 名离职成员；另加 1 名不在 role_a 的独立成员。
    role_other = store.create_role("政企支撑组", platform="zdxlz", owner_id=sub_b_id)
    for role_id, phone, ext_id, name, dept, owner in (
        (role_a["role_id"], "13800001001", "u-a1", "王一", "公司/装维部", sub_a_id),
        (role_a["role_id"], "13800001002", "u-a2", "王二", "公司/装维部", sub_a_id),
        (role_a["role_id"], "13800001003", "u-a3", "王三", "公司/装维部", sub_a_id),
        (role_other["role_id"], "13800001004", "u-b1", "赵四", "公司/政企部", sub_b_id),
    ):
        store.add_role_member(role_id, phone, name, dept=dept, owner_id=owner)
        store.upsert_delivery_target(phone, ext_id, platform="zdxlz", external_type="user")
    store.conn.execute("UPDATE member SET enabled = 0 WHERE phone = ?", ("13800001002",))
    store.conn.execute("UPDATE member SET is_left_org = 1 WHERE phone = ?", ("13800001003",))
    store.conn.commit()

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources"):
            return httpx.Response(200, json=[
                {"id": sid, "name": sid, "document_count": 2, "status": "ready"}
                for sid in ("src-allow", "src-except")
            ])
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, _manager, _sub):
        repo = KnowledgeBotStore(store)

        # 1. /scope-options 返回全部量子密信角色分组（含空分组、归属管理员和有效激活人数），排除企微角色
        opts_resp = client.get(ADMIN + "/scope-options", headers=headers)
        assert opts_resp.status_code == 200, opts_resp.text
        roles_by_id = {item["role_id"]: item for item in opts_resp.json()["roles"]}
        assert role_a["role_id"] in roles_by_id
        assert role_empty["role_id"] in roles_by_id
        assert role_other["role_id"] in roles_by_id
        assert role_wecom["role_id"] not in roles_by_id
        assert roles_by_id[role_a["role_id"]]["owner_name"] == "张主管"
        assert roles_by_id[role_a["role_id"]]["member_count"] == 1
        assert roles_by_id[role_empty["role_id"]]["owner_name"] == "李经理"
        assert roles_by_id[role_empty["role_id"]]["member_count"] == 0

        # 2. 非法 role_id 返回 400
        bad = client.put(
            ADMIN + "/scope", headers=headers,
            json={"source_id": "src-allow", "mode": "allow_only", "role_ids": ["non-existent-role"]},
        )
        assert bad.status_code == 400
        assert bad.json()["code"] == "KB_ROLE_UNAVAILABLE"

        # 3. 分别保存 allow_only（仅 role_a）与 all_except（排除 role_a）
        r_allow = client.put(
            ADMIN + "/scope", headers=headers,
            json={"source_id": "src-allow", "mode": "allow_only", "role_ids": [role_a["role_id"]]},
        )
        assert r_allow.status_code == 200, r_allow.text
        assert r_allow.json()["scope"]["roles"] == [{
            "role_id": role_a["role_id"], "name": "装维一线组", "owner_name": "张主管",
        }]
        r_except = client.put(
            ADMIN + "/scope", headers=headers,
            json={"source_id": "src-except", "mode": "all_except", "role_ids": [role_a["role_id"]]},
        )
        assert r_except.status_code == 200, r_except.text

        # 王一在 role_a 中：可查 src-allow，被 src-except 排除；赵四不在 role_a 中：相反
        assert repo.allowed_sources(repo.member("u-a1", ""), ["src-allow", "src-except"]) == ["src-allow"]
        assert repo.allowed_sources(repo.member("u-b1", ""), ["src-allow", "src-except"]) == ["src-except"]

        # 4. 动态跟随角色成员变更：把赵四加入 role_a 后，立即获得 src-allow 并被 src-except 排除
        store.add_role_member(role_a["role_id"], "13800001004", "赵四", dept="公司/政企部", owner_id=sub_a_id)
        assert repo.allowed_sources(repo.member("u-b1", ""), ["src-allow", "src-except"]) == ["src-allow"]

        # 停用赵四在 role_a 的行后，自动回退为仅受 role_other 影响
        store.conn.execute(
            "UPDATE member SET enabled = 0 WHERE role_id = ? AND phone = ?",
            (role_a["role_id"], "13800001004"),
        )
        store.conn.commit()
        assert repo.allowed_sources(repo.member("u-b1", ""), ["src-allow", "src-except"]) == ["src-except"]


