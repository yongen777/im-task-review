from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pymysql
import pytest
from fastapi.testclient import TestClient
from mysql_testbank import TEST_CFG_BASE

from app.channels.zdxlz import SendResult, ZdxlzChannel, encrypt_event_payload
from app.config import Config, KnowledgeBotConfig
from app.channels.plain_text import render_markdown
from app.kb.bot import KnowledgeBot
from app.kb.sag import CitationDocument, SagClient
from app.kb.storage import KnowledgeBotStore
from app.main import create_apps
from app.state import StateStore

CALLBACK = "/api/kb/zdxlz/callback"
ADMIN = "/api/admin/channel-config/kb"
LOGIN = "SAG 固定联调账号"


@pytest.fixture
def config(tmp_path):
    return Config(
        public_port=9020, admin_port=9013, public_base_url="http://localhost:9020",
        data_dir=tmp_path, app_id="101", app_secret="main-secret",
        verify_token="main-token", encrypt_key="m" * 32,
        kb=KnowledgeBotConfig(
            enabled=True, api_url="http://sag.test:8000", sag_user=LOGIN,
            app_id="202", app_secret="kb-secret", verify_token="kb-token", encrypt_key="k" * 32,
            api_base="http://channel.test",
        ),
    )


@pytest.fixture
def store(tmp_path):
    state = StateStore(data_dir=tmp_path)
    yield state
    state.close()


def post_event(client, credentials, event_id="Q1", *, app_id=202, user="user-test", union="",
               event_type="callback:direct", timestamp=None, question="合成测试问题 13800009999"):
    body = {
        "appId": app_id, "eventType": event_type,
        "userId": user, "union_id": union, "type": "text", "msgUid": event_id,
        "content": {"content": question},
    }
    ts = str(timestamp if timestamp is not None else int(time.time() * 1000))
    nonce = "xFWXh8zvUcRDJmm5"
    encrypted = encrypt_event_payload(credentials.encrypt_key, ts, nonce, body)
    signature = hmac.new(
        credentials.verify_token.encode(), (ts + nonce + encrypted).encode(), hashlib.sha256,
    ).hexdigest()
    return client.post(CALLBACK, content=encrypted, headers={
        "X-CTQ-Timestamp": ts, "X-CTQ-Nonce": nonce, "X-CTQ-Signature": signature,
    })


def add_member(store, role_id, phone, external_id, *, platform="zdxlz", external_type="user", owner_id=1):
    store.add_role_member(role_id, phone, "测试成员", owner_id=owner_id)
    store.upsert_delivery_target(phone, external_id, platform=platform, external_type=external_type)


def sag_response(source_id="s1"):
    return {"output": "合成回答[1]", "citations": [
        {"n": 1, "kind": "internal", "source_id": source_id, "chunk_id": "c1"},
    ]}


def wait_for(predicate):
    deadline = time.monotonic() + 4
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_signed_callback_ack_dedup_async_and_transport_isolation(config, store, monkeypatch):
    started, release = threading.Event(), threading.Event()
    searches, sends = [], []

    def search(self, query, source_ids):
        searches.append((query, source_ids))
        started.set()
        assert release.wait(4)
        return sag_response()

    def send(self, recipient, text, idem_key, receive_type="user"):
        sends.append((self.config.app_id, recipient, text, idem_key, receive_type))
        return SendResult(True, "sent")

    monkeypatch.setattr(SagClient, "ask", search)
    monkeypatch.setattr(SagClient, "citation_documents", lambda *_: {1: CitationDocument("d1", "合成参考.pdf")})
    monkeypatch.setattr(ZdxlzChannel, "send_text", send)
    monkeypatch.setenv("IMT_ALLOW_PLAIN_EVENT", "1")
    role = store.create_role("量密专属")
    add_member(store, role["role_id"], "13800000001", "union-test", external_type="union_id")

    public, admin, _, main_channel = create_apps(config, store)
    repository = KnowledgeBotStore(store)
    repository.replace_grants(role["role_id"], ["s1"], "test-admin")
    try:
        with TestClient(public) as client, TestClient(admin) as admin_client:
            assert client.get(f"{CALLBACK}?echostr=probe").text == "probe"
            assert admin_client.get(CALLBACK).status_code == 404
            assert post_event(client, config, app_id=101).status_code == 401
            assert post_event(client, config.kb, app_id=101).status_code == 401
            assert post_event(client, config.kb, timestamp=1).status_code == 401
            assert client.post(CALLBACK, json={"msgUid": "no-signature"}).status_code == 401
            assert post_event(client, config.kb, event_type="callback:group").status_code == 200
            assert post_event(client, config.kb, event_id="").status_code == 400
            assert not searches
            try:
                assert post_event(client, config.kb, user="", union="union-test").status_code == 200
                assert started.wait(2)
                assert not sends
                assert post_event(client, config.kb, user="", union="union-test").status_code == 200
                assert post_event(client, config.kb, "Q2", user="", union="union-test").status_code == 200
                wait_for(lambda: any(row["status"] == "rate_limited" for row in repository.recent()))
                assert len(searches) == 1
            finally:
                release.set()
            wait_for(lambda: any(row["status"] == "answered" for row in repository.recent()))
            for _ in range(3):
                assert post_event(client, config.kb, user="", union="union-test").status_code == 200
        # 重新创建应用后依然由 MySQL 唯一键挡住同一消息。
        restarted, _, _, other_main = create_apps(config, store)
        try:
            with TestClient(restarted) as client:
                assert post_event(client, config.kb, user="", union="union-test").status_code == 200
        finally:
            other_main.close()
    finally:
        main_channel.close()
    assert len(searches) == len(sends) == 1
    assert sends[0][:2] == ("202", "union-test")
    assert sends[0][-1] == "union_id"
    assert "合成回答[1]" in sends[0][2] and "参考文档\n[1] 合成参考.pdf" in sends[0][2]
    logs = repository.recent()
    assert len(logs) == 2
    assert any(row["source_ids"] == ["s1"] for row in logs)
    assert all(secret not in json.dumps(logs, ensure_ascii=False)
               for secret in ["13800009999", "合成测试", "合成回答", "union-test", "Q1"])


