"""数据源的公共令牌上传入口。"""
import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ..data_inbox import MAX_UPLOAD_BYTES, authorize_upload, check_size, publish_upload, source_key as validate_key
from ..data_inbox_notice import MAX_MANIFEST_BYTES, MAX_NOTICE_ITEMS, store_notice, wake_source
from ..state import BizError
from ..variable_notice import VariableTableError

logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 64 * 1024


class UploadRequestTooLarge(MultiPartException):
    pass


def error(status, code, message):
    return JSONResponse({"ok": False, "code": code, "message": message}, status_code=status)


async def authorize_request(state, request, key, *, for_notice=False):
    scheme, _, bearer = request.headers.get("Authorization", "").partition(" ")
    token = request.headers.get("X-Data-Token") or (bearer if scheme.lower() == "bearer" else "")
    return await run_in_threadpool(authorize_upload, state, key, token, for_notice=for_notice)


@asynccontextmanager
async def multipart(request, *, limit, max_files, max_fields):
    content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        raise BizError(400, "INVALID_DATA_INBOX_UPLOAD", "请使用 multipart/form-data 上传")
    length = request.headers.get("Content-Length", "")
    if length.isascii() and length.isdecimal() and (len(length) > 16 or int(length) > limit):
        raise UploadRequestTooLarge("upload exceeds request limit")

    async def bounded_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise UploadRequestTooLarge("upload exceeds request limit")
            yield chunk

    form = await MultiPartParser(request.headers, bounded_stream(), max_files=max_files, max_fields=max_fields,
                                 max_part_size=MAX_MANIFEST_BYTES).parse()
    try:
        yield form
    finally:
        await form.close()


def create_data_inbox_router(state):
    router = APIRouter()

    @router.post("/api/data-inbox/{source_key:path}/upload")
    async def upload(source_key: str, request: Request):
        try:
            key = validate_key(source_key)
            await authorize_request(state, request, key)
            async with multipart(request, limit=MAX_REQUEST_BYTES, max_files=1, max_fields=0) as form:
                file = form.get("file")
                if not isinstance(file, UploadFile) or not file.filename:
                    raise BizError(400, "INVALID_DATA_INBOX_UPLOAD", "请上传 file 字段")
                check_size(file.size or 0)
                return await run_in_threadpool(publish_upload, state, key, file.filename, file.file)
        except UploadRequestTooLarge:
            return error(413, "DATA_INBOX_FILE_TOO_LARGE", "文件大小不得超过 20 MB")
        except MultiPartException:
            return error(400, "INVALID_DATA_INBOX_UPLOAD", "无法读取上传的文件，请检查 multipart/form-data 请求")
        except VariableTableError as exc:
            return error(400, exc.code, exc.issues[0]["reason"])
        except BizError as exc:
            return error(exc.status_code, exc.code, exc.message)
        except OSError:
            logger.exception("数据接入文件写入失败 source_key=%s", source_key)
            return error(503, "DATA_INBOX_STORAGE_UNAVAILABLE", "数据接入目录暂不可写")

    @router.post("/api/data-inbox/{source_key:path}/push-notice", include_in_schema=False)
    @router.post("/api/data-inbox/{source_key:path}/stage-media", status_code=201)
    async def stage_media(source_key: str, request: Request):
        try:
            key = validate_key(source_key)
            owner_id = await authorize_request(state, request, key, for_notice=True)
            async with multipart(request, limit=MAX_UPLOAD_BYTES, max_files=MAX_NOTICE_ITEMS, max_fields=1) as form:
                files = {}
                for field, part in form.multi_items():
                    if field == "manifest" and isinstance(part, str):
                        continue
                    if field == "manifest" or field in files or not isinstance(part, UploadFile):
                        raise BizError(400, "INVALID_DATA_INBOX_NOTICE", "图文上传字段无效或重复")
                    files[field] = (part.filename, part.file)
                receipt = await run_in_threadpool(store_notice, state, key, owner_id, form.get("manifest"), files)
            scheduler = getattr(request.app.state, "scheduler", None)
            wake = BackgroundTask(wake_source, scheduler, key, owner_id) if scheduler is not None else None
            return JSONResponse(receipt, status_code=201, background=wake)
        except UploadRequestTooLarge:
            return error(413, "DATA_INBOX_FILE_TOO_LARGE", "图文总包不得超过 20 MB")
        except MultiPartException:
            return error(400, "INVALID_DATA_INBOX_UPLOAD", "无法读取图文上传表单")
        except BizError as exc:
            return error(exc.status_code, exc.code, exc.message)
        except OSError:
            logger.exception("动态图文文件写入失败 source_key=%s", source_key)
            return error(503, "DATA_INBOX_STORAGE_UNAVAILABLE", "数据接入目录暂不可写")

    return router
