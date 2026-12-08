from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pymysql
import pytest
from fastapi.testclient import TestClient
from mysql_testbank import TEST_CFG_BASE

from app.channel_config import ChannelConfigStore, decrypt_json
from app.channels.zdxlz import SendResult, ZdxlzChannel, encrypt_event_payload
from app.config import Config, KnowledgeBotConfig, format_dt
from app.channels.plain_text import render_markdown
from app.kb.bot import KnowledgeBot
from app.kb.management import KnowledgeManagement
from app.kb.sag import CitationDocument, SagClient
from app.kb.storage import KnowledgeBotStore
from app.main import create_apps
from app.state import StateStore

CALLBACK = "/api/kb/zdxlz/callback"
ADMIN = "/api/admin/channel-config/kb"
LOGIN = "SAG 固定联调账号"


def test_source_create_proxies_to_sag_and_audits(config, store, monkeypatch):
    def create(_self, name, description):
        assert (name, description) == ("制度", "员工手册")
        return {**sources("created")[0], "name": name, "description": description}

    monkeypatch.setattr(SagClient, "create_source", create, raising=False)
    session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
    _, admin, _, channel = create_apps(config, store)
    try:
        with TestClient(admin) as client:
            client.cookies.set("sid", session["sid"])
            response = client.post(ADMIN + "/sources", headers={"X-CSRF-Token": session["csrf"]},
                                   json={"name": "制度", "description": "员工手册"})
            assert response.status_code == 201, response.text
            assert response.json()["source"]["id"] == "created"
            audit = next(row for row in store.list_audit_logs() if row["action"] == "kb.source.create")
            assert audit["target_id"] == "created"
    finally:
        channel.close()


def test_disabled_bot_keeps_super_admin_settings_available(config, store):
    session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
    public, admin, _, channel = create_apps(replace(config, kb=KnowledgeBotConfig()), store)
    try:
        with TestClient(public) as web, TestClient(admin) as client:
            client.cookies.set("sid", session["sid"])
            assert web.get(CALLBACK).status_code == 404
            response = client.get(ADMIN)
            assert response.status_code == 200
            assert response.json()["config"]["enabled"] is False
    finally:
        channel.close()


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


def sources(*ids):
    return [{"id": source_id, "name": source_id, "document_count": 2, "status": "ready"} for source_id in ids]


def replay_hashes(store):
    return {row["event_hash"] for row in store.conn.execute("SELECT event_hash FROM kb_question_log").fetchall()}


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

    monkeypatch.setattr(SagClient, "sources", lambda _: sources("s1"))
    monkeypatch.setattr(SagClient, "ask", search)
    monkeypatch.setattr(SagClient, "citation_documents", lambda *_: {1: CitationDocument("d1", "合成参考.pdf")})
    monkeypatch.setattr(ZdxlzChannel, "send_text", send)
    monkeypatch.setenv("IMT_ALLOW_PLAIN_EVENT", "1")
    role = store.create_role("量密专属")
    add_member(store, role["role_id"], "13800000001", "union-test", external_type="union_id")
    KnowledgeBotStore(store).replace_scope("s1", "all_except", [], [], "admin")

    public, admin, _, main_channel = create_apps(config, store)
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
                wait_for(lambda: len(sends) == 1)
                assert sends[0][2] == "上一条问题正在查询中，请稍候片刻再发新问题。"
                assert post_event(client, config.kb, "Q2", user="", union="union-test").status_code == 200
                assert len(searches) == 1
            finally:
                release.set()
            wait_for(lambda: len(sends) == 2)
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
    assert len(searches) == 1
    assert len(sends) == 2
    assert sends[1][:2] == ("202", "union-test")
    assert sends[1][-1] == "union_id"
    assert "合成回答[1]" in sends[1][2] and "参考文档\n[1] 合成参考.pdf" in sends[1][2]
    assert replay_hashes(store) == {
        hashlib.sha256(f"202\0{event_id}".encode()).hexdigest() for event_id in ("Q1", "Q2")
    }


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
    monkeypatch.setattr(SagClient, "sources", lambda _: sources("s1"))
    monkeypatch.setattr(SagClient, "ask", lambda *_: sag_response())
    monkeypatch.setattr(SagClient, "citation_documents", lambda *_: {})
    role = store.create_role("短 ID 回调")
    add_member(store, role["role_id"], "13800000001", "user-test")
    public, _, _, main_channel = create_apps(replace(config, kb=kb), store)
    try:
        with TestClient(public) as client:
            assert post_event(client, kb, app_id=73821).status_code == 200
            assert post_event(client, kb, "wrong-app", app_id=73822).status_code == 401
            wait_for(lambda: bool(sends))
    finally:
        main_channel.close()
    assert sends == [(api_app_id, "user-test")]
    assert any("appId=73822" in message for message in caplog.messages)


