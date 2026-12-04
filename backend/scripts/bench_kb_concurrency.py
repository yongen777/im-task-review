#!/usr/bin/env python3
"""知识库企业级问答链路只读并发压测脚本（支持 20 / 50 / 100 三档，不向真实用户发密信）。

用法（示例）：
    python scripts/bench_kb_concurrency.py --levels 20,50,100 --mode retrieval
    python scripts/bench_kb_concurrency.py --levels 20,50,100 --mode cache-unit
    python scripts/bench_kb_concurrency.py --levels 20,50 --mode full-uncached
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.channel_config import KEY_ENV, KEY_FILENAME
from app.config import Config
from app.db import MySQLConnProxy, _NoLock, mysql_config_from_env
from app.kb.bot import KnowledgeBot
from app.kb.pipeline import CachedAnswer, ChatLlmClient, ExactAnswerCache, RerankClient
from app.kb.sag import SagClient
from app.kb.settings import KnowledgeSettings, valid_api_url
from app.kb.storage import KnowledgeBotStore
from app.channels.zdxlz import ZdxlzChannel


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _run_level(concurrency: int, fn) -> dict:
    latencies: list[float] = []
    errors: dict[str, int] = {}
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = [pool.submit(fn, i) for i in range(concurrency)]
        for fut in as_completed(futs):
            try:
                elapsed_ms = fut.result()
                latencies.append(elapsed_ms)
            except Exception as exc:
                key = type(exc).__name__
                errors[key] = errors.get(key, 0) + 1
    total_s = max(0.001, time.perf_counter() - t0)
    ok = len(latencies)
    return {
        "concurrency": concurrency,
        "ok": ok,
        "failed": concurrency - ok,
        "total_s": round(total_s, 3),
        "qps": round(ok / total_s, 2),
        "p50_ms": round(_percentile(latencies, 50), 1),
        "p95_ms": round(_percentile(latencies, 95), 1),
        "p99_ms": round(_percentile(latencies, 99), 1),
        "avg_ms": round(statistics.mean(latencies), 1) if latencies else 0.0,
        "errors": errors,
    }


class _ReadOnlyConnection(MySQLConnProxy):
    def execute(self, sql: str, params=()):
        if not sql.lstrip().upper().startswith("SELECT "):
            raise RuntimeError("压测仅支持只读数据库查询")
        return super().execute(sql, params)


class _CacheBenchmarkSag(SagClient):
    def iter_ask(self, query: str, source_ids: list[str]):
        # 命中档位遇到撤权、过期或范围变化时报告失败，禁止回退到创建 SAG 会话。
        raise RuntimeError("entry cache miss")


def _report_levels(levels: list[int], worker) -> int:
    failed = False
    for level in levels:
        report = _run_level(level, worker)
        print(
            f"LEVEL={level:>3d} | ok={report['ok']}/{level} | total={report['total_s']}s | "
            f"QPS={report['qps']} | avg={report['avg_ms']}ms | "
            f"P50={report['p50_ms']}ms | P95={report['p95_ms']}ms | P99={report['p99_ms']}ms"
        )
        if report["failed"]:
            failed = True
            print("  ERRORS:", report["errors"])
    return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser(description="IMTask 知识库只读并发压测（始终禁用消息投递和 H5 快照）")
    parser.add_argument("--levels", default="20,50,100", help="逗号分隔并发档位，默认 20,50,100")
    parser.add_argument(
        "--mode",
        choices=("retrieval", "rerank", "cache-unit", "entry-cached", "full-uncached"),
        default="retrieval",
        help="分别测仅检索、检索加精排、纯缓存、缓存命中问答入口、直连 RAG 缓存穿透",
    )
    parser.add_argument("--query", default="制度的适用条件与例外是什么", help="压测问题")
    args = parser.parse_args()
    try:
        levels = [int(value) for value in args.levels.split(",")]
        if any(level <= 0 for level in levels):
            raise ValueError
    except ValueError:
        parser.error("--levels 需要逗号分隔的正整数")
    if not args.query.strip():
        parser.error("--query 不能为空")
    print(f"MODE={args.mode}")

    sample = CachedAnswer("压测回答\0" + "1\0", (("压测参考文档", (1,)),))
    if args.mode == "cache-unit":
        cache = ExactAnswerCache()
        cache.put(args.query, ["sample"], sample)

        def cache_lookup(_idx: int) -> float:
            started = time.perf_counter()
            if cache.get(args.query, ["sample"]) is None:
                raise RuntimeError("cache miss")
            return (time.perf_counter() - started) * 1000.0

        return _report_levels(levels, cache_lookup)

    cfg = Config.from_env()
    with ExitStack() as resources, ExitStack() as clients:
        conn = _ReadOnlyConnection(mysql_config_from_env())
        resources.callback(conn.close)
        state = SimpleNamespace(conn=conn, lock=_NoLock(), data_dir=cfg.data_dir)
        channel = ZdxlzChannel(cfg)
        clients.callback(channel.close)
        settings = KnowledgeSettings(state, cfg, channel)
        if not os.environ.get(KEY_ENV) and not (cfg.data_dir / KEY_FILENAME).is_file():
            if conn.execute("SELECT 1 FROM channel_config WHERE channel = ?", ("kb",)).fetchone():
                print("ERROR: 存在加密配置，请提供现有配置密钥")
                return 2
        kb = settings.read()
        repo = KnowledgeBotStore(state)
        sag_client = _CacheBenchmarkSag if args.mode == "entry-cached" else SagClient
        sag = sag_client(kb.api_url, kb.sag_user)
        clients.callback(sag.close)
        llm = None
        rerank = None
        if args.mode == "full-uncached":
            if not kb.has_direct_llm or not valid_api_url(kb.llm_base_url):
                print("ERROR: full-uncached 需要直连 LLM 配置")
                return 2
            llm = ChatLlmClient(kb.llm_base_url, kb.llm_model, kb.llm_api_key)
            clients.callback(llm.close)
        if args.mode in {"rerank", "full-uncached"} and kb.has_rerank and valid_api_url(kb.rerank_url):
            rerank = RerankClient(kb.rerank_url, kb.rerank_model, kb.rerank_api_key)
            clients.callback(rerank.close)
        if args.mode == "rerank" and rerank is None:
            print("ERROR: rerank 档需要有效的精排配置")
            return 2

        # 直接调用问答函数，跳过事件写库与投递，公网地址始终为空。
        bot = KnowledgeBot(
            channel, sag, repo, llm=llm, rerank=rerank, rerank_min_score=kb.rerank_min_score_value,
            cache_ttl_seconds=600 if args.mode == "entry-cached" else 0, public_base_url="",
        )
        resources.callback(bot.close)
        clients.pop_all()  # 客户端所有权交给 bot。
        sources = bot._catalog()
        if not sources:
            print("ERROR: SAG 中没有可用信源")
            return 2
        print(f"SOURCES={len(sources)} direct_llm={llm is not None} rerank={rerank is not None}")

        user_id = os.environ.get("IMT_KB_BENCH_USER_ID", "")
        union_id = os.environ.get("IMT_KB_BENCH_UNION_ID", "")
        if args.mode == "entry-cached":
            member = repo.member(user_id, union_id) if user_id or union_id else None
            allowed = repo.allowed_sources(member, sources) if member else []
            if not allowed:
                print("ERROR: 请用 IMT_KB_BENCH_USER_ID 或 IMT_KB_BENCH_UNION_ID 指定有信源权限的测试身份")
                return 2
            sample = CachedAnswer(sample.marked_answer, sample.references, tuple(allowed))
            bot._cache.put(args.query, allowed, sample)
            expected = bot._format_answer_with_refs(sample)

        def worker(idx: int) -> float:
            started = time.perf_counter()
            if args.mode == "entry-cached":
                member = repo.member(user_id, union_id)
                if member is None or bot._reply(member, user_id, union_id, args.query) != expected:
                    raise RuntimeError("entry cache miss or access denied")
            elif args.mode == "full-uncached":
                if bot._retrieve_direct_rag(f"{args.query}（批次{idx}）", sources) is None:
                    raise RuntimeError("no grounded answer")
            else:
                sections = sag.search_sections(args.query, sources, top_k=20)
                if not sections or (args.mode == "rerank" and not bot._select_evidence(args.query, sections)):
                    raise RuntimeError("no evidence selected")
            return (time.perf_counter() - started) * 1000.0

        return _report_levels(levels, worker)


if __name__ == "__main__":
    raise SystemExit(main())
