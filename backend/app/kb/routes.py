"""知识库机器人的独立回调及管理员设置。"""
from __future__ import annotations

import logging
from pathlib import Path as FilePath
import re
from typing import Literal

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, constr
from starlette.concurrency import run_in_threadpool

from ..api.admin import _admin_profile, _is_super_admin, error_response, require_session
from ..api.events import _extract_message_text, _extract_union_id, _extract_user_id
from ..channels.zdxlz import SignatureVerificationError, is_event_timestamp_fresh
from ..state import BizError, is_valid_phone
from .bot import KnowledgeBot
from .management import KnowledgeManagement, MAX_BATCH_FILES, MAX_FILE_BYTES, UPLOAD_EXTENSIONS
from .management_routes import create_management_routes
from .settings import valid_api_url
from .storage import KnowledgeBotStore

logger = logging.getLogger(__name__)

CALLBACK_PATH = "/api/kb/zdxlz/callback"
ADMIN_PATH = "/api/admin/channel-config/kb"
_MAX_CALLBACK_BYTES = 65536
_KB_ANSWER_HTML = FilePath(__file__).resolve().parent.parent / "h5" / "kb-answer.html"

SourceId = constr(strict=True, min_length=1, max_length=128)
DepartmentId = constr(strict=True, min_length=1, max_length=1024)
RoleId = constr(strict=True, min_length=1, max_length=64)


class MemberSelection(BaseModel):
    phone: constr(strict=True, min_length=11, max_length=11)
    name: constr(strict=True, max_length=128) = ""


class ScopeUpdate(BaseModel):
    source_id: SourceId
    mode: Literal["all_except", "allow_only"]
    department_ids: list[DepartmentId] = Field(default_factory=list, max_length=5000)
    role_ids: list[RoleId] = Field(default_factory=list, max_length=5000)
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


def create_knowledge_callback(bot: KnowledgeBot, *, callback_app_id: str = "", main_app_id: str = "") -> APIRouter:
    router = APIRouter()
    send_app_id = bot.channel.config.app_id
    expected_app_id = callback_app_id or send_app_id
    accepts_short_id = not callback_app_id and bool(
        re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", send_app_id)
    )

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
        # 只有独立 Token 验签和 EncryptKey 解密均通过后，才兼容量密回调中的数字 appId。
        if received_app_id is not None and (received_app_id == main_app_id or (
            received_app_id != expected_app_id and not (
                accepts_short_id and re.fullmatch(r"[0-9]{1,32}", received_app_id)
            )
        )):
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