def test_knowledge_robot_can_enable_and_validate_callbacks_without_manual_short_id(config, store, monkeypatch):
    kb = replace(config.kb, enabled=False, callback_app_id="73821")
    config = replace(config, kb=kb)
    new_app_id = "00000000-0000-4000-8000-000000000303"
    session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
    monkeypatch.setattr(SagClient, "sources", lambda _: [])
    _, admin, _, channel = create_apps(config, store)
    try:
        with TestClient(admin) as client:
            client.cookies.set("sid", session["sid"])
            response = client.post(ADMIN + "/config", headers={"X-CSRF-Token": session["csrf"]},
                                   json={"enabled": True, "payload": {"app_id": new_app_id}})
            assert response.status_code == 200, response.text
            assert not {"callback_app_id", "api_base", "api_url"} & response.json()["config"]["values"].keys()
    finally:
        channel.close()

    public, _, _, channel = create_apps(config, store)
    try:
        with TestClient(public) as web:
            for app_id in (74222, new_app_id):
                assert post_event(web, kb, app_id=app_id, event_type="callback:group").status_code == 200
            for app_id in (config.app_id, "00000000-0000-4000-8000-000000000404"):
                assert post_event(web, kb, app_id=app_id, event_type="callback:group").status_code == 401
            assert post_event(web, config, app_id=74222, event_type="callback:group").status_code == 401
    finally:
        channel.close()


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
    store.upsert_delivery_target("13800000006", "binding-only", platform="zdxlz")
    add_member(store, main_role["role_id"], "13800000007", "unusable")
    store.conn.execute("UPDATE delivery_target SET usable = 0 WHERE phone = ?", ("13800000007",))
    try:
        with TestClient(public):
            assert repository.member("user-test", "").phone == "13800000001"
            assert repository.member("", "other-union").phone == "13800000002"
            for user, union in [("unbound", ""), ("wecom-only", ""), ("disabled-user", ""),
                                ("user-test", "other-union"), ("other-union", ""), ("departed-user", ""),
                                ("binding-only", ""), ("unusable", "")]:
                assert repository.member(user, union) is None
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
                result = SimpleNamespace(rowcount=cursor.rowcount, fetchall=lambda: rows,
                                         fetchone=lambda: rows[0] if rows else None)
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
                "SELECT event_hash, created_at FROM kb_question_log WHERE event_hash = %s",
                (event_hash,),
            )
            return cursor.fetchone()

    with pymysql.connect(**connect) as raw:
        state = SimpleNamespace(conn=LockedConnection(raw), lock=lock, now_str=store.now_str)
        repo = KnowledgeBotStore(state)
        repo.init_schema()
        assert repo.scopes() == {}
        KnowledgeBotStore(store).replace_scope("s1", "allow_only", [], [
            {"phone": "13800000001", "name": "测试成员"},
        ], "test-admin")
        barrier = threading.Barrier(3, timeout=5)

        def claim():
            barrier.wait()
            return repo.claim(event_hash)

        def access():
            barrier.wait()
            member = repo.member("user-test", "")
            return repo.allowed_sources(member, ["s1", "new"])

        with ThreadPoolExecutor(max_workers=3) as workers:
            claims = [workers.submit(claim), workers.submit(claim)]
            authorization = workers.submit(access)
            assert sorted(claim.result(timeout=5) for claim in claims) == [False, True]
            assert authorization.result(timeout=5) == ["s1"]
            assert read_from_new_connection()["event_hash"] == event_hash


def test_permission_denial_and_sag_failure_each_send_one_safe_reply(config, store, monkeypatch):
    sent, queries = [], []

    def fail_search(self, query, source_ids):
        queries.append(source_ids)
        raise httpx.ConnectError("内部数据不得出现在回复")

    def send(self, recipient, text, idem_key, receive_type="user"):
        sent.append((recipient, text))
        return SendResult(True, "sent")

    monkeypatch.setattr(SagClient, "sources", lambda _: sources("s1"))
    monkeypatch.setattr(SagClient, "ask", fail_search)
    monkeypatch.setattr(ZdxlzChannel, "send_text", send)
    public, _, _, main_channel = create_apps(config, store)
    role = store.create_role("已授权")
    add_member(store, role["role_id"], "13800000001", "user-test")
    KnowledgeBotStore(store).replace_scope("s1", "all_except", [], [], "admin")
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
    assert "尚未开通" in sent[0][1]
    assert "稍后再试" in sent[1][1] and "内部数据" not in sent[1][1]


def test_agent_reply_formats_only_actual_citations_and_denies_out_of_scope(config, store, monkeypatch):
    looked_up = []

    def ask(self, query, sources):
        assert sources == ["s1", "s2"]
        if query == "out of scope":
            return {**sag_response("s3"), "output": "未引用的越权证据也必须拦截"}
        if query == "请问你是谁":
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

    monkeypatch.setattr(SagClient, "sources", lambda _: sources("s1", "s2"))
    monkeypatch.setattr(SagClient, "ask", ask)
    monkeypatch.setattr(SagClient, "citation_documents", filenames)
    role = store.create_role("跨两个信源")
    add_member(store, role["role_id"], "13800000001", "user-test")
    repo = KnowledgeBotStore(store)
    repo.replace_scope("s1", "all_except", [], [], "admin")
    repo.replace_scope("s2", "all_except", [], [], "admin")
    sent = []
    monkeypatch.setattr(ZdxlzChannel, "send_text", lambda self, user, text, *args, **kwargs: (
        sent.append(text) or SendResult(True, "sent")
    ))
    public, _, _, channel = create_apps(config, store)
    try:
        with TestClient(public) as client:
            assert post_event(client, config.kb).status_code == 200
            wait_for(lambda: len(sent) == 1)
            assert sent[0] == "两条合成依据[1]\n\n第二段[2]\n\n参考文档\n[1] 合成来源-s1.pdf\n[2] 合成来源-s2.pdf"
            assert post_event(client, config.kb, "Q2", question="out of scope").status_code == 200
            wait_for(lambda: len(sent) == 2)
            assert "越权证据" not in sent[1] and "稍后再试" in sent[1]
            assert post_event(client, config.kb, "Q3", question="请问你是谁").status_code == 200
            wait_for(lambda: len(sent) == 3)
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
        retrieved = bot._retrieve("question", ["s1"])
        answer = bot._format_answer_with_refs(retrieved)
    finally:
        sag.close()
    assert retrieved.used_sources == ("s1",) and looked_up == [("s1", [1, 2, 3])]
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
        retrieved = bot._retrieve("question", ["s1", "s2"])
        answer = bot._format_answer_with_refs(retrieved)
    finally:
        sag.close()
    assert retrieved.used_sources == ("s1", "s2")
    assert answer.endswith("参考文档\n[1] Policy.pdf\n[2] Policy.pdf")