def test_callback_short_id_is_independent_of_send_app_id(config, store, monkeypatch, caplog):
    api_app_id = "00000000-0000-4000-8000-000000000202"
    for key, value in {
        "IMT_KB_ENABLED": "1",
        "IMT_KB_API_URL": config.kb.api_url,
        "IMT_KB_SAG_USER": config.kb.sag_user,
        "IMT_KB_ZDXLZ_APP_ID": api_app_id,
        "IMT_KB_ZDXLZ_CALLBACK_APP_ID": "73821",
        "IMT_KB_ZDXLZ_APP_SECRET": config.kb.app_secret,
        "IMT_KB_ZDXLZ_ENCRYPT_KEY": config.kb.encrypt_key,
        "IMT_KB_ZDXLZ_VERIFY_TOKEN": config.kb.verify_token,
        "IMT_KB_ZDXLZ_API_BASE": config.kb.api_base,
    }.items():
        monkeypatch.setenv(key, value)
    kb = KnowledgeBotConfig.from_env()
    sends = []

    def send(self, recipient, text, idem_key, receive_type="user"):
        sends.append((self.config.app_id, recipient))
        return SendResult(True, "sent")

    monkeypatch.setattr(ZdxlzChannel, "send_text", send)
    monkeypatch.setattr(SagClient, "ask", lambda *_: sag_response())
    monkeypatch.setattr(SagClient, "citation_documents", lambda *_: {})
    role = store.create_role("短 ID 回调")
    add_member(store, role["role_id"], "13800000001", "user-test")
    public, _, _, main_channel = create_apps(replace(config, kb=kb), store)
    repository = KnowledgeBotStore(store)
    repository.replace_grants(role["role_id"], ["s1"], "test-admin")
    try:
        with TestClient(public) as client:
            assert post_event(client, kb, app_id=73821).status_code == 200
            assert post_event(client, kb, "wrong-app", app_id=73822).status_code == 401
            wait_for(lambda: bool(sends))
    finally:
        main_channel.close()
    assert sends == [(api_app_id, "user-test")]
    assert any("appId=73822" in message for message in caplog.messages)