def create_knowledge_admin(manager: KnowledgeManagement) -> APIRouter:
    router = APIRouter()
    settings, repository = manager.settings, manager.repository
    bot, startup = manager.bot, manager.startup
    state = repository.state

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
        kb = settings.read()
        catalog_config = manager.config(kb)
        sources, scopes, sag_status = [], {}, "unconfigured"
        if catalog_config.sag_user.strip() and valid_api_url(catalog_config.api_url):
            try:
                with manager.sag_for(catalog_config) as sag:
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
            "sag_restart_required": (kb.api_url, kb.sag_user) != (catalog_config.api_url, catalog_config.sag_user),
            "upload": {
                "extensions": UPLOAD_EXTENSIONS,
                "max_file_bytes": MAX_FILE_BYTES,
                "max_batch_files": MAX_BATCH_FILES,
                "ocr_enabled": kb.has_ocr,
                "ocr_vl_enabled": kb.has_ocr_vl,
                "ocr_max_pages": kb.ocr_max_pages,
            },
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
        return {
            "ok": True,
            "config": settings.view(saved, startup, bot is not None),
            "restart_required": True,
        }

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
        current = repository.scope(update.source_id)
        options = repository.scope_options()
        department_choices = {dept["dept_id"]: dept for dept in current["departments"]}
        pending = list(options["departments"])
        while pending:
            branch = pending.pop()
            path = branch["path"]
            department_choices.setdefault(path, {"dept_id": path, "path": path, "name": branch["name"]})
            pending.extend(branch["children"])
        if any(dept_id not in department_choices for dept_id in update.department_ids):
            return error_response(400, "KB_DEPARTMENT_UNAVAILABLE", "所选部门不在已激活成员覆盖范围内，请重新选择")
        departments = list({department_choices[dept_id]["path"]: department_choices[dept_id]
                            for dept_id in update.department_ids}.values())
        role_choices = {
            role["role_id"]: {
                "role_id": role["role_id"],
                "name": role.get("name", ""),
                "owner_name": role.get("owner_name", ""),
            }
            for role in current.get("roles", [])
            if isinstance(role, dict) and role.get("role_id")
        }
        for role in options["roles"]:
            role_choices[role["role_id"]] = {
                "role_id": role["role_id"],
                "name": role["name"],
                "owner_name": role["owner_name"],
            }
        if any(role_id not in role_choices for role_id in update.role_ids):
            return error_response(400, "KB_ROLE_UNAVAILABLE", "所选角色分组不存在，请重新选择")
        roles = [role_choices[role_id] for role_id in dict.fromkeys(update.role_ids)]
        member_choices = {member["phone"]: member["name"] for member in [*current["members"], *options["members"]]}
        if any(member.phone not in member_choices for member in update.members):
            return error_response(400, "KB_MEMBER_UNAVAILABLE", "所选成员未激活或已停用，请重新选择")
        members = [{"phone": phone, "name": member_choices[phone]} for phone in dict.fromkeys(m.phone for m in update.members)]
        try:
            manager.save_scope(update.source_id, update.mode, departments, members, session["username"], roles=roles)
        except BizError as exc:
            return error_response(exc.status_code, exc.code, exc.message)
        except (httpx.HTTPError, ValueError, KeyError):
            return error_response(503, "KB_SAG_UNAVAILABLE", "SAG 暂不可用，无法核验信源")
        return {"ok": True, "scope": {"mode": update.mode, "departments": departments, "roles": roles, "members": members}}

    @router.get(f"{ADMIN_PATH}/scope-options")
    def scope_options(request: Request):
        _, error = authorize(request)
        if error is not None:
            return error
        return JSONResponse(repository.scope_options(), headers={"Cache-Control": "no-store"})

    router.include_router(create_management_routes(ADMIN_PATH, manager, authorize))
    return router


def create_knowledge_answer_routes(repository: KnowledgeBotStore, bot: KnowledgeBot | None = None) -> APIRouter:
    router = APIRouter()

    @router.get("/h5/kb-answer", response_class=HTMLResponse)
    def kb_answer_page():
        html = _KB_ANSWER_HTML.read_text(encoding="utf-8") if _KB_ANSWER_HTML.is_file() else (
            "<!DOCTYPE html><html><body><p>页面资源缺失</p></body></html>"
        )
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @router.get("/api/kb/answer")
    def kb_answer_detail(request: Request):
        status, data = repository.get_answer_snapshot(request.headers.get("X-KB-Answer-Token", ""))
        if status == "not_found":
            return JSONResponse(
                {"ok": False, "code": "KB_ANSWER_NOT_FOUND", "message": "完整回答链接不存在或已失效。"},
                status_code=404,
                headers={"Cache-Control": "no-store"},
            )
        if status == "expired" or data is None:
            return JSONResponse(
                {"ok": False, "code": "KB_ANSWER_EXPIRED", "message": "该完整回答链接已过期，请重新提问获取最新内容。"},
                status_code=410,
                headers={"Cache-Control": "no-store"},
            )
        owner_phone, source_ids = data.pop("owner_phone"), data.pop("source_ids")
        member = repository.member_by_phone(owner_phone) if owner_phone and source_ids else None
        allowed = member is not None and repository.allowed_sources(member, source_ids) == source_ids
        if allowed and bot is not None:
            try:
                allowed = set(source_ids).issubset(bot._catalog())
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                allowed = False
        if not allowed:
            return JSONResponse(
                {"ok": False, "code": "KB_ANSWER_FORBIDDEN", "message": "您已无权查看该完整回答。"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse({"ok": True, **data}, headers={"Cache-Control": "no-store"})

    return router
