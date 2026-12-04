"""SAG 信源、文档和跨请求的替换任务。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from threading import Condition
from typing import BinaryIO

import httpx

from ..config import KnowledgeBotConfig
from ..state import BizError
from .bot import KnowledgeBot
from .management_store import ManagementStore, Operation
from .sag import SagClient
from .settings import KnowledgeSettings, valid_api_url
from .storage import KnowledgeBotStore

logger = logging.getLogger(__name__)
UPLOAD_EXTENSIONS = (".md", ".txt", ".docx", ".pptx", ".xlsx", ".xls", ".csv", ".pdf")
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_BATCH_FILES = 5
DELETING = {"deleting", "delete_failed"}
_PDF_WARNING = "未提取到有效文字，疑似纯图片扫描件。请转为文字版或 Word 后重传。"


def job_view(job: dict | None) -> dict | None:
    if job is None:
        return None
    return {key: job.get(key) for key in ("id", "status", "error")}


def pdf_warning(document: dict) -> str | None:
    if not str(document["filename"]).lower().endswith(".pdf"):
        return None
    if document["status"] == "ready" and document.get("chunk_count") == 0:
        return _PDF_WARNING
    if document["status"] == "failed" and (
        document.get("parser_status") == "failed" or document.get("error_stage") == "parse"
        or any(marker in str(document.get("error") or "").lower()
               for marker in ("空文本", "文本为空", "内容为空", "有效内容", "没有提取", "未提取", "解析失败",
                              "empty text", "no text", "no valid text"))
    ):
        return _PDF_WARNING
    return None


def document_view(document: dict, operation: Operation | None = None) -> dict:
    result = {key: document.get(key) for key in (
        "id", "source_id", "filename", "status", "size_bytes", "chunk_count", "event_count",
        "error", "updated_at", "progress", "processing_stage",
    )}
    result["deletion_job"] = job_view(document.get("deletion_job"))
    result["warning"] = pdf_warning(document)
    result["replacement"] = ({"new_document_id": operation.new_document_id, "filename": operation.filename,
                              "stage": "deleting_old" if operation.job_id else "processing_new",
                              "error": operation.error} if operation else None)
    return result


def upstream_error(error: httpx.HTTPError) -> BizError:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in {400, 404, 409, 413, 422}:
            defaults = {400: "SAG 拒绝了请求", 404: "信源或文档不存在", 409: "SAG 正在处理冲突操作",
                        413: "文件超出 SAG 的上传上限", 422: "SAG 未接受提交的数据"}
            # 仅采用 SAG 的业务错误信封，避免透传框架异常和响应正文。
            try:
                message = (error.response.json().get("error") or {}).get("message")
            except (ValueError, AttributeError):
                message = None
            return BizError(status, "KB_SAG_REQUEST_FAILED",
                            message[:300] if isinstance(message, str) and message else defaults[status])
        if status in {401, 403}:
            return BizError(502, "KB_SAG_ACCESS_DENIED", "SAG 拒绝访问，请检查固定登录账号及权限")
    return BizError(503, "KB_SAG_UNAVAILABLE", "SAG 暂不可用，请稍后重试")


class KnowledgeManagement:
    def __init__(self, settings: KnowledgeSettings, repository: KnowledgeBotStore,
                 bot: KnowledgeBot | None, startup: KnowledgeBotConfig) -> None:
        self.settings = settings
        self.repository = repository
        self.store = ManagementStore(repository)
        self.bot = bot
        self.startup = startup
        self._operations_lock = Condition()
        self._active_sources: set[str] = set()
        self._ready_signatures: dict[tuple[str, str], frozenset[tuple[str, str]]] = {}

    @contextmanager
    def _source_operation(self, source_id: str):
        # 同一信源的删除需要与该信源的文档维护互斥。
        with self._operations_lock:
            self._operations_lock.wait_for(lambda: source_id not in self._active_sources)
            self._active_sources.add(source_id)
        try:
            yield
        finally:
            with self._operations_lock:
                self._active_sources.remove(source_id)
                self._operations_lock.notify_all()

    def config(self, saved: KnowledgeBotConfig | None = None) -> KnowledgeBotConfig:
        if self.bot is not None:
            return self.startup
        return saved if saved is not None else self.settings.read()

    @staticmethod
    def engine_key(config: KnowledgeBotConfig) -> str:
        url = config.api_url.rstrip("/").removesuffix("/api/v1")
        return hashlib.sha256(url.encode()).hexdigest()

    @contextmanager
    def sag_for(self, config: KnowledgeBotConfig):
        if not config.sag_user.strip() or not valid_api_url(config.api_url):
            raise BizError(400, "KB_SAG_UNCONFIGURED", "请先配置 SAG API 地址和登录名")
        if self.bot is not None:
            yield self.bot.sag
        else:
            sag = SagClient(config.api_url, config.sag_user)
            try:
                yield sag
            finally:
                sag.close()

    def audit(self, actor: str, action: str, source_id: str, **detail) -> None:
        state = self.repository.state
        with state.lock, state.conn:
            state._insert_audit_unlocked(actor, action, "kb_source", source_id, {"source_id": source_id, **detail})
            state.conn.commit()

    def invalidate_sources(self, source_id: str | None = None) -> None:
        if self.bot is not None:
            self.bot.invalidate_sources(source_id)

    def save_scope(self, source_id: str, mode: str, departments: list[dict], members: list[dict], actor: str) -> None:
        with self._source_operation(source_id), self.sag_for(self.config()) as sag:
            if not any(source["id"] == source_id and source["status"] not in DELETING for source in sag.sources()):
                raise BizError(404, "KB_SOURCE_NOT_FOUND", "所选信源已不存在或正在删除，请刷新后重试")
            self.repository.replace_scope(source_id, mode, departments, members, actor)
            self.invalidate_sources(source_id)

    def delete_source(self, sag: SagClient, engine: str, source_id: str, actor: str) -> dict:
        with self._source_operation(source_id):
            operation = Operation(engine, source_id, "", actor)
            self.store.save(operation, "kb.source.delete")
            return job_view(self._submit_source_deletion(sag, operation))

    def _submit_source_deletion(self, sag: SagClient, operation: Operation) -> dict:
        try:
            job = sag.delete_source(operation.source_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {400, 403, 404, 422}:
                self._fail(operation, "SAG 未接受信源删除请求")
            raise
        finally:
            self.invalidate_sources()
        operation = replace(operation, job_id=job["id"])
        self.store.save(operation)
        self._finish_job(operation, job)
        return job

    def documents(self, sag: SagClient, engine: str, source_id: str) -> list[dict]:
        with self._source_operation(source_id):
            items = sag.document_list(source_id)
            self._observe_ready_documents(engine, source_id, items)
            operations = {operation.document_id: operation for operation in self.store.operations(engine, source_id)}
        return [document_view(item, operations.get(item["id"])) for item in items if item["source_id"] == source_id]

    def _observe_ready_documents(self, engine: str, source_id: str, items: list[dict]) -> None:
        key = (engine, source_id)
        signature = frozenset(
            (item["id"], str(item.get("updated_at") or ""))
            for item in items if item["source_id"] == source_id and item["status"] == "ready"
        )
        previous = self._ready_signatures.get(key)
        self._ready_signatures[key] = signature
        if previous != signature and (previous is not None or signature):
            self.invalidate_sources(source_id)

    def upload(self, sag: SagClient, source_id: str, filename: str, stream: BinaryIO, actor: str) -> dict:
        with self._source_operation(source_id):
            document = sag.upload_document(source_id, filename, stream)
            self.invalidate_sources(source_id)
            self.audit(actor, "kb.document.upload", source_id, filename=filename, document_id=document["id"])
            return document_view(document)

    def replace_document(self, sag: SagClient, engine: str, source_id: str, document_id: str,
                         filename: str, stream: BinaryIO, actor: str) -> dict:
        with self._source_operation(source_id):
            self._check_replacement(engine, source_id, document_id)
            old = sag.document(source_id, document_id)
            if old.get("status") in DELETING:
                raise BizError(409, "KB_DOCUMENT_DELETING", "旧文档正在删除，无法替换")
            document = sag.upload_document(source_id, filename, stream)
            if document["id"] == document_id or document["source_id"] != source_id:
                raise BizError(502, "KB_SAG_INVALID_DOCUMENT", "SAG 未返回独立的新文档，原文档已保留")
            operation = Operation(engine, source_id, document_id, actor, filename, document["id"])
            try:
                self.store.save(operation, "kb.document.replace")
            except Exception:
                logger.exception("登记知识库文档替换任务失败")
                raise BizError(503, "KB_REPLACEMENT_SAVE_FAILED",
                               "无法登记替换任务，原文档已保留。请刷新文档列表核对新文件状态。") from None
            self.invalidate_sources(source_id)
            return document_view(document)

    def delete_document(self, sag: SagClient, engine: str, source_id: str, document_id: str, actor: str) -> dict:
        with self._source_operation(source_id):
            self._check_replacement(engine, source_id, document_id)
            document = next((item for item in sag.document_list(source_id)
                             if item["id"] == document_id and item["source_id"] == source_id), None)
            if document is None:
                raise BizError(404, "KB_DOCUMENT_NOT_FOUND", "所选文档不存在，请刷新后重试")
            job = sag.delete_document(source_id, document_id)
            self.invalidate_sources(source_id)
            self.audit(actor, "kb.document.delete", source_id, filename=document["filename"], document_id=document_id)
            return job_view(job)

    def _check_replacement(self, engine: str, source_id: str, document_id: str) -> None:
        active = [item for item in self.store.operations(engine, source_id) if not item.error]
        if any(not item.document_id for item in active):
            raise BizError(409, "KB_SOURCE_DELETING", "信源正在删除，无法继续维护文档")
        if any(document_id in {item.document_id, item.new_document_id} for item in active):
            raise BizError(409, "KB_REPLACEMENT_PENDING", "该文档的替换任务尚未完成")

    def _finish_job(self, operation: Operation, job: dict) -> None:
        if job["status"] == "succeeded":
            self.store.finish(operation)
            if not operation.document_id:
                self._ready_signatures.pop((operation.engine_key, operation.source_id), None)
            self.invalidate_sources(operation.source_id)
        elif job["status"] in {"failed", "paused"}:
            message = "旧文档删除未完成，新旧文档均保留" if operation.document_id else "SAG 信源清理未完成"
            self._fail(operation, message)

    def _fail(self, operation: Operation, message: str) -> None:
        action = "kb.document.replace.failed" if operation.document_id else "kb.source.delete.failed"
        self.store.save(replace(operation, error=message), action)

    def _advance(self, sag: SagClient, operation: Operation) -> None:
        if operation.job_id:
            self._finish_job(operation, sag.job(operation.job_id))
            return
        if not operation.document_id:
            self._submit_source_deletion(sag, operation)
            return
        source, old_id, new_id = operation.source_id, operation.document_id, operation.new_document_id
        try:
            document = sag.document(source, new_id)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            self._fail(operation, "新文档已不存在，原文档已保留")
            return
        if document.get("id") != new_id or document.get("source_id") != source:
            self._fail(operation, "SAG 返回的新文档标识不匹配，原文档已保留")
            return
        if document["status"] in {"failed", "paused", *DELETING}:
            self._fail(operation, pdf_warning(document) or "新文档未能完成处理，原文档已保留")
        elif document["status"] == "ready":
            if not document.get("chunk_count"):
                self._fail(operation, pdf_warning(document) or "新文档未生成可查询分块，原文档已保留")
                return
            self.invalidate_sources(source)
            try:
                job = sag.delete_document(source, old_id)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 404:
                    self.store.finish(operation)
                    return
                if error.response.status_code in {400, 403, 422}:
                    self._fail(operation, "SAG 拒绝删除旧文档，请检查新旧文档")
                    return
                raise
            operation = replace(operation, job_id=job["id"])
            self.store.save(operation)
            self._finish_job(operation, job)

    def reconcile(self) -> None:
        config = self.config()
        if not config.sag_user.strip() or not valid_api_url(config.api_url):
            return
        engine = self.engine_key(config)
        sources = dict.fromkeys(item.source_id for item in self.store.operations(engine) if not item.error)
        if not sources:
            return
        with self.sag_for(config) as sag:
            for source_id in sources:
                with self._source_operation(source_id):
                    # 前台操作可能在等待信源时完成，取得操作权后重新读取。
                    operations = self.store.operations(engine, source_id)
                    deleting_source = any(not item.document_id for item in operations)
                    for operation in operations:
                        if operation.error or (operation.document_id and deleting_source):
                            continue
                        try:
                            self._advance(sag, operation)
                        except (httpx.HTTPError, ValueError, KeyError):
                            logger.warning("知识库后台任务暂未同步，稍后重试")
                    if operations and not deleting_source and self.bot is not None:
                        try:
                            self._observe_ready_documents(engine, source_id, sag.document_list(source_id))
                        except (httpx.HTTPError, ValueError, KeyError):
                            logger.warning("知识库文档状态暂未同步，稍后重试")

    @asynccontextmanager
    async def lifespan(self, _app):
        stop = asyncio.Event()

        async def run():
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=4)
                except asyncio.TimeoutError:
                    try:
                        await asyncio.to_thread(self.reconcile)
                    except Exception:
                        logger.exception("知识库后台任务同步失败")

        task = asyncio.create_task(run())
        try:
            yield
        finally:
            stop.set()
            await task