def test_permission_scope_denies_unbound_disabled_wrong_platform_and_conflicting_ids(config, store):
    public, _, _, main_channel = create_apps(config, store)
    repository = KnowledgeBotStore(store)
    main_role = store.create_role("办公室")
    other_role = store.create_role("另一组", owner_id=22)
    wecom_role = store.create_role("企微组", platform="wecom")
    add_member(store, main_role["role_id"], "13800000001", "user-test")
    add_member(store, other_role["role_id"], "13800000002", "other-union", external_type="union_id", owner_id=22)
    add_member(store, wecom_role["role_id"], "13800000003", "wecom-only", platform="wecom")
    add_member(store, main_role["role_id"], "13800000004", "disabled-user")
    store.update_role_member(main_role["role_id"], "13800000004", enabled=False)
    add_member(store, main_role["role_id"], "13800000005", "departed-user")
    store.conn.execute("UPDATE member SET is_left_org = 1 WHERE phone = ?", ("13800000005",))
    store.upsert_delivery_target("13800000003", "wecom-only", platform="zdxlz")
    repository.replace_grants(other_role["role_id"], ["s2"], "test-admin")
    repository.replace_grants(wecom_role["role_id"], ["ignored"], "test-admin")
    try:
        with TestClient(public):
            assert repository.access("user-test", "") == ("13800000001", [])
            assert repository.access("", "other-union") == ("13800000002", ["s2"])
            repository.replace_grants(None, ["common"], "test-admin")
            repository.replace_grants(main_role["role_id"], ["s1", "common"], "test-admin")
            assert repository.access("user-test", "") == ("13800000001", ["common", "s1"])
            assert repository.access("", "other-union") == ("13800000002", ["common", "s2"])
            for user, union in [("unbound", ""), ("wecom-only", ""), ("disabled-user", ""),
                                ("user-test", "other-union"), ("other-union", ""), ("departed-user", "")]:
                assert repository.access(user, union)[1] == []
    finally:
        main_channel.close()


def test_storage_locks_concurrent_calls_and_commits_before_return(store):
    role = store.create_role("存储并发测试")
    add_member(store, role["role_id"], "13800000001", "user-test")
    lock = threading.RLock()

    class LockedConnection:
        """退出事务时回滚，隔离连接只能看到显式提交的数据。"""

        def __init__(self, raw):
            self.raw = raw
            self.in_transaction = False

        def __enter__(self):
            assert lock._is_owned(), "入口未持有 state.lock"
            assert not self.in_transaction
            self.in_transaction = True
            return self

        def __exit__(self, *_exc):
            assert lock._is_owned(), "退出事务前释放了 state.lock"
            self.raw.rollback()
            self.in_transaction = False

        def execute(self, sql, params=()):
            assert lock._is_owned(), "SQL 执行时未持有 state.lock"
            if sql.lstrip().startswith(("CREATE", "INSERT", "UPDATE", "SELECT DISTINCT")):
                assert self.in_transaction, "写入或多语句读取缺少事务"
            with self.raw.cursor() as cursor:
                cursor.execute(sql.replace("?", "%s"), params)
                rows = cursor.fetchall()
                result = SimpleNamespace(rowcount=cursor.rowcount, fetchall=lambda: rows)
            if not self.in_transaction:
                self.raw.rollback()
            return result

        def commit(self):
            assert lock._is_owned() and self.in_transaction
            self.raw.commit()

    event_hash = hashlib.sha256(b"transaction-regression").hexdigest()
    connect = dict(TEST_CFG_BASE, autocommit=False, cursorclass=pymysql.cursors.DictCursor)

    def read_from_new_connection():
        with pymysql.connect(**connect) as reader, reader.cursor() as cursor:
            cursor.execute(
                "SELECT status, elapsed_ms, source_ids FROM kb_question_log WHERE event_hash = %s",
                (event_hash,),
            )
            return cursor.fetchone()

    with pymysql.connect(**connect) as raw:
        state = SimpleNamespace(conn=LockedConnection(raw), lock=lock, now_str=store.now_str)
        repo = KnowledgeBotStore(state)
        repo.init_schema()
        assert repo.grants() == []
        KnowledgeBotStore(store).replace_grants(role["role_id"], ["s1"], "test-admin")
        assert repo.grants() == [{"role_id": role["role_id"], "source_id": "s1"}]
        barrier = threading.Barrier(3, timeout=5)

        def claim():
            barrier.wait()
            return repo.claim(event_hash, 8)

        def access():
            barrier.wait()
            return repo.access("user-test", "")

        with ThreadPoolExecutor(max_workers=3) as workers:
            claims = [workers.submit(claim), workers.submit(claim)]
            authorization = workers.submit(access)
            assert sorted(claim.result(timeout=5) for claim in claims) == [False, True]
            assert authorization.result(timeout=5) == ("13800000001", ["s1"])
            assert read_from_new_connection()["status"] == "processing"
            workers.submit(repo.finish, event_hash, "answered", 42, ["s1"]).result(timeout=5)

        row = read_from_new_connection()
        assert row["status"] == "answered"
        assert row["elapsed_ms"] == 42
        assert json.loads(row["source_ids"]) == ["s1"]
        assert repo.recent()[0]["status"] == "answered"


