#!/usr/bin/env python3
"""知识库企业级问答链路只读并发压测脚本（支持 20 / 50 / 100 三档，不向真实用户发密信）。

用法（示例）：
    python scripts/bench_kb_concurrency.py --levels 20,50,100 --mode retrieval
    python scripts/bench_kb_concurrency.py --levels 20,50,100 --mode full-cached
    python scripts/bench_kb_concurrency.py --levels 20,50 --mode full-uncached
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config
from app.kb.bot import KnowledgeBot
from app.kb.pipeline import ChatLlmClient, RerankClient
from app.kb.sag import SagClient
from app.kb.settings import KnowledgeSettings, valid_api_url
from app.kb.storage import KnowledgeBotStore
from app.state import StateStore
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
                key = f"{type(exc).__name__}: {str(exc)[:100]}"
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


def main() -> int:
    parser = argparse.ArgumentParser(description="IMTask 知识库只读并发压测")
    parser.add_argument("--levels", default="20,50,100", help="逗号分隔并发档位，默认 20,50,100")
    parser.add_argument(
        "--mode",
        choices=("retrieval", "rerank", "full-cached", "full-uncached"),
        default="retrieval",
        help="retrieval=SAG无状态检索; rerank=检索+精排; full-cached=含精确缓存; full-uncached=穿透全链路",
    )
    parser.add_argument("--query", default="春促全屋光纤活动适用条件和补贴标准是什么", help="压测问题")
    args = parser.parse_args()

    cfg = Config.from_env()
    store = StateStore(data_dir=cfg.data_dir)
    chan = ZdxlzChannel(cfg)
    kb_settings = KnowledgeSettings(store, cfg, chan)
    kb_cfg = kb_settings.read()
    kb_repo = KnowledgeBotStore(store)

    sag = SagClient(kb_cfg.api_url, kb_cfg.sag_user)
    llm = (
        ChatLlmClient(kb_cfg.llm_base_url, kb_cfg.llm_model, kb_cfg.llm_api_key)
        if kb_cfg.has_direct_llm and valid_api_url(kb_cfg.llm_base_url)
        else None
    )
    rerank = (
        RerankClient(kb_cfg.rerank_url, kb_cfg.rerank_model, kb_cfg.rerank_api_key)
        if kb_cfg.has_rerank and valid_api_url(kb_cfg.rerank_url)
        else None
    )

    try:
        sources = [s["id"] for s in sag.sources() if s.get("status") not in {"deleting", "delete_failed"}]
        if not sources:
            print("ERROR: SAG 中没有可用信源")
            return 2
        bot = KnowledgeBot(
            chan, sag, kb_repo,
            llm=llm, rerank=rerank,
            rerank_min_score=kb_cfg.rerank_min_score_value,
            max_workers=kb_cfg.max_workers,
            max_pending=kb_cfg.max_pending,
            cache_ttl_seconds=kb_cfg.cache_ttl_seconds if args.mode == "full-cached" else 0,
            public_base_url=cfg.public_base_url,
        )
        print(f"MODE={args.mode} sources={len(sources)} direct_llm={llm is not None} rerank={rerank is not None}")

        if args.mode == "full-cached":
            # 先预热 1 次缓存，再测热点并发命中
            t_warm = time.perf_counter()
            warm_reply, _, _ = bot._retrieve_direct_rag(args.query, sources) if llm else (*bot._retrieve(args.query, sources), ())
            from app.kb.pipeline import CachedAnswer
            bot._cache.put(args.query, sources, CachedAnswer(reply=warm_reply or "空"))
            print(f"WARMUP_DONE ms={round((time.perf_counter() - t_warm) * 1000, 1)} reply_len={len(warm_reply)}")

        def worker(idx: int) -> float:
            t1 = time.perf_counter()
            if args.mode == "retrieval":
                sections = sag.search_sections(args.query, sources, top_k=20)
                if not sections:
                    raise RuntimeError("empty sections")
            elif args.mode == "rerank":
                sections = sag.search_sections(args.query, sources, top_k=20)
                if not sections:
                    raise RuntimeError("empty sections")
                selected = bot._select_evidence(args.query, sections)
                if not selected:
                    raise RuntimeError("empty reranked evidence")
            elif args.mode == "full-cached":
                hit = bot._cache.get(args.query, sources)
                if hit is None:
                    raise RuntimeError("cache miss")
            else:
                q = f"{args.query}（批次{idx}）"
                if llm is not None:
                    reply, _, _ = bot._retrieve_direct_rag(q, sources)
                else:
                    reply, _ = bot._retrieve(q, sources)
                if not reply:
                    raise RuntimeError("empty reply")
            return (time.perf_counter() - t1) * 1000.0

        levels = [int(x.strip()) for x in args.levels.split(",") if x.strip()]
        for lv in levels:
            report = _run_level(lv, worker)
            print(
                f"LEVEL={lv:>3d} | ok={report['ok']}/{lv} | total={report['total_s']}s | "
                f"QPS={report['qps']} | avg={report['avg_ms']}ms | "
                f"P50={report['p50_ms']}ms | P95={report['p95_ms']}ms | P99={report['p99_ms']}ms"
            )
            if report["errors"]:
                print("  ERRORS:", report["errors"])
        return 0
    finally:
        if llm is not None:
            llm.close()
        if rerank is not None:
            rerank.close()
        sag.close()
        chan.close()
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
