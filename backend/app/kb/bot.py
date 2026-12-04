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
from .sag import CitationDocument, SagClient, validate_citations
from .settings import KnowledgeSettings, channel_config, valid_api_url
from .storage import KnowledgeBotStore, MemberScope

logger = logging.getLogger(__name__)
_DENIED = "您好，您的知识库问答权限尚未开通，请联系管理员。"
_UNAVAILABLE = "知识库暂时无法完成查询，请稍后再试。"
_NO_MATCH = "暂未在您有权限的知识库中找到相关内容。可以换个问法再试。"
_RATE_LIMITED = "上一条问题正在查询中，请稍候片刻再发新问题。"
_MAX_PENDING = 64
_ANSWER_LIMIT = 1400
_SOURCE_CACHE_SECONDS = 30


def _visible_answer(answer: str, allowed: set[int] | None = None) -> tuple[str, list[int]]:
    """只记录限长后的完整引用，保留代码与被转义的普通方括号。"""
    retained: dict[int, None] = {}
    parts: list[str] = []
    remaining = _ANSWER_LIMIT
    # CommonMark 会将输入的 NUL 转成 U+FFFD，NUL 仅可能来自渲染器的引用回调。
    for index, segment in enumerate(answer.split("\0")):
        reference = index % 2 == 1
        if reference and allowed is not None and int(segment) not in allowed:
            continue
        text = f"[{segment}]" if reference else segment
        if len(text) > remaining:
            if not reference:
                parts.append(text[:remaining])
            return "".join(parts).rstrip() + "…", list(retained)
        parts.append(text)
        remaining -= len(text)
        if reference:
            retained[int(segment)] = None
    return "".join(parts), list(retained)


class KnowledgeBot:
    def __init__(self, channel: ZdxlzChannel, sag: SagClient, repository: KnowledgeBotStore) -> None:
        self.channel = channel
        self.sag = sag
        self.repository = repository
        self._lock = threading.Lock()
        self._queued: set[str] = set()
        self._active_users: set[str] = set()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="imtask-kb")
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
        self._executor.shutdown()
        try:
            self.sag.close()
        finally:
            self.channel.close()

    def queue_depth(self) -> int:
        """当前排队或正在处理的请求数。"""
        with self._lock:
            return len(self._queued)

    def enqueue(self, event_id: str, user_id: str, union_id: str, question: str) -> bool:
        app_id = self.channel.config.app_id
        event_hash = hashlib.sha256(f"{app_id}\0{event_id}".encode()).hexdigest()
        with self._lock:
            if event_hash in self._queued:
                return True
            if len(self._queued) >= _MAX_PENDING:
                return False
            self._queued.add(event_hash)
            try:
                self._executor.submit(self._run, event_hash, user_id, union_id, question)
            except RuntimeError:
                self._queued.remove(event_hash)
                return False
        return True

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

    def invalidate_sources(self) -> None:
        with self._source_lock:
            self._sources_expire_at = 0.0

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
                reply = _UNAVAILABLE

            try:
                result = self.channel.send_text(
                    user_id or union_id, reply, f"kb-{event_hash}",
                    receive_type="user" if user_id else "union_id",
                )
                if not result.ok:
                    logger.warning("知识库机器人回复发送失败")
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
        reply, _ = self._retrieve(question, sources)
        # 检索期间可能撤权或重绑，发送前重新检查本轮实际使用的信源。
        current = self.repository.member(user_id, union_id)
        if current is None or current.phone != member.phone or self.repository.allowed_sources(current, sources) != sources:
            return _DENIED
        if not set(sources).issubset(self._catalog()):
            return _DENIED
        return reply or _NO_MATCH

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
        _, visible_numbers = _visible_answer(combined)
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
        answer, _ = _visible_answer(combined, {n for _, numbers in displayed for n in numbers})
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
    return KnowledgeBot(channel, SagClient(kb.api_url, kb.sag_user), repository)