def test_permission_denial_and_sag_failure_each_send_one_safe_reply(config, store, monkeypatch):
    sent, queries = [], []

    def fail_search(self, query, source_ids):
        queries.append(source_ids)
        raise httpx.ConnectError("内部数据不得出现在回复")

    def send(self, recipient, text, idem_key, receive_type="user"):
        sent.append((recipient, text))
        return SendResult(True, "sent")

    monkeypatch.setattr(SagClient, "ask", fail_search)
    monkeypatch.setattr(ZdxlzChannel, "send_text", send)
    public, _, _, main_channel = create_apps(config, store)
    repository = KnowledgeBotStore(store)
    role = store.create_role("已授权")
    add_member(store, role["role_id"], "13800000001", "user-test")
    repository.replace_grants(role["role_id"], ["s1"], "test-admin")
    try:
        with TestClient(public) as client:
            assert post_event(client, config.kb, "deny", user="unknown").status_code == 200
            wait_for(lambda: len(sent) == 1)
            assert not queries
            assert post_event(client, config.kb, "error").status_code == 200
            wait_for(lambda: len(sent) == 2)
    finally:
        main_channel.close()
    assert queries == [["s1"]]
    assert [row["status"] for row in repository.recent()] == ["sag_error", "denied"]
    assert "尚未开通" in sent[0][1]
    assert "稍后再试" in sent[1][1] and "内部数据" not in sent[1][1]


def test_agent_reply_formats_only_actual_citations_and_denies_out_of_scope(config, store, monkeypatch):
    looked_up = []

    def ask(self, query, sources):
        assert sources == ["s1", "s2"]
        if query == "out of scope":
            return {**sag_response("s3"), "output": "未引用的越权证据也必须拦截"}
        if query == "你好":
            return {"output": "**您好！**", "citations": []}
        if query == "无关问题":
            return {**sag_response(), "output": "暂无足够依据。"}
        return {"output": "## **两条合成依据**[2]\n\n第二段[1]", "citations": [
            {"kind": "internal", "source_id": "s1", "chunk_id": "chunk-1", "n": 2},
            {"kind": "internal", "source_id": "s2", "chunk_id": "chunk-2", "n": 1},
            {"kind": "internal", "source_id": "s1", "chunk_id": "unused", "n": 3},
        ]}

    def filenames(self, source_id, citations):
        looked_up.append((source_id, [citation["chunk_id"] for citation in citations]))
        return {citations[0]["n"]: CitationDocument("d1", f"合成来源-{source_id}.pdf")}

    monkeypatch.setattr(SagClient, "ask", ask)
    monkeypatch.setattr(SagClient, "citation_documents", filenames)
    role = store.create_role("跨两个信源")
    add_member(store, role["role_id"], "13800000001", "user-test")
    sent = []
    monkeypatch.setattr(ZdxlzChannel, "send_text", lambda self, user, text, *args, **kwargs: (
        sent.append(text) or SendResult(True, "sent")
    ))
    public, _, _, channel = create_apps(config, store)
    repository = KnowledgeBotStore(store)
    repository.replace_grants(role["role_id"], ["s1", "s2"], "test-admin")
    try:
        with TestClient(public) as client:
            assert post_event(client, config.kb).status_code == 200
            wait_for(lambda: any(row["status"] == "answered" for row in repository.recent()))
            assert sent[0] == "两条合成依据[1]\n\n第二段[2]\n\n参考文档\n[1] 合成来源-s1.pdf\n[2] 合成来源-s2.pdf"
            assert repository.recent()[0]["source_ids"] == ["s1", "s2"]
            assert post_event(client, config.kb, "Q2", question="out of scope").status_code == 200
            wait_for(lambda: any(row["status"] == "sag_error" for row in repository.recent()))
            assert "越权证据" not in sent[1] and "稍后再试" in sent[1]
            assert post_event(client, config.kb, "Q3", question="你好").status_code == 200
            wait_for(lambda: len(repository.recent()) == 3 and repository.recent()[0]["status"] == "answered")
            assert post_event(client, config.kb, "Q4", question="无关问题").status_code == 200
            wait_for(lambda: len(sent) == 4)
            assert sent[2:] == ["您好！", "暂无足够依据。"]
            assert looked_up == [("s1", ["chunk-1"]), ("s2", ["chunk-2"])]
    finally:
        channel.close()


def test_markdown_plain_text_preserves_document_structure_and_literal_code():
    markdown = (
        "# Title\n\n"
        "**Bold and _nested_**; ~~old~~; R&D; `x ** y`.\n\n"
        "3. Parent\n   - Child\n4. Next\n\n"
        "> A quote\n> over two lines\n\n"
        "| Field | Value |\n| :--- | ---: |\n| Range | **10** |\n\n"
        "[Guide](https://example.com/guide) and ![Diagram](diagram.png).\n\n"
        "```python\nvalue = '[1]'\n  indented\n```"
    )
    assert render_markdown(markdown) == (
        "Title\n\nBold and nested; old; R&D; x ** y.\n\n"
        "3. Parent\n\n   • Child\n4. Next\n\n"
        "│ A quote\n│ over two lines\n\n"
        "Field │ Value\nRange │ 10\n\n"
        "Guide (https://example.com/guide) and Diagram.\n\n"
        "value = '[1]'\n  indented"
    )