def test_super_admin_overview_scope_and_csrf(config, store, monkeypatch):
    password = "Test-Password-2026"
    super_session = store.create_admin_session(store.upsert_admin_user("admin", password))
    sub_session = store.create_admin_session(store.upsert_admin_user("kb-test-sub", password))
    monkeypatch.setattr(SagClient, "sources", lambda _: sources("s1", "private", "deny-all", "untouched"))
    public, admin, _, channel = create_apps(config, store)
    repo = KnowledgeBotStore(store)
    role = store.create_role("量密角色")
    for phone, user, path in (
        ("13800000001", "child", "公司/办公组/下级"),
        ("13800000002", "direct", "公司/办公组"),
        ("13800000003", "similar", "公司/办公组二"),
        ("13800000004", "picked", "公司/其他组"),
        ("13800000005", "same-name", "另一公司/办公组"),
    ):
        add_member(store, role["role_id"], phone, user)
        store.conn.execute("UPDATE member SET dept_path = ? WHERE phone = ?", (path, phone))

    # 部门候选取本地可用量密绑定，排除未绑、停用、离职和仅企业微信激活的名册行。
    for index, branch in enumerate(("未激活", "停用", "离职", "企微绑定"), start=6):
        phone = f"138000000{index:02d}"
        store.add_role_member(role["role_id"], phone, branch)
        store.conn.execute("UPDATE member SET dept_path = ? WHERE phone = ?", (f"公司/{branch}", phone))
        if branch != "未激活":
            store.upsert_delivery_target(phone, f"user-{index}", platform="wecom" if branch == "企微绑定" else "zdxlz")
        if branch == "停用":
            store.conn.execute("UPDATE member SET enabled = 0 WHERE phone = ?", (phone,))
        if branch == "离职":
            store.conn.execute("UPDATE member SET is_left_org = 1 WHERE phone = ?", (phone,))

    # 已保存的官方部门 ID 与同路径规则在编辑时继续可用。
    repo.replace_scope("private", "allow_only", [{"dept_id": "dept-1", "name": "办公组", "path": "公司/办公组"}],
                       [], "admin")
    common = {"department_ids": ["公司/办公组"], "members": [{"phone": "13800000004", "name": "选中成员"}]}

    def allowed(user):
        return repo.allowed_sources(repo.member(user, ""), ["s1", "private", "deny-all", "untouched"])
    try:
        with TestClient(public), TestClient(admin) as client:
            assert client.get(ADMIN).status_code == 401
            client.cookies.set("sid", sub_session["sid"])
            headers = {"X-CSRF-Token": sub_session["csrf"]}
            for verb, tail in (("GET", ""), ("GET", "/scope-options"), ("POST", "/config"),
                               ("POST", "/test"), ("PUT", "/scope")):
                assert client.request(verb, ADMIN + tail, headers=headers, json={}).status_code == 403
            assert "knowledge_bot_enabled" not in client.get("/api/admin/me").json()
            client.cookies.set("sid", super_session["sid"])
            assert client.get("/api/admin/me").json()["knowledge_bot_enabled"] is True
            response = client.get(ADMIN)
            data = response.json()
            assert response.headers["Cache-Control"] == "no-store"
            assert data["sag_status"] == "connected"
            assert data["sources"][0]["document_count"] == 2
            assert set(data["scopes"]) == {"private"}
            assert "recent" not in data and "grants" not in data
            options = client.get(ADMIN + "/scope-options")
            assert options.headers["Cache-Control"] == "no-store"
            assert {m["phone"] for m in options.json()["members"]} == {f"1380000000{i}" for i in range(1, 6)}
            company = next(node for node in options.json()["departments"] if node["path"] == "公司")
            assert company["count"] == 4
            assert {node["name"] for node in company["children"]} == {"办公组", "办公组二", "其他组"}
            assert next(node for node in company["children"] if node["name"] == "办公组")["count"] == 2
            assert repo.allowed_sources(repo.member("picked", ""), ["private"]) == []
            assert allowed("child") == ["private"]
            assert client.put(ADMIN + "/scope", json={"source_id": "s1", "mode": "allow_only"}).status_code == 403
            assert client.post(ADMIN + "/config", json={"enabled": False}).status_code == 403
            assert client.post(ADMIN + "/test", json={}).status_code == 403
            headers = {"X-CSRF-Token": super_session["csrf"]}
            assert client.put(ADMIN + "/scope", headers=headers, json={
                "source_id": "unknown", "mode": "allow_only",
            }).status_code == 404
            assert client.put(ADMIN + "/scope", headers=headers, json={
                "source_id": "s1", "mode": "all_except", "department_ids": ["missing"],
            }).status_code == 400
            assert client.put(ADMIN + "/scope", headers=headers, json={
                "source_id": "s1", "mode": "all_except", "members": [{"phone": "13800000006"}],
            }).status_code == 400
            for source, mode, selected in (
                ("s1", "all_except", common), ("private", "allow_only", {**common, "department_ids": ["dept-1"]}),
                ("deny-all", "allow_only", {}),
            ):
                response = client.put(ADMIN + "/scope", headers=headers, json={
                    "source_id": source, "mode": mode, **selected,
                })
                assert response.status_code == 200, response.text
            assert client.get(ADMIN).json()["scopes"]["s1"]["departments"] == [
                {"dept_id": "公司/办公组", "name": "办公组", "path": "公司/办公组"},
            ]
            assert repo.scope("private")["departments"][0]["dept_id"] == "dept-1"
            for user in ("direct", "child", "picked"):
                assert allowed(user) == ["private"]
            for user in ("similar", "same-name"):
                assert allowed(user) == ["s1"]
            assert any(row["action"] == "kb.scope.replace" for row in store.list_audit_logs())
    finally:
        channel.close()


