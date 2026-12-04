"""知识库机器人的配置、后台执行和单聊回复。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx

from ..channels.plain_text import render_markdown
from ..channels.zdxlz import ZdxlzChannel
from ..config import KnowledgeBotConfig
from ..throttle import TokenBucket
from .pipeline import (
    CachedAnswer,
    ChatLlmClient,
    ExactAnswerCache,
    RerankClient,
    match_greeting_reply,
    validate_api_key,
)
from .qalog import KbQaLogger, QaTrace
from .sag import CitationDocument, RetrievedEvidence, SagClient, validate_citations
from .settings import KnowledgeSettings, channel_config, valid_api_url
from .storage import KnowledgeBotStore, MemberScope

logger = logging.getLogger(__name__)
_DENIED = "您好，您的知识库问答权限尚未开通，请联系管理员。"
_UNAVAILABLE = "知识库暂时无法完成查询，请稍后再试。"
_NO_MATCH = "暂未在您有权限的知识库中找到相关内容。可以换个问法再试。"
_RATE_LIMITED = "上一条问题正在查询中，请稍候片刻再发新问题。"
_QUEUED_NOTICE = "当前提问人数较多，正在为您排队查询，请稍候…"
_MAX_PENDING = 256
_MAX_PENDING_NOTICES = 16
_ANSWER_LIMIT = 1400
_SNAPSHOT_PREVIEW_LIMIT = 1150
_SOURCE_CACHE_SECONDS = 30
_RETRIEVE_TOP_K = 20
_EVIDENCE_TOP_N = 6


def _visible_answer(
    answer: str,
    allowed: set[int] | None = None,
    *,
    limit: int = _ANSWER_LIMIT,
) -> tuple[str, list[int], bool]:
    """只记录限长后的完整引用，保留代码与被转义的普通方括号。返回 (正文, 保留引用号, 是否截断)。"""
    retained: dict[int, None] = {}
    parts: list[str] = []
    remaining = limit
    # CommonMark 会将输入的 NUL 转成 U+FFFD，NUL 仅可能来自渲染器的引用回调。
    for index, segment in enumerate(answer.split("\0")):
        reference = index % 2 == 1
        if reference and allowed is not None and int(segment) not in allowed:
            continue
        text = f"[{segment}]" if reference else segment
        if len(text) > remaining:
            if not reference:
                parts.append(text[:max(0, remaining - 1)])
            return "".join(parts).rstrip() + ("…" if remaining else ""), list(retained), True
        parts.append(text)
        remaining -= len(text)
        if reference:
            retained[int(segment)] = None
    return "".join(parts), list(retained), False


def _render_unbounded(answer: str, allowed: set[int] | None = None) -> tuple[str, list[int]]:
    retained: dict[int, None] = {}
    parts: list[str] = []
    for index, segment in enumerate(answer.split("\0")):
        reference = index % 2 == 1
        if reference and allowed is not None and int(segment) not in allowed:
            continue
        parts.append(f"[{segment}]" if reference else segment)
        if reference:
            retained[int(segment)] = None
    return "".join(parts), list(retained)


def _error_tag(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTPStatusError:{error.response.status_code}"
    return type(error).__name__


def _log_failure(operation: str, error: Exception) -> None:
    status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
    logger.warning("%s失败，异常类型=%s HTTP状态=%s", operation, type(error).__name__, status)


@dataclass
class _InflightEvent:
    lock: threading.Lock = field(default_factory=threading.Lock)
    claimed: bool | None = None
    started: bool = False


class KnowledgeBot:
    def __init__(
        self,
        channel: ZdxlzChannel,
        sag: SagClient,
        repository: KnowledgeBotStore,
        *,
        llm: ChatLlmClient | None = None,
        rerank: RerankClient | None = None,
        rerank_min_score: float = 0.25,
        max_workers: int = 16,
        max_pending: int = _MAX_PENDING,
        cache_ttl_seconds: int = 600,
        public_base_url: str = "",
        qa_logger: KbQaLogger | None = None,
    ) -> None:
        self.channel = channel
        self.sag = sag
        self.repository = repository
        self._llm = llm
        self._rerank = rerank
        self._rerank_min_score = max(0.0, min(1.0, float(rerank_min_score)))
        self._max_workers = max(2, int(max_workers))
        self._max_pending = max(self._max_workers, int(max_pending))
        self._public_base_url = (public_base_url or "").strip().rstrip("/")
        self._qa_logger = qa_logger
        self._cache = ExactAnswerCache(ttl_seconds=cache_ttl_seconds)
        self._send_bucket = TokenBucket(25.0, burst=8)
        self._lock = threading.Lock()
        self._inflight_events: dict[str, _InflightEvent] = {}
        self._closing = False
        self._close_lock = threading.Lock()
        self._notice_slots = threading.BoundedSemaphore(_MAX_PENDING_NOTICES)
        self._active_users: set[str] = set()
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="imtask-kb")
        self._notice_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="imtask-kb-notice")
        self._source_lock = threading.Lock()
        self._source_ids: list[str] = []
        self._sources_expire_at = 0.0

    @asynccontextmanager
    async def lifespan(self, _app):
        try:
            yield
        finally:
            await asyncio.to_thread(self.close)

    def close(self) -> None:
        with self._close_lock:
            with self._lock:
                if self._closing:
                    return
                self._closing = True
            self._notice_executor.shutdown(wait=True, cancel_futures=True)
            self._executor.shutdown(wait=True)
            try:
                if self._llm is not None:
                    self._llm.close()
            finally:
                try:
                    if self._rerank is not None:
                        self._rerank.close()
                finally:
                    try:
                        self.sag.close()
                    finally:
                        try:
                            self.channel.close()
                        finally:
                            if self._qa_logger is not None:
                                self._qa_logger.close()

    def queue_depth(self) -> int:
        """当前排队或正在处理的请求数。"""
        with self._lock:
            return len(self._inflight_events)

    def kb_revision(self) -> int:
        return self._cache.revision

    def enqueue(self, event_id: str, user_id: str, union_id: str, question: str) -> bool:
        app_id = self.channel.config.app_id
        event_hash = hashlib.sha256(f"{app_id}\0{event_id}".encode()).hexdigest()
        with self._lock:
            if self._closing:
                return False
            if event_hash in self._inflight_events:
                return True
            pending = len(self._inflight_events)
            if pending >= self._max_pending:
                return False
            event = self._inflight_events[event_hash] = _InflightEvent()
            self._executor.submit(self._run, event_hash, event, user_id, union_id, question)
            if pending >= self._max_workers and self._notice_slots.acquire(blocking=False):
                future = self._notice_executor.submit(self._send_queue_notice, event_hash, event, user_id, union_id)
                future.add_done_callback(lambda _: self._notice_slots.release())
        return True

    def _claim(self, event_hash: str, event: _InflightEvent) -> bool:
        # 通知和作答在同一事件锁下共享唯一键的写入结果。
        if event.claimed is None:
            event.claimed = self.repository.claim(event_hash)
        return event.claimed

    def _send_queue_notice(self, event_hash: str, event: _InflightEvent, user_id: str, union_id: str) -> None:
        try:
            member = self.repository.member(user_id, union_id)
            if member is None:
                return
            with event.lock:
                with self._lock:
                    if self._closing or event.started or member.phone in self._active_users:
                        return
                if self._claim(event_hash, event):
                    self._send_text_throttled(user_id, union_id, _QUEUED_NOTICE, f"kb-q-{event_hash}")
        except Exception as error:
            _log_failure("知识库排队提示发送", error)

    def _send_text_throttled(self, user_id: str, union_id: str, text: str, idempotency_key: str) -> bool:
        self._send_bucket.acquire()
        result = self.channel.send_text(
            user_id or union_id, text, idempotency_key,
            receive_type="user" if user_id else "union_id",
        )
        if not result.ok:
            logger.warning("知识库机器人回复发送失败")
        return bool(result.ok)

    def _run(self, event_hash: str, event: _InflightEvent, user_id: str, union_id: str, question: str) -> None:
        try:
            with event.lock:
                event.started = True
                claimed = self._claim(event_hash, event)
            if claimed:
                self._answer_and_send(event_hash, user_id, union_id, question)
        except Exception as error:
            _log_failure("知识库消息处理", error)
        finally:
            with self._lock:
                del self._inflight_events[event_hash]

    def _catalog(self) -> list[str]:
        with self._source_lock:
            if time.monotonic() >= self._sources_expire_at:
                self._source_ids = list(dict.fromkeys(
                    source["id"] for source in self.sag.sources()
                    if isinstance(source["id"], str) and 1 <= len(source["id"]) <= 128
                    and source["status"] not in {"deleting", "delete_failed"}
                ))
                self._sources_expire_at = time.monotonic() + _SOURCE_CACHE_SECONDS
            return self._source_ids

    def invalidate_sources(self, source_id: str | None = None) -> None:
        with self._source_lock:
            self._sources_expire_at = 0.0
        self.sag.invalidate_meta(source_id)
        self._cache.bump_revision()

    def _answer_and_send(self, event_hash: str, user_id: str, union_id: str, question: str) -> None:
        active_key = None
        trace = QaTrace(req=event_hash[:12], q_len=len(question), question=question)
        try:
            try:
                member = self.repository.member(user_id, union_id)
                # 同一在册成员可能分别用 userId 和 union_id 触发回调。
                reply = _DENIED
                trace.outcome = "denied"
                if member is not None:
                    trace.user_phone = member.phone
                    with self._lock:
                        if member.phone not in self._active_users:
                            active_key = member.phone
                            self._active_users.add(active_key)
                    if active_key:
                        reply = self._reply(member, user_id, union_id, question, trace=trace)
                    else:
                        trace.outcome = "rate_limited"
                        reply = _RATE_LIMITED
            except Exception as error:
                _log_failure("知识库查询", error)
                trace.outcome = "error"
                trace.err = _error_tag(error)
                reply = _UNAVAILABLE

            t_reply = time.monotonic()
            try:
                sent_ok = self._send_text_throttled(user_id, union_id, reply, f"kb-{event_hash}")
                if not sent_ok and not trace.err:
                    trace.err = "send:SendFailed"
            except Exception as error:
                _log_failure("知识库机器人回复发送", error)
                if not trace.err:
                    trace.err = f"send:{_error_tag(error)}"
            finally:
                trace.reply_ms = max(0, int(round((time.monotonic() - t_reply) * 1000.0)))
        finally:
            if active_key is not None:
                with self._lock:
                    self._active_users.remove(active_key)
            if self._qa_logger is not None:
                try:
                    self._qa_logger.record(trace)
                except Exception:
                    pass

    def _reply(
        self, member: MemberScope, user_id: str, union_id: str, question: str,
        *, trace: QaTrace | None = None,
    ) -> str:
        sources = self.repository.allowed_sources(member, self._catalog())
        if trace is not None:
            trace.sources = len(sources)
        if not sources:
            if trace is not None:
                trace.outcome = "denied"
            return _DENIED
        if len(question) > 4000:
            if trace is not None:
                trace.outcome = "too_long"
            return "问题过长，请缩短到 4000 字以内再试。"
        greeting = match_greeting_reply(question)
        if greeting is not None:
            if trace is not None:
                trace.outcome = "greeting"
                trace.mode = "shortcut"
            return greeting

        revision_before = self._cache.revision
        cached = self._cache.get(question, sources)
        answer = cached
        if answer is None:
            if trace is not None:
                trace.mode = "direct" if self._llm is not None else "agent"
            answer = (self._retrieve_direct_rag(question, sources, trace=trace) if self._llm is not None
                      else self._retrieve(question, sources, trace=trace))
        elif trace is not None:
            trace.outcome = "cache_hit"
            trace.mode = "shortcut"
        used_sources = list(answer.used_sources) if answer else sources
        current = self.repository.member(user_id, union_id)
        if (current is None or current.phone != member.phone
                or self.repository.allowed_sources(current, used_sources) != used_sources
                or not set(used_sources).issubset(self._catalog())):
            if trace is not None:
                trace.outcome = "denied"
            return _DENIED
        if answer is None:
            if trace is not None and trace.outcome not in {"rejected_rerank", "rejected_llm", "rejected_no_citation", "rejected_empty"}:
                trace.outcome = "rejected_empty"
            return _NO_MATCH
        if cached is None:
            self._cache.put(question, sources, answer, expected_revision=revision_before)
            if trace is not None:
                trace.outcome = "answered"
        if trace is not None:
            trace.docs = [name for name, _ in answer.references[:5]]
        return self._format_answer_with_refs(answer, question=question, owner_phone=current.phone, trace=trace)

    def _format_answer_with_refs(
        self, answer: CachedAnswer, *, question: str = "", owner_phone: str = "", trace: QaTrace | None = None,
    ) -> str:
        def reference_text(refs: tuple[tuple[str, tuple[int, ...]], ...], numbers: set[int]) -> str:
            lines = []
            for name, refs_numbers in refs:
                markers = " ".join(f"[{n}]" for n in refs_numbers if n in numbers)
                if markers:
                    lines.append(f"{markers} {name}")
            return "\n\n参考文档\n" + "\n".join(lines) if lines else ""

        refs = answer.references
        all_numbers = {n for _, numbers in refs for n in numbers}
        full_text, _ = _render_unbounded(answer.marked_answer, all_numbers)
        full_text = full_text.strip()
        full_message = full_text + reference_text(refs, all_numbers)
        displayed = refs[:5]
        allowed = {n for _, numbers in displayed for n in numbers}
        if len(full_message) <= _ANSWER_LIMIT:
            body, _ = _render_unbounded(answer.marked_answer, allowed)
            return body.strip() + reference_text(displayed, allowed)

        suffix = ""
        body_limit = _ANSWER_LIMIT
        if self._public_base_url and owner_phone and answer.used_sources:
            try:
                ref_payload = [{"name": name, "numbers": list(nums)} for name, nums in refs]
                token = self.repository.save_answer_snapshot(
                    owner_phone, list(answer.used_sources), question, full_text, ref_payload,
                )
                link = f"{self._public_base_url}/h5/kb-answer#{token}"
                suffix = f"\n\n内容较长，完整回答请查看：\n{link}"
                body_limit = min(_SNAPSHOT_PREVIEW_LIMIT, _ANSWER_LIMIT - len(suffix))
                if trace is not None:
                    trace.h5_snap = True
            except Exception as error:
                _log_failure("保存知识库完整回答快照", error)

        while displayed and len(reference_text(displayed, allowed)) >= body_limit:
            displayed = displayed[:-1]
            allowed = {n for _, numbers in displayed for n in numbers}
        ref_budget = len(reference_text(displayed, allowed))
        body, visible, _ = _visible_answer(answer.marked_answer, allowed, limit=max(0, body_limit - ref_budget))
        return body.strip() + reference_text(displayed, set(visible)) + suffix

    def _select_evidence(
        self, question: str, candidates: list[RetrievedEvidence], *, trace: QaTrace | None = None,
    ) -> list[RetrievedEvidence]:
        """Rerank 精排与降级安全：仅在 Rerank 成功返回时应用 rerank_min_score 硬拒答。"""
        if not candidates:
            return []
        if self._rerank is not None:
            t_rr = time.monotonic()
            try:
                docs = [
                    f"{item.filename or item.source_name} {item.heading}\n{item.content}".strip()
                    for item in candidates
                ]
                ranked = self._rerank.rerank(question, docs, top_n=_EVIDENCE_TOP_N)
            except Exception as error:
                _log_failure("知识库 Rerank 精排", error)
                if trace is not None:
                    trace.rr_fallback = True
                    trace.err = trace.err or f"rerank:{_error_tag(error)}"
            else:
                if trace is not None and ranked:
                    trace.top_rr = ranked[0][1]
                selected: list[RetrievedEvidence] = []
                for idx, score in ranked:
                    if 0 <= idx < len(candidates) and score >= self._rerank_min_score:
                        selected.append(candidates[idx])
                return selected[:_EVIDENCE_TOP_N]
            finally:
                if trace is not None:
                    trace.rerank_ms = max(0, int(round((time.monotonic() - t_rr) * 1000.0)))
        # 未配置 Rerank 或 Rerank 异常降级：不套用 rerank_min_score，防止分数量纲不同误拒。
        return candidates[:_EVIDENCE_TOP_N]

    def _retrieve_direct_rag(
        self, question: str, sources: list[str], *, trace: QaTrace | None = None,
    ) -> CachedAnswer | None:
        assert self._llm is not None
        t_search = time.monotonic()
        try:
            candidates = self.sag.search_sections(question, sources, top_k=_RETRIEVE_TOP_K)
        finally:
            if trace is not None:
                trace.search_ms = max(0, int(round((time.monotonic() - t_search) * 1000.0)))
        if trace is not None:
            trace.cand_n = len(candidates)
        if not candidates:
            if trace is not None:
                trace.outcome = "rejected_empty"
            return None
        evidence = self._select_evidence(question, candidates, trace=trace)
        if not evidence:
            if trace is not None:
                trace.outcome = "rejected_rerank"
            return None

        evidence_blocks: list[str] = []
        evidence_by_num: dict[int, RetrievedEvidence] = {}
        for idx, item in enumerate(evidence, 1):
            evidence_by_num[idx] = item
            label_parts = [p for p in (item.filename or item.source_name, item.heading) if p]
            header = " · ".join(label_parts) if label_parts else f"资料 {idx}"
            evidence_blocks.append(f"[{idx}] {header}\n{item.content}")

        t_llm = time.monotonic()
        try:
            raw_output = self._llm.synthesize(question, evidence_blocks)
        finally:
            if trace is not None:
                trace.llm_ms = max(0, int(round((time.monotonic() - t_llm) * 1000.0)))
        if not raw_output:
            if trace is not None:
                trace.outcome = "rejected_llm"
            return None

        renumbered: dict[int, int] = {}
        selected_evidence: dict[int, RetrievedEvidence] = {}

        def replace_marker(old_number: int) -> str:
            item = evidence_by_num.get(old_number)
            if item is None:
                return ""
            if old_number not in renumbered:
                new_num = len(selected_evidence) + 1
                renumbered[old_number] = new_num
                selected_evidence[new_num] = item
            return f"\0{renumbered[old_number]}\0"

        rendered = render_markdown(raw_output, numbered_reference=replace_marker)
        _, all_numbers = _render_unbounded(rendered)
        if not all_numbers:
            if trace is not None:
                trace.outcome = "rejected_no_citation"
            return None
        references: dict[tuple[str, str], tuple[str, list[int]]] = {}
        for num in all_numbers:
            ev = selected_evidence[num]
            doc_key = ev.document_id or ev.filename or ev.source_name
            display_name = ev.filename or ev.source_name or f"资料 {num}"
            references.setdefault((ev.source_id, doc_key or ev.chunk_id), (display_name, []))[1].append(num)
        return CachedAnswer(
            rendered, tuple((name, tuple(nums)) for name, nums in references.values()),
            tuple(sorted({item.source_id for item in evidence})),
        )

    def _retrieve(
        self, question: str, sources: list[str], *, trace: QaTrace | None = None,
    ) -> CachedAnswer | None:
        t_agent = time.monotonic()
        grounded_answers: list[str] = []
        selected_citations: dict[int, dict] = {}
        used_sources: set[str] = set()
        uncited_answer = ""
        uncited_scope: list[str] = []
        for scope, response in self.sag.iter_ask(question, sources):
            if not scope or not set(sources).issuperset(scope):
                raise ValueError("SAG Agent used an unauthorized source scope")
            validate_citations(response["citations"], set(scope))
            citations = {citation["n"]: citation for citation in response["citations"]}
            if len(citations) != len(response["citations"]):
                raise ValueError("SAG Agent returned ambiguous citation numbers")
            renumbered: dict[int, int] = {}

            def replace_marker(old_number: int) -> str:
                citation = citations.get(old_number)
                if citation is None or citation.get("mapped") is False:
                    return ""
                if old_number not in renumbered:
                    number = len(selected_citations) + 1
                    renumbered[old_number] = number
                    selected_citations[number] = {**citation, "n": number}
                return f"\0{renumbered[old_number]}\0"

            answer = render_markdown(response["output"], numbered_reference=replace_marker)
            if renumbered:
                grounded_answers.append(answer)
                used_sources.update(scope)
            elif not uncited_answer:
                uncited_answer = answer
                uncited_scope = scope

        if trace is not None:
            trace.llm_ms = max(0, int(round((time.monotonic() - t_agent) * 1000.0)))
        combined = "\n\n".join(grounded_answers) or uncited_answer
        if not combined.strip():
            return None
        _, visible_numbers = _render_unbounded(combined)
        evidence_by_source: dict[str, list[dict]] = {}
        for number in visible_numbers:
            citation = selected_citations[number]
            evidence_by_source.setdefault(citation["source_id"], []).append(citation)

        documents: dict[int, CitationDocument] = {}
        for source_id, evidence in evidence_by_source.items():
            try:
                documents.update(self.sag.citation_documents(source_id, evidence))
            except Exception:
                continue
        references: dict[tuple[str, str], tuple[str, list[int]]] = {}
        for number in visible_numbers:
            document = documents.get(number)
            if document is None:
                continue
            name = " ".join(document.filename.split())[:100]
            if name:
                key = (selected_citations[number]["source_id"], document.id)
                references.setdefault(key, (name, []))[1].append(number)
        return CachedAnswer(
            combined, tuple((name, tuple(nums)) for name, nums in references.values()),
            tuple(sorted(used_sources or set(uncited_scope))),
        )


def configure_knowledge_bot(
    settings: KnowledgeSettings, kb: KnowledgeBotConfig, repository: KnowledgeBotStore,
) -> KnowledgeBot | None:
    if not (
        kb.sag_user.strip() and valid_api_url(kb.api_url) and valid_api_url(kb.api_base)
        and all((kb.app_id, kb.app_secret, kb.encrypt_key, kb.verify_token))
    ):
        logger.warning("知识库机器人配置不完整，入口未启用")
        return None
    if settings.conflicts_with_main(kb):
        logger.warning("知识库机器人凭证与任务机器人冲突，入口未启用")
        return None

    try:
        validate_api_key(kb.llm_api_key)
        validate_api_key(kb.rerank_api_key)
    except ValueError:
        logger.warning("知识库模型凭据包含控制字符，入口未启用")
        return None

    try:
        repository.init_schema()
    except Exception:
        logger.error("知识库机器人数据库初始化失败，入口未启用")
        return None
    channel = ZdxlzChannel(channel_config(settings.config, kb))
    llm = (
        ChatLlmClient(kb.llm_base_url, kb.llm_model, kb.llm_api_key)
        if kb.has_direct_llm and valid_api_url(kb.llm_base_url)
        else None
    )
    rerank = (
        RerankClient(kb.rerank_url, kb.rerank_model, kb.rerank_api_key)
        if kb.has_rerank and valid_api_url(kb.rerank_url)
        else None
    )
    return KnowledgeBot(
        channel,
        SagClient(kb.api_url, kb.sag_user),
        repository,
        llm=llm,
        rerank=rerank,
        rerank_min_score=kb.rerank_min_score_value,
        max_workers=kb.max_workers,
        max_pending=kb.max_pending,
        cache_ttl_seconds=kb.cache_ttl_seconds,
        public_base_url=settings.config.public_base_url,
        qa_logger=KbQaLogger(settings.config.logs_dir, salt=kb.app_id),
    )
