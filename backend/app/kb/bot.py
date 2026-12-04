"""知识库机器人的配置、后台执行和单聊回复。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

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
)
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
                parts.append(text[:remaining])
            return "".join(parts).rstrip() + "…", list(retained), True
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
        self._cache = ExactAnswerCache(ttl_seconds=cache_ttl_seconds)
        self._send_bucket = TokenBucket(25.0, burst=8)
        self._lock = threading.Lock()
        self._queued: set[str] = set()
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
        self._notice_executor.shutdown(wait=False)
        self._executor.shutdown()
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
                    self.channel.close()

    def queue_depth(self) -> int:
        """当前排队或正在处理的请求数。"""
        with self._lock:
            return len(self._queued)

    def kb_revision(self) -> int:
        return self._cache.revision

    def enqueue(self, event_id: str, user_id: str, union_id: str, question: str) -> bool:
        app_id = self.channel.config.app_id
        event_hash = hashlib.sha256(f"{app_id}\0{event_id}".encode()).hexdigest()
        send_queue_notice = False
        with self._lock:
            if event_hash in self._queued:
                return True
            if len(self._queued) >= self._max_pending:
                return False
            send_queue_notice = len(self._queued) >= self._max_workers
            self._queued.add(event_hash)
            try:
                self._executor.submit(self._run, event_hash, user_id, union_id, question)
            except RuntimeError:
                self._queued.remove(event_hash)
                return False
        if send_queue_notice:
            try:
                self._notice_executor.submit(self._send_queue_notice, event_hash, user_id, union_id)
            except RuntimeError:
                pass
        return True

    def _send_queue_notice(self, event_hash: str, user_id: str, union_id: str) -> None:
        try:
            member = self.repository.member(user_id, union_id)
            if member is None:
                return
            with self._lock:
                if event_hash not in self._queued or member.phone in self._active_users:
                    return
            self._send_text_throttled(user_id, union_id, _QUEUED_NOTICE, f"kb-q-{event_hash}")
        except Exception:
            logger.debug("知识库排队提示发送跳过", exc_info=True)

    def _send_text_throttled(self, user_id: str, union_id: str, text: str, idempotency_key: str) -> None:
        self._send_bucket.acquire()
        result = self.channel.send_text(
            user_id or union_id, text, idempotency_key,
            receive_type="user" if user_id else "union_id",
        )
        if not result.ok:
            logger.warning("知识库机器人回复发送失败")

    def _run(self, event_hash: str, user_id: str, union_id: str, question: str) -> None:
        try:
            if self.repository.claim(event_hash):
                self._answer_and_send(event_hash, user_id, union_id, question)
        except Exception:
            logger.warning("知识库消息处理失败")
        finally:
            with self._lock:
                self._queued.remove(event_hash)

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
        try:
            try:
                member = self.repository.member(user_id, union_id)
                # 同一在册成员可能分别用 userId 和 union_id 触发回调。
                reply = _DENIED
                if member is not None:
                    with self._lock:
                        if member.phone not in self._active_users:
                            active_key = member.phone
                            self._active_users.add(active_key)
                    reply = self._reply(member, user_id, union_id, question) if active_key else _RATE_LIMITED
            except Exception:
                logger.warning("知识库查询异常", exc_info=True)
                reply = _UNAVAILABLE

            try:
                self._send_text_throttled(user_id, union_id, reply, f"kb-{event_hash}")
            except Exception:
                logger.warning("知识库机器人回复发送失败")
        finally:
            if active_key is not None:
                with self._lock:
                    self._active_users.remove(active_key)

    def _reply(self, member: MemberScope, user_id: str, union_id: str, question: str) -> str:
        sources = self.repository.allowed_sources(member, self._catalog())
        if not sources:
            return _DENIED
        if len(question) > 4000:
            return "问题过长，请缩短到 4000 字以内再试。"
        greeting = match_greeting_reply(question)
        if greeting is not None:
            return greeting

        revision_before = self._cache.revision
        cached = self._cache.get(question, sources)
        if cached is not None:
            reply = cached.reply
        else:
            if self._llm is not None:
                reply, full_text, refs = self._retrieve_direct_rag(question, sources)
            else:
                reply, _ = self._retrieve(question, sources)
                full_text, refs = "", ()
            # 检索期间可能撤权或重绑，发送与写缓存前重新检查本轮实际使用的信源。
            current = self.repository.member(user_id, union_id)
            if current is None or current.phone != member.phone or self.repository.allowed_sources(current, sources) != sources:
                return _DENIED
            if not set(sources).issubset(self._catalog()):
                return _DENIED
            final_reply = reply or _NO_MATCH
            self._cache.put(
                question, sources,
                CachedAnswer(reply=final_reply, full_markdown=full_text, references=refs),
                expected_revision=revision_before,
            )
            return final_reply

        # 缓存命中同样做实时权限复核，防止撤权后读到旧缓存。
        current = self.repository.member(user_id, union_id)
        if current is None or current.phone != member.phone or self.repository.allowed_sources(current, sources) != sources:
            return _DENIED
        if not set(sources).issubset(self._catalog()):
            return _DENIED
        return reply or _NO_MATCH

    def _format_answer_with_refs(
        self,
        question: str,
        marked_answer: str,
        references_list: list[tuple[str, list[int]]],
    ) -> tuple[str, str, tuple[tuple[str, tuple[int, ...]], ...]]:
        """格式化最终密信回复；超 1400 字且配置了公网地址时自动保存只读快照并附 H5 链接。"""
        displayed = references_list[:5]
        allowed_nums = {n for _, numbers in displayed for n in numbers}
        preview, _, truncated = _visible_answer(marked_answer, allowed_nums, limit=_ANSWER_LIMIT)
        full_text, _ = _render_unbounded(marked_answer, {n for _, numbers in references_list for n in numbers})
        full_text = full_text.strip()
        ref_tuples = tuple((name, tuple(nums)) for name, nums in references_list)

        if truncated and self._public_base_url:
            short_body, short_nums, _ = _visible_answer(marked_answer, allowed_nums, limit=_SNAPSHOT_PREVIEW_LIMIT)
            short_body = short_body.strip()
            try:
                ref_payload = [{"name": name, "numbers": list(nums)} for name, nums in references_list]
                token = self.repository.save_answer_snapshot(question, full_text, ref_payload)
                link = f"{self._public_base_url}/h5/kb-answer?token={token}"
                short_refs = [(name, [n for n in nums if n in short_nums]) for name, nums in displayed]
                short_refs = [(name, nums) for name, nums in short_refs if nums]
                if short_refs:
                    short_body += "\n\n参考文档\n" + "\n".join(
                        " ".join([*(f"[{n}]" for n in nums), name]) for name, nums in short_refs
                    )
                short_body += f"\n\n内容较长，完整回答请查看：\n{link}"
                return short_body, full_text, ref_tuples
            except Exception:
                logger.warning("保存知识库完整回答快照失败，回退常规截断", exc_info=True)

        answer = preview.strip()
        if displayed:
            answer += "\n\n参考文档\n" + "\n".join(
                " ".join([*(f"[{n}]" for n in numbers), name]) for name, numbers in displayed
            )
        return answer, full_text, ref_tuples

    def _select_evidence(self, question: str, candidates: list[RetrievedEvidence]) -> list[RetrievedEvidence]:
        """Rerank 精排与降级安全：仅在 Rerank 成功返回时应用 rerank_min_score 硬拒答。"""
        if not candidates:
            return []
        if self._rerank is not None:
            try:
                docs = [
                    f"{item.filename or item.source_name} {item.heading}\n{item.content}".strip()
                    for item in candidates
                ]
                ranked = self._rerank.rerank(question, docs, top_n=_EVIDENCE_TOP_N)
            except Exception:
                logger.warning("知识库 Rerank 精排失败，平滑降级为 SAG 粗排结果", exc_info=True)
            else:
                selected: list[RetrievedEvidence] = []
                for idx, score in ranked:
                    if 0 <= idx < len(candidates) and score >= self._rerank_min_score:
                        selected.append(candidates[idx])
                return selected[:_EVIDENCE_TOP_N]
        # 未配置 Rerank 或 Rerank 异常降级：不套用 rerank_min_score，防止分数量纲不同误拒。
        return candidates[:_EVIDENCE_TOP_N]

    def _retrieve_direct_rag(
        self, question: str, sources: list[str],
    ) -> tuple[str, str, tuple[tuple[str, tuple[int, ...]], ...]]:
        assert self._llm is not None
        candidates = self.sag.search_sections(question, sources, top_k=_RETRIEVE_TOP_K)
        if not candidates:
            return "", "", ()
        evidence = self._select_evidence(question, candidates)
        if not evidence:
            return "", "", ()

        evidence_blocks: list[str] = []
        evidence_by_num: dict[int, RetrievedEvidence] = {}
        for idx, item in enumerate(evidence, 1):
            evidence_by_num[idx] = item
            label_parts = [p for p in (item.filename or item.source_name, item.heading) if p]
            header = " · ".join(label_parts) if label_parts else f"资料 {idx}"
            evidence_blocks.append(f"[{idx}] {header}\n{item.content}")

        raw_output = self._llm.synthesize(question, evidence_blocks)
        if not raw_output:
            return "", "", ()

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
        references: dict[tuple[str, str], tuple[str, list[int]]] = {}
        for num in all_numbers:
            ev = selected_evidence[num]
            doc_key = ev.document_id or ev.filename or ev.source_name
            display_name = ev.filename or ev.source_name
            if display_name:
                references.setdefault((ev.source_id, doc_key), (display_name, []))[1].append(num)
        return self._format_answer_with_refs(question, rendered, list(references.values()))

    def _retrieve(self, question: str, sources: list[str]) -> tuple[str, list[str]]:
        grounded_answers: list[str] = []
        selected_citations: dict[int, dict] = {}
        uncited_answer = ""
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
            elif not uncited_answer:
                uncited_answer = answer

        combined = "\n\n".join(grounded_answers) or uncited_answer
        _, visible_numbers, _ = _visible_answer(combined)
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
        displayed = list(references.values())[:5]
        answer, _, _ = _visible_answer(combined, {n for _, numbers in displayed for n in numbers})
        answer = answer.strip()
        if displayed:
            answer += "\n\n参考文档\n" + "\n".join(
                " ".join([*(f"[{n}]" for n in numbers), name]) for name, numbers in displayed
            )
        return answer, sorted(evidence_by_source)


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
    )