def test_new_catalog_source_is_denied_by_default_and_revocation_applies_before_reply(config, store, monkeypatch):
    role = store.create_role("普通成员")
    add_member(store, role["role_id"], "13800000001", "user-test")
    catalog, searched, replies = ["initial"], [], []
    repo = KnowledgeBotStore(store)
    repo.replace_scope("initial", "all_except", [], [], "admin")
    monkeypatch.setattr("app.kb.bot._SOURCE_CACHE_SECONDS", 0)
    monkeypatch.setattr(SagClient, "sources", lambda _: sources(*catalog))

    def ask(_self, question, source_ids):
        searched.append(source_ids)
        if question == "撤权":
            repo.replace_scope("future", "allow_only", [], [], "admin")
        return {"output": "合成问答", "citations": []}

    def send(_self, _recipient, reply, _event, **_kwargs):
        replies.append(reply)
        return SendResult(True, "sent")

    monkeypatch.setattr(SagClient, "ask", ask)
    monkeypatch.setattr(ZdxlzChannel, "send_text", send)
    public, _, _, channel = create_apps(config, store)
    try:
        with TestClient(public) as web:
            assert post_event(web, config.kb).status_code == 200
            wait_for(lambda: len(replies) == 1)
            # 未显式授权的新信源默认不可查
            catalog.append("future")
            assert post_event(web, config.kb, "Q2", question="未授权新信源探测").status_code == 200
            wait_for(lambda: len(replies) == 2)
            assert "future" not in repo.scopes()
            # 显式授权后可查，且查询中途撤权在发送前立刻拦截
            repo.replace_scope("future", "all_except", [], [], "admin")
            assert post_event(web, config.kb, "Q3", question="撤权").status_code == 200
            wait_for(lambda: len(replies) == 3)
            assert searched == [["initial"], ["initial"], ["initial", "future"]]
            assert replies[:2] == ["合成问答", "合成问答"]
            assert "尚未开通" in replies[2]
    finally:
        channel.close()


