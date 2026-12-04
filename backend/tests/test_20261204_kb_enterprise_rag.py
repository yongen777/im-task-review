"""2026-12-04 企业级知识库问答编排专项回归测试。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.channels.zdxlz import SendResult, ZdxlzChannel
from app.config import SHANGHAI_TZ, Config, KnowledgeBotConfig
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
from app.kb.sag import RetrievedEvidence, SagClient
from app.kb.settings import KnowledgeSettings
from app.kb.storage import KnowledgeBotStore
from app.main import create_apps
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
    try:
        yield cfg, store, repo, clock
    finally:
        store.close()


def _make_channel(cfg: Config, sent: list[tuple[str, str]]) -> ZdxlzChannel:
    chan = ZdxlzChannel(cfg)
    chan.send_text = lambda target, text, key, receive_type="user": (  # type: ignore[method-assign]
        sent.append((target, text)) or SendResult(ok=True, message_id="m1")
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
        assert "/h5/kb-answer?token=" in reply
        token = reply.split("/h5/kb-answer?token=", 1)[1].strip()
        assert len(token) >= 40

        pub_app, _, _, _ = create_apps(config=cfg, state=store, channel=chan, manage_kb_lifespan=False)
        with TestClient(pub_app) as client:
            page = client.get("/h5/kb-answer")
            assert page.status_code == 200
            assert "知识库完整回答" in page.text

            detail = client.get(f"/api/kb/answer/{token}")
            assert detail.status_code == 200
            body = detail.json()
            assert body["ok"] is True
            assert len(body["answer_text"]) > 1500
            assert body["references"][0]["name"] == "长制度.pdf"

            assert client.get("/api/kb/answer/nonexistent-token").status_code == 404

            # 未运行清理任务前，推进 8 天后实时返回 410 Gone
            clock.advance(days=8)
            expired = client.get(f"/api/kb/answer/{token}")
            assert expired.status_code == 410
            assert expired.json()["code"] == "KB_ANSWER_EXPIRED"

            # 定时清理移除过期快照
            assert repo.cleanup_answer_snapshots() == 1
            assert client.get(f"/api/kb/answer/{token}").status_code == 404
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
    monkeypatch.setattr(ChatLlmClient, "ping", lambda self: True)
    monkeypatch.setattr(RerankClient, "rerank", lambda self, q, d, top_n=1: [(0, 0.9)])
    checks = settings.probe({})
    assert checks == {"zdxlz": True, "sag": True, "llm": True, "rerank": True}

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
        return SendResult(ok=True, message_id="m1")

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
        release.set()
    finally:
        release.set()
        bot.close()
    assert any(target == "u3" and _QUEUED_NOTICE in text for target, text in sent)
    assert any(target == "u3" and "已查到结果[1]" in text for target, text in sent)
