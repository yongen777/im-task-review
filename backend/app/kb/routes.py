"""知识库机器人的独立回调及管理员设置。"""
from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, constr
from starlette.concurrency import run_in_threadpool

from ..api.admin import _admin_profile, _is_super_admin, error_response, require_session
from ..api.events import _extract_message_text, _extract_union_id, _extract_user_id
from ..channels.zdxlz import SignatureVerificationError, is_event_timestamp_fresh
from ..config import KnowledgeBotConfig
from ..state import is_valid_phone
from .bot import KnowledgeBot
from .sag import SagClient
from .settings import KnowledgeSettings, valid_api_url
from .storage import KnowledgeBotStore, department_path

logger = logging.getLogger(__name__)

CALLBACK_PATH = "/api/kb/zdxlz/callback"
ADMIN_PATH = "/api/admin/channel-config/kb"
_MAX_CALLBACK_BYTES = 65536

SourceId = constr(strict=True, min_length=1, max_length=128)
DepartmentId = constr(strict=True, min_length=1, max_length=128)


class MemberSelection(BaseModel):
    phone: constr(strict=True, min_length=11, max_length=11)
    name: constr(strict=True, max_length=128) = ""


class ScopeUpdate(BaseModel):
    source_id: SourceId
    mode: Literal["all_except", "allow_only"]
    department_ids: list[DepartmentId] = Field(default_factory=list, max_length=5000)
    members: list[MemberSelection] = Field(default_factory=list, max_length=5000)


async def _config_body(request: Request) -> tuple[dict[str, str], bool | None]:
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError
    payload, enabled = body.get("payload", {}), body.get("enabled")
    if (not isinstance(payload, dict) or any(not isinstance(val, str) or len(val) > 2048 for val in payload.values())
            or (enabled is not None and not isinstance(enabled, bool))):
        raise ValueError
    return payload, enabled


def create_knowledge_callback(bot: KnowledgeBot, *, callback_app_id: str = "") -> APIRouter:
    router = APIRouter()
    expected_app_id = callback_app_id or bot.channel.config.app_id

    @router.get(CALLBACK_PATH)
    async def verify(request: Request):
        echo = request.query_params.get("echostr", "")
        return PlainTextResponse(echo) if echo else {"ok": True}

    @router.post(CALLBACK_PATH)
    async def callback(request: Request):
        def header(name: str) -> str:
            return (request.headers.get(f"X-CTQ-{name}") or request.headers.get(f"X-{name}") or "").strip()

        timestamp, nonce, signature = header("Timestamp"), header("Nonce"), header("Signature")
        try:
            fresh = is_event_timestamp_fresh(timestamp)
        except OverflowError:
            fresh = False
        if not fresh or not nonce or len(signature) != 64 or not signature.isascii():
            return error_response(401, "KB_CALLBACK_UNAUTHORIZED", "回调签名或时间戳无效")

        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_CALLBACK_BYTES:
                return error_response(413, "KB_CALLBACK_TOO_LARGE", "回调报文过大")
            body.extend(chunk)
        try:
            event = bot.channel.parse_callback_event(timestamp, nonce, signature, body.decode("utf-8"))
        except SignatureVerificationError:
            return error_response(401, "KB_CALLBACK_UNAUTHORIZED", "回调签名或时间戳无效")
        except (ValueError, TypeError, RuntimeError):
            return error_response(400, "KB_CALLBACK_INVALID", "回调报文无法解密")

        app_id = event.get("appId", event.get("app_id"))
        received_app_id = str(app_id) if app_id is not None else None
        if received_app_id is not None and received_app_id != expected_app_id:
            logged_app_id = received_app_id if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", received_app_id) else "<invalid>"
            logger.warning("知识库回调应用不匹配 appId=%s", logged_app_id)
            return error_response(401, "KB_CALLBACK_WRONG_APP", "回调应用不匹配")
        if event.get("eventType") != "callback:direct" or event.get("groupId"):
            return {"ok": True}
        extra = event.get("extra")
        event_id = str(event.get("msgUid") or event.get("msgId") or "").strip()
        if event_id == "http-callback-test" or (isinstance(extra, dict) and extra.get("test") is True):
            return {"ok": True, "test": True}
        if event.get("type") not in (None, "text") or event.get("msgType") not in (None, "text"):
            return {"ok": True}

        question = _extract_message_text(event).strip()
        if not question:
            return {"ok": True}
        user_id, union_id = _extract_user_id(event), _extract_union_id(event)
        if not event_id or len(event_id) > 256 or not (user_id or union_id) or max(len(user_id), len(union_id)) > 128:
            return error_response(400, "KB_CALLBACK_INVALID", "回调缺少有效的消息或发送者标识")
        if not bot.enqueue(event_id, user_id, union_id, question):
            return error_response(503, "KB_CALLBACK_BUSY", "问答队列繁忙，请重试")
        return {"ok": True}

    return router


