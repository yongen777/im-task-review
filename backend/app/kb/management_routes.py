"""知识库超管的信源与文档接口。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from typing import Annotated

import httpx
from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from ..api.admin import error_response
from ..state import BizError
from . import management as kb

ResourceId = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
SourceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class SourceCreate(BaseModel):
    name: SourceName
    description: str = ""


class SourceUpdate(BaseModel):
    name: SourceName | None = None
    description: str | None = None


class DocumentReprocessRequest(BaseModel):
    confirmation_token: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = None


class _FileTooLarge(MultiPartException):
    pass


class _BoundedFiles(MultiPartParser):
    complete = False

    def on_part_begin(self) -> None:
        super().on_part_begin()
        self.part_bytes = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        self.part_bytes += end - start
        if self.part_bytes > kb.MAX_FILE_BYTES:
            raise _FileTooLarge("file too large")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.complete = True
        super().on_end()


@asynccontextmanager
async def upload_files(request: Request, field: str, max_files: int):
    content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        raise BizError(400, "KB_INVALID_UPLOAD", "请使用 multipart/form-data 上传文件")
    request_limit = max_files * kb.MAX_FILE_BYTES + 64 * 1024
    content_length = request.headers.get("Content-Length", "")

    async def bounded_body():
        size = 0
        try:
            async for chunk in request.stream():
                size += len(chunk)
                if size > request_limit:
                    raise _FileTooLarge("request too large")
                yield chunk
        except ClientDisconnect:
            raise MultiPartException("upload interrupted") from None

    try:
        if content_length.isascii() and content_length.isdecimal() and (
            len(content_length) > 16 or int(content_length) > request_limit
        ):
            raise _FileTooLarge("request too large")
        parser = _BoundedFiles(request.headers, bounded_body(), max_files=max_files, max_fields=1)
        form = await parser.parse()
    except _FileTooLarge:
        limit_mb = kb.MAX_FILE_BYTES / (1024 * 1024)
        raise BizError(413, "KB_FILE_TOO_LARGE", f"单个文件不得超过 {limit_mb:g} MiB") from None
    except (MultiPartException, ValueError):
        raise BizError(400, "KB_INVALID_UPLOAD", f"请在 {field} 字段上传文件，每批最多 {max_files} 个") from None
    try:
        if not parser.complete:
            raise BizError(400, "KB_INVALID_UPLOAD", "上传数据不完整，请重新选择文件")
        files = []
        ocr_mode = "ocr"
        for key, uploaded in form.multi_items():
            if key == "ocr_mode" and isinstance(uploaded, str):
                candidate_mode = uploaded.strip().lower()
                if candidate_mode not in kb.OCR_MODES:
                    raise BizError(400, "KB_INVALID_OCR_MODE", "不支持的 OCR 识别模式")
                ocr_mode = candidate_mode
                continue
            if key != field or not isinstance(uploaded, UploadFile) or not uploaded.filename or not uploaded.size:
                raise BizError(400, "KB_INVALID_UPLOAD", "请上传非空文件")
            filename = uploaded.filename.replace("\\", "/").rsplit("/", 1)[-1]
            # SAG 的文件名使用 32 位文档 ID 加下划线作为磁盘文件名前缀。
            if (not filename or len(filename.encode("utf-8")) > 222
                    or any(ord(char) < 32 or ord(char) == 127 for char in filename)):
                raise BizError(400, "KB_INVALID_FILENAME", "文件名过长或含有控制字符")
            if PurePosixPath(filename).suffix.lower() not in kb.UPLOAD_EXTENSIONS:
                raise BizError(400, "KB_INVALID_FILE_TYPE", f"不支持该文件格式。支持 {'、'.join(kb.UPLOAD_EXTENSIONS)}")
            files.append((filename, uploaded.file))
        if not files:
            raise BizError(400, "KB_INVALID_UPLOAD", "请选择要上传的文件")
        yield files, ocr_mode
    finally:
        await form.close()


def _response(error: BizError):
    if isinstance(error, kb.DocumentRestartRequired):
        return JSONResponse(
            status_code=error.status_code,
            content={
                "ok": False,
                "code": error.code,
                "message": error.message,
                "confirmation_token": error.confirmation_token,
                "restart_reason": error.restart_reason,
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "confirmation_token": error.confirmation_token,
                    "restart_reason": error.restart_reason,
                },
            },
        )
    return error_response(error.status_code, error.code, error.message)


def create_management_routes(prefix, manager: kb.KnowledgeManagement, authorize) -> APIRouter:
    router = APIRouter(prefix=f"{prefix}/sources")

    def invoke(operation):
        try:
            config = manager.config()
            with manager.sag_for(config) as sag:
                return operation(sag, manager.engine_key(config))
        except BizError as error:
            return _response(error)
        except httpx.HTTPError as error:
            return _response(kb.upstream_error(error))
        except (ValueError, KeyError, TypeError):
            return error_response(502, "KB_SAG_INVALID_RESPONSE", "SAG 返回的数据无效，请刷新后核对实际状态")

    @router.post("", status_code=201)
    def create_source(request: Request, body: SourceCreate):
        session, error = authorize(request, write=True)
        if error is not None:
            return error

        def create(sag, _engine):
            source = sag.create_source(body.name, body.description)
            manager.repository.ensure_default_scope(source["id"])
            manager.invalidate_sources()
            manager.audit(session["username"], "kb.source.create", source["id"])
            return {"source": source}

        return invoke(create)

    @router.put("/{source_id}")
    def update_source(request: Request, source_id: ResourceId, body: SourceUpdate):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        fields = body.model_dump(exclude_none=True)
        if not fields:
            return error_response(400, "VALIDATION_FAILED", "请填写信源名称或简介")

        def update(sag, _engine):
            source = sag.update_source(source_id, fields)
            manager.invalidate_sources(source_id)
            manager.audit(session["username"], "kb.source.update", source_id, fields=sorted(fields))
            return {"source": source}

        return invoke(update)

    @router.delete("/{source_id}", status_code=202)
    def delete_source(request: Request, source_id: ResourceId):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        return invoke(lambda sag, engine: {"job": manager.delete_source(sag, engine, source_id, session["username"])})

    @router.get("/{source_id}/documents")
    def documents(request: Request, source_id: ResourceId):
        _, error = authorize(request)
        if error is not None:
            return error
        return invoke(lambda sag, engine: {"documents": manager.documents(sag, engine, source_id)})

    @router.post("/{source_id}/documents", status_code=201)
    async def upload(request: Request, source_id: ResourceId):
        session, error = await run_in_threadpool(authorize, request, write=True)
        if error is not None:
            return error
        try:
            async with upload_files(request, "files", kb.MAX_BATCH_FILES) as (files, ocr_mode):
                def batch(sag, engine):
                    results = []
                    for filename, stream in files:
                        try:
                            document = manager.upload(
                                sag, source_id, filename, stream, session["username"],
                                engine=engine, ocr_mode=ocr_mode,
                            )
                            results.append({"filename": filename, "document": document})
                        except BizError as exc:
                            results.append({"filename": filename, "error": exc.message})
                        except httpx.HTTPError as exc:
                            results.append({"filename": filename, "error": kb.upstream_error(exc).message})
                    return {"results": results}

                return await run_in_threadpool(invoke, batch)
        except BizError as exc:
            return _response(exc)

    @router.post("/{source_id}/documents/{document_id}/replace", status_code=202)
    async def replace_document(request: Request, source_id: ResourceId, document_id: ResourceId):
        session, error = await run_in_threadpool(authorize, request, write=True)
        if error is not None:
            return error
        try:
            async with upload_files(request, "file", 1) as (files, ocr_mode):
                filename, stream = files[0]

                def replace(sag, engine):
                    document = manager.replace_document(
                        sag, engine, source_id, document_id, filename, stream, session["username"],
                        ocr_mode=ocr_mode,
                    )
                    return {"document": document}

                return await run_in_threadpool(invoke, replace)
        except BizError as exc:
            return _response(exc)

    @router.post("/{source_id}/documents/{document_id}/reprocess", status_code=202)
    def reprocess_document(
        request: Request, source_id: ResourceId, document_id: ResourceId,
        body: DocumentReprocessRequest | None = None,
    ):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        token = body.confirmation_token if body is not None else None
        return invoke(lambda sag, engine: {"job": manager.reprocess_document(
            sag, engine, source_id, document_id, session["username"], confirmation_token=token,
        )})

    @router.delete("/{source_id}/documents/{document_id}", status_code=202)
    def delete_document(request: Request, source_id: ResourceId, document_id: ResourceId):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        return invoke(lambda sag, engine: {"job": manager.delete_document(
            sag, engine, source_id, document_id, session["username"],
        )})

    return router