def test_config_encryption_probe_and_restart(config, store, monkeypatch):
    kb = replace(config.kb, enabled=False, callback_app_id="73821")
    config = replace(config, kb=kb)
    pending_main_id = "pending-main-id"
    calls = []

    def token_probe(self):
        calls.append(("token", self.config.app_id, self.config.app_secret, self.config.api_base))
        return "mock-channel-token"

    def sag_probe(self):
        calls.append(("sag", self._base, self._user))
        return []

    monkeypatch.setattr(ZdxlzChannel, "get_access_token", token_probe)
    monkeypatch.setattr(SagClient, "sources", sag_probe)

    def no_send(*_args, **_kwargs):
        pytest.fail("测试连接不能发送消息")

    monkeypatch.setattr(ZdxlzChannel, "send_text", no_send)
    session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
    headers = {"X-CSRF-Token": session["csrf"]}
    cc = ChannelConfigStore(store.conn, store.lock, config.data_dir)
    cc.save("zdxlz", {"app_id": pending_main_id, "app_secret": "pending-main-secret",
                     "encrypt_key": "pending-main-key", "verify_token": "pending-main-token"},
            now_str=store.now_str())
    public, admin, _, channel = create_apps(config, store)
    try:
        with TestClient(public) as web, TestClient(admin) as client:
            client.cookies.set("sid", session["sid"])
            overview = client.get(ADMIN).json()
            assert overview["callback_url"] == config.public_base_url + CALLBACK
            assert overview["config"]["values"]["app_secret"] == "****"
            calls.clear()
            response = client.post(ADMIN + "/test", headers=headers, json={
                "payload": {"app_secret": "draft-probe-secret", "api_url": "http://draft.test", "sag_user": LOGIN},
            })
            assert response.json() == {"connected": True, "checks": {"zdxlz": True, "sag": True}}
            assert calls == [
                ("token", kb.app_id, "draft-probe-secret", kb.api_base),
                ("sag", "http://draft.test/api/v1", LOGIN),
            ]
            assert cc.read("kb") is None
            assert not any(row["action"] == "kb.config.save" for row in store.list_audit_logs())
            for key, value in (("app_id", config.app_id), ("callback_app_id", config.app_id),
                               ("app_secret", config.app_secret), ("verify_token", config.verify_token),
                               ("encrypt_key", config.encrypt_key), ("app_id", pending_main_id)):
                response = client.post(ADMIN + "/config", headers=headers, json={
                    "enabled": True, "payload": {key: value},
                })
                assert response.status_code == 400, response.text
                assert "冲突" in response.text
            assert cc.read("kb") is None
            response = client.post(ADMIN + "/config", headers=headers, json={
                "enabled": True, "payload": {"app_secret": "synthetic-secret-new", "sag_user": "SAG 联调新账号"},
            })
            assert response.status_code == 200, response.text
            saved = response.json()
            assert saved["restart_required"] and saved["config"]["restart_required"]
            assert saved["config"]["values"]["app_secret"] == "synt****-new"
            assert "synthetic-secret-new" not in response.text
            assert web.get(CALLBACK).status_code == 404
            row = store.conn.execute("SELECT payload FROM channel_config WHERE channel = 'kb'").fetchone()
            blob = row["payload"]
            assert blob.startswith("v1:") and "synthetic-secret-new" not in blob
            assert decrypt_json(cc.key, blob, aad="kb")["app_secret"] == "synthetic-secret-new"
            with pytest.raises(ValueError):
                decrypt_json(cc.key, blob, aad="zdxlz")
            assert client.post(ADMIN + "/config", headers=headers, json={
                "payload": {"app_secret": "  ", "verify_token": "", "api_url": ""},
            }).status_code == 200
            assert cc.read("kb")["app_secret"] == "synthetic-secret-new"
            assert cc.read("kb")["verify_token"] == kb.verify_token
            assert cc.read("kb")["api_url"] == kb.api_url
            assert cc.read_active_channel() is None
            audit = next(row for row in store.list_audit_logs() if row["action"] == "kb.config.save")
            assert audit["username"] == "admin" and audit["target_id"] == "kb"
            assert "synthetic-secret-new" not in audit["detail"] and kb.verify_token not in audit["detail"]

        # 以空的知识库环境配置重建，验证凭据、回调和启用开关均从库读回。
        public, admin, _, restarted = create_apps(replace(config, kb=KnowledgeBotConfig()), store)
        try:
            with TestClient(public) as web, TestClient(admin) as client:
                client.cookies.set("sid", session["sid"])
                assert client.get(ADMIN).json()["config"]["running"] is True
                assert web.get(CALLBACK + "?echostr=probe").text == "probe"
                assert post_event(web, kb, app_id=202).status_code == 401
                assert post_event(web, kb, app_id=73821, event_type="callback:group").status_code == 200
                assert client.post(ADMIN + "/config", headers=headers, json={"enabled": False}).status_code == 200
                assert web.get(CALLBACK).status_code == 200
        finally:
            restarted.close()
        disabled, _, _, restarted = create_apps(replace(config, kb=replace(kb, enabled=True)), store)
        try:
            with TestClient(disabled) as web:
                assert web.get(CALLBACK).status_code == 404
        finally:
            restarted.close()
    finally:
        channel.close()


def test_replay_cleanup_keeps_seven_day_window_and_recent_duplicates(store, monkeypatch):
    now = store.now()
    monkeypatch.setattr(store, "_now_fn", lambda: now)
    repo = KnowledgeBotStore(store)
    repo.init_schema()
    for event, age in (("old", timedelta(days=7, seconds=1)), ("boundary", timedelta(days=7)),
                       ("fresh", timedelta(days=1))):
        event_hash = hashlib.sha256(event.encode()).hexdigest()
        store.conn.execute("INSERT INTO kb_question_log(event_hash, created_at) VALUES (?, ?)",
                           (event_hash, format_dt(store.now() - age)))
    assert repo.cleanup_replays() == 1
    assert replay_hashes(store) == {hashlib.sha256(event.encode()).hexdigest() for event in ("boundary", "fresh")}
    assert not repo.claim(hashlib.sha256(b"fresh").hexdigest())
    assert repo.claim(hashlib.sha256(b"old").hexdigest())