def create_knowledge_admin(
    settings: KnowledgeSettings, repository: KnowledgeBotStore,
    bot: KnowledgeBot | None, startup: KnowledgeBotConfig,
) -> APIRouter:
    router = APIRouter()
    state = repository.state

    def authorize(request: Request, *, write: bool = False):
        session, error = require_session(request, state, check_csrf=write)
        if error is None and not _is_super_admin(_admin_profile(state, session)):
            error = error_response(403, "FORBIDDEN", "知识库机器人设置仅超级管理员可访问")
        return session, error

    @contextmanager
    def sag_for(kb: KnowledgeBotConfig):
        if bot is not None and (kb.api_url, kb.sag_user) == (startup.api_url, startup.sag_user):
            yield bot.sag
        else:
            sag = SagClient(kb.api_url, kb.sag_user)
            try:
                yield sag
            finally:
                sag.close()

    @router.get(ADMIN_PATH)
    def overview(request: Request):
        _, error = authorize(request)
        if error is not None:
            return error
        kb = settings.read()
        sources, scopes, sag_status = [], {}, "unconfigured"
        if kb.sag_user.strip() and valid_api_url(kb.api_url):
            try:
                with sag_for(kb) as sag:
                    sources = sag.sources()
            except Exception:
                sag_status = "unavailable"
            else:
                sag_status = "connected"
                if sources:
                    scopes = repository.scopes()
        return JSONResponse({
            "config": settings.view(kb, startup, bot is not None),
            "callback_url": settings.config.public_base_url.rstrip("/") + CALLBACK_PATH,
            "sag_status": sag_status, "sources": sources, "scopes": scopes,
        }, headers={"Cache-Control": "no-store"})

    @router.post(f"{ADMIN_PATH}/config")
    async def save_config(request: Request):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        try:
            payload, enabled = await _config_body(request)
        except ValueError:
            return error_response(400, "VALIDATION_FAILED", "配置格式有误")
        try:
            saved = await run_in_threadpool(settings.save, payload, enabled, session["username"])
        except ValueError as exc:
            return error_response(400, "VALIDATION_FAILED", str(exc))
        except Exception:
            logger.exception("保存知识库机器人配置失败")
            return error_response(500, "SAVE_FAILED", "知识库机器人配置保存失败")
        return {"ok": True, "config": settings.view(saved, startup, bot is not None), "restart_required": True}

    @router.post(f"{ADMIN_PATH}/test")
    async def test_connection(request: Request):
        _, error = authorize(request, write=True)
        if error is not None:
            return error
        try:
            payload, _ = await _config_body(request)
        except ValueError:
            return error_response(400, "VALIDATION_FAILED", "配置格式有误")
        try:
            checks = await run_in_threadpool(settings.probe, payload)
        except ValueError as exc:
            return error_response(400, "VALIDATION_FAILED", str(exc))
        return {"connected": all(checks.values()), "checks": checks}

    @router.put(f"{ADMIN_PATH}/scope")
    def update_scope(request: Request, update: ScopeUpdate):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        if update.source_id != update.source_id.strip() or any(not is_valid_phone(m.phone) for m in update.members):
            return error_response(400, "VALIDATION_FAILED", "信源或成员标识有误")
        kb = settings.read()
        if not kb.sag_user.strip() or not valid_api_url(kb.api_url):
            return error_response(400, "VALIDATION_FAILED", "请先配置 SAG API 地址和登录名")
        try:
            with sag_for(kb) as sag:
                available = {source["id"] for source in sag.sources()}
        except Exception:
            return error_response(503, "KB_SAG_UNAVAILABLE", "SAG 暂不可用，无法核验信源")
        if update.source_id not in available:
            return error_response(404, "KB_SOURCE_NOT_FOUND", "所选信源不存在，请刷新后重试")

        departments = []
        contacts = getattr(state, "contacts", None)
        for dept_id in dict.fromkeys(update.department_ids):
            try:
                department = contacts.get_department(dept_id) if contacts is not None else None
            except Exception:
                department = None
            path = department_path((department or {}).get("full_name") or "")
            if not path or department.get("dept_id") != dept_id:
                return error_response(400, "KB_DEPARTMENT_UNAVAILABLE", "无法核验所选量子密信部门，请重新选择")
            departments.append({"dept_id": dept_id, "name": department.get("name") or path[-1], "path": "/".join(path)})
        members = list({m.phone: {"phone": m.phone, "name": m.name.strip()} for m in update.members}.values())
        repository.replace_scope(update.source_id, update.mode, departments, members, session["username"])
        return {"ok": True, "scope": {"mode": update.mode, "departments": departments, "members": members}}

    return router
