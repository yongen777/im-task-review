"""2026-12-04 企业级知识库问答编排专项回归测试。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.channels.zdxlz import SendResult, ZdxlzChannel
from app.config import SHANGHAI_TZ, Config, KnowledgeBotConfig
from app.h5log import H5AccessLogMiddleware
from app.kb.bot import KnowledgeBot, _NO_MATCH, _QUEUED_NOTICE
from app.kb.pipeline import (
    ChatLlmClient,
    ExactAnswerCache,
    RerankClient,
    _GREETING_REPLY,
    _NO_EVIDENCE_MARKER,
    _THANKS_REPLY,
    match_greeting_reply,
)
from app.kb.routes import create_knowledge_answer_routes
from app.kb.sag import CitationDocument, RetrievedEvidence, SagClient
from app.kb.settings import KnowledgeSettings
from app.kb.storage import KnowledgeBotStore
from app.state import StateStore


class _Clock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 4, 15, 0, 0, tzinfo=SHANGHAI_TZ)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> None:
        self.current += timedelta(**kwargs)


@pytest.fixture
def env(tmp_path):
    clock = _Clock()
    cfg = Config(
        public_port=19021,
        admin_port=19014,
        public_base_url="https://tasks.example.com",
        app_id="main-app-id",
        app_secret="main-app-secret",
        verify_token="main-verify-token",
        encrypt_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY",
        data_dir=tmp_path / "data",
        kb=KnowledgeBotConfig(
            enabled=True,
            api_url="http://127.0.0.1:8000",
            sag_user="kb-admin",
            app_id="kb-app-id",
            app_secret="kb-app-secret",
            verify_token="kb-verify-token",
            encrypt_key="ZmVkY2JhOTg3NjU0MzIxMGZlZGNiYTk4NzY1NDMyMTA",
        ),
    )
    store = StateStore(now_fn=clock, data_dir=cfg.data_dir)
    repo = KnowledgeBotStore(store)
    repo.init_schema()
    role = store.create_role("测试角色", platform="zdxlz", owner_id=1)
    store.add_role_member(role["role_id"], "13800000001", "张三", owner_id=1)
    store.add_role_member(role["role_id"], "13800000002", "李四", owner_id=1)
    store.upsert_delivery_target("13800000001", "u1", platform="zdxlz", external_type="user")
    store.upsert_delivery_target("13800000002", "u2", platform="zdxlz", external_type="user")
    repo.replace_scope("s1", "all_except", [], [], "admin")
    repo.replace_scope("s2", "all_except", [], [], "admin")
    try:
        yield cfg, store, repo, clock
    finally:
        store.close()


def _make_channel(cfg: Config, sent: list[tuple[str, str]]) -> ZdxlzChannel:
    chan = ZdxlzChannel(cfg)
    chan.send_text = lambda target, text, key, receive_type="user": (  # type: ignore[method-assign]
        sent.append((target, text)) or SendResult(ok=True, result="sent")
    )
    return chan


def test_exact_greeting_short_circuit_and_no_false_positive():
    assert match_greeting_reply("你好") == _GREETING_REPLY
    assert match_greeting_reply("  你好！！  ") == _GREETING_REPLY
    assert match_greeting_reply("在吗？") == _GREETING_REPLY
    assert match_greeting_reply("谢谢！") == _THANKS_REPLY
    assert match_greeting_reply("收到。") == _THANKS_REPLY
    # 严禁误伤真实业务提问
    assert match_greeting_reply("你好，请问春促全屋光纤活动怎么办理？") is None
    assert match_greeting_reply("谢谢，再问一下老旧小区豁免条款") is None
    assert match_greeting_reply("你好吗政策文件在哪里") is None
    assert match_greeting_reply("请帮我查一下收到货后的退单流程") is None


def test_sag_stateless_search_stream_multi_source_and_early_close():
    calls: list[tuple[str, dict]] = []
    consumed_summary = {"flag": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "jwt-tok"})
        if request.url.path.endswith("/search/stream"):
            body = json.loads(request.content.decode("utf-8"))
            calls.append((request.url.path, body))
            batch = body["source_ids"]
            result_payload = {
                "query": body["query"],
                "sections": [
                    {
                        "chunk_id": f"chk-{batch[0]}",
                        "heading": "适用条件",
                        "content": f"信源 {batch[0]} 的规则正文",
                        "score": 0.88,
                        "rank": 1,
                        "source_id": batch[0],
                        "source_name": f"库-{batch[0]}",
                    },
                    # 越权信源必须被过滤
                    {
                        "chunk_id": "chk-evil",
                        "heading": "越权",
                        "content": "未授权数据",
                        "score": 0.99,
                        "rank": 0,
                        "source_id": "unauthorized-src",
                        "source_name": "越权库",
                    },
                ],
                "events": [
                    {"id": "ev1", "document_id": f"doc-{batch[0]}", "source_id": batch[0], "chunk_id": f"chk-{batch[0]}"},
                ],
                "stats": {},
            }

            class _Stream(httpx.SyncByteStream):
                def __iter__(self):
                    yield f"event: result\ndata: {json.dumps(result_payload, ensure_ascii=False)}\n\n".encode("utf-8")
                    consumed_summary["flag"] = True
                    yield b"event: summary.delta\ndata: {\"delta\": \"should-not-read\"}\n\n"

            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                stream=_Stream(),
            )
        if request.url.path.endswith("/documents"):
            src = request.url.path.split("/")[-2]
            return httpx.Response(200, json=[{"id": f"doc-{src}", "source_id": src, "filename": f"{src}_制度.pdf"}])
        raise AssertionError(f"unexpected call: {request.method} {request.url}")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    sag = SagClient("http://sag.local", "kb-admin", http=http)
    try:
        # 12 个信源（>8）：一次请求完成，不建 thread，不消费 summary 帧
        sources_12 = [f"s{i}" for i in range(12)]
        ev = sag.search_sections("活动规则", sources_12, top_k=20)
        assert len(calls) == 1
        assert len(calls[0][1]["source_ids"]) == 12
        assert consumed_summary["flag"] is False
        assert len(ev) == 1
        assert ev[0].source_id == "s0"
        assert ev[0].filename == "s0_制度.pdf"

        # 20 个信源（>16）：自动分 2 批聚合并去重
        calls.clear()
        sources_20 = [f"s{i}" for i in range(20)]
        ev2 = sag.search_sections("活动规则", sources_20, top_k=20)
        assert len(calls) == 2
        assert len(calls[0][1]["source_ids"]) == 16
        assert len(calls[1][1]["source_ids"]) == 4
        assert {item.source_id for item in ev2} == {"s0", "s16"}
    finally:
        sag.close()
        http.close()


def test_enterprise_rag_greeting_out_of_scope_and_grounded_citations(env):
    cfg, store, repo, _ = env
    sent: list[tuple[str, str]] = []
    chan = _make_channel(cfg, sent)

    sag = MagicMock(spec=SagClient)
    sag.sources.return_value = [{"id": "s1", "name": "春促库", "status": "active"}]
    sag.search_sections.return_value = [
        RetrievedEvidence("s1", "春促库", "c1", "办理条件", "199元以上套餐可享全屋光纤免初装费。", 0.85, "d1", "01_春促规则.md"),
        RetrievedEvidence("s1", "春促库", "c2", "豁免条款", "老旧小区信用分>=650可豁免押金。", 0.81, "d2", "03_老旧小区豁免.md"),
    ]

    # 模拟 Rerank：超纲题返回极低分，业务题返回高分
    rerank = MagicMock(spec=RerankClient)
    def fake_rerank(query, docs, top_n=6):
        if "天气" in query:
            return [(0, 0.0015), (1, 0.0008)]
        return [(0, 0.88), (1, 0.72)]
    rerank.rerank.side_effect = fake_rerank

    llm = MagicMock(spec=ChatLlmClient)
    # 故意混入非法 [99] 引用，验证被剥离
    llm.synthesize.return_value = "199元以上套餐免初装费[1]；老旧小区信用分达到650分可豁免押金[2][99]。"

    bot = KnowledgeBot(
        chan, sag, repo, llm=llm, rerank=rerank, rerank_min_score=0.25,
        public_base_url=cfg.public_base_url,
    )
    try:
        member = repo.member("u1", "")
        assert member is not None

        # 1. 寒暄精确短路：0 检索、0 Rerank、0 LLM
        assert bot._reply(member, "u1", "", "你好！") == _GREETING_REPLY
        assert sag.search_sections.call_count == 0
        assert rerank.rerank.call_count == 0
        assert llm.synthesize.call_count == 0

        # 2. 库外超纲：Rerank 低于 0.25 硬拒答，0 LLM 调用
        assert bot._reply(member, "u1", "", "今天天气怎么样") == _NO_MATCH
        assert sag.search_sections.call_count == 1
        assert rerank.rerank.call_count == 1
        assert llm.synthesize.call_count == 0

        # 3. 带寒暄前缀的真实业务提问：不短路，正常检索 + 精排 + 合法引用 + 剥离 [99]
        ans = bot._reply(member, "u1", "", "你好，请问全屋光纤免初装费和老旧小区豁免条件？")
        assert "199元以上套餐免初装费[1]" in ans
        assert "[99]" not in ans
        assert "参考文档" in ans
        assert "[1] 01_春促规则.md" in ans
        assert "[2] 03_老旧小区豁免.md" in ans

        # 4. 精确缓存命中（忽略末尾问号）：不再调用 SAG / Rerank / LLM
        prev_search = sag.search_sections.call_count
        prev_llm = llm.synthesize.call_count
        ans_cached = bot._reply(member, "u1", "", "你好，请问全屋光纤免初装费和老旧小区豁免条件")
        assert ans_cached == ans
        assert sag.search_sections.call_count == prev_search
        assert llm.synthesize.call_count == prev_llm

        # 5. kb_revision 递增后缓存立即失效
        bot.invalidate_sources("s1")
        bot._reply(member, "u1", "", "你好，请问全屋光纤免初装费和老旧小区豁免条件")
        assert sag.search_sections.call_count == prev_search + 1
    finally:
        bot.close()


def test_llm_partial_no_evidence_marker_does_not_discard_grounded_answer():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        if "纯超纲" in user_msg:
            return httpx.Response(200, json={"choices": [{"message": {"content": _NO_EVIDENCE_MARKER}}]})
        return httpx.Response(200, json={"choices": [{"message": {
            "content": f"一、押金规则：五星级免收[1]。\n二、补贴标准：\n{_NO_EVIDENCE_MARKER}",
        }}]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = ChatLlmClient("https://llm.example.com/v1", "qwen-plus", "sk-test", http=http)
    try:
        assert client.synthesize("纯超纲问题", ["[1] 资料"]) is None
        partial = client.synthesize("复合问题", ["[1] 资料"])
        assert partial is not None
        assert "五星级免收[1]" in partial
        assert _NO_EVIDENCE_MARKER not in partial
    finally:
        client.close()
        http.close()


def test_rerank_downgrade_does_not_apply_min_score(env):
    """未配置 Rerank 或 Rerank 异常降级时，绝不套用 rerank_min_score 误拒。"""
    cfg, store, repo, _ = env
    chan = _make_channel(cfg, [])
    sag = MagicMock(spec=SagClient)
    sag.sources.return_value = [{"id": "s1", "name": "制度库", "status": "active"}]
    # SAG 粗排分数故意设成 0.12（低于 rerank_min_score=0.25）
    sag.search_sections.return_value = [
        RetrievedEvidence("s1", "制度库", "c1", "标题", "病假需附医院证明。", 0.12, "d1", "考勤制度.docx"),
    ]
    llm = MagicMock(spec=ChatLlmClient)
    llm.synthesize.return_value = "病假需附医院证明[1]。"

    # 场景 A：未配置 Rerank
    bot_no_rerank = KnowledgeBot(chan, sag, repo, llm=llm, rerank=None, rerank_min_score=0.25)
    try:
        member = repo.member("u1", "")
        ans = bot_no_rerank._reply(member, "u1", "", "病假需要什么证明")
        assert "病假需附医院证明[1]" in ans
    finally:
        bot_no_rerank.close()

    # 场景 B：Rerank 超时/异常降级
    broken_rerank = MagicMock(spec=RerankClient)
    broken_rerank.rerank.side_effect = httpx.ReadTimeout("timeout")
    bot_fallback = KnowledgeBot(chan, sag, repo, llm=llm, rerank=broken_rerank, rerank_min_score=0.25)
    try:
        member = repo.member("u1", "")
        ans = bot_fallback._reply(member, "u1", "", "病假需要什么证明")
        assert "病假需附医院证明[1]" in ans
    finally:
        bot_fallback.close()


def test_long_answer_h5_snapshot_and_realtime_expiry(env):
    cfg, store, repo, clock = env
    chan = _make_channel(cfg, [])
    sag = MagicMock(spec=SagClient)
    sag.sources.return_value = [{"id": "s1", "name": "制度库", "status": "active"}]
    sag.search_sections.return_value = [
        RetrievedEvidence("s1", "制度库", "c1", "详细条款", "长规则内容", 0.9, "d1", "长制度.pdf"),
    ]
    long_text = ("详细规则条款说明[1]。" * 220)  # > 1800 字
    llm = MagicMock(spec=ChatLlmClient)
    llm.synthesize.return_value = long_text

    bot = KnowledgeBot(chan, sag, repo, llm=llm, rerank=None, public_base_url=cfg.public_base_url)
    try:
        member = repo.member("u1", "")
        reply = bot._reply(member, "u1", "", "请完整列出所有规则条款")
        assert "完整回答请查看" in reply
        assert "/h5/kb-answer#" in reply
        token = reply.split("/h5/kb-answer#", 1)[1].strip()
        assert len(token) >= 40

        app = FastAPI()
        app.include_router(create_knowledge_answer_routes(repo, bot))
        app.add_middleware(H5AccessLogMiddleware, log_dir=cfg.logs_dir)
        with TestClient(app) as client:
            page = client.get("/h5/kb-answer")
            assert page.status_code == 200
            assert "知识库完整回答" in page.text
            assert "window.location.hash.slice(1)" in page.text
            assert "window.history.replaceState" in page.text
            assert 'fetch("/api/kb/answer", { headers: { "X-KB-Answer-Token": token }, cache: "no-store" })' in page.text
            assert client.get("/h5/kb-answer", params={"token": token}).status_code == 200
            assert client.get(f"/api/kb/answer/{token}").status_code == 404

            detail = client.get("/api/kb/answer", headers={"X-KB-Answer-Token": token})
            assert detail.status_code == 200
            body = detail.json()
            assert body["ok"] is True
            assert len(body["answer_text"]) > 1500
            assert body["references"][0]["name"] == "长制度.pdf"

            assert "owner_phone" not in body and "source_ids" not in body
            assert client.get("/api/kb/answer", headers={"X-KB-Answer-Token": "nonexistent-token"}).status_code == 404

            # 未运行清理任务前，推进 8 天后实时返回 410 Gone
            clock.advance(days=8)
            expired = client.get("/api/kb/answer", headers={"X-KB-Answer-Token": token})
            assert expired.status_code == 410
            assert expired.json()["code"] == "KB_ANSWER_EXPIRED"

            # 定时清理移除过期快照
            assert repo.cleanup_answer_snapshots() == 1
            assert client.get("/api/kb/answer", headers={"X-KB-Answer-Token": token}).status_code == 404
        access_log = "\n".join(path.read_text(encoding="utf-8") for path in cfg.logs_dir.glob("h5_access-*.log"))
        assert "/api/kb/answer/***" in access_log
        assert token not in access_log
    finally:
        bot.close()


def test_settings_encryption_validation_clear_and_probe(env, monkeypatch):
    cfg, store, _, _ = env
    chan = ZdxlzChannel(cfg)
    settings = KnowledgeSettings(store, cfg, chan)

    # 半配置拦截
    with pytest.raises(ValueError, match="同时填写"):
        settings.save({"llm_base_url": "https://llm.example.com/v1"}, True, "admin")

    with pytest.raises(ValueError, match="0 到 1"):
        settings.save({"rerank_min_score": "1.5"}, True, "admin")

    # 正常保存并加密
    saved = settings.save({
        "llm_base_url": "https://llm.example.com/v1",
        "llm_model": "qwen-plus",
        "llm_api_key": "sk-llm-secret-1234",
        "rerank_url": "https://llm.example.com/compatible-api/v1/reranks",
        "rerank_model": "qwen3.7-text-rerank",
        "rerank_api_key": "sk-rerank-secret-5678",
        "rerank_min_score": "0.3",
    }, True, "admin")
    assert saved.has_direct_llm and saved.has_rerank
    assert saved.rerank_min_score_value == pytest.approx(0.3)

    # 改 URL 不重填密钥时拒绝（防 SSRF 凭据外泄）
    with pytest.raises(ValueError, match="重新填写问答模型 API Key"):
        settings.save({"llm_base_url": "https://other.example.com/v1"}, True, "admin")

    # probe 分项返回
    monkeypatch.setattr(ZdxlzChannel, "get_access_token", lambda self: "tok")
    monkeypatch.setattr(SagClient, "sources", lambda self: [])
    probe_clients = []

    def ping(client):
        probe_clients.append(client._http)
        return True

    def rerank(client, _query, _docs, top_n=1):
        probe_clients.append(client._http)
        return [(0, 0.9)]

    monkeypatch.setattr(ChatLlmClient, "ping", ping)
    monkeypatch.setattr(RerankClient, "rerank", rerank)
    checks = settings.probe({})
    assert checks == {"zdxlz": True, "sag": True, "llm": True, "rerank": True}
    assert probe_clients[0] is not probe_clients[1]
    assert all(client.is_closed for client in probe_clients)

    # 清空可选 Rerank 字段平滑降级
    cleared = settings.save({"rerank_url": "", "rerank_model": ""}, True, "admin")
    assert not cleared.has_rerank
    assert cleared.rerank_api_key == ""


def test_queue_backlog_notice_for_authorized_user(env):
    cfg, store, repo, _ = env
    sent: list[tuple[str, str]] = []
    sent_evt = threading.Event()
    release = threading.Event()
    chan = ZdxlzChannel(cfg)

    def record_send(target, text, key, receive_type="user"):
        sent.append((target, text))
        if _QUEUED_NOTICE in text:
            sent_evt.set()
        return SendResult(ok=True, result="sent")

    chan.send_text = record_send  # type: ignore[method-assign]
    sag = MagicMock(spec=SagClient)
    sag.sources.return_value = [{"id": "s1", "name": "库", "status": "active"}]

    def slow_search(*args, **kwargs):
        release.wait(timeout=3)
        return [RetrievedEvidence("s1", "库", "c1", "H", "内容", 0.9, "d1", "文档.md")]

    sag.search_sections.side_effect = slow_search
    llm = MagicMock(spec=ChatLlmClient)
    llm.synthesize.return_value = "已查到结果[1]。"

    bot = KnowledgeBot(chan, sag, repo, llm=llm, max_workers=2, max_pending=16, cache_ttl_seconds=0)
    try:
        # 先塞满 2 个并发槽位
        bot.enqueue("e1", "u1", "", "问题一")
        bot.enqueue("e2", "u2", "", "问题二")
        time.sleep(0.05)
        # 再入第 3 个，验证触发排队提示（用不同用户 u2 会触发并发单人限流，用新用户 u3 验证排队提示）
        role = store.list_roles(owner_id=1, platform="zdxlz")[0]
        store.add_role_member(role["role_id"], "13800000003", "王五", owner_id=1)
        store.upsert_delivery_target("13800000003", "u3", platform="zdxlz", external_type="user")
        assert bot.enqueue("e3", "u3", "", "问题三") is True
        assert sent_evt.wait(timeout=2.0), f"expected queue notice, got {sent}"
        assert bot.enqueue("e3", "u3", "", "问题三") is True
        release.set()
    finally:
        release.set()
        bot.close()
    replies = [text for target, text in sent if target == "u3"]
    assert len(replies) == 2
    assert replies[0] == _QUEUED_NOTICE
    assert "已查到结果[1]" in replies[1]
    assert not bot.enqueue("new", "u3", "", "停机后提交")


@pytest.mark.parametrize("result", [
    [{"index": 1, "score": 0.99}],
    [{"index": 0, "score": float("nan")}],
    [{"index": True, "score": 0.99}, {"index": -1, "score": 0.9}],
    [],
])
def test_invalid_rerank_results_raise_and_use_coarse_evidence(result, env):
    from app.kb.pipeline import _parse_rerank_results

    with pytest.raises(ValueError):
        _parse_rerank_results({"results": result}, 1)
    cfg, _, repo, _ = env
    with httpx.Client(transport=httpx.MockTransport(lambda _:
        httpx.Response(200, content=json.dumps({"results": result}))
    )) as http:
        sag = MagicMock(spec=SagClient)
        sag.sources.return_value = [{"id": "s1", "status": "active"}]
        sag.search_sections.return_value = [RetrievedEvidence("s1", "库", "c", "", "证据", 0.0, "d", "文档")]
        llm = MagicMock(spec=ChatLlmClient)
        llm.synthesize.return_value = "有依据的回答[1]"
        reranker = RerankClient("https://model.example/rerank", "test-model", http=http)
        bot = KnowledgeBot(_make_channel(cfg, []), sag, repo, llm=llm, rerank=reranker, rerank_min_score=0.95)
        try:
            assert "有依据的回答[1]" in bot._reply(repo.member("u1", ""), "u1", "", "制度规则")
        finally:
            bot.close()


def test_model_config_clear_overrides_environment(env):
    from dataclasses import replace

    cfg, store, _, _ = env
    cfg = replace(cfg, kb=replace(
        cfg.kb, llm_base_url="https://old.example/v1", llm_model="old", llm_api_key="synthetic-key",
        rerank_url="https://old.example/rerank", rerank_model="old", rerank_api_key="synthetic-rerank",
    ))
    with httpx.Client() as http:
        settings = KnowledgeSettings(store, cfg, ZdxlzChannel(cfg, http_client=http))
        for operation in (lambda changes: settings.save(changes, True, "admin"), settings.probe):
            with pytest.raises(ValueError, match="重新填写问答模型 API Key"):
                operation({"llm_base_url": "https://new.example/v1"})
            with pytest.raises(ValueError, match="缺少必填项"):
                operation({"sag_user": " "})
            with pytest.raises(ValueError, match="控制字符"):
                operation({"llm_api_key": "synthetic-key\n"})
        saved = settings.save({}, True, "admin")
        assert saved.llm_key_bound_url == "https://old.example/v1"
        payload = settings.store._row("kb")["payload"]
        assert "synthetic-key" not in str(payload)
        assert "llm_key_bound_url" not in settings.view(saved, saved, False)["values"]
        cleared = settings.save(dict.fromkeys(("llm_base_url", "llm_model", "rerank_url", "rerank_model"), ""), True, "admin")
        assert not cleared.llm_api_key and not cleared.rerank_api_key
        assert settings.store.read("kb")["llm_api_key"] == "__cleared__"
        assert settings.store.read("kb")["rerank_api_key"] == "__cleared__"
        assert settings.read() == cleared
        settings.save({
            "llm_base_url": "https://new.example/v1", "llm_model": "new",
            "rerank_url": "https://new.example/rerank", "rerank_model": "new",
        }, True, "admin")
        assert not settings.read().llm_api_key and not settings.read().rerank_api_key


def test_bearer_secrets_are_redacted():
    from app.main import SensitiveLogFilter

    assert SensitiveLogFilter.redact("Authorization: Bearer synthetic-key; Bearer other-key") == (
        "Authorization: Bearer ***; Bearer ***"
    )


def test_cached_sag_long_answer_snapshot_is_recipient_specific_and_revocable(env):
    cfg, store, repo, _ = env
    sag = MagicMock(spec=SagClient)
    sag.sources.return_value = [{"id": "s1", "status": "active"}]
    # 正文不足 1400 字，合并参考文档后超过限制。
    sag.iter_ask.side_effect = lambda *_: iter([(["s1"], {
        "output": "制度" * 675 + "[1]。",
        "citations": [{"n": 1, "kind": "internal", "source_id": "s1"}],
    })])
    sag.citation_documents.return_value = {1: CitationDocument("d1", "测试文档" * 20)}
    bot = KnowledgeBot(_make_channel(cfg, []), sag, repo, public_base_url=cfg.public_base_url)

    try:
        tokens = []
        for user in ("u1", "u2"):
            reply = bot._reply(repo.member(user, ""), user, "", "请列出制度")
            assert len(reply) <= 1400
            tokens.append(reply.split("/h5/kb-answer#", 1)[1])
        assert tokens[0] != tokens[1]
        assert sag.iter_ask.call_count == 1
        assert repo.get_answer_snapshot(tokens[0])[1]["owner_phone"] == "13800000001"
        assert repo.get_answer_snapshot(tokens[1])[1]["owner_phone"] == "13800000002"

        app = FastAPI()
        app.include_router(create_knowledge_answer_routes(repo, bot))
        with TestClient(app) as client:
            def get(index):
                return client.get("/api/kb/answer", headers={"X-KB-Answer-Token": tokens[index]})

            def assert_forbidden(index):
                response = get(index)
                assert response.status_code == 403
                assert response.json()["code"] == "KB_ANSWER_FORBIDDEN"
                assert response.headers["Cache-Control"] == "no-store"

            assert get(0).status_code == get(1).status_code == 200
            with store.lock, store.conn:
                store.conn.execute("UPDATE member SET enabled = 0 WHERE phone = ?", ("13800000001",))
                store.conn.commit()
            assert_forbidden(0)
            assert get(1).status_code == 200
            with store.lock, store.conn:
                store.conn.execute("UPDATE delivery_target SET usable = 0 WHERE phone = ?", ("13800000002",))
                store.conn.commit()
            assert_forbidden(1)
            with store.lock, store.conn:
                store.conn.execute("UPDATE delivery_target SET usable = 1 WHERE phone = ?", ("13800000002",))
                store.conn.commit()
            repo.replace_scope("s1", "allow_only", [], [], "admin")
            assert_forbidden(1)
            repo.replace_scope("s1", "all_except", [], [], "admin")
            sag.sources.return_value = []
            bot.invalidate_sources("s1")
            assert_forbidden(1)
    finally:
        bot.close()


@pytest.mark.parametrize("response", ["没有引用的回答", "越界引用[99]", "代码里的引用 `1` 和 `[1]`"])
def test_direct_rag_rejects_and_does_not_cache_invalid_citations(env, response):
    cfg, _, repo, _ = env
    sag = MagicMock(spec=SagClient)
    sag.sources.return_value = [{"id": "s1", "status": "active"}]
    sag.search_sections.return_value = [RetrievedEvidence("s1", "库", "c", "", "证据", 0.9, "d", "文档")]
    llm = MagicMock(spec=ChatLlmClient)
    llm.synthesize.return_value = response
    bot = KnowledgeBot(_make_channel(cfg, []), sag, repo, llm=llm, public_base_url=cfg.public_base_url)
    try:
        assert bot._reply(repo.member("u1", ""), "u1", "", "请说明制度") == _NO_MATCH
        assert bot._cache.get("请说明制度", ["s1"]) is None
    finally:
        bot.close()


def test_search_outline_matches_chunk_key_after_filtered_sections(monkeypatch):
    with httpx.Client() as http:
        sag = SagClient("http://sag.example", "test-user", http=http)
        monkeypatch.setattr(sag, "_search_stream_result", lambda *_, **__: {
            "sections": [
                {"source_id": "s1", "chunk_id": "empty", "content": ""},
                {"source_id": "outside", "chunk_id": "shared", "content": "越权"},
                {"source_id": "s1", "chunk_id": "shared", "content": "授权内容"},
            ],
            "events": [{"source_id": "s1", "chunk_id": "shared", "document_id": "foreign"}],
        })

        def upstream(method, path, **kwargs):
            if path.endswith("/documents"):
                return [
                    {"source_id": "outside", "id": "foreign", "filename": "越权文档"},
                    {"source_id": "s1", "id": "local", "filename": "授权文档"},
                ]
            if path.endswith("/graph"):
                return {"events": []}
            assert path.endswith("/outline") and kwargs["params"]["document_id"] == "local"
            return {"document_id": "local", "outline": [{"chunk_id": "shared"}]}

        monkeypatch.setattr(sag, "_request", upstream)
        evidence, = sag.search_sections("规则", ["s1"])
        assert (evidence.source_id, evidence.document_id, evidence.filename) == ("s1", "local", "授权文档")


def test_notice_durable_dedup_and_shutdown_drains_send_before_clients_close():
    from types import SimpleNamespace

    channel = MagicMock(spec=ZdxlzChannel, config=SimpleNamespace(app_id="test-app"))
    sag = MagicMock(spec=SagClient)
    llm = MagicMock(spec=ChatLlmClient)
    rerank = MagicMock(spec=RerankClient)
    repo = MagicMock(spec=KnowledgeBotStore)
    repo.member.return_value.phone = "test-phone"
    claimed = set()

    def claim(event_hash):
        if event_hash in claimed:
            return False
        claimed.add(event_hash)
        return True

    repo.claim.side_effect = claim
    answering = threading.Event()
    release_answers = threading.Event()
    notice_started = threading.Event()
    release_notice = threading.Event()
    sent = []
    closed = []

    def send(_, text, _key, **_kwargs):
        if text == _QUEUED_NOTICE:
            notice_started.set()
            assert release_notice.wait(5)
        sent.append(text)
        return SendResult(ok=True, result="sent")

    channel.send_text.side_effect = send
    for client, name in ((llm, "llm"), (rerank, "rerank"), (sag, "sag"), (channel, "channel")):
        client.close.side_effect = lambda name=name: closed.append(name)

    bot = KnowledgeBot(channel, sag, repo, llm=llm, rerank=rerank, max_workers=2)
    workers = threading.Barrier(2, action=answering.set)

    def answer(event_hash, user, union, question):
        if question == "block":
            workers.wait(timeout=5)
            assert release_answers.wait(5)
        else:
            bot._send_text_throttled(user, union, question, event_hash)

    bot._answer_and_send = answer
    closer = threading.Thread(target=bot.close)
    try:
        for _ in range(3):
            assert bot.enqueue("replay", "user", "", "initial")
            deadline = time.monotonic() + 5
            while bot.queue_depth() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert bot.queue_depth() == 0
        assert sent == ["initial"]
        assert bot.enqueue("block1", "user", "", "block")
        assert bot.enqueue("block2", "user", "", "block")
        assert answering.wait(5)
        assert bot.enqueue("replay", "user", "", "duplicate")
        assert bot.enqueue("fresh", "user", "", "body")
        assert notice_started.wait(5)
        closer.start()
        release_answers.set()
        assert closer.is_alive()
        assert closed == [] and sent == ["initial"]
    finally:
        release_answers.set()
        release_notice.set()
        if closer.ident is not None:
            closer.join(5)
        else:
            bot.close()
    assert not closer.is_alive()
    assert sent == ["initial", _QUEUED_NOTICE, "body"]
    assert closed == ["llm", "rerank", "sag", "channel"]


@pytest.mark.parametrize("kind", ["docs", "graph", "outline"])
def test_meta_invalidation_discards_inflight_cache_write(monkeypatch, kind):
    from concurrent.futures import ThreadPoolExecutor

    entered = threading.Event()
    release = threading.Event()
    calls = 0
    sag = SagClient("http://sag.example", "test-user")

    def upstream(_method, path, **_kwargs):
        nonlocal calls
        calls += 1
        old = calls == 1
        if old:
            entered.set()
            assert release.wait(5)
        value = "old" if old else "new"
        if path.endswith("/documents"):
            return [{"id": "d", "source_id": "s", "filename": value}]
        if path.endswith("/graph"):
            return {"events": [{"id": value}]}
        return {"document_id": "d", "outline": [{"chunk_id": value}]}

    monkeypatch.setattr(sag, "_request", upstream)
    try:
        fetch, expected = {
            "docs": (lambda: sag.documents("s"), {"d": "new"}),
            "graph": (lambda: sag._cached_graph_events("s"), [{"id": "new"}]),
            "outline": (lambda: sag._cached_outline_chunks("s", "d"), {"new"}),
        }[kind]
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(fetch)
            try:
                assert entered.wait(5)
                sag.invalidate_meta("s")
                assert fetch() == expected
            finally:
                release.set()
            assert first.result(5) != expected
        assert fetch() == expected
        assert calls == 2
    finally:
        sag.close()


def test_ready_document_signature_invalidates_answer_cache(env):
    from app.kb.management import KnowledgeManagement

    cfg, store, repo, _ = env
    sag = MagicMock(spec=SagClient)
    channel = _make_channel(cfg, [])
    bot = KnowledgeBot(channel, sag, repo)
    management = KnowledgeManagement(KnowledgeSettings(store, cfg, channel), repo, bot, cfg.kb)
    engine = management.engine_key(cfg.kb)
    doc = {"id": "d", "source_id": "s", "status": "pending", "filename": "test.md", "updated_at": "v1"}
    sag.document_list.return_value = [doc]
    try:
        management.documents(sag, engine, "s")
        assert bot.kb_revision() == 0
        doc["status"] = "ready"
        management.documents(sag, engine, "s")
        management.documents(sag, engine, "s")
        assert bot.kb_revision() == 1
        doc["updated_at"] = "v2"
        management.documents(sag, engine, "s")
        assert bot.kb_revision() == 2
        sag.document_list.return_value = []
        management.documents(sag, engine, "s")
        assert bot.kb_revision() == 3
    finally:
        bot.close()


def test_model_clients_validate_public_and_private_targets_and_dns_results(monkeypatch):
    import socket

    dns_ip = "10.0.0.5"
    sent = []

    def getaddrinfo(_host, port, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (dns_ip, port))]

    def request_stub(_transport, request):
        sent.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        return httpx.Response(200, json={"results": [{"index": 0, "score": 0.95}]})

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", request_stub)
    llm = ChatLlmClient("https://llm.example/v1", "test")
    rerank = RerankClient("https://rank.example/rerank", "test")
    try:
        assert llm.ping()
        assert rerank.rerank("制度", ["文档"]) == [(0, 0.95)]
        assert sent == [("10.0.0.5", "llm.example", "llm.example"),
                        ("10.0.0.5", "rank.example", "rank.example")]
        dns_ip = "169.254.1.2"
        with pytest.raises(ValueError, match="目标地址不可用"):
            llm.ping()
        with pytest.raises(ValueError, match="目标地址不可用"):
            rerank.rerank("制度", ["文档"])
        assert len(sent) == 2
        for cls in (ChatLlmClient, RerankClient):
            with pytest.raises(ValueError, match="控制字符"):
                cls("https://models.example", "test", "synthetic-key\x7f")
    finally:
        llm.close()
        rerank.close()


def test_legacy_snapshot_schema_migration_invalidates_old_rows(env):
    _, store, _, _ = env
    with store.lock, store.conn:
        store.conn.execute("ALTER TABLE kb_answer_snapshot DROP COLUMN owner_phone, DROP COLUMN source_ids_json")
        store.conn.execute(
            "INSERT INTO kb_answer_snapshot(token, question, answer_text, references_json, created_at, expires_at) "
            "VALUES (?, ?, ?, '[]', ?, ?)",
            ("legacy-test-token", "旧问题", "旧回答", store.now_str(), "2099-01-01 00:00:00"),
        )
        store.conn.commit()
    repo = KnowledgeBotStore(store)
    repo.init_schema()
    KnowledgeBotStore(store).init_schema()
    status, snapshot = repo.get_answer_snapshot("legacy-test-token")
    assert status == "ok"
    assert snapshot["owner_phone"] == "" and snapshot["source_ids"] == []
    app = FastAPI()
    app.include_router(create_knowledge_answer_routes(repo))
    with TestClient(app) as client:
        response = client.get("/api/kb/answer", headers={"X-KB-Answer-Token": "legacy-test-token"})
    assert response.status_code == 403
    assert response.json()["code"] == "KB_ANSWER_FORBIDDEN"