def test_legacy_grants_and_replay_schema_migrate_without_losing_deduplication(store):
    role = store.create_role("原有信源授权角色")
    add_member(store, role["role_id"], "13800000001", "legacy-user")
    repo = KnowledgeBotStore(store)
    repo.init_schema()
    store.conn.execute(
        "CREATE TABLE IF NOT EXISTS kb_source_grant (role_id VARCHAR(64) NOT NULL, "
        "source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL, PRIMARY KEY (role_id, source_id)) "
        "ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4"
    )
    store.conn.executemany("INSERT INTO kb_source_grant(role_id, source_id) VALUES (?, ?)", [
        (role["role_id"], "legacy-private"), ("", "legacy-global"), ("deleted", "legacy-empty"),
    ])
    store.conn.execute(
        "ALTER TABLE kb_question_log DROP INDEX ix_kb_event_created_at, "
        "ADD COLUMN question_length SMALLINT UNSIGNED NOT NULL, ADD COLUMN elapsed_ms INT NOT NULL DEFAULT 0, "
        "ADD COLUMN source_ids JSON NOT NULL, ADD COLUMN status VARCHAR(24) NOT NULL"
    )
    event_hash = hashlib.sha256(b"legacy-replay").hexdigest()
    store.conn.execute("INSERT INTO kb_question_log(event_hash, created_at, question_length, source_ids, status) "
                       "VALUES (?, ?, 5, '[]', 'answered')", (event_hash, store.now_str()))
    repo = KnowledgeBotStore(store)
    repo.init_schema()
    assert repo.scopes()["legacy-private"]["members"][0]["phone"] == "13800000001"
    assert repo.scopes()["legacy-global"]["mode"] == "all_except"
    assert repo.scopes()["legacy-empty"] == {"mode": "allow_only", "departments": [], "roles": [], "members": []}
    assert not repo.claim(event_hash)
    columns = store.conn.execute("SHOW COLUMNS FROM kb_question_log").fetchall()
    assert {row["Field"] for row in columns} == {"id", "created_at", "event_hash"}
    repo.replace_scope("legacy-private", "all_except", [], [], "test-admin")
    assert KnowledgeBotStore(store).scopes()["legacy-private"]["mode"] == "all_except"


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
    disabled = KnowledgeBotConfig.from_env()
    assert disabled.enabled is False
    assert disabled.api_url == "http://127.0.0.1:8000"
    assert disabled.sag_user == " 固定账号 "
    assert disabled.app_id == ""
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
    monkeypatch.setattr(SagClient, "sources", lambda _: [])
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
                assert client.get(ADMIN).json()["config"]["running"] is False
                assert client.get("/api/admin/me").json()["knowledge_bot_enabled"] is True
        finally:
            main_channel.close()


@pytest.fixture
def managed_sag(config, store):
    @contextmanager
    def open_admin(respond):
        def transport(request):
            if request.url.path == "/api/v1/auth/login":
                assert request.method == "POST"
                assert json.loads(request.content) == {"name": LOGIN}
                return httpx.Response(200, json={"access_token": "local-test-token"})
            assert request.headers["Authorization"] == "Bearer local-test-token"
            return respond(request)

        _, admin, _, main_channel = create_apps(config, store)
        management = admin.state.kb_management
        management.bot.sag.close()
        session = store.create_admin_session(store.upsert_admin_user("admin", "Test-Password-2026"))
        headers = {"X-CSRF-Token": session["csrf"]}
        try:
            with httpx.Client(transport=httpx.MockTransport(transport)) as http:
                management.bot.sag = SagClient(config.kb.api_url, config.kb.sag_user, http=http)
                client = TestClient(admin)
                client.cookies.set("sid", session["sid"])
                try:
                    yield client, headers, management
                finally:
                    client.close()
        finally:
            main_channel.close()

    return open_admin


def test_sag_source_lifecycle_invalidates_cache_and_cleans_scope_after_job_succeeds(store, managed_sag):
    catalog = {"existing": sources("existing")[0]}
    jobs = {}
    seen = []

    def respond(request):
        path = request.url.path.removeprefix("/api/v1")
        seen.append((request.method, path))
        if (request.method, path) == ("GET", "/sources"):
            return httpx.Response(200, json=list(catalog.values()))
        if (request.method, path) == ("POST", "/sources"):
            assert json.loads(request.content) == {"name": "新资料", "description": "简介", "connector_kind": "file_upload"}
            result = {**sources("new")[0], "name": "新资料", "description": "简介", "status": "active"}
            catalog["new"] = result
            return httpx.Response(201, json=result)
        if (request.method, path) == ("PATCH", "/sources/new"):
            body = json.loads(request.content)
            assert body == {"name": "改名", "description": ""}
            catalog["new"].update(body)
            return httpx.Response(200, json=catalog["new"])
        if (request.method, path) == ("DELETE", "/sources/new"):
            jobs["delete-source"] = {"id": "delete-source", "status": "queued"}
            catalog["new"]["status"] = "deleting"
            return httpx.Response(202, json=jobs["delete-source"])
        if path == "/jobs/delete-source":
            return httpx.Response(200, json=jobs["delete-source"])
        if (request.method, path) == ("DELETE", "/sources/existing"):
            if seen.count(("DELETE", "/sources/existing")) == 1:
                catalog["existing"]["status"] = "deleting"
                raise httpx.ReadTimeout("SAG accepted the request before the response timed out", request=request)
            del catalog["existing"]
            return httpx.Response(202, json={"id": "delete-existing", "status": "succeeded"})
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    repo = KnowledgeBotStore(store)
    with managed_sag(respond) as (client, headers, manager):
        assert manager.bot._catalog() == ["existing"]
        assert client.post(ADMIN + "/sources", headers=headers, json={
            "name": "新资料", "description": "简介",
        }).status_code == 201
        assert manager.bot._catalog() == ["existing", "new"]
        assert client.put(ADMIN + "/sources/new", headers=headers, json={
            "name": "改名", "description": "",
        }).json()["source"]["name"] == "改名"
        repo.replace_scope("new", "allow_only", [], [], "admin")
        store.conn.execute(
            "CREATE TABLE IF NOT EXISTS kb_source_grant (role_id VARCHAR(64) NOT NULL, "
            "source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL, PRIMARY KEY (role_id, source_id)) "
            "ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4"
        )
        store.conn.execute("INSERT INTO kb_source_grant(role_id, source_id) VALUES ('', 'new')")
        assert client.delete(ADMIN + "/sources/new", headers=headers).json()["job"]["status"] == "queued"
        assert manager.bot._catalog() == ["existing"]
        assert repo.scopes()["new"]["mode"] == "allow_only"
        manager.reconcile()
        assert "new" in repo.scopes()
        jobs["delete-source"]["status"] = "succeeded"
        del catalog["new"]
        restarted = KnowledgeManagement(manager.settings, manager.repository, manager.bot, manager.startup)
        restarted.reconcile()
        assert "new" not in KnowledgeBotStore(store).scopes()
        assert ("GET", "/jobs/delete-source") in seen
        repo.replace_scope("existing", "allow_only", [], [], "admin")
        assert client.delete(ADMIN + "/sources/existing", headers=headers).status_code == 503
        assert "existing" in repo.scopes()
        restarted.reconcile()
        assert "existing" not in repo.scopes()
        assert seen.count(("DELETE", "/sources/existing")) == 2
    actions = {row["action"]: row for row in store.list_audit_logs() if row["target_id"] == "new"}
    assert {"kb.source.create", "kb.source.update", "kb.source.delete", "kb.source.delete.completed"} <= actions.keys()
    assert all(row["username"] == "admin" for row in actions.values())
    assert "简介" not in actions["kb.source.create"]["detail"]