def test_markdown_renders_break_tags_and_preserves_literal_examples():
    markdown = (
        "first<BR>second<br />third<Br\t/ >fourth\n\n"
        "| A | B |\n| --- | --- |\n| one<br/>two | three<BR >four |\n\n"
        "Literal `<br>`, escaped \\<br>, and entity &lt;br&gt;.\n\n"
        "```html\na<br>b<BR />\n```\n\n"
        "    c<br>d"
    )
    assert render_markdown(markdown) == (
        "first\nsecond\nthird\nfourth\n\n"
        "A │ B\none two │ three four\n\n"
        "Literal <br>, escaped <br>, and entity <br>.\n\n"
        "a<br>b<BR />\n\nc<br>d"
    )


def test_only_structured_claims_produce_one_reference_list(monkeypatch):
    sag = SagClient("http://sag.test", LOGIN)
    bot = KnowledgeBot(None, sag, None)
    looked_up = []
    citations = [
        {"n": n, "kind": "internal", "source_id": "s1", "mapped": n != 7}
        for n in (1, 2, 3, 4, 5, 6, 7)
    ]
    output = (
        "主张 [2] 与重复 [2]，另一个主张 [1]。另外 `[3]` 和 \\[4] 是字面量。"
        "另有 [5](https://example.com) 和未映射的编号 [7]。\n\n"
        "[2]: https://untrusted.example/duplicate\n\n"
        + "文字" * 750 + " [6]"
    )
    monkeypatch.setattr(sag, "iter_ask", lambda *_: iter([(["s1"], {"output": output, "citations": citations})]))

    def documents(source_id, claims):
        looked_up.append((source_id, [claim["n"] for claim in claims]))
        return {1: CitationDocument("doc", "Source.pdf"), 2: CitationDocument("doc", "Source.pdf")}

    monkeypatch.setattr(sag, "citation_documents", documents)
    try:
        answer, sources = bot._retrieve("question", ["s1"])
    finally:
        sag.close()
    assert sources == ["s1"] and looked_up == [("s1", [1, 2])]
    assert "主张 [1] 与重复 [1]，另一个主张 [2]" in answer
    assert "[3] 和 [4] 是字面量" in answer
    assert "untrusted.example" not in answer
    assert answer.count("参考文档\n") == 1
    assert answer.endswith("…\n\n参考文档\n[1] [2] Source.pdf")


def test_identically_named_documents_keep_distinct_attribution(monkeypatch):
    sag = SagClient("http://sag.test", LOGIN)
    bot = KnowledgeBot(None, sag, None)
    response = {"output": "One [1]. Two [2].", "citations": [
        {"kind": "internal", "n": 1, "source_id": "s1"},
        {"kind": "internal", "n": 2, "source_id": "s2"},
    ]}
    monkeypatch.setattr(sag, "iter_ask", lambda *_: iter([(["s1", "s2"], response)]))
    monkeypatch.setattr(sag, "citation_documents", lambda _, claims: {
        claims[0]["n"]: CitationDocument("same-local-id", "Policy.pdf"),
    })
    try:
        answer, sources = bot._retrieve("question", ["s1", "s2"])
    finally:
        sag.close()
    assert sources == ["s1", "s2"]
    assert answer.endswith("参考文档\n[1] Policy.pdf\n[2] Policy.pdf")


