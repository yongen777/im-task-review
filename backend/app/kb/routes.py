"""知识库机器人的独立回调及管理员设置。"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, constr

from ..api.admin import _admin_profile, _is_super_admin, error_response, require_session
from ..api.events import _extract_message_text, _extract_union_id, _extract_user_id
from ..channels.zdxlz import SignatureVerificationError, is_event_timestamp_fresh
from .bot import KnowledgeBot

logger = logging.getLogger(__name__)

CALLBACK_PATH = "/api/kb/zdxlz/callback"
ADMIN_PATH = "/api/admin/channel-config/kb"
_MAX_CALLBACK_BYTES = 65536

SourceId = constr(strict=True, min_length=1, max_length=128)
RoleId = constr(strict=True, min_length=1, max_length=64)


class GrantUpdate(BaseModel):
    role_id: RoleId | None = Field(...)
    source_ids: list[SourceId]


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


def create_knowledge_admin(bot: KnowledgeBot) -> APIRouter:
    router = APIRouter()
    state = bot.repository.state

    def authorize(request: Request, *, write: bool = False):
        session, error = require_session(request, state, check_csrf=write)
        if error is None and not _is_super_admin(_admin_profile(state, session)):
            error = error_response(403, "FORBIDDEN", "知识库机器人设置仅超级管理员可访问")
        return session, error

    @router.get(ADMIN_PATH)
    def overview(request: Request):
        _, error = authorize(request)
        if error is not None:
            return error
        try:
            sources = bot.sag.sources()
            sag_status = "connected"
        except Exception:
            sources, sag_status = [], "unavailable"
        roles = [
            {"id": item["role_id"], "name": item["name"],
             "owner": item["owner_display_name"] or item["owner_username"]}
            for item in state.list_roles(platform="zdxlz")
        ]
        return {
            "sag_status": sag_status, "sources": sources, "roles": roles,
            "grants": bot.repository.grants(), "recent": bot.repository.recent(),
        }

    @router.put(ADMIN_PATH)
    def update_grants(request: Request, update: GrantUpdate):
        session, error = authorize(request, write=True)
        if error is not None:
            return error
        if len(update.source_ids) > 256:
            return error_response(400, "KB_TOO_MANY_SOURCES", "单个授权对象最多选择 256 个信源")
        if update.role_id is not None:
            role = state.get_role(update.role_id)
            if not role or role["role_id"] != update.role_id or role["platform"] != "zdxlz":
                return error_response(404, "KB_ROLE_NOT_FOUND", "指定的量子密信角色不存在")
        # 清空授权始终可用。涉及新增授权时核验信源确实存在。
        existing = {grant["source_id"] for grant in bot.repository.grants() if grant["role_id"] == update.role_id}
        added = set(update.source_ids) - existing
        if added:
            try:
                available = {source["id"] for source in bot.sag.sources()}
            except Exception:
                return error_response(503, "KB_SAG_UNAVAILABLE", "SAG 暂不可用，无法核验新增信源")
            if not added.issubset(available):
                return error_response(400, "KB_SOURCE_NOT_FOUND", "选中的信源已不存在，请刷新后重试")
        bot.repository.replace_grants(update.role_id, update.source_ids, session["username"])
        return {"ok": True}

    return router