def test_sag_upload_listing_and_delete_validate_format_size_and_pdf_warnings(store, managed_sag, monkeypatch):
    monkeypatch.setattr("app.kb.management.MAX_FILE_BYTES", 32)
    uploads = []
    documents = {
        "scan": {"id": "scan", "source_id": "s1", "filename": "扫描件.PDF", "status": "ready", "chunk_count": 0,
                 "event_count": 0, "updated_at": "2026-12-03T02:00:00Z"},
        "failed": {"id": "failed", "source_id": "s1", "filename": "解析失败.pdf", "status": "failed",
                   "error_stage": "parse", "error": "无法读取文件内容"},
        "normal": {"id": "normal", "source_id": "s1", "filename": "可查询.pdf", "status": "ready", "chunk_count": 4},
    }
    upstream_path = "/api/v1/sources/s1/documents"

    def respond(request):
        if request.method == "GET" and request.url.path == upstream_path:
            return httpx.Response(200, json=list(documents.values()))
        if request.method == "POST" and request.url.path == upstream_path:
            assert "multipart/form-data; boundary=" in request.headers["content-type"]
            assert request.content.count(b'name="file"') == 1
            filename = "one.MD" if b'filename="one.MD"' in request.content else "two.csv"
            assert b"test document" in request.content
            uploads.append(filename)
            document = {"id": f"upload-{len(uploads)}", "source_id": "s1", "filename": filename, "status": "pending"}
            documents[document["id"]] = document
            return httpx.Response(201, json=document)
        if request.method == "DELETE" and request.url.path == upstream_path + "/normal":
            del documents["normal"]
            return httpx.Response(202, json={"id": "doc-delete", "status": "queued"})
        pytest.fail(f"unexpected SAG request: {request.method} {request.url.path}")

    path = ADMIN + "/sources/s1/documents"
    with managed_sag(respond) as (client, headers, _manager):
        assert client.post(path, headers=headers, files=[
            ("files", ("one.MD", b"test document")), ("files", ("unsafe.exe", b"no")),
        ]).status_code == 400
        assert client.post(path, headers=headers, files={"files": ("large.pdf", b"x" * 33)}).status_code == 413
        assert client.post(path, headers=headers, files={"wrong": ("one.MD", b"test document")}).status_code == 400
        truncated = (b'--batch\r\nContent-Disposition: form-data; name="files"; filename="one.MD"\r\n\r\ndata\r\n'
                     b'--batch\r\nContent-Disposition: form-data; name="files"; filename="two.csv"\r\n\r\n')
        assert client.post(path, content=truncated, headers={
            **headers, "Content-Type": "multipart/form-data; boundary=batch",
        }).status_code == 400
        assert uploads == []
        response = client.post(path, headers=headers, files=[
            ("files", ("one.MD", b"test document")), ("files", ("two.csv", b"test document")),
        ])
        assert response.status_code == 201, response.text
        assert [r["document"]["id"] for r in response.json()["results"]] == ["upload-1", "upload-2"]
        assert uploads == ["one.MD", "two.csv"]
        items = {doc["id"]: doc for doc in client.get(path).json()["documents"]}
        assert "疑似纯图片扫描件" in items["scan"]["warning"]
        assert items["scan"]["event_count"] == 0 and items["scan"]["updated_at"].startswith("2026-12-03")
        assert "未提取到有效文字" in items["failed"]["warning"] and items["failed"]["error"] == "无法读取文件内容"
        assert items["normal"]["warning"] is None
        assert client.delete(path + "/normal", headers=headers).status_code == 202
        assert "normal" not in {doc["id"] for doc in client.get(path).json()["documents"]}
    actions = store.list_audit_logs()
    uploads = [json.loads(row["detail"]) for row in actions if row["action"] == "kb.document.upload"]
    assert {item["filename"] for item in uploads} == {"one.MD", "two.csv"}
    assert all(item["source_id"] == "s1" for item in uploads)
    deletion = next(json.loads(row["detail"]) for row in actions if row["action"] == "kb.document.delete")
    assert deletion == {"source_id": "s1", "filename": "可查询.pdf", "document_id": "normal"}
    assert not any("test document" in (row["detail"] or "") for row in actions)