def test_admin_overview_grants_and_csrf(config, store, monkeypatch):
    password = "Test-Password-2026"
    super_session = store.create_admin_session(store.upsert_admin_user("admin", password))
    sub_session = store.create_admin_session(store.upsert_admin_user("kb-test-sub", password))
    role = store.create_role("量密角色")
    wrong_role = store.create_role("企微角色", platform="wecom")
    monkeypatch.setattr(SagClient, "sources", lambda _: [
        {"id": "s1", "name": "已就绪信源", "document_count": 2, "status": "ready"},
    ])
    public, admin, _, channel = create_apps(config, store)
    try:
        with TestClient(public), TestClient(admin) as client:
            assert client.get(ADMIN).status_code == 401
            client.cookies.set("sid", sub_session["sid"])
            assert client.get(ADMIN).status_code == 403
            assert client.put(ADMIN, json={"role_id": None, "source_ids": ["s1"]}).status_code == 403
            assert "knowledge_bot_enabled" not in client.get("/api/admin/me").json()
            client.cookies.set("sid", super_session["sid"])
            assert client.get("/api/admin/me").json()["knowledge_bot_enabled"] is True
            data = client.get(ADMIN).json()
            assert data["sag_status"] == "connected"
            assert data["sources"][0]["document_count"] == 2
            assert [entry["id"] for entry in data["roles"]] == [role["role_id"]]
            assert client.put(ADMIN, json={"role_id": None, "source_ids": ["s1"]}).status_code == 403
            headers = {"X-CSRF-Token": super_session["csrf"]}
            assert client.put(ADMIN, headers=headers, json={"source_ids": ["s1"]}).status_code == 422
            assert client.put(ADMIN, headers=headers, json={
                "role_id": None, "source_ids": ["s1"] * 257,
            }).status_code == 400
            assert client.put(ADMIN, headers=headers, json={
                "role_id": wrong_role["role_id"], "source_ids": ["s1"],
            }).status_code == 404
            assert client.put(ADMIN, headers=headers, json={
                "role_id": role["role_id"], "source_ids": ["unknown"],
            }).status_code == 400
            for scope in (None, role["role_id"]):
                assert client.put(ADMIN, headers=headers, json={
                    "role_id": scope, "source_ids": ["s1"],
                }).status_code == 200
            assert client.get(ADMIN).json()["grants"] == [
                {"role_id": None, "source_id": "s1"}, {"role_id": role["role_id"], "source_id": "s1"},
            ]

            def unreachable(_):
                raise httpx.ConnectError("SAG test unavailable")

            monkeypatch.setattr(SagClient, "sources", unreachable)
            assert client.get(ADMIN).json()["sag_status"] == "unavailable"
            assert client.put(ADMIN, headers=headers, json={
                "role_id": None, "source_ids": [],
            }).status_code == 200
            assert client.get(ADMIN).json()["grants"] == [{"role_id": role["role_id"], "source_id": "s1"}]
            assert any(row["action"] == "kb.grants.replace" for row in store.list_audit_logs())
    finally:
        channel.close()


def agent_sse(scope, output="合成回答[1]", citations=None, *, actual_sources=None, web_enabled=False):
    records = (
        ("run.started", {
            "source_scope": [{"id": source} for source in scope],
            "sources": [{"id": source} for source in (scope if actual_sources is None else actual_sources)],
            "web_enabled": web_enabled, "knowledge_only": not web_enabled, "tools": ["search_context"],
        }),
        ("run.completed", {"output": output, "citations": citations or []}),
    )
    return "".join(
        f"event: {name}\r\ndata: {json.dumps({'type': name, 'payload': data})}\r\n\r\n"
        for name, data in records
    )


def test_sag_agent_consumes_scoped_sse_and_deletes_its_thread():
    requests = []
    saved_agents = [{"id": "shared", "is_default": True}]

    def respond(request):
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, path, body))
        if path.endswith("/auth/login"):
            assert body == {"name": LOGIN}
            return httpx.Response(200, json={"access_token": "mock-token"})
        assert request.headers["Authorization"] == "Bearer mock-token"
        if path.endswith("/agents"):
            if request.method == "GET":
                return httpx.Response(200, json=saved_agents)
            assert request.method == "POST"
            assert body["persona"]["system_prompt"]
            assert "temperature" not in body["persona"]
            saved_agents.append({"id": "agent-1", **body})
            return httpx.Response(201, json=saved_agents[-1])
        if path.endswith("/threads"):
            return httpx.Response(201, json={"id": "temporary-thread"})
        if path.endswith("/ask"):
            assert request.headers["Accept"] == "text/event-stream"
            assert body == {"query": "合成两跳问题", "source_ids": ["s1", "s2"], "web_enabled": False}
            return httpx.Response(200, text=agent_sse(
                ["s1", "s2"], citations=[{"n": 1, "kind": "internal", "source_id": "s2", "chunk_id": "c1"}],
            ), headers={"Content-Type": "text/event-stream; charset=utf-8"})
        assert request.method == "DELETE" and path.endswith("/threads/temporary-thread")
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sag = SagClient("http://sag.test:8000", LOGIN, http=http)
        with pytest.raises(ValueError):
            sag.ask("空授权范围", [])
        assert not requests
        result = sag.ask("合成两跳问题", ["s1", "s2"])
        sag.ask("合成两跳问题", ["s1", "s2"])
        SagClient("http://sag.test:8000", LOGIN, http=http).ask("合成两跳问题", ["s1", "s2"])
    assert result["output"] == "合成回答[1]"
    assert result["citations"][0]["source_id"] == "s2"
    assert requests[-1][:2] == ("DELETE", "/api/v1/agents/agent-1/threads/temporary-thread")
    assert [method for method, path, _ in requests if path == "/api/v1/agents"] == ["GET", "POST", "GET"]


