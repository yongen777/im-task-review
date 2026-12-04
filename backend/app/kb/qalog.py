"""知识库问答轻量结构化 JSONL 观测日志（零面板、按天切割、自动脱敏与滚动清理）。"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO

from ..config import SHANGHAI_TZ

logger = logging.getLogger(__name__)

_KB_QA_LOG_NAME = re.compile(r"kb_qa-(\d{8})\.jsonl")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_BEARER_RE = re.compile(r"""(?i)(\bBearer[ \t]+)(?:<[^>\s]+>|[^\s"',;<>}\]]+)""")
_QUERY_SECRET_RE = re.compile(r"""(?i)(\b(?:corpsecret|access_token|apikey|client_secret|token)=)[^&#\s"'<>]+""")
_WS_RE = re.compile(r"\s+")
_MAX_QUERY_PREVIEW = 120


def log_query_enabled() -> bool:
    raw = os.environ.get("IMT_KB_LOG_QUERY", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def redact_query_preview(question: str, *, limit: int = _MAX_QUERY_PREVIEW) -> str:
    text = _WS_RE.sub(" ", (question or "").strip())
    if not text:
        return ""
    text = _BEARER_RE.sub(r"\g<1>***", text)
    text = _QUERY_SECRET_RE.sub(r"\g<1>***", text)
    text = _IDCARD_RE.sub("<ID>", text)
    text = _PHONE_RE.sub("1**********", text)
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def cleanup_old_kb_qa_logs(log_dir: Path, retention_days: int = 30) -> int:
    if retention_days <= 0 or not log_dir.is_dir() or log_dir.is_symlink():
        return 0
    cutoff = (datetime.now(SHANGHAI_TZ) - timedelta(days=retention_days)).strftime("%Y%m%d")
    removed = 0
    for path in log_dir.glob("kb_qa-*.jsonl"):
        if path.is_symlink() or not path.is_file():
            continue
        match = _KB_QA_LOG_NAME.fullmatch(path.name)
        if match and match.group(1) < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
    return removed


@dataclass
class QaTrace:
    req: str
    q_len: int
    question: str
    started_at: float = field(default_factory=time.monotonic)
    user_phone: str = ""
    outcome: str = "error"
    mode: str = "shortcut"
    sources: int = 0
    cand_n: int = 0
    top_rr: float | None = None
    rr_fallback: bool = False
    docs: list[str] = field(default_factory=list)
    h5_snap: bool = False
    search_ms: int = 0
    rerank_ms: int = 0
    llm_ms: int = 0
    reply_ms: int = 0
    err: str = ""


class KbQaLogger:
    """按天追加写入 kb_qa-YYYYMMDD.jsonl，供 Agent 快速统计与排障。"""

    def __init__(self, log_dir: Path, *, salt: str = "") -> None:
        self._log_dir = Path(log_dir)
        self._salt = (salt or "imtask-kb-qa").encode("utf-8")
        self._lock = threading.Lock()
        self._current_day: str | None = None
        self._fh: TextIO | None = None
        self._last_warn = 0.0

    def _user_tag(self, phone: str) -> str:
        if not phone:
            return "anon"
        digest = hmac.digest(self._salt, phone.encode("utf-8"), "sha256").hex()[:10]
        return f"u_{digest}"

    def record(self, trace: QaTrace) -> None:
        try:
            now = datetime.now(SHANGHAI_TZ)
            day = now.strftime("%Y%m%d")
            ts = now.strftime("%Y-%m-%d %H:%M:%S.") + f"{now.microsecond // 1000:03d}"
            total_ms = max(0, int(round((time.monotonic() - trace.started_at) * 1000.0)))
            payload: dict = {
                "ts": ts,
                "req": trace.req[:12],
                "user": self._user_tag(trace.user_phone),
                "outcome": trace.outcome,
                "mode": trace.mode,
                "q_len": trace.q_len,
                "sources": trace.sources,
                "cand_n": trace.cand_n,
                "top_rr": round(trace.top_rr, 4) if trace.top_rr is not None else None,
                "rr_fallback": trace.rr_fallback,
                "docs": [" ".join(d.split())[:100] for d in trace.docs[:5] if d],
                "h5_snap": trace.h5_snap,
                "ms": {
                    "search": trace.search_ms,
                    "rerank": trace.rerank_ms,
                    "llm": trace.llm_ms,
                    "reply": trace.reply_ms,
                    "total": total_ms,
                },
                "err": trace.err[:80],
            }
            if log_query_enabled():
                payload["q"] = redact_query_preview(trace.question)
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            with self._lock:
                if self._current_day != day or self._fh is None:
                    if self._fh is not None:
                        self._fh.close()
                        self._fh = None
                    self._log_dir.mkdir(parents=True, exist_ok=True)
                    target = self._log_dir / f"kb_qa-{day}.jsonl"
                    self._fh = open(target, "a", encoding="utf-8")
                    self._current_day = day
                self._fh.write(line + "\n")
                self._fh.flush()
        except Exception:
            now_mono = time.monotonic()
            with self._lock:
                if now_mono - self._last_warn < 60.0:
                    return
                self._last_warn = now_mono
            logger.warning("写入知识库问答观测日志失败")

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
                self._current_day = None