def test_replacement_never_deletes_old_until_new_document_has_queryable_chunks(store, managed_sag):
    source_path = "/api/v1/sources/s1/documents"
    documents = {"old": {"id": "old", "source_id": "s1", "filename": "旧制度.md", "status": "ready"}}
    calls = []
    job_status = "queued"

    def respond(request):
        if request.method == "GET" and request.url.path == source_path:
            return httpx.Response(200, json=list(documents.values()))
        if request.method == "GET" and request.url.path.startswith(source_path + "/"):
            target = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=documents[target])
        if request.method == "POST" and request.url.path == source_path:
            calls.append("upload")
            if b"reject.md" in request.content:
                return httpx.Response(422, json={"error": {"message": "不接受该文件"}})
            doc_id = f"new-{calls.count('upload')}"
            doc = {"id": doc_id, "source_id": "s1", "filename": "新制度.pdf", "status": "pending", "chunk_count": 0}
            documents[doc_id] = doc
            return httpx.Response(201, json=doc)
        if request.method == "DELETE" and request.url.path == source_path + "/old":
            calls.append("delete-old")
            assert documents["new-4"]["status"] == "ready" and documents["new-4"]["chunk_count"] == 2
            documents["old"]["status"] = "deleting"
            return httpx.Response(202, json={"id": "delete-old", "status": "queued"})
        if request.url.path == "/api/v1/jobs/delete-old":
            return httpx.Response(200, json={"id": "delete-old", "status": job_status})
        pytest.fail(f"unexpected SAG request: {request.method} {request.url.path}")

    path = ADMIN + "/sources/s1/documents"
    with managed_sag(respond) as (client, headers, manager):
        url = path + "/old/replace"
        assert client.post(url, headers=headers, files={"file": ("reject.md", b"x")}).status_code == 422
        assert calls == ["upload"] and documents["old"]["status"] == "ready"
        assert client.post(url, headers=headers, files={"file": ("new.pdf", b"x")}).status_code == 202
        assert client.post(url, headers=headers, files={"file": ("retry.pdf", b"x")}).status_code == 409
        manager.reconcile()
        assert "delete-old" not in calls
        documents["new-2"]["status"] = "failed"
        manager.reconcile()
        assert "delete-old" not in calls and documents["old"]["status"] == "ready"
        assert client.post(url, headers=headers, files={"file": ("scan.pdf", b"x")}).status_code == 202
        documents["new-3"]["status"] = "ready"
        manager.reconcile()
        old = next(doc for doc in client.get(path).json()["documents"] if doc["id"] == "old")
        assert "疑似纯图片扫描件" in old["replacement"]["error"]
        assert "delete-old" not in calls
        assert client.post(url, headers=headers, files={"file": ("final.pdf", b"x")}).status_code == 202
        documents["new-4"].update(status="ready", chunk_count=2)
        restarted = KnowledgeManagement(manager.settings, manager.repository, manager.bot, manager.startup)
        restarted.reconcile()
        assert calls == ["upload", "upload", "upload", "upload", "delete-old"]
        old = next(doc for doc in client.get(path).json()["documents"] if doc["id"] == "old")
        assert old["replacement"]["stage"] == "deleting_old"
        job_status = "succeeded"
        del documents["old"]
        restarted.reconcile()
        assert restarted.store.operations(restarted.engine_key(restarted.config())) == []
    completed = next(row for row in store.list_audit_logs() if row["action"] == "kb.document.replace.completed")
    assert json.loads(completed["detail"])["filename"] == "final.pdf"


def test_lifecycle_routes_require_super_admin_and_csrf(store, managed_sag):
    sub = store.create_admin_session(store.upsert_admin_user("document-sub", "Test-Password-2026"))

    def unexpected(_request):
        pytest.fail("Unauthorized requests must not reach SAG")

    paths = [
        ("POST", "/sources", {"name": "test"}),
        ("PUT", "/sources/s1", {"name": "test"}),
        ("DELETE", "/sources/s1", None),
        ("GET", "/sources/s1/documents", None),
        ("POST", "/sources/s1/documents", None),
        ("POST", "/sources/s1/documents/d1/replace", None),
        ("DELETE", "/sources/s1/documents/d1", None),
    ]
    with managed_sag(unexpected) as (client, _headers, _manager):
        for method, tail, body in paths:
            if method != "GET":
                assert client.request(method, ADMIN + tail, json=body).status_code == 403
        client.cookies.set("sid", sub["sid"])
        headers = {"X-CSRF-Token": sub["csrf"]}
        for method, tail, body in paths:
            assert client.request(method, ADMIN + tail, headers=headers, json=body).status_code == 403
