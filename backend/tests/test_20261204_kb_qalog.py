"""2026-12-04 知识库轻量 JSONL 观测日志专项测试。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock

from app.channels.zdxlz import SendResult, ZdxlzChannel
from app.config import SHANGHAI_TZ, Config, KnowledgeBotConfig
from app.kb.bot import KnowledgeBot
from app.kb.pipeline import ChatLlmClient, RerankClient
from app.kb.qalog import KbQaLogger, QaTrace, cleanup_old_kb_qa_logs, redact_query_preview
from app.kb.sag import RetrievedEvidence, SagClient
from app.kb.storage import KnowledgeBotStore
from app.scheduler import cleanup_retained_data
from app.state import StateStore


def test_redact_query_preview_masks_pii_and_secrets():
    raw = (
        "我的手机号 138 1234 5678 和 139-0000-1111 身份证 51060319900101123X "
        "Authorization: Bearer sk-secret-999 ?api_key=demo123&token=abc123\n换行"
    )
    redacted = redact_query_preview(raw)
    assert "138 1234 5678" not in redacted
    assert "139-0000-1111" not in redacted
    assert "1**********" in redacted
    assert "51060319900101123X" not in redacted
    assert "<ID>" in redacted
    assert "sk-secret-999" not in redacted
    assert "demo123" not in redacted
    assert "abc123" not in redacted
    assert "\n" not in redacted


def test_kb_qa_logger_records_metrics_outcomes_and_toggle(tmp_path, monkeypatch):
    cfg = Config(
        public_port=19021,
        admin_port=19014,
        public_base_url="https://tasks.example.com",
        app_id="main-app",
        app_secret="main-secret",
        verify_token="main-token",
        encrypt_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY",
        data_dir=tmp_path / "data",
        kb=KnowledgeBotConfig(
            enabled=True,
            api_url="http://127.0.0.1:8000",
            sag_user="kb-admin",
            app_id="kb-app",
            app_secret="kb-secret",
            verify_token="kb-token",
            encrypt_key="ZmVkY2JhOTg3NjU0MzIxMGZlZGNiYTk4NzY1NDMyMTA",
        ),
    )
    store = StateStore(data_dir=cfg.data_dir)
    try:
        repo = KnowledgeBotStore(store)
        repo.init_schema()
        role = store.create_role("测试角色", platform="zdxlz", owner_id=1)
        store.add_role_member(role["role_id"], "13800000001", "张三", owner_id=1)
        store.upsert_delivery_target("13800000001", "u1", platform="zdxlz", external_type="user")
        repo.replace_scope("s1", "all_except", [], [], "admin")

        sent: list[str] = []
        chan = ZdxlzChannel(cfg)
        chan.send_text = lambda target, text, key, receive_type="user": (  # type: ignore[method-assign]
            sent.append(text) or SendResult(ok=True, detail="m1")
        )

        sag = MagicMock(spec=SagClient)
        sag.sources.return_value = [{"id": "s1", "name": "规则库", "status": "active"}]
        sag.search_sections.return_value = [
            RetrievedEvidence("s1", "规则库", "c1", "条件", "春促规则正文", 0.9, "d1", "01_春促规则.md"),
        ]
        rerank = MagicMock(spec=RerankClient)
        rerank.rerank.side_effect = lambda q, docs, top_n=6: [(0, 0.05)] if "天气" in q else [(0, 0.91)]
        llm = MagicMock(spec=ChatLlmClient)
        llm.synthesize.return_value = "春促规则适用条件说明[1]。"

        log_dir = tmp_path / "logs"
        qa_logger = KbQaLogger(log_dir, salt="kb-app")
        bot = KnowledgeBot(chan, sag, repo, llm=llm, rerank=rerank, qa_logger=qa_logger)
        try:
            bot._answer_and_send("hash00000001", "u1", "", "你好")
            bot._answer_and_send("hash00000002", "u1", "", "春促规则怎么算，我电话13800000001")
            bot._answer_and_send("hash00000003", "u1", "", "春促规则怎么算，我电话13800000001")
            bot._answer_and_send("hash00000004", "u1", "", "今天天气怎么样")
            monkeypatch.setenv("IMT_KB_LOG_QUERY", "0")
            bot._answer_and_send("hash00000005", "u1", "", "关闭原文记录测试")
        finally:
            bot.close()

        files = list(log_dir.glob("kb_qa-*.jsonl"))
        assert len(files) == 1
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 5

        assert rows[0]["outcome"] == "greeting"
        assert rows[0]["mode"] == "shortcut"
        assert "reply" in rows[0]["ms"] and rows[0]["ms"]["reply"] >= 0
        assert rows[0]["user"].startswith("u_")
        assert "13800000001" not in files[0].read_text(encoding="utf-8")

        assert rows[1]["outcome"] == "answered"
        assert rows[1]["top_rr"] == 0.91
        assert rows[1]["docs"] == ["01_春促规则.md"]
        assert "1**********" in rows[1]["q"]

        assert rows[2]["outcome"] == "cache_hit"
        assert rows[3]["outcome"] == "rejected_rerank"
        assert rows[3]["top_rr"] == 0.05

        assert "q" not in rows[4]
        assert rows[4]["q_len"] == len("关闭原文记录测试")
    finally:
        store.close()


def test_kb_qa_logger_silent_fallback_never_breaks_qa(tmp_path):
    cfg = Config(
        public_port=19021,
        admin_port=19014,
        public_base_url="https://tasks.example.com",
        app_id="main-app",
        app_secret="main-secret",
        verify_token="main-token",
        encrypt_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY",
        data_dir=tmp_path / "data",
    )
    store = StateStore(data_dir=cfg.data_dir)
    try:
        repo = KnowledgeBotStore(store)
        repo.init_schema()
        role = store.create_role("测试角色", platform="zdxlz", owner_id=1)
        store.add_role_member(role["role_id"], "13800000001", "张三", owner_id=1)
        store.upsert_delivery_target("13800000001", "u1", platform="zdxlz", external_type="user")
        repo.replace_scope("s1", "all_except", [], [], "admin")

        sent: list[str] = []
        chan = ZdxlzChannel(cfg)
        chan.send_text = lambda target, text, key, receive_type="user": (  # type: ignore[method-assign]
            sent.append(text) or SendResult(ok=True, detail="m1")
        )
        sag = MagicMock(spec=SagClient)
        sag.sources.return_value = [{"id": "s1", "name": "库", "status": "active"}]

        broken_logger = MagicMock(spec=KbQaLogger)
        broken_logger.record.side_effect = RuntimeError("disk full")

        bot = KnowledgeBot(chan, sag, repo, qa_logger=broken_logger)
        try:
            bot._answer_and_send("hash99999999", "u1", "", "你好")
        finally:
            bot.close()

        assert len(sent) == 1
        assert "知识库问答助手" in sent[0]
        # 验证 KbQaLogger 自身遇到只读/非法路径也静默不抛异常
        file_as_dir = tmp_path / "not_a_dir"
        file_as_dir.write_text("x", encoding="utf-8")
        qa = KbQaLogger(file_as_dir)
        qa.record(QaTrace(req="r1", q_len=2, question="你好", outcome="greeting"))
        qa.close()
    finally:
        store.close()


def test_cleanup_old_kb_qa_logs_and_scheduler_integration(tmp_path, monkeypatch):
    logs_dir = tmp_path / "data" / "logs"
    logs_dir.mkdir(parents=True)
    today = datetime.now(SHANGHAI_TZ)
    old_day = (today - timedelta(days=35)).strftime("%Y%m%d")
    keep_day = (today - timedelta(days=5)).strftime("%Y%m%d")

    old_file = logs_dir / f"kb_qa-{old_day}.jsonl"
    keep_file = logs_dir / f"kb_qa-{keep_day}.jsonl"
    other_file = logs_dir / "other.jsonl"
    old_file.write_text("{}\n", encoding="utf-8")
    keep_file.write_text("{}\n", encoding="utf-8")
    other_file.write_text("{}\n", encoding="utf-8")

    monkeypatch.setenv("IMT_LOGS_DIR", str(logs_dir))
    store = StateStore(data_dir=tmp_path / "data")
    try:
        counts = cleanup_retained_data(store)
        assert counts["kb_qa_logs"] == 1
        assert not old_file.exists()
        assert keep_file.exists()
        assert other_file.exists()
        assert cleanup_old_kb_qa_logs(logs_dir, 30) == 0
    finally:
        store.close()