def test_sag_agent_updates_outdated_prompt_and_reuses_the_existing_agent():
    from app.kb.sag import _ENTERPRISE_AGENT_NAME, _ENTERPRISE_SYSTEM_PROMPT

    original_persona = {"system_prompt": "Previous prompt", "greeting": "Existing greeting", "tools": ["get_time"]}
    existing = {"id": "enterprise", "name": _ENTERPRISE_AGENT_NAME, "persona": original_persona}
    requests = []

    def respond(request):
        path = request.url.path
        requests.append((request.method, path))
        if path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "mock-token"})
        if path == "/api/v1/agents":
            assert request.method == "GET"
            return httpx.Response(200, json=[
                {"id": "default", "name": _ENTERPRISE_AGENT_NAME, "is_default": True,
                 "persona": {"system_prompt": _ENTERPRISE_SYSTEM_PROMPT}},
                existing,
            ])
        if path == "/api/v1/agents/enterprise":
            assert request.method == "PATCH"
            payload = json.loads(request.content)
            assert payload == {"persona": {**original_persona, "system_prompt": _ENTERPRISE_SYSTEM_PROMPT}}
            existing.update(payload)
            return httpx.Response(200, json=existing)
        if path == "/api/v1/agents/enterprise/threads":
            return httpx.Response(201, json={"id": "thread"})
        if path == "/api/v1/agents/enterprise/threads/thread/ask":
            return httpx.Response(200, text=agent_sse(["s1"]), headers={"Content-Type": "text/event-stream"})
        assert request.method == "DELETE" and path == "/api/v1/agents/enterprise/threads/thread"
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sag = SagClient("http://sag.test", LOGIN, http=http)
        sag.ask("合成问题", ["s1"])
        sag.ask("另一轮合成问题", ["s1"])
        SagClient("http://sag.test", LOGIN, http=http).ask("重新连接后的合成问题", ["s1"])

    assert requests.count(("GET", "/api/v1/agents")) == 2
    assert requests.count(("PATCH", "/api/v1/agents/enterprise")) == 1
    assert requests.index(("PATCH", "/api/v1/agents/enterprise")) < requests.index(
        ("POST", "/api/v1/agents/enterprise/threads"),
    )
    assert requests.count(("POST", "/api/v1/agents/enterprise/threads")) == 3


def test_sag_401_relogin_uses_exact_config_and_explicit_multi_source_scope():
    tried = []

    def respond(request):
        path, headers = request.url.path, request.headers
        payload = json.loads(request.content) if request.content else None
        tried.append((path, headers.get("Authorization"), payload))
        if path.endswith("/auth/login"):
            assert payload == {"name": LOGIN}
            count = sum(p.endswith("/auth/login") for p, _, _ in tried)
            return httpx.Response(200, json={"access_token": f"token-{count}"})
        if path.endswith("/agents") and request.method == "GET":
            return httpx.Response(200, json=[])
        if path.endswith("/ask"):
            if headers["Authorization"] == "Bearer token-1":
                return httpx.Response(401)
            return httpx.Response(200, text=agent_sse(payload["source_ids"]),
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json={"id": "mock-id"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sag = SagClient("http://sag.test:8000", LOGIN, http=http)
        assert sag.ask("两个信源", ["s1", "s2"])["output"] == "合成回答[1]"
        assert sag.ask("一个信源", ["s1"])["output"] == "合成回答[1]"
    asks = [(auth, body) for path, auth, body in tried if path.endswith("/ask")]
    two_sources = {"query": "两个信源", "source_ids": ["s1", "s2"], "web_enabled": False}
    assert asks == [
        ("Bearer token-1", two_sources), ("Bearer token-2", two_sources),
        ("Bearer token-2", {"query": "一个信源", "source_ids": ["s1"], "web_enabled": False}),
    ]
    assert sum(path.endswith("/auth/login") for path, _, _ in tried) == 2


@pytest.mark.parametrize("stream_args", [
    {"actual_sources": ["outside"]},
    {"web_enabled": True},
    {"citations": sag_response("outside")["citations"]},
    {"citations": [{"kind": "external", "n": 1, "source_id": "s1"}]},
])
def test_agent_stream_rejects_scope_violations_and_cleans_up(stream_args):
    deleted = []

    def respond(request):
        path = request.url.path
        if path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "mock-token"})
        if path.endswith("/agents") and request.method == "GET":
            return httpx.Response(200, json=[])
        if path.endswith("/ask"):
            return httpx.Response(200, text=agent_sse(["s1"], **stream_args),
                                  headers={"Content-Type": "text/event-stream"})
        if request.method == "DELETE":
            deleted.append(path)
        return httpx.Response(200, json={"id": "mock-id"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sag = SagClient("http://sag.test:8000", LOGIN, http=http)
        with pytest.raises(ValueError, match="scope"):
            sag.ask("必须拦截", ["s1"])
    assert deleted == ["/api/v1/agents/mock-id/threads/mock-id"]


def test_sag_maps_agent_citations_to_scoped_graph_and_outline_documents():
    def respond(request):
        path = request.url.path
        if path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "mock-token"})
        assert path.startswith("/api/v1/sources/s1/")
        if path.endswith("/documents"):
            return httpx.Response(200, json=[
                {"source_id": "s1", "id": "d1", "filename": "合成图谱.pdf"},
                {"source_id": "s1", "id": "d2", "filename": "合成大纲.pdf"},
                {"source_id": "outside", "id": "d3", "filename": "越权文件.pdf"},
            ])
        if path.endswith("/graph"):
            return httpx.Response(200, json={"events": [
                {"id": "e1", "document_id": "d1"},
                {"id": "e3", "document_id": "d3"},
            ]})
        document_id = request.url.params["document_id"]
        chunks = [{"chunk_id": "c2"}] if document_id == "d2" else []
        return httpx.Response(200, json={"document_id": document_id, "outline": chunks})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sag = SagClient("http://sag.test:8000", LOGIN, http=http)
        assert sag.citation_documents("s1", [
            {"n": 1, "event_refs": [{"id": "e1"}]},
            {"n": 2, "chunk_id": "c2"},
            {"n": 3, "event_refs": [{"id": "e3"}]},
        ]) == {1: CitationDocument("d1", "合成图谱.pdf"), 2: CitationDocument("d2", "合成大纲.pdf")}


