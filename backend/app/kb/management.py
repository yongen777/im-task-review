"""SAG 信源、文档和跨请求的替换任务。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Condition, Event
from typing import BinaryIO

import httpx

from ..config import KnowledgeBotConfig, SHANGHAI_TZ, parse_dt
from ..state import BizError
from .bot import KnowledgeBot
from .management_store import ManagementStore, Operation
from .ocr import (
    IMAGE_EXTENSIONS,
    OCR_MODES,
    OcrProcessingError,
    VisionOcrClient,
    assemble_markdown,
    inspect_pdf,
    is_image_filename,
    is_pdf_filename,
    normalize_image_to_jpeg,
    render_pdf_page_to_jpeg,
    target_markdown_filename,
)
from .ocr_store import (
    OcrJob,
    OcrJobStore,
    extract_ocr_job_id,
    new_ocr_job_id,
    ocr_job_dir,
    ocr_job_document_view,
    remove_job_dir,
)
from .sag import SagAuthError, SagClient
from .settings import KnowledgeSettings, valid_api_url
from .storage import KnowledgeBotStore

logger = logging.getLogger(__name__)
UPLOAD_EXTENSIONS = (".md", ".txt", ".docx", ".pptx", ".xlsx", ".xls", ".csv", ".pdf", *IMAGE_EXTENSIONS)
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_BATCH_FILES = 5
DELETING = {"deleting", "delete_failed"}
_PROGRESSING_DOC_STATUSES = {"pending", "processing", "loading", "extracting", "pausing"}
_OCR_DOC_WORKERS = 2
_OCR_PAGE_WORKERS = 3
_PDF_WARNING = "未提取到有效文字，疑似纯图片扫描件。请转为文字版或 Word 后重传。"


def job_view(job: dict | None) -> dict | None:
    if job is None:
        return None
    return {key: job.get(key) for key in ("id", "status", "error")}


def _parse_doc_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI_TZ)
        return dt.astimezone(SHANGHAI_TZ)
    except ValueError:
        pass
    try:
        dt = parse_dt(text)
        return dt.astimezone(SHANGHAI_TZ) if dt.tzinfo else dt.replace(tzinfo=SHANGHAI_TZ)
    except Exception:
        return None


def _exact_int_size(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def _match_uploaded_document(
    documents: object,
    *,
    filename: str,
    size_bytes: int,
    exclude_id: str,
    started_at: str,
    now_dt: datetime,
) -> tuple[str, dict | None]:
    """严格核查 SAG 中是否已有本次上传尝试后落库的同名新文档。

    返回三态：
    - ("matched", doc)：严格满足同名 + 精确整数字节数 + created_at 在 [started_at-5s, now+60s] 窗口内的唯一文档；
    - ("ambiguous", None)：响应格式异常、存在多条候选、或存在缺 id/非法状态/缺合法 created_at/size_bytes 的同名记录；
    - ("missing", None)：响应为合法列表且确认不存在匹配的新文档，允许安全重传。
    """
    if not isinstance(documents, list):
        return "ambiguous", None
    started_ts = _parse_doc_timestamp(started_at)
    if started_ts is None:
        return "ambiguous", None
    lower = started_ts - timedelta(seconds=5)
    upper = (now_dt.astimezone(SHANGHAI_TZ) if now_dt.tzinfo else now_dt.replace(tzinfo=SHANGHAI_TZ)) + timedelta(seconds=60)
    matched: list[dict] = []
    unverifiable_same_name = False
    for doc in documents:
        if not isinstance(doc, dict):
            return "ambiguous", None
        if doc.get("filename") != filename:
            continue
        raw_id = doc.get("id")
        doc_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not doc_id:
            unverifiable_same_name = True
            continue
        if doc_id == exclude_id:
            continue
        raw_status = doc.get("status")
        if raw_status is not None and not isinstance(raw_status, str):
            unverifiable_same_name = True
            continue
        if raw_status in DELETING:
            continue
        doc_created = _parse_doc_timestamp(doc.get("created_at"))
        doc_size = _exact_int_size(doc.get("size_bytes"))
        if doc_created is None or doc_size is None:
            unverifiable_same_name = True
            continue
        if doc_created < lower or doc_created > upper:
            continue
        if doc_size != int(size_bytes):
            continue
        matched.append(doc)
    if len(matched) == 1 and not unverifiable_same_name:
        return "matched", matched[0]
    if len(matched) > 1 or unverifiable_same_name:
        return "ambiguous", None
    return "missing", None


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


class DocumentRestartRequired(BizError):
    def __init__(self, message: str, *, confirmation_token: str = "", restart_reason: str = "") -> None:
        super().__init__(409, "KB_DOCUMENT_RESTART_REQUIRED", message)
        self.confirmation_token = confirmation_token
        self.restart_reason = restart_reason


def _restart_required_error(error: httpx.HTTPStatusError) -> DocumentRestartRequired | None:
    if error.response.status_code != 409:
        return None
    try:
        payload = error.response.json().get("error")
    except (ValueError, AttributeError):
        return None
    if not isinstance(payload, dict) or payload.get("code") != "document_restart_required":
        return None
    message = payload.get("message")
    token = payload.get("confirmation_token")
    reason = payload.get("restart_reason")
    return DocumentRestartRequired(
        message[:300] if isinstance(message, str) and message else "文档旧断点无法沿用，请确认重新处理文档",
        confirmation_token=token if isinstance(token, str) else "",
        restart_reason=reason if isinstance(reason, str) else "",
    )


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
        self.ocr_store = OcrJobStore(repository)
        self.bot = bot
        self.startup = startup
        self._operations_lock = Condition()
        self._active_sources: set[str] = set()
        self._ready_signatures: dict[tuple[str, str], frozenset[tuple[str, str, int | None]]] = {}
        self._watched_documents: dict[tuple[str, str], set[str]] = {}
        self._ocr_executor = ThreadPoolExecutor(max_workers=_OCR_DOC_WORKERS, thread_name_prefix="imtask-kb-ocr")
        self._ocr_active_jobs: set[str] = set()
        self._ocr_closing = False
        self._ocr_stop = Event()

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

    def save_scope(
        self, source_id: str, mode: str, departments: list[dict], members: list[dict], actor: str,
        roles: list[dict] | None = None,
    ) -> None:
        with self._source_operation(source_id), self.sag_for(self.config()) as sag:
            if not any(source["id"] == source_id and source["status"] not in DELETING for source in sag.sources()):
                raise BizError(404, "KB_SOURCE_NOT_FOUND", "所选信源已不存在或正在删除，请刷新后重试")
            self.repository.replace_scope(source_id, mode, departments, members, actor, roles=roles)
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
            self._sync_document_states(engine, source_id, items)
            operations = {operation.document_id: operation for operation in self.store.operations(engine, source_id)}
            ocr_jobs = self.ocr_store.list_jobs(engine, source_id)
        sag_docs = [document_view(item, operations.get(item["id"])) for item in items if item["source_id"] == source_id]
        return [ocr_job_document_view(job) for job in ocr_jobs] + sag_docs

    def _watch_document(self, engine: str, source_id: str, document_id: str) -> None:
        if not document_id:
            return
        with self._operations_lock:
            self._watched_documents.setdefault((engine, source_id), set()).add(document_id)

    def _observe_ready_documents(self, engine: str, source_id: str, items: list[dict]) -> bool:
        key = (engine, source_id)
        signature = frozenset(
            (item["id"], str(item.get("updated_at") or ""), item.get("chunk_count"))
            for item in items if item["source_id"] == source_id and item["status"] == "ready"
        )
        previous = self._ready_signatures.get(key)
        self._ready_signatures[key] = signature
        if previous != signature and (previous is not None or signature):
            self.invalidate_sources(source_id)
            return True
        return False

    def _sync_document_states(self, engine: str, source_id: str, items: list[dict]) -> None:
        key = (engine, source_id)
        source_items = {item["id"]: item for item in items if item["source_id"] == source_id}
        invalidated = self._observe_ready_documents(engine, source_id, items)
        ready_watched = False
        with self._operations_lock:
            watched = self._watched_documents.get(key)
            if watched:
                remaining: set[str] = set()
                for doc_id in watched:
                    doc = source_items.get(doc_id)
                    if doc is None:
                        continue
                    if doc.get("status") in _PROGRESSING_DOC_STATUSES:
                        remaining.add(doc_id)
                    elif doc.get("status") == "ready":
                        ready_watched = True
                if remaining:
                    self._watched_documents[key] = remaining
                else:
                    self._watched_documents.pop(key, None)
            active_docs = {
                doc_id for doc_id, doc in source_items.items()
                if doc.get("status") in _PROGRESSING_DOC_STATUSES
            }
            if active_docs:
                self._watched_documents.setdefault(key, set()).update(active_docs)
        if ready_watched and not invalidated:
            self.invalidate_sources(source_id)

    def _enqueue_ocr_job(self, job: OcrJob) -> None:
        with self._operations_lock:
            if self._ocr_closing:
                raise BizError(503, "KB_OCR_CLOSING", "服务正在停止，暂无法提交 OCR 任务")
            if job.job_id in self._ocr_active_jobs:
                raise BizError(409, "KB_OCR_RUNNING", "该文档正在 OCR 解析中，请稍候")
            self._ocr_active_jobs.add(job.job_id)
        try:
            self._ocr_executor.submit(self._run_ocr_job_safe, job.job_id, job.engine_key, job.source_id)
        except Exception:
            with self._operations_lock:
                self._ocr_active_jobs.discard(job.job_id)
            raise

    def _prepare_ocr_job(
        self, engine: str, source_id: str, filename: str, stream: BinaryIO, actor: str,
        *, ocr_mode: str | None = None, replace_document_id: str = "",
    ) -> tuple[OcrJob | None, Path | None]:
        """判断文件是否需要 OCR；独立图片自动优先走 ocr_vl_model（未配置回退 ocr_model），扫描版 PDF 固定走 ocr_model。"""
        ocr_cfg = self.settings.read()
        data_dir = self.repository.state.data_dir

        if is_image_filename(filename):
            if not ocr_cfg.has_ocr:
                raise BizError(
                    400, "KB_OCR_UNCONFIGURED",
                    "当前未启用图片 OCR 解析，请在服务环境配置 OCR 模型后再上传图片",
                )
            resolved_mode = (
                ocr_mode if ocr_mode in OCR_MODES
                else ("vl" if ocr_cfg.has_ocr_vl else "ocr")
            )
            if resolved_mode == "vl" and not ocr_cfg.has_ocr_vl:
                resolved_mode = "ocr"
            raw = stream.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                raise BizError(413, "KB_FILE_TOO_LARGE", "图片文件超出上传上限")
            try:
                jpeg_bytes = normalize_image_to_jpeg(raw)
            except OcrProcessingError as exc:
                raise BizError(400, "KB_INVALID_IMAGE", str(exc)) from None
            job_id = new_ocr_job_id()
            job_dir = ocr_job_dir(data_dir, job_id)
            job_dir.mkdir(parents=True, exist_ok=True)
            try:
                (job_dir / "source.jpg").write_bytes(jpeg_bytes)
                job = self.ocr_store.create(OcrJob(
                    job_id=job_id,
                    engine_key=engine,
                    source_id=source_id,
                    actor=actor,
                    orig_filename=filename,
                    target_filename=target_markdown_filename(filename),
                    ocr_mode=resolved_mode,
                    replace_document_id=replace_document_id,
                    status="ocr_pending",
                    total_pages=1,
                    done_pages=0,
                    progress=0,
                ))
            except Exception:
                remove_job_dir(data_dir, job_id)
                raise
            return job, None

        if is_pdf_filename(filename) and ocr_cfg.has_ocr:
            job_id = new_ocr_job_id()
            job_dir = ocr_job_dir(data_dir, job_id)
            job_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = job_dir / "source.pdf"
            try:
                with pdf_path.open("wb") as fh:
                    shutil.copyfileobj(stream, fh, length=64 * 1024)
                try:
                    inspection = inspect_pdf(pdf_path)
                except OcrProcessingError as exc:
                    raise BizError(400, "KB_INVALID_PDF", str(exc)) from None
                if inspection is None or not inspection.is_scanned:
                    # 正常文字版 PDF 或本机无检测工具时，直接走原 SAG 通道不消耗 OCR token。
                    return None, pdf_path
                if inspection.page_count > ocr_cfg.ocr_max_pages:
                    raise BizError(
                        400, "KB_OCR_TOO_MANY_PAGES",
                        f"扫描版 PDF 共 {inspection.page_count} 页，超过单次 OCR 上限（{ocr_cfg.ocr_max_pages} 页），请拆分后上传",
                    )
                job = self.ocr_store.create(OcrJob(
                    job_id=job_id,
                    engine_key=engine,
                    source_id=source_id,
                    actor=actor,
                    orig_filename=filename,
                    target_filename=target_markdown_filename(filename),
                    ocr_mode="ocr",
                    replace_document_id=replace_document_id,
                    status="ocr_pending",
                    total_pages=inspection.page_count,
                    done_pages=0,
                    progress=0,
                ))
                return job, None
            except Exception:
                remove_job_dir(data_dir, job_id)
                raise

        return None, None

    def _run_ocr_job_safe(self, job_id: str, engine: str, source_id: str) -> None:
        try:
            self._run_ocr_job(job_id, engine, source_id)
        except Exception:
            logger.exception("知识库异步 OCR 任务未捕获异常 job_id=%s", job_id)
            self.ocr_store.update_state(job_id, status="failed", error="OCR 转换发生内部异常，请点击重试")
        finally:
            with self._operations_lock:
                self._ocr_active_jobs.discard(job_id)

    @staticmethod
    def _write_text_atomic(path: Path, text: str) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def _run_ocr_job(self, job_id: str, engine: str, source_id: str) -> None:
        job = self.ocr_store.get(engine, source_id, job_id)
        if job is None:
            return
        if self._ocr_stop.is_set():
            self.ocr_store.update_state(job_id, status="failed", error="服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")
            return
        data_dir = self.repository.state.data_dir
        job_dir = ocr_job_dir(data_dir, job_id)
        pages_dir = job_dir / "pages"
        cache_dir = job_dir / "cache"

        uploaded_doc_id = job.uploaded_document_id
        md_bytes: bytes | None = None

        try:
            if not uploaded_doc_id:
                pages_dir.mkdir(parents=True, exist_ok=True)
                cache_dir.mkdir(parents=True, exist_ok=True)
                img_src = job_dir / "source.jpg"
                pdf_src = job_dir / "source.pdf"
                is_pdf = pdf_src.is_file()
                if not is_pdf and not img_src.is_file():
                    self.ocr_store.update_state(job_id, status="failed", error="临时原件已清理，请删除后重新上传")
                    return

                ocr_cfg = self.settings.read()
                if not ocr_cfg.has_ocr:
                    self.ocr_store.update_state(job_id, status="failed", error="OCR 模型配置已清空，请重新配置后点击重试")
                    return

                model_name = ocr_cfg.effective_ocr_vl_model if job.ocr_mode == "vl" else ocr_cfg.effective_ocr_model
                total_pages = max(1, job.total_pages)
                self.ocr_store.update_state(
                    job_id, status="ocr_processing", total_pages=total_pages,
                    done_pages=job.done_pages, progress=min(90, int(job.done_pages / total_pages * 90)), error=None,
                )

                page_texts: dict[int, str] = {}
                with VisionOcrClient(
                    ocr_cfg.effective_ocr_base_url, model_name, ocr_cfg.effective_ocr_api_key,
                    stop_event=self._ocr_stop,
                ) as client:
                    if not is_pdf:
                        if self._ocr_stop.is_set():
                            raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")
                        cache_file = cache_dir / "page_0001.md"
                        if cache_file.is_file():
                            page_texts[1] = cache_file.read_text(encoding="utf-8")
                        else:
                            text = client.recognize_jpeg(img_src.read_bytes(), mode=job.ocr_mode)
                            self._write_text_atomic(cache_file, text)
                            page_texts[1] = text
                        self.ocr_store.update_state(job_id, status="ocr_processing", done_pages=1, progress=90)
                    else:
                        pending_pages: list[int] = []
                        for page_no in range(1, total_pages + 1):
                            cache_file = cache_dir / f"page_{page_no:04d}.md"
                            if cache_file.is_file():
                                page_texts[page_no] = cache_file.read_text(encoding="utf-8")
                            else:
                                pending_pages.append(page_no)
                        done_count = len(page_texts)
                        if done_count:
                            self.ocr_store.update_state(
                                job_id, status="ocr_processing",
                                done_pages=done_count, progress=min(90, int(done_count / total_pages * 90)),
                            )

                        def process_page(page_no: int) -> tuple[int, str]:
                            if self._ocr_stop.is_set():
                                raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")
                            jpeg = render_pdf_page_to_jpeg(pdf_src, page_no, pages_dir)
                            if self._ocr_stop.is_set():
                                raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")
                            text = client.recognize_jpeg(jpeg, mode="ocr")
                            self._write_text_atomic(cache_dir / f"page_{page_no:04d}.md", text)
                            return page_no, text

                        if pending_pages:
                            workers = min(_OCR_PAGE_WORKERS, len(pending_pages))
                            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="imtask-kb-ocr-page") as pool:
                                futures = {pool.submit(process_page, p): p for p in pending_pages}
                                for fut in as_completed(futures):
                                    page_no = futures[fut]
                                    try:
                                        p, text = fut.result()
                                    except OcrProcessingError as exc:
                                        for other in futures:
                                            other.cancel()
                                        if self._ocr_stop.is_set():
                                            raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理") from None
                                        raise OcrProcessingError(f"第 {page_no}/{total_pages} 页识别失败：{exc}") from None
                                    page_texts[p] = text
                                    done_count += 1
                                    self.ocr_store.update_state(
                                        job_id, status="ocr_processing",
                                        done_pages=done_count, progress=min(90, int(done_count / total_pages * 90)),
                                    )

                md_text = assemble_markdown(job.orig_filename, list(page_texts.items()), is_pdf=is_pdf)
                md_bytes = md_text.encode("utf-8")
                self.ocr_store.update_state(job_id, status="ocr_processing", done_pages=total_pages, progress=95)

            if self._ocr_stop.is_set():
                raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")

            config = self.config()
            if self.engine_key(config) != engine:
                raise OcrProcessingError("SAG 接口地址已变更，为防错传已中止入库，请删除后重新上传")

            with self.sag_for(config) as sag, self._source_operation(source_id):
                current_job = self.ocr_store.get(engine, source_id, job_id)
                if current_job is None:
                    return
                active_ops = [item for item in self.store.operations(engine, source_id) if not item.error]
                if any(not item.document_id for item in active_ops):
                    self.ocr_store.delete(job_id)
                    return
                if current_job.replace_document_id:
                    self._check_replacement(
                        engine, source_id, current_job.replace_document_id, exclude_ocr_job_id=job_id,
                    )

                doc_id = current_job.uploaded_document_id
                doc_status = ""
                if not doc_id:
                    assert md_bytes is not None
                    # 1. 先预热 SAG 登录令牌，严格隔离「登录超时」与「上传 POST 超时」。
                    sag.ensure_authenticated()

                    document: dict | None = None
                    if current_job.upload_started_at:
                        # 曾经发起过上传 POST 但结果未知：必须先向 SAG 对账；对账失败绝不盲目二次 POST。
                        try:
                            existing_docs = sag.document_list(source_id)
                        except (httpx.HTTPError, SagAuthError):
                            raise OcrProcessingError(
                                "无法核对上次上传结果（SAG 暂不可用），为防重复创建已中止上传，请稍后重试"
                            ) from None
                        match_state, matched_doc = _match_uploaded_document(
                            existing_docs,
                            filename=current_job.target_filename,
                            size_bytes=len(md_bytes),
                            exclude_id=current_job.replace_document_id,
                            started_at=current_job.upload_started_at,
                            now_dt=self.repository.state.now(),
                        )
                        if match_state == "ambiguous":
                            raise OcrProcessingError(
                                "检测到无法唯一确认归属的同名文档，为防重复或误删已中止自动入库，请刷新文档列表人工核对"
                            )
                        if match_state == "matched" and matched_doc is not None:
                            if current_job.replace_document_id:
                                raise OcrProcessingError(
                                    "上次替换上传结果未确认，为防误删原文档已暂停自动替换，请刷新文档列表人工核对"
                                )
                            document = matched_doc

                    if document is None:
                        had_prior_upload = bool(current_job.upload_started_at)
                        started_at = self.ocr_store.mark_upload_started(job_id)
                        try:
                            document = sag.upload_document(source_id, current_job.target_filename, io.BytesIO(md_bytes))
                        except SagAuthError:
                            # 401 后刷新访问令牌失败/超时说明前一次 POST 已被 401 拒绝、二次 POST 尚未发出。
                            if not had_prior_upload:
                                self.ocr_store.clear_upload_started(job_id)
                            raise OcrProcessingError("知识库鉴权刷新失败，请稍后点击「重试解析」") from None
                        except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError):
                            # 请求超时/中断不等于 SAG 未创建：立即严格对账；仅普通上传且唯一精确命中才接管。
                            try:
                                existing_docs = sag.document_list(source_id)
                            except (httpx.HTTPError, SagAuthError):
                                raise OcrProcessingError(
                                    "上传至知识库超时且暂无法核对结果，请稍后点击「重试解析」自动对账（不会盲目重复创建）"
                                ) from None
                            match_state, recovered = _match_uploaded_document(
                                existing_docs,
                                filename=current_job.target_filename,
                                size_bytes=len(md_bytes),
                                exclude_id=current_job.replace_document_id,
                                started_at=started_at,
                                now_dt=self.repository.state.now(),
                            )
                            if match_state == "matched" and recovered is not None and not current_job.replace_document_id:
                                document = recovered
                            elif match_state == "matched" and current_job.replace_document_id:
                                raise OcrProcessingError(
                                    "替换文档上传超时且检测到同名新文档，为防误删原文档已暂停自动替换，请刷新文档列表核对"
                                ) from None
                            elif match_state == "ambiguous":
                                raise OcrProcessingError(
                                    "上传至知识库超时且存在多份无法区分的同名文档，请刷新文档列表人工核对"
                                ) from None
                            else:
                                raise OcrProcessingError(
                                    "上传至知识库超时，当前未确认文档是否已创建，请稍后点击「重试解析」继续对账"
                                ) from None

                    doc_id = document["id"]
                    doc_status = str(document.get("status") or "")
                    if current_job.replace_document_id and (
                        doc_id == current_job.replace_document_id or document.get("source_id", source_id) != source_id
                    ):
                        raise OcrProcessingError("SAG 未返回独立的新文档，原文档已保留")
                    self.ocr_store.mark_uploaded(job_id, doc_id)

                if current_job.replace_document_id:
                    operation = Operation(
                        engine, source_id, current_job.replace_document_id,
                        current_job.actor, current_job.target_filename, doc_id,
                    )
                    inserted = self.store.save_if_absent(operation, "kb.document.replace")
                    if not inserted:
                        existing_op = next(
                            (op for op in self.store.operations(engine, source_id)
                             if op.document_id == current_job.replace_document_id),
                            None,
                        )
                        if existing_op is None or existing_op.new_document_id != doc_id:
                            raise OcrProcessingError("该文档已有其他替换任务进行中，请刷新文档列表核对")
                else:
                    if doc_status != "ready":
                        self._watch_document(engine, source_id, doc_id)
                    self.audit(
                        current_job.actor, "kb.document.upload", source_id,
                        filename=current_job.target_filename, orig_filename=current_job.orig_filename,
                        document_id=doc_id, ocr_mode=current_job.ocr_mode,
                    )
                self.invalidate_sources(source_id)
                self.ocr_store.delete(job_id)
        except OcrProcessingError as exc:
            self.ocr_store.update_state(job_id, status="failed", error=str(exc))
        except BizError as exc:
            self.ocr_store.update_state(job_id, status="failed", error=exc.message)
        except (httpx.HTTPError, SagAuthError) as exc:
            msg = "知识库鉴权失败，请检查固定登录账号及 SAG 状态" if isinstance(exc, SagAuthError) else upstream_error(exc).message
            self.ocr_store.update_state(job_id, status="failed", error=msg)
        finally:
            if pages_dir.exists() and not pages_dir.is_symlink():
                shutil.rmtree(pages_dir, ignore_errors=True)

    def upload(self, sag: SagClient, source_id: str, filename: str, stream: BinaryIO, actor: str,
               *, engine: str | None = None, ocr_mode: str | None = None) -> dict:
        resolved_engine = engine if engine is not None else self.engine_key(self.config())
        ocr_job, temp_pdf = self._prepare_ocr_job(
            resolved_engine, source_id, filename, stream, actor, ocr_mode=ocr_mode,
        )
        if ocr_job is not None:
            try:
                self._enqueue_ocr_job(ocr_job)
            except Exception:
                self.ocr_store.delete(ocr_job.job_id)
                raise
            return ocr_job_document_view(ocr_job)
        try:
            with self._source_operation(source_id):
                if temp_pdf is not None:
                    with temp_pdf.open("rb") as pdf_fh:
                        document = sag.upload_document(source_id, filename, pdf_fh)
                else:
                    document = sag.upload_document(source_id, filename, stream)
                if document.get("status") != "ready":
                    self._watch_document(resolved_engine, source_id, document["id"])
                self.invalidate_sources(source_id)
                self.audit(actor, "kb.document.upload", source_id, filename=filename, document_id=document["id"])
                return document_view(document)
        finally:
            if temp_pdf is not None:
                remove_job_dir(self.repository.state.data_dir, temp_pdf.parent.name)

    def reprocess_document(
        self, sag: SagClient, engine: str, source_id: str, document_id: str, actor: str,
        *, confirmation_token: str | None = None,
    ) -> dict:
        ocr_job_id = extract_ocr_job_id(document_id)
        if ocr_job_id is not None:
            with self._source_operation(source_id):
                job = self.ocr_store.get(engine, source_id, ocr_job_id)
                if job is None:
                    raise BizError(404, "KB_DOCUMENT_NOT_FOUND", "所选 OCR 任务不存在，请刷新后重试")
                if job.status != "failed":
                    raise BizError(409, "KB_DOCUMENT_NOT_FAILED", "仅处理失败的 OCR 任务支持重试解析")
                if job.replace_document_id:
                    self._check_replacement(engine, source_id, job.replace_document_id, exclude_ocr_job_id=ocr_job_id)
                if not job.uploaded_document_id:
                    if not self.settings.read().has_ocr:
                        raise BizError(400, "KB_OCR_UNCONFIGURED", "当前未配置 OCR 视觉模型，请先配置后再重试")
                    job_dir = ocr_job_dir(self.repository.state.data_dir, ocr_job_id)
                    if not (job_dir / "source.jpg").is_file() and not (job_dir / "source.pdf").is_file():
                        raise BizError(409, "KB_OCR_SOURCE_MISSING", "临时原件已清理，请删除该记录后重新上传")
                claimed = self.ocr_store.claim_retry(engine, source_id, ocr_job_id)
                if claimed is None:
                    raise BizError(409, "KB_DOCUMENT_STATE_CHANGED", "该 OCR 任务状态已变化或已被清理，请刷新后重试")
                try:
                    self._enqueue_ocr_job(claimed)
                except Exception:
                    self.ocr_store.update_state(ocr_job_id, status="failed", error=job.error)
                    raise
                self.audit(
                    actor, "kb.document.reprocess", source_id,
                    filename=job.orig_filename, document_id=document_id, ocr_job_id=ocr_job_id,
                )
                return {"id": ocr_job_id, "status": "queued", "error": None}
        token = (confirmation_token or "").strip() or None
        with self._source_operation(source_id):
            self._check_replacement(engine, source_id, document_id)
            document = sag.document(source_id, document_id)
            if document.get("id") != document_id or document.get("source_id") != source_id:
                raise BizError(404, "KB_DOCUMENT_NOT_FOUND", "所选文档不存在，请刷新后重试")
            status = document.get("status")
            waiting_confirm = status == "paused" and document.get("processing_stage") == "waiting_confirmation"
            if token is not None:
                if not waiting_confirm:
                    raise BizError(409, "KB_DOCUMENT_STATE_CHANGED", "文档状态已变化，无需确认重处理，请刷新后重试")
            elif status != "failed" and not waiting_confirm:
                raise BizError(409, "KB_DOCUMENT_NOT_FAILED", "仅处理失败或等待确认重处理的文档支持重试解析")
            try:
                job = sag.reprocess_document(source_id, document_id, confirmation_token=token)
            except httpx.HTTPStatusError as exc:
                restart = _restart_required_error(exc)
                if restart is not None:
                    raise restart from None
                raise
            self._watch_document(engine, source_id, document_id)
            self.invalidate_sources(source_id)
            self.audit(actor, "kb.document.reprocess", source_id,
                       filename=document.get("filename", ""), document_id=document_id,
                       confirmed=bool(token))
            return job_view(job)

    def replace_document(self, sag: SagClient, engine: str, source_id: str, document_id: str,
                         filename: str, stream: BinaryIO, actor: str, *, ocr_mode: str | None = None) -> dict:
        if extract_ocr_job_id(document_id) is not None:
            raise BizError(409, "KB_OCR_REPLACE_UNSUPPORTED", "OCR 预处理记录请直接「重试解析」或删除后重新上传")
        with self._source_operation(source_id):
            self._check_replacement(engine, source_id, document_id)
            old = sag.document(source_id, document_id)
            if old.get("status") in DELETING:
                raise BizError(409, "KB_DOCUMENT_DELETING", "旧文档正在删除，无法替换")
            ocr_job, temp_pdf = self._prepare_ocr_job(
                engine, source_id, filename, stream, actor, ocr_mode=ocr_mode, replace_document_id=document_id,
            )
            if ocr_job is not None:
                try:
                    self._enqueue_ocr_job(ocr_job)
                except Exception:
                    self.ocr_store.delete(ocr_job.job_id)
                    raise
                return ocr_job_document_view(ocr_job)
            try:
                if temp_pdf is not None:
                    with temp_pdf.open("rb") as pdf_fh:
                        document = sag.upload_document(source_id, filename, pdf_fh)
                else:
                    document = sag.upload_document(source_id, filename, stream)
            finally:
                if temp_pdf is not None:
                    remove_job_dir(self.repository.state.data_dir, temp_pdf.parent.name)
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
        ocr_job_id = extract_ocr_job_id(document_id)
        if ocr_job_id is not None:
            with self._source_operation(source_id):
                job = self.ocr_store.get(engine, source_id, ocr_job_id)
                if job is None:
                    raise BizError(404, "KB_DOCUMENT_NOT_FOUND", "所选 OCR 任务不存在，请刷新后重试")
                with self._operations_lock:
                    if ocr_job_id in self._ocr_active_jobs:
                        raise BizError(409, "KB_OCR_RUNNING", "该文档正在 OCR 解析中，请稍候完成后再删除")
                self.ocr_store.delete(ocr_job_id)
                self.audit(actor, "kb.document.delete", source_id, filename=job.orig_filename, document_id=document_id)
                return {"id": ocr_job_id, "status": "succeeded", "error": None}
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

    def _check_replacement(
        self, engine: str, source_id: str, document_id: str, *, exclude_ocr_job_id: str | None = None,
    ) -> None:
        active = [item for item in self.store.operations(engine, source_id) if not item.error]
        if any(not item.document_id for item in active):
            raise BizError(409, "KB_SOURCE_DELETING", "信源正在删除，无法继续维护文档")
        if any(document_id in {item.document_id, item.new_document_id} for item in active):
            raise BizError(409, "KB_REPLACEMENT_PENDING", "该文档的替换任务尚未完成")
        if any(
            job.replace_document_id == document_id
            and job.status != "failed"
            and job.job_id != exclude_ocr_job_id
            for job in self.ocr_store.list_jobs(engine, source_id)
        ):
            raise BizError(409, "KB_REPLACEMENT_PENDING", "该文档的 OCR 替换任务正在处理中")

    def _finish_job(self, operation: Operation, job: dict) -> None:
        if job["status"] == "succeeded":
            self.store.finish(operation)
            if not operation.document_id:
                self._ready_signatures.pop((operation.engine_key, operation.source_id), None)
                with self._operations_lock:
                    self._watched_documents.pop((operation.engine_key, operation.source_id), None)
                self.ocr_store.delete_for_source(operation.engine_key, operation.source_id)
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
        op_sources = [item.source_id for item in self.store.operations(engine) if not item.error]
        with self._operations_lock:
            watched_sources = [sid for (eng, sid), ids in self._watched_documents.items() if eng == engine and ids]
        sources = dict.fromkeys([*op_sources, *watched_sources])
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
                    with self._operations_lock:
                        has_watched = bool(self._watched_documents.get((engine, source_id)))
                    if not deleting_source and (has_watched or (operations and self.bot is not None)):
                        try:
                            self._sync_document_states(engine, source_id, sag.document_list(source_id))
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code == 404:
                                self._ready_signatures.pop((engine, source_id), None)
                                with self._operations_lock:
                                    self._watched_documents.pop((engine, source_id), None)
                                self.invalidate_sources(source_id)
                            else:
                                logger.warning("知识库文档状态暂未同步，稍后重试")
                        except (httpx.HTTPError, ValueError, KeyError):
                            logger.warning("知识库文档状态暂未同步，稍后重试")

    def _recover_interrupted_ocr_jobs(self) -> None:
        config = self.config()
        if not valid_api_url(config.api_url):
            return
        try:
            recovered = self.ocr_store.fail_interrupted_jobs(self.engine_key(config))
            if recovered:
                logger.info("已恢复上次中断的知识库 OCR 任务数量=%d", recovered)
        except Exception:
            logger.exception("恢复中断的知识库 OCR 任务失败")

    @asynccontextmanager
    async def lifespan(self, _app):
        await asyncio.to_thread(self._recover_interrupted_ocr_jobs)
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
            # 停机时先关闭 OCR 接单并立即置位 _ocr_stop 唤醒所有退避等待，再等待后台任务退出。
            with self._operations_lock:
                self._ocr_closing = True
            self._ocr_stop.set()
            stop.set()
            await task
            await asyncio.to_thread(self._ocr_executor.shutdown, wait=True, cancel_futures=True)
