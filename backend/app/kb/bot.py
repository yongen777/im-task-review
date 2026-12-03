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
from ..config import Config, is_valid_public_base_url
from ..state import StateStore
from .sag import CitationDocument, SagClient, validate_citations
from .storage import KnowledgeBotStore

logger = logging.getLogger(__name__)
_DENIED = "您好，您的知识库问答权限尚未开通，请联系管理员。"
_UNAVAILABLE = "知识库暂时无法完成查询，请稍后再试。"
_NO_MATCH = "暂未在您有权限的知识库中找到相关内容。可以换个问法再试。"
_MAX_PENDING = 64
_ANSWER_LIMIT = 1400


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

    @asynccontextmanager
    async def lifespan(self, _app):
        try:
            yield
        finally:
            await asyncio.to_thread(self._executor.shutdown)
            self.sag.close()
            self.channel.close()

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
        started = time.monotonic()
        try:
            if not self.repository.claim(event_hash, len(question)):
                return
            status, hits = self._answer_and_send(event_hash, user_id, union_id, question)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self.repository.finish(event_hash, status, elapsed_ms, hits)
        except Exception:
            logger.warning("知识库问答记录读写失败")
        finally:
            with self._lock:
                self._queued.remove(event_hash)

    def _answer_and_send(
        self, event_hash: str, user_id: str, union_id: str, question: str,
    ) -> tuple[str, list[str]]:
        active_key = None
        hits: list[str] = []
        try:
            try:
                phone, sources = self.repository.access(user_id, union_id)
                # 同一在册成员可能分别用 userId 和 union_id 触发回调。
                key = f"member:{phone}" if phone else f"event:{union_id or user_id}"
                with self._lock:
                    if key in self._active_users:
                        return "rate_limited", []
                    self._active_users.add(key)
                    active_key = key
                if not sources:
                    reply, status = _DENIED, "denied"
                elif len(question) > 4000:
                    reply, status = "问题过长，请缩短到 4000 字以内再试。", "invalid_query"
                else:
                    reply, hits = self._retrieve(question, sources)
                    status = "answered" if reply else "no_match"
                    reply = reply or _NO_MATCH
                    # 检索期间可能撤权或重绑，发送前重新检查授权范围。
                    current_phone, current_sources = self.repository.access(user_id, union_id)
                    if current_phone != phone or not set(sources).issubset(current_sources):
                        reply, status, hits = _DENIED, "denied", []
            except Exception:
                reply, status, hits = _UNAVAILABLE, "sag_error", []

            try:
                result = self.channel.send_text(
                    user_id or union_id, reply, f"kb-{event_hash}",
                    receive_type="user" if user_id else "union_id",
                )
                if not result.ok:
                    status = "send_error"
            except Exception:
                status = "send_error"
            return status, hits
        finally:
            if active_key is not None:
                with self._lock:
                    self._active_users.remove(active_key)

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


def configure_knowledge_bot(config: Config, state: StateStore, main_channel: ZdxlzChannel) -> KnowledgeBot | None:
    kb = config.kb
    if not (
        kb.sag_user.strip() and is_valid_public_base_url(kb.api_url)
        and is_valid_public_base_url(kb.api_base)
        and all((kb.app_id, kb.app_secret, kb.encrypt_key, kb.verify_token))
    ):
        logger.warning("知识库机器人配置不完整，入口未启用")
        return None
    if any(getattr(kb, key) == getattr(current, key)
           for current in (config, main_channel.config)
           for key in ("app_id", "app_secret", "encrypt_key", "verify_token")):
        logger.warning("知识库机器人凭证与任务机器人冲突，入口未启用")
        return None

    repository = KnowledgeBotStore(state)
    try:
        repository.init_schema()
    except Exception:
        logger.error("知识库机器人数据库初始化失败，入口未启用")
        return None
    channel = ZdxlzChannel(Config(
        public_port=config.public_port, admin_port=config.admin_port, public_base_url=config.public_base_url,
        app_id=kb.app_id, app_secret=kb.app_secret, encrypt_key=kb.encrypt_key,
        verify_token=kb.verify_token, api_base=kb.api_base,
    ))
    return KnowledgeBot(channel, SagClient(kb.api_url, kb.sag_user), repository)
