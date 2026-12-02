"""知识库机器人的配置、后台执行和单聊回复。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from ..channels.zdxlz import ZdxlzChannel
from ..config import Config, is_valid_public_base_url
from ..state import StateStore
from .sag import SagClient
from .storage import KnowledgeBotStore

logger = logging.getLogger(__name__)
_DENIED = "您好，您的知识库问答权限尚未开通，请联系管理员。"
_UNAVAILABLE = "知识库暂时无法完成查询，请稍后再试。"
_NO_MATCH = "暂未在您有权限的知识库中找到相关内容。可以换个问法再试。"
_MAX_PENDING = 64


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
        summaries: list[str] = []
        hits: set[str] = set()
        evidence_by_source: dict[str, list[dict]] = {}
        for scope, response in self.sag.iter_search(question, sources):
            sections = response["sections"]
            source_hits = response.get("source_hits", [])
            # 摘要可能已合并全部片段。发现越权或无法归属的证据时丢弃整次结果。
            if any(evidence.get("source_id") not in scope for evidence in [*sections, *source_hits]):
                raise ValueError("SAG returned evidence outside the authorized source scope")
            hits.update(hit["source_id"] for hit in source_hits)
            if not sections:
                continue
            summary = (response.get("summary") or "").strip()
            excerpts = (section["content"].strip() for section in sections[:3])
            summaries.append(summary or "\n\n".join(excerpts))
            for section in sections:
                source_id = section["source_id"]
                hits.add(source_id)
                evidence_by_source.setdefault(source_id, []).append(section)

        answer = "\n\n".join(summary for summary in summaries if summary)
        if not answer:
            return "", sorted(hits)
        names: dict[str, None] = {}
        for source_id, evidence in evidence_by_source.items():
            try:
                for filename in self._reference_names(source_id, evidence):
                    clean_name = " ".join(filename.split())[:100]
                    if clean_name:
                        names[clean_name] = None
            except Exception:
                continue
            if len(names) >= 5:
                break

        answer = answer[:1400] + ("…" if len(answer) > 1400 else "")
        if names:
            answer += "\n\n参考文档\n" + "\n".join(f"- {name}" for name in list(names)[:5])
        else:
            answer += "\n\n参考文档名称暂不可用。"
        return answer, sorted(hits)

    def _reference_names(self, source_id: str, evidence: list[dict]) -> list[str]:
        documents = self.sag.documents(source_id)
        if not documents:
            return []
        document_ids, event_ids, chunk_ids = set(), set(), set()
        for section in evidence:
            metadata = section.get("metadata") or {}
            document_id = metadata.get("document_id")
            if isinstance(document_id, str) and document_id in documents:
                document_ids.add(document_id)
                continue
            event_ids.update(metadata.get("event_ids") or [])
            if section.get("chunk_id"):
                chunk_ids.add(section["chunk_id"])
        if event_ids or chunk_ids:
            try:
                document_ids.update(self.sag.document_ids_for_evidence(source_id, event_ids, chunk_ids))
            except Exception:
                pass
        if not document_ids and chunk_ids and len(documents) <= 5:
            for document_id in documents:
                try:
                    if self.sag.document_contains_chunks(source_id, document_id, chunk_ids):
                        document_ids.add(document_id)
                except Exception:
                    continue
        return [documents[doc_id] for doc_id in sorted(document_ids) if doc_id in documents]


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