def test_kb_configuration_is_opt_in_and_reads_only_its_own_environment(monkeypatch):
    monkeypatch.setenv("IMT_KB_ENABLED", "0")
    monkeypatch.setenv("IMT_KB_SAG_USER", " 固定账号 ")
    monkeypatch.setenv("IMT_APP_ID", "legacy-app")
    monkeypatch.delenv("IMT_KB_ZDXLZ_APP_ID", raising=False)
    assert KnowledgeBotConfig.from_env() == KnowledgeBotConfig()
    monkeypatch.setenv("IMT_KB_ENABLED", "1")
    assert KnowledgeBotConfig.from_env().app_id == ""
    assert KnowledgeBotConfig.from_env().sag_user == " 固定账号 "
    monkeypatch.setenv("IMT_KB_ZDXLZ_APP_ID", "kb-app")
    assert KnowledgeBotConfig.from_env().app_id == "kb-app"


def test_sag_agent_limit_splits_only_the_authorized_scope():
    searched = []

    def respond(request):
        path = request.url.path
        if path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "mock-token"})
        if path.endswith("/agents") and request.method == "GET":
            return httpx.Response(200, json=[])
        if path.endswith("/ask"):
            scope = json.loads(request.content)["source_ids"]
            searched.append(scope)
            return httpx.Response(200, text=agent_sse(scope), headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json={"id": "mock-id"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        sag = SagClient("http://sag.test:8000", LOGIN, http=http)
        sources = [f"s{i}" for i in range(10)]
        assert [scope for scope, _ in sag.iter_ask("超过单次上限", sources)] == [sources[:8], sources[8:]]
    assert searched == [sources[:8], sources[8:]]


def test_disabled_or_shared_credential_keeps_legacy_apps_and_never_initializes_kb(config, store, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("关闭或凭证冲突时不能初始化知识库")

    monkeypatch.setattr(KnowledgeBotStore, "init_schema", forbidden)
    session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
    for kb in (replace(config.kb, enabled=False), replace(config.kb, sag_user=""),
               replace(config.kb, app_id=config.app_id), replace(config.kb, verify_token=config.verify_token)):
        public, admin, _, main_channel = create_apps(replace(config, kb=kb), store)
        try:
            with TestClient(public) as client:
                assert client.get(CALLBACK).status_code == 404
                assert client.post(CALLBACK).status_code == 404
                assert client.get("/api/app-events?echostr=legacy").text == "legacy"
                assert set(client.get("/healthz").json()) == {"status", "db", "channel", "crypto"}
            with TestClient(admin) as client:
                client.cookies.set("sid", session["sid"])
                assert client.get(ADMIN).status_code == 404
                assert "knowledge_bot_enabled" not in client.get("/api/admin/me").json()
        finally:
            main_channel.close()
