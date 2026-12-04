# -*- coding: utf-8 -*-
"""后台管理 API（§9.1 会话 / §9.2 模板 / §9.3 角色成员 / §9.4 实例与审核 / §9.5 日志 / §9.6 统计与导出 + v1.2 §16 P2 守卫）。"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import csv
import hmac
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pymysql.err import IntegrityError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ..channel_config import (
    CHANNEL_SCHEMA,
    ChannelConfigStore,
    build_callback_url,
    channel_configured,
    field_map,
    key_source,
    mask_value,
    masked_view,
    normalize_payload,
    validate_payload,
)
from ..config import format_dt
from ..h5log import client_ip, is_trusted_proxy, trusted_proxy_networks
from ..stats_export import build_stats_xlsx, export_filename
from ..scheduler import canonical_period_key, period_key
from ..state import (
    SESSION_TTL_HOURS,
    TEMPLATE_ROLE_MATCH_SQL,
    BizError,
    StateStore,
    calc_resubmit_deadline,
    effective_h5_modules,
    escape_like,
    task_attachment_limits,
    resolve_notice_image,
    verify_password,
)
from ..variable_notice import VariableTableError, config_for as variable_notice_config, summarize_template

from .h5 import prepare_task_upload, task_upload_limits

COOKIE_NAME = "sid"
CSRF_HEADER = "X-CSRF-Token"


def _set_session_cookie(response: JSONResponse, request: Request, sid: str) -> None:
    mode = os.getenv("IMT_COOKIE_SECURE", "auto").strip().lower()
    secure = mode == "1"
    if mode not in {"0", "1"}:
        secure = request.url.scheme == "https" or (
            request.client is not None
            and is_trusted_proxy(request.client.host, trusted_proxy_networks())
            and [proto.strip().lower() for proto in request.headers.getlist("X-Forwarded-Proto")] == ["https"]
        )
    response.set_cookie(
        key=COOKIE_NAME, value=sid, max_age=SESSION_TTL_HOURS * 3600,
        httponly=True, samesite="lax", path="/", secure=secure,
    )

logger = logging.getLogger(__name__)

# §16 P2：must_change=1 时仅允许访问的白名单接口（其余 /api/admin/* 一律 403 MUST_CHANGE_PASSWORD）
MUST_CHANGE_ALLOWED_ENDPOINTS = {
    ("POST", "/api/admin/login"),
    ("GET", "/api/admin/me"),
    ("POST", "/api/admin/change-password"),
    ("POST", "/api/admin/logout"),
    # 2026-11-05：切回超管不依赖代管账号是否已改密（代登录一个未改密的新号也要能一键切回）
    ("POST", "/api/admin/accounts/unassume"),
}

# ── 2026-11-04 多管理员分级（超级管理员 + 分级管理员）─────────────────────
SUPER_ADMIN_LEVEL = "super_admin"
# 超管允许的写操作：只有账号管理与通道配置（全局设置），业务数据一律只读
SUPER_ADMIN_WRITE_ALLOW_PREFIXES = (
    "/api/admin/accounts",
    "/api/admin/channel-config",
    "/api/admin/member-pool",
)
PERSONAL_INBOX_TOKEN_PATH = "/me/data-inbox-token"
PERSONAL_INBOX_TOKEN_PATHS = {
    f"/api/admin{PERSONAL_INBOX_TOKEN_PATH}{suffix}" for suffix in ("", "/rotate", "/disable")
}
SUPER_ADMIN_WRITE_ALLOW_EXACT = {
    "/api/admin/change-password", "/api/admin/logout",
    f"/api/admin{PERSONAL_INBOX_TOKEN_PATH}/rotate", f"/api/admin{PERSONAL_INBOX_TOKEN_PATH}/disable",
}


def _admin_profile(state: StateStore, sess: Dict[str, Any]) -> Dict[str, Any]:
    """当前登录管理员档案（role_level / display_name / allowed_platforms）。"""
    user = state.get_admin_by_id(int(sess.get("user_id") or 0)) or {}
    return state.parse_admin_account(user)


def _is_super_admin(admin: Dict[str, Any]) -> bool:
    return str(admin.get("role_level") or "") == SUPER_ADMIN_LEVEL


def _owner_filter(admin: Dict[str, Any], owner_id_param: Optional[str | int]) -> Optional[int]:
    """列表接口的 owner 过滤值：超管=指定管理员或 None(全部)；分级管理员=自己。"""
    if _is_super_admin(admin):
        if owner_id_param is not None and str(owner_id_param) not in ("all", ""):
            try:
                return int(owner_id_param)
            except (TypeError, ValueError):
                return None
        return None
    return int(admin.get("id") or 0)


def _platform_allowed(admin: Dict[str, Any], platform: Optional[str]) -> bool:
    """分级管理员的办公软件平台授权校验；超管恒为 True。"""
    plat = (platform or "").strip().lower()
    if not plat or _is_super_admin(admin):
        return True
    return plat in [str(p).lower() for p in (admin.get("allowed_platforms") or [])]


def _check_path_ownership(state: StateStore, admin: Dict[str, Any], path: str) -> Optional[JSONResponse]:
    """分级管理员：路径里带角色/模板/实例 id 的接口，校验资源归属；不是自己的 → 403。"""
    if _is_super_admin(admin):
        return None
    parts = [p for p in path.split("/") if p]
    if len(parts) < 4 or parts[0] != "api" or parts[1] != "admin":
        return None
    instance_id = None
    if parts[2] == "instances":
        try:
            instance_id = int(parts[3])
        except ValueError:
            return None  # 列表下的命名路由由各自的作用域处理
    try:
        owner_id = int(admin.get("id") or 0)
        with state.lock:
            if parts[2] == "roles":
                row = state.conn.execute("SELECT owner_id FROM role WHERE role_id = ?", (parts[3],)).fetchone()
                if row is not None and int(row["owner_id"] or 1) != owner_id:
                    return error_response(403, "FORBIDDEN_OWNER", "该角色分组不属于当前管理员")
            elif parts[2] == "templates":
                row = state.conn.execute("SELECT owner_id FROM task_template WHERE template_id = ?", (parts[3],)).fetchone()
                if row is not None and int(row["owner_id"] or 1) != owner_id:
                    return error_response(403, "FORBIDDEN_OWNER", "该任务模板不属于当前管理员")
            elif parts[2] == "instances":
                row = state.conn.execute("SELECT owner_id FROM task_instance WHERE id = ?", (instance_id,)).fetchone()
                if row is not None and int(row["owner_id"] or 1) != owner_id:
                    return error_response(403, "FORBIDDEN_OWNER", "该任务实例不属于当前管理员")
    except Exception:
        logger.exception("校验管理端资源归属失败")
        return error_response(503, "OWNERSHIP_CHECK_FAILED", "权限校验暂时不可用，请稍后重试")
    return None


def _check_template_role_scope(
    state: StateStore, admin: Dict[str, Any], body: Dict[str, Any]
) -> Optional[JSONResponse]:
    """2026-11-04：模板的 role_ids 必须全部属于当前管理员，且其平台在授权范围内。

    缺这一步的话，分级管理员可以把「别人的角色」挂到自己的模板上，
    于是自己的任务模板会给别人的成员派单——越权。
    """
    if _is_super_admin(admin):
        return None
    raw_ids = body.get("role_ids") or []
    if isinstance(raw_ids, str):
        raw_ids = [x for x in raw_ids.replace(",", " ").split() if x]
    role_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
    if not role_ids:
        return None
    owner_id = int(admin.get("id") or 0)
    allowed = [str(p).lower() for p in (admin.get("allowed_platforms") or [])]
    try:
        with state.lock:
            for rid in role_ids:
                row = state.conn.execute(
                    "SELECT owner_id, platform FROM role WHERE role_id = ?", (rid,)
                ).fetchone()
                if row is None:
                    return error_response(400, "ROLE_NOT_FOUND", f"角色分组不存在：{rid}")
                if int(row["owner_id"] or 1) != owner_id:
                    return error_response(
                        403, "FORBIDDEN_OWNER", "只能选择自己创建的角色分组作为任务对象"
                    )
                plat = str(row["platform"] or "").lower()
                if allowed and plat not in allowed:
                    return error_response(
                        403, "PLATFORM_NOT_ALLOWED", "当前账号未被授权该办公软件平台"
                    )
    except Exception:
        logger.exception("校验任务模板角色归属失败")
        return error_response(503, "OWNERSHIP_CHECK_FAILED", "权限校验暂时不可用，请稍后重试")
    return None


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    """§9 通用错误响应结构：{"ok": false, "code": "...", "message": "...", "error": {"code": "...", "message": "..."}}。"""
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "code": code,
            "message": message,
            "error": {"code": code, "message": message},
        },
    )


def biz_error_response(exc: BizError) -> JSONResponse:
    if isinstance(exc, VariableTableError):
        return JSONResponse(
            status_code=exc.status_code, headers={"Cache-Control": "no-store"},
            content={"ok": False, "code": exc.code, "message": exc.message,
                     "error": {"code": exc.code, "message": exc.message}, "issues": exc.issues},
        )
    return error_response(exc.status_code, exc.code, exc.message)


def _parse_optional_bool(val: Optional[str]) -> Optional[bool]:
    if val is None:
        return None
    s = str(val).strip().lower()
    if s == "":
        return None
    if s in ("1", "true", "yes"):
        return True
    if s in ("0", "false", "no"):
        return False
    return None


def _clamp_page_size(page: int, size: int) -> tuple[int, int]:
    try:
        p = max(1, int(page))
    except Exception:
        p = 1
    try:
        s = max(1, min(200, int(size)))
    except Exception:
        s = 20
    return p, s


# ── 2026-10-29 P2-3：登录失败锁定（内存计数，单进程生效；默认 5 次锁 15 分钟）──
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILURES: Dict[str, Dict[str, float]] = {}
_LOGIN_FAIL_MAX_KEYS = 2000  # 2026-11-05：字典容量护栏，超过即淘汰 15 分钟未活跃的条目


def _csv_safe(val: Any) -> Any:
    """2026-10-29 P2-4：CSV 公式注入防护——以 = + - @ 制表符开头的单元格前置单引号。

    只处理字符串；数字原样返回，避免把实例 ID 变成文本。
    """
    if not isinstance(val, str):
        return val
    if val[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def _csv_row(cells: List[Any]) -> List[Any]:
    return [_csv_safe(c) for c in cells]


def _login_max_fails() -> int:
    raw = os.environ.get("IMT_LOGIN_MAX_FAILS", "").strip()
    if not raw:
        return 5
    try:
        return max(0, int(raw))  # 0 = 关闭锁定
    except ValueError:
        return 5


def _login_locked_for(key: str) -> int:
    """返回剩余锁定秒数，0 表示未锁定。"""
    if _login_max_fails() <= 0:
        return 0
    now = time.time()
    with _LOGIN_FAIL_LOCK:
        info = _LOGIN_FAILURES.get(key)
        if not info:
            return 0
        left = int(info.get("locked_until", 0) - now)
        return max(0, left)


def _login_note_failure(key: str) -> None:
    max_fails = _login_max_fails()
    if max_fails <= 0:
        return
    now = time.time()
    with _LOGIN_FAIL_LOCK:
        info = _LOGIN_FAILURES.setdefault(key, {"count": 0.0, "locked_until": 0.0})
        info["count"] = float(info.get("count", 0)) + 1
        info["last_fail"] = now
        if info["count"] >= max_fails:
            info["locked_until"] = now + 900.0
            info["count"] = 0.0
        _LOGIN_FAILURES[key] = info
        # 2026-11-05 容量护栏：fail_key 含客户端可控的用户名/IP，爆破会不断造新 key。
        # 超过上限时先淘汰 15 分钟无动静的条目，字典不会随攻击无限膨胀。
        if len(_LOGIN_FAILURES) > _LOGIN_FAIL_MAX_KEYS:
            cutoff = now - 900.0
            for k in [k for k, v in _LOGIN_FAILURES.items() if float(v.get("last_fail") or 0) < cutoff]:
                _LOGIN_FAILURES.pop(k, None)


def _login_clear(key: str) -> None:
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAILURES.pop(key, None)


async def _read_json_body(request: Request) -> Dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def require_session(
    request: Request,
    state: StateStore,
    check_csrf: bool = False,
    allow_must_change: bool = False,
) -> tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    """校验登录 Cookie sid；校验 must_change 强制改密（§16 P2）；若 check_csrf=True 则校验 X-CSRF-Token（R44, R45）。"""
    sid = request.cookies.get(COOKIE_NAME, "").strip()
    sess = state.get_admin_session(sid)
    if not sess:
        return None, error_response(401, "UNAUTHORIZED", "未登录或登录已过期")

    if bool(sess.get("must_change")) and not allow_must_change:
        return None, error_response(
            403, "MUST_CHANGE_PASSWORD", "首次登录必须先修改密码"
        )

    if check_csrf:
        header_csrf = (request.headers.get(CSRF_HEADER) or "").strip()
        if not header_csrf or not hmac.compare_digest(header_csrf, sess["csrf"]):
            return None, error_response(403, "CSRF_INVALID", "CSRF 令牌缺失或无效")

    return sess, None


def register_admin_guard(app: FastAPI, state: StateStore) -> None:
    """§16 P2 + R44：服务端层面对 /api/admin/* 统一拦截未登录（返回 401 JSON，不 302）与 must_change=1 状态。"""

    def authorize(request: Request, method: str, path: str) -> Optional[JSONResponse]:
        def session_error(status, code, message):
            response = error_response(status, code, message)
            if path in PERSONAL_INBOX_TOKEN_PATHS or path == "/api/admin/system/health":
                response.headers["Cache-Control"] = "no-store"
            return response

        sid = request.cookies.get(COOKIE_NAME, "").strip()
        sess = state.get_admin_session(sid)
        if not sess:
            return session_error(401, "UNAUTHORIZED", "未登录或登录已过期")
        if bool(sess.get("must_change")) and (
            method,
            path,
        ) not in MUST_CHANGE_ALLOWED_ENDPOINTS:
            return session_error(
                403, "MUST_CHANGE_PASSWORD", "首次登录必须先修改密码"
            )
        # ── 2026-11-04 多管理员分级 ────────────────────────────────
        admin = _admin_profile(state, sess)
        if _is_super_admin(admin):
            # 超管：全局只读 + 账号/通道配置可写；业务写接口一律拒绝
            if method in ("POST", "PUT", "DELETE", "PATCH") and not (
                path.startswith(SUPER_ADMIN_WRITE_ALLOW_PREFIXES)
                or path in SUPER_ADMIN_WRITE_ALLOW_EXACT
            ):
                return error_response(
                    403, "SUPER_ADMIN_READONLY",
                    "超级管理员仅负责全平台查看与账号分配，业务数据（任务/角色/成员）请由分级管理员账号维护",
                )
        else:
            # 分级管理员：全局通道配置只读给超管；路径里的资源必须属于自己
            if path.startswith("/api/admin/channel-config"):
                return error_response(403, "FORBIDDEN", "通道配置仅超级管理员可访问")
            forbidden = _check_path_ownership(state, admin, path)
            if forbidden is not None:
                return forbidden
        # 成员发布的任务只能经独立只读监管接口访问，禁止旧模板/实例写入口旁路。
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 4 and parts[2] == "templates" and parts[3].lower().startswith("pt_"):
            return error_response(403, "PORTAL_READONLY", "授权成员任务仅可只读监管")
        if len(parts) >= 4 and parts[2] == "instances":
            try:
                inst_id = int(parts[3])
            except ValueError:
                inst_id = None
            if inst_id is not None:
                inst = state.get_instance(inst_id)
                if inst and inst["template_id"].startswith("pt_"):
                    return error_response(403, "PORTAL_READONLY", "授权成员任务仅可只读监管")
        return None

    @app.middleware("http")
    async def _admin_session_and_must_change_guard(request: Request, call_next):
        path = request.url.path.rstrip("/") or "/"
        method = request.method.upper()
        if path.startswith("/api/admin") and (method, path) != ("POST", "/api/admin/login"):
            forbidden = await asyncio.to_thread(authorize, request, method, path)
            if forbidden is not None:
                return forbidden
        return await call_next(request)


# 兼容旧版免审代交留下的 submitted，筛选与统计按完成状态处理。
_INSTANCE_STATUS_SQL = "CASE WHEN i.status = 'submitted' AND t.kind <> 'notice' AND t.need_review = 0 THEN 'approved' ELSE i.status END"

# ── 2026-11-23 执行状态细分：按任务类型智能联动 ──────────────────────────
# 通知提醒 6 项 / 上传任务 9 项（含 pending 细分为「待推送 / 待上传」）。
# 列表徽章（refined_status 下发）、详情徽章（同一字段）、下拉筛选（status=refined 键）、
# KPI 聚合（stats.refined 计数）四处共用这一份口径，保证数字与筛出来的行完全一致。
#
# 2026-11-23 第二波性能治本：原版在 CASE 里对 reminder_log / submission 各做
# 逐行相关子查询（published_at 展开 2 次 + latest source 展开 3 次），十万行后
# MySQL 5.7 统计明显变慢；改为读 SCHEMA_VERSION=3 的物化冗余列
#   · i.first_sent_at        = 首次成功投递时间（reminder_log 'sent' 钩子 + 迁移回填维护）
#   · i.latest_submit_source = 最新非驳回提交来源（提交/代交/驳回钩子维护）
# 单条 SQL 零相关子查询，条件语义与旧口径逐条等价。
_IS_ADHOC_SQL = "(t.is_adhoc = 1 OR i.period_key LIKE 'adhoc-%')"
_IS_UPLOAD_SQL = "COALESCE(t.kind, '') <> 'notice'"

# 细分键 → 精确 SQL 条件（互斥且并集覆盖全部实例行；kind 自带，可与其他筛选自由组合）。
_REFINED_STATUS_SQL: Dict[str, str] = {
    # 通用：待推送（通知=尚未发送；上传=非自主上报且提醒未送达）
    "push_pending": (
        "(i.status = 'pending' AND (t.kind = 'notice' "
        f"OR ({_IS_UPLOAD_SQL} AND NOT {_IS_ADHOC_SQL} AND i.first_sent_at IS NULL)))"
    ),
    # 通用：已取消（成员移出/模板停用等作废行，两种类型语义一致）
    "cancelled": "(i.status = 'cancelled')",
    # 通知提醒：已送达（已发送且未开启回执；兼容历史 approved 无回执行）
    "sent": (
        "(t.kind = 'notice' AND i.status IN ('sent','approved') AND i.receipt_at IS NULL "
        "AND (i.receipt_mode IS NULL OR i.status = 'approved'))"
    ),
    # 通知提醒：待回复（开启回执、已发送、尚未确认）
    "await_reply": (
        "(t.kind = 'notice' AND i.status = 'sent' AND i.receipt_mode IS NOT NULL AND i.receipt_at IS NULL)"
    ),
    # 通知提醒：已回复（任意送达态 + 回执时间已落库）
    "replied": "(t.kind = 'notice' AND i.status IN ('sent','approved') AND i.receipt_at IS NOT NULL)",
    # 通知提醒：未送达（当天 23:59 后仍未发出的实例）
    "notice_expired": "(t.kind = 'notice' AND i.status = 'expired')",
    # 上传任务：待上传（提醒已送达仍未交，或自主上报待提交）
    "upload_pending": (
        f"(i.status = 'pending' AND {_IS_UPLOAD_SQL} AND ({_IS_ADHOC_SQL} OR i.first_sent_at IS NOT NULL))"
    ),
    # 上传任务：已提交（待审核）
    "reviewing": f"({_IS_UPLOAD_SQL} AND i.status = 'submitted' AND t.need_review = 1)",
    # 上传任务：已完成（管理员代交优先于普通完成判定）
    "done_admin": (
        f"({_IS_UPLOAD_SQL} AND (i.status = 'approved' OR (i.status = 'submitted' AND t.need_review = 0)) "
        "AND i.latest_submit_source = 'admin')"
    ),
    # 上传任务：已完成（审核通过或免审自交；含历史无提交行副本——家族共享展示不落列，与旧子查询口径一致）
    "done": (
        f"({_IS_UPLOAD_SQL} AND (i.status = 'approved' OR (i.status = 'submitted' AND t.need_review = 0)) "
        "AND (i.latest_submit_source IS NULL OR i.latest_submit_source <> 'admin'))"
    ),
    # 上传任务：已驳回（待重交）
    "rejected": f"({_IS_UPLOAD_SQL} AND i.status = 'rejected')",
    # 上传任务：已逾期未交
    "overdue": f"({_IS_UPLOAD_SQL} AND i.status = 'overdue')",
    # 上传任务：已失效（逾期超 72h / 驳回重交窗口关闭）
    "expired": f"({_IS_UPLOAD_SQL} AND i.status = 'expired')",
}
# CASE 分支顺序即优先级（done_admin 必须先于 done；其余互斥）。
_REFINED_CASE_ORDER = [
    "push_pending", "upload_pending", "reviewing", "done_admin", "done",
    "rejected", "overdue", "expired", "sent", "await_reply", "replied",
    "notice_expired", "cancelled",
]


def refined_status_case_sql() -> str:
    """生成「一行 → 细分状态键」的 CASE 表达式（stats 聚合分组用）。

    兜底分支与 compute_refined_status() 逐口径对齐（2026-11-23 审计修补）：
    通知类历史脏行（如 status='submitted'，正常链路不会出现）按「已送达」展示，
    其余未知态一律归「待上传」——避免同一条记录在统计与详情中落入不同状态。
    """
    branches = " ".join(
        f"WHEN {_REFINED_STATUS_SQL[key]} THEN '{key}'" for key in _REFINED_CASE_ORDER
    )
    fallback = "CASE WHEN t.kind = 'notice' THEN 'sent' ELSE 'upload_pending' END"
    return f"CASE {branches} ELSE {fallback} END"


def compute_refined_status(
    *,
    kind: str,
    status: str,
    need_review: bool,
    is_adhoc: bool = False,
    published_at: Optional[str] = None,
    receipt_mode: Optional[str] = None,
    receipt_at: Optional[str] = None,
    latest_submission_source: Optional[str] = None,
) -> str:
    """纯函数版细分判定（列表/详情逐行计算用，与 _REFINED_STATUS_SQL 逐条对齐）。"""
    status = str(status or "")
    is_notice = str(kind or "form") == "notice"
    receipt_mode = receipt_mode or None
    receipt_at = receipt_at or None
    source = latest_submission_source or None
    if status == "cancelled":
        return "cancelled"
    if is_notice:
        if status == "pending":
            return "push_pending"
        if status == "expired":
            return "notice_expired"
        if status in ("sent", "approved"):
            if receipt_at:
                return "replied"
            if status == "sent" and receipt_mode:
                return "await_reply"
            return "sent"
        return "sent"  # 历史脏行兜底：送达态之外不再细分
    if status == "pending":
        if is_adhoc or published_at:
            return "upload_pending"
        return "push_pending"
    if status == "submitted":
        return "reviewing" if need_review else ("done_admin" if source == "admin" else "done")
    if status == "approved":
        return "done_admin" if source == "admin" else "done"
    if status == "rejected":
        return "rejected"
    if status == "overdue":
        return "overdue"
    if status == "expired":
        return "expired"
    return "upload_pending"


def _notice_media_admin_url(state: StateStore, *, asset: Optional[Dict[str, Any]],
                            name: str, kind: str, size: int, mime: str) -> Dict[str, Any]:
    """把通知附件归一成后台可展示的结构（URL 走登录态的 notice-assets 预览接口）。"""
    return {
        "kind": str(kind or (asset or {}).get("kind") or "file"),
        "name": str(name or (asset or {}).get("file_name") or "附件"),
        "url": f"/api/admin/notice-assets/{asset['asset_id']}" if asset else "",
        "size": int(size or (asset or {}).get("size") or 0),
        "mime": str(mime or (asset or {}).get("mime") or ""),
    }


def _build_notice_view(state: StateStore, inst: Dict[str, Any],
                       tpl: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """通知实例内容优先读取该实例的 notice_receipt_view 快照。

    · 变量通知在创建实例时固化快照，普通链接回执在发送确认链接时写入；
    · 旧实例没有快照时回退到模板正文与附件；
    · media.relative 形如 notice_assets/<asset_id>.<ext>，这里反查 notice_asset 拿
      asset_id，前端才能用 /api/admin/notice-assets/{asset_id} 在线预览/下载。
    """
    from ..notice_media import get_asset

    row = state.conn.execute(
        "SELECT content_json FROM notice_receipt_view WHERE instance_id = ?", (int(inst["id"]),)
    ).fetchone()
    if row:
        try:
            view = json.loads(row["content_json"])
        except Exception:
            view = None
        if isinstance(view, dict):
            media: List[Dict[str, Any]] = []
            for item in view.get("media") or []:
                if not isinstance(item, dict):
                    continue
                relative = str(item.get("relative") or "")
                asset = None
                storage = relative[len("notice_assets/"):] if relative.startswith("notice_assets/") else ""
                if storage and re.fullmatch(r"[0-9a-f]{32}\.[a-z0-9]+", storage):
                    found = state.conn.execute(
                        "SELECT * FROM notice_asset WHERE storage_name = ?", (storage,)
                    ).fetchone()
                    asset = dict(found) if found else None
                media.append(_notice_media_admin_url(
                    state, asset=asset, name=str(item.get("name") or ""),
                    kind=str(item.get("kind") or ""), size=int(item.get("size") or 0),
                    mime=str(item.get("mime") or ""),
                ))
            return {
                "title": str(view.get("title") or inst.get("template_name") or ""),
                "body": str(view.get("body") or ""),
                "published_at": view.get("published_at"),
                "media": media,
                "source": "snapshot",
            }
    # 无快照：回退模板当前正文与附件（asset 项可在线预览；legacy 直链/看板图无
    # 后台预览通道，保留文件名提示不丢证据）。
    _tpl = tpl or {}
    spec = _tpl.get("spec_json") or {}
    items = spec.get("notice_items") if isinstance(spec, dict) else None
    media = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or item.get("format") not in ("image", "file", "video"):
                continue
            asset = get_asset(state, str(item.get("asset_id") or "")) if item.get("asset_id") else None
            if asset and int(asset.get("owner_id") or 0) != int(_tpl.get("owner_id") or 0):
                asset = None
            media.append(_notice_media_admin_url(
                state, asset=asset, name=str(item.get("file_name") or ""),
                kind=str(item.get("format") or ""), size=0, mime="",
            ))
    return {
        "title": str(_tpl.get("name") or inst.get("template_name") or ""),
        "body": str(_tpl.get("text_tpl") or ""),
        "published_at": None,
        "media": media,
        "source": "template",
    }


def _instance_filter_sql(
    state: StateStore,
    *,
    template_id: Optional[str] = None,
    template_name: Optional[str] = None,
    kind: Optional[str] = None,
    role_id: Optional[str] = None,
    phone: Optional[str] = None,
    q: Optional[str] = None,
    period_key: Optional[str] = None,
    status: Optional[str] = None,
    platform: Optional[str] = None,
    owner_id: Optional[int] = None,
) -> tuple[str, str, List[Any]]:
    """「任务实例」统一筛选条件（列表 / 统计 / 导出共用）。

    2026-10-28 修复：此前 `/api/admin/instances` 只接受 template_id / period_key / status / q，
    前端发来的 kind、role_id、phone 被 FastAPI 静默丢弃 —— 于是「选纯通知提醒」仍显示上传任务、
    「所属角色」筛选无效。这里补齐，并返回 (FROM, WHERE, params) 供两处一致复用。
    """
    from_sql = (
        "FROM task_instance i "
        "LEFT JOIN task_template t ON t.template_id = i.template_id "
        "LEFT JOIN admin_user u ON u.id = i.owner_id"
    )
    where: List[str] = []
    params: List[Any] = []

    # 2026-10-29 用户口径：停用（enabled=0）或已删除的模板，其历史实例不再出现在
    # 任务实例列表与统计里——否则「停用」了还挂在列表上，看起来像没生效。
    where.append("t.enabled = 1 AND t.deleted = 0")
    where.append("((t.is_adhoc=0 AND i.period_key NOT LIKE 'adhoc-%') "
                 "OR EXISTS (SELECT 1 FROM submission s WHERE s.instance_id=i.id))")

    # 2026-11-04 多管理员分级：实例按归属（继承模板 owner_id）隔离
    if owner_id is not None:
        where.append("i.owner_id = ?")
        params.append(int(owner_id))

    if template_id and template_id.strip():
        where.append("i.template_id = ?")
        params.append(template_id.strip())
    if template_name and template_name.strip():
        where.append(r"t.name LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(template_name.strip())}%")
    if period_key and period_key.strip():
        key = period_key.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
            # 日期视图按日键、创建或首次推送时间查询，自主上报同时保留按提交日查询。
            day_start = key + " 00:00:00"
            day_end = (datetime.strptime(key, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d") + " 00:00:00"
            bounds = (day_start, day_end)
            where.append(r"(i.period_key=? OR i.period_key LIKE ? ESCAPE '\\' "
                         "OR (i.created_at>=? AND i.created_at<?) "
                         "OR (i.first_sent_at>=? AND i.first_sent_at<?) "
                         "OR (i.period_key LIKE 'adhoc-%' AND ((i.submitted_at>=? AND i.submitted_at<?) "
                         "OR (i.submitted_at IS NULL AND EXISTS (SELECT 1 FROM submission s "
                         "WHERE s.instance_id=i.id AND s.created_at>=? AND s.created_at<?)))))")
            params.extend((key, escape_like(key) + "#%", *bounds, *bounds, *bounds, *bounds))
        elif (template_id or "").strip() and re.fullmatch(r"[1-9]\d{3}-(?:W(?:0[1-9]|[1-4]\d|5[0-3])|0[1-9]|1[0-2])", key):
            # 单任务周期查询纳入旧日键及其批次，与统计采用同一匹配范围，实例仍逐条返回。
            clause, cycle_params = state._stats_period_where(key)
            where.append(clause)
            params.extend(cycle_params)
        else:
            # 2026-11-20 切期改造：周/月/once 等归属周期键同时覆盖其重推批次
            # （`{key}#YYYYMMDDHHMMSS`），与统计面板的「整个归属周期」口径一致。
            where.append(r"(i.period_key=? OR i.period_key LIKE ? ESCAPE '\\')")
            params.extend((key, escape_like(key) + "#%"))
    if status and status.strip():
        # 2026-10-29：支持逗号分隔多状态（「已提醒 / 已完成」= approved,sent），
        # 否则统计卡片上的数字与点进去的列表条数对不上。
        # 2026-11-23：同时支持「细分状态键」（push_pending / await_reply / done_admin …），
        # 与原生 DB 状态键可混用，多值之间按 OR 组合。
        _parts = [x.strip() for x in status.split(",") if x.strip()]
        _conds: List[str] = []
        for part in _parts:
            if part in _REFINED_STATUS_SQL:
                _conds.append(_REFINED_STATUS_SQL[part])
            else:
                _conds.append(f"({_INSTANCE_STATUS_SQL}) = ?")
                params.append(part)
        if _conds:
            where.append("(" + " OR ".join(_conds) + ")")
    # 2026-11-12 任务E3：「补交申请状态」筛选随申请补交链路一并下线。

    # 任务类型：notice=纯通知；upload=所有上传类（form/image/file）
    k = (kind or "").strip()
    if k == "notice":
        where.append("t.kind = 'notice'")
    elif k == "upload":
        where.append("COALESCE(t.kind, '') <> 'notice'")
    elif k:
        where.append("t.kind = ?")
        params.append(k)

    # 所属角色：实例本身不存 role，按「模板的 role_ids」反查模板
    rid = (role_id or "").strip()
    if rid:
        with state.lock:
            tids = [
                r["template_id"]
                for r in state.conn.execute("SELECT template_id, role_ids FROM task_template").fetchall()
                if rid in (json.loads(r["role_ids"] or "[]") or [])
            ]
        if tids:
            where.append(f"i.template_id IN ({','.join('?' for _ in tids)})")
            params.extend(tids)
        else:
            where.append("1 = 0")

    if phone and phone.strip():
        where.append(r"i.phone LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(phone.strip())}%")
    if q and q.strip():
        kw = f"%{escape_like(q.strip())}%"
        where.append(r"(i.name_snap LIKE ? ESCAPE '\\' OR i.phone LIKE ? ESCAPE '\\' "
                     r"OR COALESCE(i.dept_snap, '') LIKE ? ESCAPE '\\')")
        params.extend([kw, kw, kw])

    # 2026-11-02 多通道面板：任务归属平台 = 模板所选角色所属平台（角色已按办公软件隔离）。
    # 不再按「成员在该平台有绑定」判断——否则同一个人两边都绑定时，密信任务会串到企微面板。
    plat = (platform or "").strip().lower()
    if plat:
        where.append(
            "(EXISTS (SELECT 1 FROM role r WHERE r.platform = ? AND instr(t.role_ids, r.role_id) > 0) "
            "OR (t.role_ids = '[]' AND t.kind = 'notice' AND i.receipt_platform = ?))"
        )
        params.extend((plat, plat))

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    return from_sql, where_sql, params


def _query_instances(
    state: StateStore,
    *,
    template_id: Optional[str] = None,
    template_name: Optional[str] = None,
    period_key: Optional[str] = None,
    status: Optional[str] = None,
    kind: Optional[str] = None,
    role_id: Optional[str] = None,
    phone: Optional[str] = None,
    q: Optional[str] = None,
    platform: Optional[str] = None,
    owner_id: Optional[int] = None,
    page: Optional[int] = 1,
    size: int = 20,
) -> Dict[str, Any]:
    p, s = _clamp_page_size(page, size)
    offset = (p - 1) * s
    from_sql, where_sql, params = _instance_filter_sql(
        state,
        template_id=template_id,
        template_name=template_name,
        period_key=period_key,
        status=status,
        kind=kind,
        role_id=role_id,
        phone=phone,
        q=q,
        platform=platform,
        owner_id=owner_id,
    )
    page_sql = "LIMIT ? OFFSET ?" if page is not None else ""
    page_params = [s, offset] if page is not None else []
    with state.lock:
        total = None
        if page is not None:
            total = state.conn.execute(
                f"SELECT COUNT(1) AS cnt {from_sql} {where_sql}",
                tuple(params),
            ).fetchone()["cnt"]
        rows = state.conn.execute(
            f"SELECT i.*, t.name AS template_name, t.kind AS template_kind, t.need_review, "
            f"t.role_ids AS template_role_ids, t.remind_at AS template_remind_at, "
            f"t.notice_times AS template_notice_times, t.is_manual AS template_is_manual, "
            # 2026-11-23：published_at 改读物化列（原为逐行相关子查询；写入由
            # reminder_log 'sent' 钩子 + 迁移回填维护，语义 = 首次成功投递时间）。
            f"i.first_sent_at AS published_at, "
            # 2026-11-04 多管理员分级：超管全局查看时需要看到「创建人」
            f"u.username AS owner_username, u.display_name AS owner_display_name "
            # 2026-10-30 用户需求：同一天内按「执行时刻」从早到晚排（08:00 在 09:00 上面），
            # 管理员顺着看一天的排期；日期维度仍是最近的在上面（period_key DESC）。
            # 通知类 remind_at 可能为空，用 COALESCE 兜底到末尾，最后再用 id 保证稳定顺序。
            f"{from_sql} {where_sql} "
            "ORDER BY i.period_key DESC, COALESCE(NULLIF(t.remind_at, ''), '99:99') ASC, i.id ASC "
            f"{page_sql}",
            tuple(params + page_params),
        ).fetchall()

        # 只查询当前列表页仍未送达的实例，按实例 ID 区分原推和补发批次。
        unsent_ids = [r["id"] for r in rows if r["published_at"] is None] if page is not None else []
        last_push_failures = {}
        if unsent_ids:
            ids_sql = ",".join("?" for _ in unsent_ids)
            kinds = tuple(sorted(state._FIRST_SENT_KINDS))
            kinds_sql = ",".join("?" for _ in kinds)
            failed_rows = state.conn.execute(
                f"SELECT instance_id, MAX(attempted_at) AS failed_at FROM reminder_log "
                f"WHERE instance_id IN ({ids_sql}) AND kind IN ({kinds_sql}) AND result='failed' "
                "AND (error IS NULL OR error <> 'CIRCUIT_OPEN') GROUP BY instance_id",
                (*unsent_ids, *kinds),
            ).fetchall()
            last_push_failures = {r["instance_id"]: r["failed_at"] for r in failed_rows}

        instance_ids = [r["id"] for r in rows]
        latest_submissions = state.get_latest_valid_submissions_bulk(instance_ids)
        histories = state.list_submissions_for_instances_bulk(
            [instance_id for instance_id in instance_ids if instance_id not in latest_submissions]
        )
        items: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if page is not None:
                d["last_push_failed_at"] = last_push_failures.get(d["id"])
            d["late_submit"] = bool(d.get("late_submit", 0))
            d["need_review"] = bool(d.get("need_review", 0))
            # 2026-10-29：notice_times 在库里是 JSON 字符串，前端要按数组渲染执行时间，这里先解析
            _nt = d.get("template_notice_times")
            if isinstance(_nt, str):
                try:
                    d["template_notice_times"] = json.loads(_nt)
                except Exception:
                    d["template_notice_times"] = None
            # 前端表格按 inst.kind / inst.role_id 渲染任务类型与所属角色，这里直接补齐，
            # 免得每一行都退化成「上传任务 / 业务角色」的兜底文案。
            d["kind"] = d.get("template_kind") or "form"
            d["is_adhoc"] = d["period_key"].startswith("adhoc-")
            # 2026-11-20：「立即推送」模板的实例没有计划执行时刻，列表/详情要改用
            # published_at（真实手动触发/送达时间），前端靠这个标记切换取数口径。
            d["is_manual"] = bool(d.get("template_is_manual", 0))
            try:
                role_ids = json.loads(d.get("template_role_ids") or "[]") or []
            except Exception:
                role_ids = []
            d["role_id"] = role_ids[0] if role_ids else ""
            d["role_ids"] = role_ids
            d["resubmit_deadline"] = (
                calc_resubmit_deadline(d["deadline_at"], d.get("reviewed_at"))
                if d.get("status") == "rejected"
                else None
            )
            sub = latest_submissions.get(d["id"])
            if sub is None:
                subs = histories.get(d["id"])
                sub = subs[-1] if subs else None
            if d["is_adhoc"] and sub and not d["submitted_at"]:
                d["submitted_at"] = sub["created_at"]
            d["latest_submission"] = sub
            # 2026-11-23：细分状态下发（列表徽章与详情徽章共用同一口径）
            d["refined_status"] = compute_refined_status(
                kind=d.get("template_kind") or "form",
                status=d.get("status") or "",
                need_review=bool(d.get("need_review", 0)),
                is_adhoc=bool(d.get("is_adhoc", 0)),
                published_at=d.get("published_at"),
                receipt_mode=d.get("receipt_mode"),
                receipt_at=d.get("receipt_at"),
                latest_submission_source=(sub or {}).get("source"),
            )
            items.append(d)

        return {"total": len(items) if total is None else int(total), "items": items}


def _probe_channel(channel: str, payload: Dict[str, str], *, notifier: Any = None) -> tuple[bool, str]:
    """用**临时凭证**做一次真实连通性自检：能换到 access_token 就算通。

    ⛔ 不写库、不改任何状态、不碰服务里正在用的通道实例 —— 纯粹探活。
    返回值 (ok, 人话说明)：错误文案要能直接给填表的人看，不能甩 Python 异常栈。
    """
    from types import SimpleNamespace

    if channel == "zdxlz":
        from ..channels.zdxlz import ZdxlzChannel

        base = payload.get("api_base") or "https://imtwo.zdxlz.com"
        shim = SimpleNamespace(
            api_base=base.rstrip("/"),
            app_id=payload.get("app_id", ""),
            app_secret=payload.get("app_secret", ""),
            verify_token=payload.get("verify_token", ""),
            encrypt_key=payload.get("encrypt_key", ""),
            channel_configured=True,
        )
        chan = ZdxlzChannel(shim)  # type: ignore[arg-type]
        try:
            token = chan.get_access_token(force_refresh=True)
            return True, f"连接成功，已换到 access_token（{mask_value(token)}）"
        except Exception as exc:  # noqa: BLE001 - 一律翻成人话
            text = str(exc)
            low = text.lower()
            if "401" in text or "403" in text:
                return False, "AppID 或 AppSecret 无效（服务端返回 401/403），请核对后重填"
            if "timeout" in low or "timed out" in low or "connect" in low:
                return False, f"网络不通或超时：{text[:120]}"
            return False, f"连接失败：{text[:160]}"
        finally:
            try:
                chan.close()
            except Exception:  # noqa: BLE001
                pass

    if channel == "wecom":
        from ..channels.wecom import WecomClient

        client = WecomClient(
            payload.get("corpid", ""), payload.get("agentid", ""), payload.get("secret", "")
        )
        try:
            token = client.get_token(force=True)
            return True, f"连接成功，已换到 access_token（{mask_value(token)}）"
        except Exception as exc:  # noqa: BLE001
            errcode = getattr(exc, "errcode", None)
            hint = {
                40001: "Secret 无效（40001），请到应用详情页重新复制",
                40013: "corpid 无效（40013），请核对企业 ID",
                40056: "agentid 无效（40056），必须是该企业下的应用 ID（整数）",
                60020: "服务器出口 IP 不在可信 IP 白名单里（60020），请让管理员添加",
                41004: "缺少 secret 参数（41004）",
            }.get(errcode) if errcode is not None else None
            if hint:
                return False, hint
            text = str(exc)
            low = text.lower()
            if "timeout" in low or "timed out" in low or "connect" in low:
                return False, f"网络不通或超时（服务器需能访问 qyapi.weixin.qq.com）：{text[:120]}"
            return False, f"连接失败：{text[:160]}"
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    if channel == "wecom_aibot":
        from ..channels.wecom_aibot import AibotBridge

        bot_id = str(payload.get("bot_id") or "").strip()
        secret = str(payload.get("bot_secret") or "").strip()
        live = getattr(notifier, "bridge", None)
        # ⚠️ 同一机器人只能维持一条长连接，新连接会把旧连接踢下线。
        #    所以当探测的正是「当前正在跑的那一个」时，直接回报已就绪，绝不再建第二条。
        if isinstance(live, AibotBridge) and live.bot_id == bot_id:
            if live.is_ready():
                return True, "当前机器人长连接已就绪"
            return False, "当前机器人长连接尚未就绪，请稍后再试"

        probe = AibotBridge(bot_id, secret, connect_timeout=8.0)
        if not probe.start():
            return False, probe.last_error or "无法启动长连接（SDK 未安装或凭证为空）"
        try:
            ready = probe.wait_ready(8.0)
            err = probe.last_error or ""
        finally:
            try:
                probe.stop()
            except Exception:  # noqa: BLE001
                pass
        if ready:
            return True, "连接成功：长连接已完成鉴权（BotID / Secret 有效）"
        if "SDK 未安装" in err:
            return False, "服务器未安装 wecom-aibot-python-sdk，无法建立长连接（需要 pip install）"
        low = err.lower()
        if "timeout" in low or "timed out" in low or "connect" in low:
            return False, (
                "8 秒内未能完成长连接鉴权，常见原因：① BotID / Secret 不正确；"
                "② 服务器出网 443 被拦，访问不了 openws.work.weixin.qq.com；③ 该机器人已在别处连接"
            )
        detail = f"（{err[:100]}）" if err else ""
        return False, f"长连接建立失败{detail}：请核对 BotID / Secret，并确认服务器可访问 openws.work.weixin.qq.com"

    return False, f"不支持的通道：{channel}"


def create_admin_router(
    state: StateStore, notifier: Any = None, public_base_url: str = "",
    notifiers: Optional[Dict[str, Any]] = None, *, require_directory: bool = False,
    knowledge_bot_enabled: bool = False,
) -> APIRouter:
    router = APIRouter(prefix="/api/admin")
    from .portal import create_portal_admin_router
    router.routes.extend(create_portal_admin_router(state).routes)
    # 2026-10-29 逾期补交审核：审核通过后要主动把新链接推给用户。
    # notifier 由 main.py 按现有装配方式注入（⛔ 不造全局单例）；缺省时只记日志不发送。
    _notifier = notifier
    # 2026-11-03 多通道：platform -> notifier，推送新链接时按任务归属平台选通道。
    _notifiers: Dict[str, Any] = dict(notifiers or {})

    # ==================================================================
    # §9.1 会话与认证接口（admin_session + HttpOnly Cookie）
    # ==================================================================
    @router.post("/login")
    async def login(request: Request):
        body = await _read_json_body(request)
        username = str(body.get("username") or "").strip()
        # 2026-11-04：初始密码常从中文输入法敲出全角「！」，登录时统一归一化
        password = StateStore.normalize_admin_password(str(body.get("password") or ""))
        if not username or not password:
            return error_response(401, "BAD_CREDENTIALS", "用户名或密码错误")

        # 2026-10-29 P2-3：连续失败锁定，挡在线爆破
        remote_ip = client_ip(request.scope, trusted_proxy_networks())
        fail_key = f"login:{username.lower()}:{remote_ip}"
        left = _login_locked_for(fail_key)
        if left > 0:
            return error_response(429, "RATE_LIMITED", f"账号已锁定，请 {max(1, left // 60)} 分钟后再试")

        user = state.verify_admin_credentials(username, password)
        if not user:
            _login_note_failure(fail_key)
            return error_response(401, "BAD_CREDENTIALS", "用户名或密码错误")
        _login_clear(fail_key)
        if not int(user.get("enabled") or 0):
            return error_response(403, "ACCOUNT_DISABLED", "该管理员账号已被停用，请联系超级管理员")

        try:
            sess = state.create_admin_session(int(user["id"]), expected_pwd_hash=user["pwd_hash"])
        except BizError as exc:
            return biz_error_response(exc)
        state.write_audit(
            username=user["username"],
            action="admin.login",
            target_type="admin_user",
            target_id=user["username"],
            detail={"must_change": bool(user["must_change"])},
        )
        _prof = state.parse_admin_account(user)
        resp = JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "username": user["username"],
                "must_change": bool(user["must_change"]),
                "csrf_token": sess["csrf"],
                "role_level": _prof.get("role_level", "sub_admin"),
                "display_name": _prof.get("display_name") or user["username"],
                "allowed_platforms": _prof.get("allowed_platforms") or [],
                "is_super_admin": _prof.get("role_level") == SUPER_ADMIN_LEVEL,
            },
        )
        _set_session_cookie(resp, request, sess["sid"])
        return resp

    @router.post("/logout")
    async def logout(request: Request):
        sess, err = require_session(
            request, state, check_csrf=True, allow_must_change=True
        )
        if err is not None:
            return err
        assert sess is not None
        state.delete_admin_session(sess.get("parent_sid") or sess["sid"], include_assumed=True)
        state.write_audit(
            username=sess["username"],
            action="admin.logout",
            target_type="admin_user",
            target_id=sess["username"],
        )
        resp = JSONResponse(status_code=200, content={"ok": True})
        resp.delete_cookie(key=COOKIE_NAME, path="/")
        return resp

    @router.get("/me")
    async def get_me(request: Request):
        sess, err = require_session(
            request, state, check_csrf=False, allow_must_change=True
        )
        if err is not None:
            return err
        assert sess is not None
        _prof = _admin_profile(state, sess)
        return {
            "ok": True,
            **({"knowledge_bot_enabled": True} if knowledge_bot_enabled and _is_super_admin(_prof) else {}),
            "username": sess["username"],
            "must_change": bool(sess["must_change"]),
            "csrf_token": sess["csrf"],
            "id": _prof.get("id"),
            "role_level": _prof.get("role_level", "sub_admin"),
            "display_name": _prof.get("display_name") or sess["username"],
            "allowed_platforms": _prof.get("allowed_platforms") or [],
            "is_super_admin": _prof.get("role_level") == SUPER_ADMIN_LEVEL,
            # 2026-11-05：代登录标识（前端显示代管徽章 + 「切回」入口）
            "assumed": bool(sess.get("parent_sid")),
        }

    @router.post("/change-password")
    async def change_password(request: Request):
        sess, err = require_session(
            request, state, check_csrf=True, allow_must_change=True
        )
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        old_password = state.normalize_admin_password(str(body.get("old_password") or ""))
        new_password = str(body.get("new_password") or "")

        user = state.get_admin_by_id(sess["user_id"])
        if not user or not verify_password(old_password, user["pwd_hash"]):
            return error_response(400, "OLD_PASSWORD_WRONG", "旧密码不正确")

        try:
            new_sess = state.change_admin_password(
                sess["user_id"], new_password, expected_pwd_hash=user["pwd_hash"], current_sid=sess["sid"],
            )
        except BizError as exc:
            return biz_error_response(exc)
        except ValueError as exc:
            return error_response(400, "VALIDATION_FAILED", str(exc))
        state.write_audit(
            username=sess["username"],
            action="admin.change_password",
            target_type="admin_user",
            target_id=sess["username"],
        )
        assert new_sess is not None
        resp = JSONResponse({"ok": True, "csrf_token": new_sess["csrf"]})
        _set_session_cookie(resp, request, new_sess["sid"])
        return resp

    # ==================================================================
    # 2026-11-04 多管理员分级：管理员账号管理（仅超级管理员）
    # ==================================================================
    def _require_super(state: StateStore, sess: Dict[str, Any]) -> Optional[JSONResponse]:
        admin = _admin_profile(state, sess)
        if not _is_super_admin(admin):
            return error_response(403, "FORBIDDEN", "仅超级管理员可管理分级管理员账号")
        return None

    @router.get("/system/health")
    def system_health(request: Request):
        headers = {"Cache-Control": "no-store"}
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            err.headers.update(headers)
            return err
        assert sess is not None
        if not _is_super_admin(_admin_profile(state, sess)):
            response = error_response(403, "FORBIDDEN", "仅超级管理员可查看系统诊断")
            response.headers.update(headers)
            return response
        diagnostics = getattr(request.app.state, "health_diagnostics", None)
        if diagnostics is None:
            return JSONResponse({"status": "unavailable"}, status_code=503, headers=headers)
        return JSONResponse(diagnostics(), headers=headers)

    @router.get("/accounts")
    async def list_accounts(request: Request, platform: Optional[str] = None):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        # 2026-11-06 平台口径：传 platform 时卡片统计（角色/成员/模板/今日实例）按该平台过滤
        return {"ok": True, "items": state.list_admin_accounts(platform=platform)}

    @router.post("/accounts")
    async def create_account(request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        body = await _read_json_body(request)
        password = body.get("password")
        if password is not None and not isinstance(password, str):
            return error_response(400, "VALIDATION_FAILED", "密码必须为文本")
        try:
            acct = await asyncio.to_thread(
                state.create_admin_account,
                username=str(body.get("username") or ""),
                display_name=str(body.get("display_name") or ""),
                phone=body.get("phone", ""),
                allowed_platforms=body.get("allowed_platforms"),
                actor=sess["username"],
                require_directory=True,
                password=password,
            )
        except BizError as exc:
            return biz_error_response(exc)
        initial_password = acct.pop("initial_password")
        return JSONResponse(
            {"ok": True, "account": acct, "initial_password": initial_password, "must_change_password": True},
            headers={"Cache-Control": "no-store"},
        )

    @router.put("/accounts/{admin_id}")
    async def update_account(admin_id: int, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        body = await _read_json_body(request)
        enabled = body.get("enabled")
        try:
            acct = state.update_admin_account(
                admin_id,
                display_name=body.get("display_name"),
                phone=body.get("phone"),
                allowed_platforms=body.get("allowed_platforms"),
                enabled=(None if enabled is None else bool(enabled)),
                actor=sess["username"],
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "account": acct}

    @router.post("/accounts/{admin_id}/reset-password")
    async def reset_account_password(admin_id: int, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        body = await _read_json_body(request)
        new_password = body.get("new_password")
        if new_password is not None and not isinstance(new_password, str):
            return error_response(400, "VALIDATION_FAILED", "密码必须为文本")
        try:
            res = state.reset_admin_password(admin_id, actor=sess["username"], new_password=new_password)
        except BizError as exc:
            return biz_error_response(exc)
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @router.post("/accounts/{admin_id}/assume")
    async def assume_account(admin_id: int, request: Request, platform: Optional[str] = None):
        """超管免退出切换身份（2026-11-05 用户需求）：以超管权限为目标分级管理员签发新会话。

        切换后即以目标身份操作（可建模板/发消息），全程审计 admin.assume；
        目标须启用、不能代超管；切回走 unassume，并撤销本次代管会话。

        2026-11-09：加 platform 参数护栏 —— 超管当前选中的办公软件若**未授权给目标分级管理员**，
        则拒绝代登录（前端也按同一口径把这类账号隐藏了；这里做后端兜底，防绕过前端直接调接口）。
        不传 platform 时不校验（保持旧调用兼容）。
        """
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        target = state.get_admin_by_id(int(admin_id))
        if not target:
            return error_response(404, "NOT_FOUND", "目标账号不存在")
        if str(target.get("role_level") or "") == SUPER_ADMIN_LEVEL:
            return error_response(400, "VALIDATION_FAILED", "不能代超级管理员账号登录")
        if not int(target.get("enabled") or 0):
            return error_response(400, "VALIDATION_FAILED", "目标账号已被停用，不能代登录")
        _tplat = (platform or "").strip().lower()
        if _tplat:
            # ⚠️ get_admin_by_id 返回的是**原始行**，allowed_platforms 存的是 JSON 字符串
            # （'["zdxlz"]'），必须用 parse_admin_account 解析成数组，否则迭代出来的是
            # 单个字符，判定恒失效（2026-11-09 修）。
            _tprof = state.parse_admin_account(target)
            _tplats = [str(p).lower() for p in (_tprof.get("allowed_platforms") or [])]
            if not _tplats:
                _tplats = ["zdxlz"]  # 与前端/store 一致：未配平台默认只有量子密信
            if _tplat not in _tplats:
                return error_response(
                    403, "PLATFORM_NOT_ALLOWED",
                    f"目标账号未授权当前办公软件（{_tplat}），不能代登录",
                )
        try:
            new_sess = state.create_admin_session(int(target["id"]), parent_sid=str(sess["sid"]))
        except BizError as exc:
            return biz_error_response(exc)
        prof = state.parse_admin_account(target)
        state.write_audit(
            username=sess["username"], action="admin.assume", target_type="admin_user",
            target_id=str(target["username"]), detail={"as": str(target["username"])},
        )
        resp = JSONResponse(status_code=200, content={
            "ok": True, "csrf_token": new_sess["csrf"],
            "profile": {
                "username": str(target["username"]),
                "display_name": str(prof.get("display_name") or target["username"]),
                "role_level": str(prof.get("role_level") or StateStore.SUB_ADMIN),
                "allowed_platforms": prof.get("allowed_platforms") or [],
                "is_super_admin": False,
            },
        })
        _set_session_cookie(resp, request, new_sess["sid"])
        return resp

    @router.post("/accounts/unassume")
    async def unassume_account(request: Request):
        """代管身份一键切回原超级管理员（2026-11-05）。HttpOnly Cookie 前端拿不到 sid，
        所以切回必须在服务端做：代管会话上挂了 parent_sid，这里反查原超管会话并重新下发 Cookie。
        普通分级管理员会话没有 parent_sid，自然 400 —— 不需要额外权限判断。"""
        sess, err = require_session(request, state, check_csrf=True, allow_must_change=True)
        if err is not None:
            return err
        assert sess is not None
        parent_sid = str(sess.get("parent_sid") or "")
        if not parent_sid:
            return error_response(400, "VALIDATION_FAILED", "当前会话不是代登录会话，无需切回")
        parent_sess = state.get_admin_session(parent_sid)
        if not parent_sess:
            return error_response(400, "SESSION_EXPIRED", "原超级管理员会话已失效，请重新登录")
        parent_user = state.get_admin_by_id(int(parent_sess["user_id"]))
        if not parent_user or str(parent_user.get("role_level") or "") != SUPER_ADMIN_LEVEL:
            return error_response(400, "SESSION_EXPIRED", "原会话已不再属于超级管理员，请重新登录")
        state.delete_admin_session(sess["sid"])
        prof = state.parse_admin_account(parent_user)
        state.write_audit(
            username=sess["username"], action="admin.unassume", target_type="admin_user",
            target_id=str(parent_user["username"]), detail={"from": str(sess["username"])},
        )
        resp = JSONResponse(status_code=200, content={
            "ok": True, "csrf_token": parent_sess["csrf"],
            "profile": {
                "username": str(parent_user["username"]),
                "display_name": str(prof.get("display_name") or parent_user["username"]),
                "role_level": SUPER_ADMIN_LEVEL,
                "allowed_platforms": prof.get("allowed_platforms") or [],
                "is_super_admin": True,
            },
        })
        _set_session_cookie(resp, request, parent_sid)
        return resp

    @router.post("/accounts/{admin_id}/transfer")
    async def transfer_account_data(admin_id: int, request: Request):
        """定向转移：把该管理员名下全部业务数据移交给另一分级管理员（删除前「先转移」选项用）。"""
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        body = await _read_json_body(request)
        to_id = body.get("to_admin_id")
        if to_id is None:
            return error_response(400, "VALIDATION_FAILED", "缺少接替管理员 to_admin_id")
        try:
            res = state.transfer_owner_between(int(admin_id), int(to_id), actor=sess["username"])
        except BizError as exc:
            return biz_error_response(exc)
        return res

    @router.delete("/accounts/{admin_id}")
    async def delete_account(admin_id: int, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        cfg = getattr(request.app.state, "config", None)
        uploads_dir = cfg.uploads_dir if cfg is not None else None
        # 2026-11-05 级联删除（不可逆）：执行前先做**作用域恢复快照** —— 备份是唯一恢复手段，
        # 失败即拒绝删除（2026-11-16 方案B：原 .db 文件备份改为 JSON 快照，护栏语义不变）。
        try:
            backup_path = state.snapshot_admin_scope_json(
                admin_id=int(admin_id), tag=f"purge-{int(admin_id)}")
        except Exception as exc:  # noqa: BLE001 - 备份失败必须拦住不可逆删除
            return error_response(500, "BACKUP_FAILED", f"删除前备份失败，已中止删除：{exc}")
        try:
            res = state.delete_admin_account(int(admin_id), actor=sess["username"], uploads_dir=uploads_dir)
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, **res, "backup": backup_path}

    @router.get("/global-activated-members")
    async def global_activated_members(
        request: Request,
        q: Optional[str] = None,
        platform: Optional[str] = None,
        limit: int = 50,
        page: int = 1,
        size: Optional[int] = None,
        role_id: Optional[str] = None,
    ):
        """全局搜索**已激活**成员：激活关系（delivery_target）全平台共享，跨管理员免二次激活。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        _admin = _admin_profile(state, sess)
        _plat = (platform or "").strip().lower()
        if role_id:
            role = state.get_role(role_id)
            if role is None:
                return error_response(404, "NOT_FOUND", "角色不存在")
            owner_id = int(_admin.get("id") or 0)
            if not _is_super_admin(_admin) and role["owner_id"] != owner_id:
                return error_response(403, "FORBIDDEN_OWNER", "该角色分组不属于当前管理员")
            if _plat and _plat != role["platform"]:
                return error_response(400, "VALIDATION_FAILED", "角色不属于所选办公软件")
            _plat = role["platform"]
        if not _plat and not _is_super_admin(_admin):
            allowed = _admin.get("allowed_platforms") or []
            _plat = state.platform if state.platform in allowed else next(iter(allowed), state.platform)
        if not _platform_allowed(_admin, _plat):
            return error_response(403, "PLATFORM_NOT_ALLOWED", "当前账号未被授权该办公软件平台")
        return {"ok": True, **state.page_global_activated(q=q or "", platform=_plat or None,
                                                          size=limit if size is None else size, page=page, role_id=role_id)}

    # ==================================================================
    # §9.2 任务模板接口
    # ==================================================================
    @router.get("/templates")
    async def list_templates(
        request: Request,
        q: Optional[str] = None,
        kind: Optional[str] = None,
        enabled: Optional[str] = None,
        page: int = 1,
        size: int = 20,
        platform: Optional[str] = None,
        owner_id: Optional[str] = None,
        role_id: Optional[str] = None,
        names_only: bool = False,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        enabled_bool = _parse_optional_bool(enabled)
        _admin = _admin_profile(state, sess)
        if not platform and not _is_super_admin(_admin) and len(_admin.get("allowed_platforms") or []) == 1:
            platform = _admin["allowed_platforms"][0]
        if not _platform_allowed(_admin, platform):
            return error_response(403, "PLATFORM_NOT_ALLOWED", "当前账号未被授权该办公软件平台")
        res = state.list_templates(
            q=q, kind=kind, enabled=enabled_bool, page=page, size=size, platform=platform,
            owner_id=_owner_filter(_admin, owner_id), role_id=role_id, names_only=names_only,
        )
        listed_page, listed_size = _clamp_page_size(page, size)
        return {"ok": True, **res, "page": listed_page, "size": listed_size,
                "has_more": listed_page * listed_size < res["total"]}

    @router.get(PERSONAL_INBOX_TOKEN_PATH)
    @router.post(PERSONAL_INBOX_TOKEN_PATH + "/rotate")
    @router.post(PERSONAL_INBOX_TOKEN_PATH + "/disable")
    def manage_personal_inbox_token(request: Request):
        sess, err = require_session(request, state, check_csrf=request.method != "GET")
        if err is not None:
            err.headers["Cache-Control"] = "no-store"
            return err
        assert sess is not None
        admin_id = sess["user_id"]
        try:
            if request.method == "GET":
                result = state.get_personal_inbox_token(admin_id)
            elif request.url.path.endswith("/rotate"):
                result = state.rotate_personal_inbox_token(admin_id, sess["username"])
            else:
                result = state.disable_personal_inbox_token(admin_id, sess["username"])
        except BizError as exc:
            response = biz_error_response(exc)
            response.headers["Cache-Control"] = "no-store"
            return response
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get("/data-inbox/{source_key:path}/token")
    @router.post("/data-inbox/{source_key:path}/token")
    @router.delete("/data-inbox/{source_key:path}/token")
    def manage_data_inbox_token(source_key: str, request: Request):
        from ..data_inbox import source_key as validate_source_key

        method = request.method
        sess, err = require_session(request, state, check_csrf=method != "GET")
        if err is not None:
            return err
        assert sess is not None
        if method != "GET" and _is_super_admin(_admin_profile(state, sess)):
            return error_response(403, "SUPER_ADMIN_READONLY", "仅归属分级管理员可以管理上传令牌")
        try:
            key = validate_source_key(source_key)
            owner_id = sess["user_id"]
            if method == "POST":
                result = state.rotate_data_inbox_token(key, owner_id, sess["username"])
                base = public_base_url.strip().rstrip("/")
                result["upload_url"] = f"{base}/api/data-inbox/{key}/upload" if base else None
            elif method == "DELETE":
                result = state.disable_data_inbox_token(key, owner_id, sess["username"])
            else:
                result = state.get_data_inbox_token(key, owner_id)
        except BizError as exc:
            return biz_error_response(exc)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/variable-notices/template")
    async def download_variable_notice_template(request: Request):
        from ..variable_notice import make_template

        _, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        body = await _read_json_body(request)
        file_type = body.get("format")
        try:
            content, mime = make_template(body.get("body"), file_type)
        except BizError as exc:
            return biz_error_response(exc)
        return Response(content, media_type=mime, headers={
            "Content-Disposition": f"attachment; filename=variable-notice.{file_type}",
            "Cache-Control": "no-store",
        })

    @router.post("/variable-notices/validate")
    async def validate_variable_notice_table(request: Request):
        from ..variable_notice import MAX_UPLOAD, read_table, validate

        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        if _is_super_admin(admin):
            return error_response(403, "SUPER_ADMIN_READONLY", "仅分级管理员可以导入变量表格")

        async def bounded_body():
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > MAX_UPLOAD + 65536:
                    raise MultiPartException("变量表文件大小不得超过 4 MB")
                yield chunk

        def check_table(raw, filename, body, platform):
            config = read_table(raw, filename, body, platform)
            return validate(state, int(admin["id"]), body, config)

        try:
            content_type = request.headers.get("content-type", "").lower()
            if content_type.startswith("application/json"):
                try:
                    draft = json.loads(b"".join([chunk async for chunk in bounded_body()]))
                except (ValueError, UnicodeError):
                    draft = None
                if not isinstance(draft, dict):
                    raise BizError(400, "INVALID_VARIABLE_UPLOAD", "变量表格数据无效")
                config, members = await asyncio.to_thread(
                    validate, state, int(admin["id"]), draft.get("body"), draft.get("config"),
                )
            elif content_type.startswith("multipart/form-data"):
                form = await MultiPartParser(request.headers, bounded_body(), max_files=1, max_fields=2).parse()
                try:
                    upload, body, platform = form.get("file"), form.get("body"), form.get("platform")
                    if not isinstance(upload, UploadFile):
                        raise BizError(400, "FILE_REQUIRED", "请选择要上传的变量表格")
                    config, members = await asyncio.to_thread(
                        check_table, await upload.read(MAX_UPLOAD + 1), upload.filename or "", body, platform,
                    )
                finally:
                    await form.close()
            else:
                raise BizError(400, "FILE_REQUIRED", "请选择要上传的变量表格")
        except MultiPartException as exc:
            return error_response(400, "INVALID_VARIABLE_UPLOAD", str(exc))
        except BizError as exc:
            return biz_error_response(exc)
        samples = [{key: member[key] for key in ("phone", "name", "body")} for member in members[:3]]
        return JSONResponse({"ok": True, "count": len(members), "samples": samples, "config": config},
                            headers={"Cache-Control": "no-store"})

    @router.post("/templates")
    async def create_template(request: Request, background_tasks: BackgroundTasks):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        _admin = _admin_profile(state, sess)
        _scope_err = _check_template_role_scope(state, _admin, body)
        if _scope_err is not None:
            return _scope_err
        push_on_create = body.get("push_on_create", False)
        request_id = body.get("request_id")
        if not isinstance(push_on_create, bool):
            return error_response(400, "INVALID_PUSH_ON_CREATE", "创建后立即推送须为布尔值")
        if push_on_create:
            if _is_super_admin(_admin):
                return error_response(403, "SUPER_ADMIN_READONLY", "请由分级管理员推送")
            if body.get("is_manual") is not True or body.get("enabled", True) is not True or body.get("is_adhoc"):
                return error_response(400, "INVALID_PUSH_ON_CREATE", "仅启用的立即推送模板可在创建时推送")
        if (request_id is not None or push_on_create) and (
            not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
        ):
            return error_response(400, "INVALID_REQUEST_ID", "创建请求编号无效，请重新打开新建窗口")
        owner_id = int(_admin.get("id") or 0)
        template_id = ("t_" + uuid.uuid5(uuid.NAMESPACE_URL, f"imtask:template:{owner_id}:{request_id}").hex[:16]
                       if request_id else None)

        def replay():
            saved = state.get_template(template_id) if template_id else None
            if saved and saved["owner_id"] == owner_id:
                return {"ok": True, "template_id": template_id, "template": saved, "replayed": True}
            return None

        if previous := replay():
            return previous
        spec = body.get("spec") if isinstance(body.get("spec"), dict) else body.get("spec_json")
        if isinstance(spec, str):
            try:
                spec = json.loads(spec)
            except ValueError:
                spec = None
        prep = None
        scheduler = getattr(request.app.state, "scheduler", None)

        def create_and_prepare_variable():
            if scheduler is None:
                raise BizError(503, "PUSH_UNAVAILABLE", "调度器未就绪，请稍后重试")
            with state.lock, state.conn:
                tpl = state.create_template(body, actor=sess["username"], owner_id=owner_id,
                                            template_id=template_id, check_image_owner=True)
                prepared = scheduler.push_now_prepare(tpl["template_id"], actor=sess["username"],
                                                       reserve_variable_push=True)
            return tpl, prepared

        try:
            if push_on_create and isinstance(spec, dict) and spec.get("variable_notice") is not None:
                tpl, prep = await asyncio.to_thread(create_and_prepare_variable)
            else:
                tpl = state.create_template(body, actor=sess["username"], owner_id=owner_id,
                                            template_id=template_id, check_image_owner=True)
        except BizError as exc:
            return biz_error_response(exc)
        except IntegrityError as exc:
            if template_id and exc.args[0] == 1062 and (previous := replay()):
                return previous
            raise
        result = {"ok": True, "template_id": tpl["template_id"], "template": tpl}
        if prep:
            result["push"] = _accept_template_push(tpl["template_id"], background_tasks, scheduler, prep,
                                                   sess["username"], prep["pushed_at"], False)
        elif push_on_create:
            queued = await _queue_template_push(tpl["template_id"], request, background_tasks, sess["username"])
            result["push"] = ({"queued": False, **json.loads(queued.body)}
                              if isinstance(queued, JSONResponse) else queued)
        return result

    @router.get("/templates/{template_id}")
    async def get_template(template_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        tpl = state.get_template(template_id, include_deleted=False)
        if not tpl:
            return error_response(404, "NOT_FOUND", "任务模板不存在")
        admin = _admin_profile(state, sess)
        if not _is_super_admin(admin) and tpl["owner_id"] != admin["id"]:
            return error_response(403, "FORBIDDEN_OWNER", "该任务模板不属于当前管理员")
        if _is_super_admin(admin):
            tpl = summarize_template(tpl)
        result = {"ok": True, "template": tpl}
        if (spec := tpl.get("spec_json")) and isinstance(spec, dict) and (key := spec.get("data_source_key")):
            from ..data_inbox import latest_record
            from ..data_inbox_notice import latest_media
            result["data_inbox_latest"] = latest_record(state, template_id, key)
            result["data_inbox_media"] = await asyncio.to_thread(latest_media, state, tpl)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get("/templates/{template_id}/data-inbox-media/{batch_id}/{index}")
    async def preview_inbox_media(template_id: str, batch_id: str, index: int, request: Request):
        from ..data_inbox_notice import preview_media

        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        tpl = state.get_template(template_id, include_deleted=False)
        if not tpl:
            return error_response(404, "NOT_FOUND", "任务模板不存在")
        if not _is_super_admin(admin) and tpl["owner_id"] != admin["id"]:
            return error_response(403, "FORBIDDEN_OWNER", "该任务模板不属于当前管理员")
        try:
            result = await asyncio.to_thread(preview_media, state, tpl, batch_id, index)
        except (BizError, OSError):
            result = None
        if not result:
            return error_response(404, "DATA_INBOX_MEDIA_NOT_FOUND", "该媒体附件不存在或已清理")
        path, item, name = result
        return FileResponse(path, filename=name, media_type=item["mime"],
                            content_disposition_type="attachment" if item["kind"] == "file" else "inline",
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                                     "Content-Security-Policy": "default-src 'none'", "Referrer-Policy": "no-referrer"})

    @router.put("/templates/{template_id}")
    async def update_template(template_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        _admin = _admin_profile(state, sess)
        _scope_err = _check_template_role_scope(state, _admin, body)
        if _scope_err is not None:
            return _scope_err
        try:
            tpl = state.update_template(template_id, body, actor=sess["username"], owner_id=int(_admin["id"]),
                                        check_image_owner=True)
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "template": tpl}

    @router.delete("/templates/{template_id}")
    async def delete_template(template_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        try:
            # 2026-11-12 下午：删除模板 = 物理清除（含磁盘附件），需要 uploads_dir
            cfg = getattr(request.app.state, "config", None)
            uploads_dir = cfg.uploads_dir if cfg is not None else (state.data_dir / "uploads")
            res = state.delete_template(template_id, actor=sess["username"], uploads_dir=uploads_dir)
        except BizError as exc:
            return biz_error_response(exc)
        return res

    # ── 2026-10-28 通知类「数据图片提醒」素材上传 ──
    # 管理员在模板里上传一张图片，到点随通知消息直接推送；不再依赖「人工填报 + 服务端出图」。
    @router.post("/template-assets")
    async def upload_template_asset(request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        filename = str(body.get("filename") or "").strip()
        b64 = str(body.get("content_base64") or "").strip()
        if b64.lower().startswith("data:") and "," in b64:
            b64 = b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:
            return error_response(400, "VALIDATION_FAILED", "图片内容解析失败，请重新选择文件")

        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ("png", "jpg", "jpeg", "webp"):
            return error_response(400, "FILE_TYPE_REJECTED", "仅支持 png / jpg / jpeg / webp 图片")
        if not raw:
            return error_response(400, "FILE_TYPE_REJECTED", "不能上传空文件")
        if len(raw) > 9 * 1024 * 1024:
            return error_response(400, "FILE_TYPE_REJECTED", "图片不能超过 9MB")
        head = raw[:12]
        is_png = head.startswith(b"\x89PNG\r\n\x1a\n")
        is_jpg = head.startswith(b"\xff\xd8\xff")
        is_webp = head.startswith(b"RIFF") and raw[8:12] == b"WEBP"
        if not (is_png or is_jpg or is_webp):
            return error_response(400, "FILE_TYPE_REJECTED", "文件内容不是有效图片")

        cfg = getattr(request.app.state, "config", None)
        data_dir = Path(cfg.data_dir) if cfg is not None else Path(state.data_dir)
        out_dir = data_dir / "notice_attach"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_ext = "jpg" if ext == "jpeg" else ext
        name = f"notice_{uuid.uuid4().hex[:12]}.{safe_ext}"
        (out_dir / name).write_bytes(raw)
        state.write_audit(
            username=sess["username"], action="template.asset_upload", target_type="task_template",
            target_id=name, detail={"file_name": filename, "size": len(raw), "owner_id": int(sess["user_id"])},
        )
        return {"ok": True, "path": f"notice_attach/{name}", "file_name": filename, "size": len(raw)}

    @router.get("/template-assets/{name}")
    async def get_template_asset(name: str, request: Request):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        if not name or "/" in name or "\\" in name:
            return error_response(404, "NOT_FOUND", "素材不存在")
        path = resolve_notice_image(state.data_dir, f"notice_attach/{name}")
        if path is None or not path.is_file():
            return error_response(404, "NOT_FOUND", "素材不存在")
        admin = _admin_profile(state, sess)
        if not _is_super_admin(admin) and not state.can_access_notice_image(path, int(admin["id"])):
            return error_response(404, "NOT_FOUND", "素材不存在")
        return FileResponse(path, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})

    @router.post("/notice-assets/{kind}")
    async def upload_notice_asset(kind: str, request: Request):
        from ..notice_media import LIMITS, store_asset
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        if _is_super_admin(admin):
            return error_response(403, "SUPER_ADMIN_READONLY", "仅分级管理员可以上传通知素材")
        if kind not in LIMITS:
            return error_response(400, "INVALID_ASSET_KIND", "请选择图片、文件或视频")
        max_body = LIMITS[kind] + 65536
        size_error = "附件超过该类型的大小上限"

        async def bounded_body():
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > max_body:
                    raise MultiPartException(size_error)
                yield chunk

        if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
            return error_response(400, "FILE_REQUIRED", "请选择要上传的附件")
        try:
            length = int(request.headers.get("content-length") or 0)
            if length > max_body:
                raise BizError(413, "FILE_SIZE_REJECTED", size_error)
            parser = MultiPartParser(request.headers, bounded_body(), max_files=1, max_fields=0)
            form = await parser.parse()
            try:
                upload = form.get("file")
                if not isinstance(upload, UploadFile):
                    raise BizError(400, "FILE_REQUIRED", "请选择要上传的附件")
                asset = await asyncio.to_thread(store_asset, state, int(admin["id"]), kind,
                                               upload.filename or "", upload.file, upload.size or 0)
            finally:
                await form.close()
        except MultiPartException as exc:
            if exc.message == size_error:
                return error_response(413, "FILE_SIZE_REJECTED", size_error)
            return error_response(400, "FILE_REQUIRED", "请逐个上传有效的附件")
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, **asset}

    @router.get("/notice-assets/{asset_id}")
    async def preview_notice_asset(asset_id: str, request: Request):
        from ..notice_media import asset_path, get_asset
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        asset = get_asset(state, asset_id)
        if not asset or (not _is_super_admin(admin) and asset["owner_id"] != admin["id"]):
            return error_response(404, "NOT_FOUND", "附件不存在")
        path = asset_path(state, asset)
        if path is None:
            return error_response(404, "NOT_FOUND", "附件不存在")
        return FileResponse(path, filename=asset["file_name"], media_type=asset["mime"],
                            content_disposition_type="inline" if asset["kind"] != "file" else "attachment",
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @router.post("/templates/{template_id}/preview")
    async def preview_template(template_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        try:
            admin = _admin_profile(state, sess)
            stats = state.preview_template_targets(template_id, owner_id=_owner_filter(admin, None))
        except BizError as exc:
            return biz_error_response(exc)
        return {
            "ok": True,
            "member_count": stats["member_count"],
            "activated_count": stats["activated_count"],
            "unactivated_count": stats["unactivated_count"],
        }

    # ── 2026-11-12 任务D：上传任务一键推送（创建者分级管理员专属测试按钮）──
    # 用户拍板：手动推送一条 + 当期定时提醒一条「同名内容双发」（测试用例场景，管理员自行判断）。
    # 权限：仅分级管理员；超管 SUPER_ADMIN_READONLY 不放行（路径不在写白名单，middleware 先拦，
    # 这里再拦一层防御）；模板归属由 middleware 的 /templates/{id} 路径归属校验兜住。
    @router.post("/templates/{template_id}/push-now")
    async def push_template_now(template_id: str, request: Request, background_tasks: BackgroundTasks,
                               confirmed: bool = False, skip_completed: bool = False):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        _admin = _admin_profile(state, sess)
        if _is_super_admin(_admin):
            return error_response(
                403, "SUPER_ADMIN_READONLY",
                "请由创建该模板的分级管理员推送",
            )
        body = await request.body()
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            return error_response(400, "VALIDATION_ERROR", "请求格式错误")
        if not isinstance(payload, dict):
            return error_response(400, "VALIDATION_ERROR", "请求格式错误")
        push_note = payload.get("push_note", "")
        if not isinstance(push_note, str):
            return error_response(400, "VALIDATION_ERROR", "附加提醒必须为字符串")
        push_note = push_note.strip()
        if len(push_note) > 200:
            return error_response(400, "VALIDATION_ERROR", "附加提醒不能超过 200 字")
        return await _queue_template_push(template_id, request, background_tasks, sess["username"],
                                         confirmed=confirmed, skip_completed=skip_completed,
                                         owner_id=int(_admin["id"]), push_note=push_note)

    @router.get("/templates/{template_id}/push-preview")
    async def push_preview(template_id: str, request: Request):
        """推送确认弹窗的只读人数预览，纯通知按送达，其他任务按完成或回执。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        _admin = _admin_profile(state, sess)
        _tpl = state.get_template(template_id, include_deleted=False)
        if not _tpl or _tpl.get("deleted"):
            return error_response(404, "NOT_FOUND", "任务模板不存在")
        if _is_super_admin(_admin):
            return error_response(403, "SUPER_ADMIN_READONLY", "请由创建该模板的分级管理员查看")
        if _tpl["owner_id"] != _admin["id"]:
            return error_response(403, "FORBIDDEN_OWNER", "该任务模板不属于当前管理员")
        canonical = "once" if _tpl.get("is_manual") else canonical_period_key(_tpl, state.now())
        try:
            from ..data_inbox_notice import check_latest_media, config_for as media_config
            if media_config(_tpl):
                await asyncio.to_thread(check_latest_media, state, _tpl, state.now())
            info = state.push_skip_completed_preview(template_id, canonical)
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, **info}

    async def _queue_template_push(template_id: str, request: Request, background_tasks: BackgroundTasks,
                                  actor: str, confirmed: bool = False, skip_completed: bool = False,
                                  owner_id: Optional[int] = None, push_note: str = ""):
        from ..data_inbox_notice import check_latest_media, config_for as media_config

        _tpl = state.get_template(template_id, include_deleted=False)
        if not _tpl or _tpl.get("deleted"):
            return error_response(404, "NOT_FOUND", "任务模板不存在")
        if owner_id is not None and _tpl["owner_id"] != owner_id:
            return error_response(403, "FORBIDDEN_OWNER", "该任务模板不属于当前管理员")
        if not _tpl.get("enabled"):
            return error_response(404, "NOT_FOUND", "任务模板已停用，请先启用再推送")
        media = bool(media_config(_tpl))
        if _tpl.get("kind") == "notice" and not _tpl.get("is_manual") and not media:
            return error_response(400, "VALIDATION_FAILED", "通知类模板按通知时刻自动发送，不支持手动推送")
        if _tpl.get("is_adhoc"):
            return error_response(400, "VALIDATION_FAILED", "自主上报不支持推送，请在个人工作台发起上报")
        variable = bool(variable_notice_config(_tpl))
        if media:
            try:
                await asyncio.to_thread(check_latest_media, state, _tpl, state.now())
            except BizError as exc:
                return biz_error_response(exc)

        # 2026-11-19 需求一：本周期/历史上已推送过 → 先回一次「要不要新建批次」。
        # ⚠ 预检只读：不写冷却 marker、不建实例、不发消息；前端确认后带 ?confirmed=1 再来。
        # portal_task（授权成员发布任务）没有批次语义，保持旧行为。
        # 2026-11-20 切期改造：预检的归属周期键改按「截止配置 + 执行日数量」分类计算
        # （与调度侧 push_now_prepare 同一函数，彻底消除批口径漂移）。
        reprocess = False
        if not _tpl.get("portal_task"):
            canonical = "once" if _tpl.get("is_manual") else canonical_period_key(_tpl, state.now())
            try:
                info = state.manual_push_repush_info(template_id, canonical)
                if info["pushed_before"] and not confirmed:
                    preview = state.push_skip_completed_preview(template_id, info["canonical_key"])
            except BizError as exc:
                return biz_error_response(exc)
            if info["pushed_before"] and not confirmed:
                # 2026-11-21 需求二：预检同样按 skip_completed 口径给出「本轮实际推送人数」。
                return {
                    "ok": True, "needs_confirm": True,
                    "target_count": (preview["unfinished"] if skip_completed else info["target_count"]),
                    "canonical_period_key": info["canonical_key"],
                    "skip_completed": bool(skip_completed),
                    "unfinished_count": preview["unfinished"],
                    "completed_count": preview["completed"],
                }
            reprocess = bool(info["pushed_before"] and confirmed)

        # 软护栏：同模板 3 秒内拒绝重复推送（防手抖双击，2026-11-20 由 2 分钟下调）；通过即记 marker 占位
        if not variable and not media:
            try:
                guard = state.check_manual_push_cooldown(template_id, actor=actor)
            except BizError as exc:
                return biz_error_response(exc)

        scheduler = getattr(request.app.state, "scheduler", None)
        if scheduler is None or not callable(getattr(scheduler, "push_now", None)):
            if variable or media:
                return error_response(503, "PUSH_UNAVAILABLE", "调度器未就绪，请稍后重试")
            state.record_reminder_log(
                template_id=template_id, instance_id=None, phone=actor,
                kind="manual_push", planned_at=guard["attempted_at"], attempted_at=guard["attempted_at"],
                sent_at=None, result="failed", error="SCHEDULER_UNAVAILABLE", retry=0,
                idem_key=f"push_unavailable|{template_id}|{guard['attempted_at']}",
            )
            return error_response(503, "PUSH_UNAVAILABLE", "调度器未就绪，请稍后重试")

        # 2026-11-13 修复一（2600 人推送防卡死）：请求内只做「权限/形态校验 + 冷却占位 +
        # 当期实例生成」（毫秒~秒级，asyncio.to_thread 移出事件循环）；实际投递
        # （8 线程 × 25QPS ≈ 107s）交给后台线程，立即返回 200 —— 浏览器/反代 60s 超时红线内，
        # 投递期间 H5 提交、后台查询、调度器 tick 全部不受影响。
        try:
            prep = await asyncio.to_thread(
                scheduler.push_now_prepare, template_id, actor=actor, reprocess=reprocess,
                skip_completed=skip_completed, **({"reserve_variable_push": True} if variable else {}))
        except BizError as exc:
            return biz_error_response(exc)
        except Exception:  # noqa: BLE001
            logger.exception("push_now prepare 异常 template=%s", template_id)
            return error_response(500, "PUSH_FAILED", "推送准备阶段异常，请稍后重试")
        if push_note:
            prep["push_note"] = push_note
        attempted_at = prep["pushed_at"] if variable or media else guard["attempted_at"]
        return _accept_template_push(template_id, background_tasks, scheduler, prep, actor, attempted_at,
                                     bool(prep.get("skip_completed")))

    def _accept_template_push(template_id, background_tasks, scheduler, prep, actor, attempted_at, skip_completed):
        note_detail = {"push_note": prep["push_note"]} if prep.get("push_note") else {}

        def _bg_deliver() -> None:
            """后台投递（线程池执行，事件循环零阻塞）；成功/异常都留痕，绝不向响应传播。"""
            try:
                stats = scheduler.push_now_deliver(template_id, prep, actor=actor)
            except Exception as exc:  # noqa: BLE001 - 后台任务异常只留痕，不炸进程
                logger.exception("push_now 后台投递异常 template=%s", template_id)
                try:
                    state.record_reminder_log(
                        template_id=template_id, instance_id=None, phone=actor,
                        kind="manual_push", planned_at=attempted_at,
                        attempted_at=attempted_at, sent_at=None, result="failed",
                        error=f"BACKGROUND_PUSH_FAILED:{str(exc)[:100]}", retry=0,
                        idem_key=f"push_bg_failed|{template_id}|{attempted_at}",
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("push_now 后台失败留痕异常 template=%s", template_id)
                return
            state.write_audit(
                username=actor, action="template.push_now", target_type="task_template",
                target_id=template_id,
                detail={"pushed_at": attempted_at, "stats": stats,
                        "new_batch": prep.get("new_batch", False),
                        "synced_completed": prep.get("synced_completed", 0), **note_detail},
            )

        background_tasks.add_task(_bg_deliver)
        # 受理审计（与完成审计同 action；detail.phase='dispatch' 区分，完成后另有一条带 stats）
        state.write_audit(
            username=actor, action="template.push_now", target_type="task_template",
            target_id=template_id,
            detail={"phase": "dispatch", "pushed_at": attempted_at,
                    "period_key": prep["period_key"], "instance_count": prep["instance_count"],
                    "new_batch": prep.get("new_batch", False),
                    "synced_completed": prep.get("synced_completed", 0),
                    "skip_completed": bool(skip_completed), **note_detail},
        )
        return {
            "ok": True, "queued": True, "pushed_at": attempted_at,
            "period_key": prep["period_key"], "deadline_at": prep["deadline_at"],
            "instance_count": prep["instance_count"],
            "new_batch": bool(prep.get("new_batch", False)),
            "synced_completed": int(prep.get("synced_completed", 0) or 0),
            "skip_completed": bool(skip_completed),
            "unfinished_count": int(prep.get("unfinished_count", 0) or 0),
        }

    # ==================================================================
    # 2026-11-03 部门选项（后台配置；成员表单与 H5 登记页共用）
    # ==================================================================
    @router.get("/departments")
    async def list_departments(request: Request):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        return {"ok": True, "items": state.list_departments()}

    @router.post("/departments")
    @router.put("/departments/{dept_id}")
    @router.delete("/departments/{dept_id}")
    async def disabled_department_write(request: Request):
        _, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        return error_response(403, "DIRECTORY_READONLY", "部门由官方通讯录维护")

    @router.get("/dept-tree")
    async def dept_tree(request: Request, platform: Optional[str] = None, owner_id: Optional[str] = None):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        plat = (platform or "").strip().lower()
        if plat and not _platform_allowed(admin, plat):
            return error_response(403, "FORBIDDEN", "当前账号未授权该平台")
        if not plat and not _is_super_admin(admin):
            plat = state.platform
            if not _platform_allowed(admin, plat):
                return {"ok": True, "items": []}
        items = state.build_dept_tree(platform=plat or None, owner_id=_owner_filter(admin, owner_id))
        return {"ok": True, "items": items}

    @router.post("/directory/sync")
    async def sync_directory(request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        if _is_super_admin(admin):
            return error_response(403, "SUPER_ADMIN_READONLY", "请由分级管理员同步自己的名册")
        body = await _read_json_body(request)
        plat = str(body.get("platform") or state.platform).strip().lower()
        if plat not in StateStore.ALL_PLATFORMS or not _platform_allowed(admin, plat):
            return error_response(403, "FORBIDDEN", "当前账号未授权该平台")
        try:
            return await asyncio.to_thread(state.sync_directory_profiles, plat, int(admin["id"]), sess["username"])
        except BizError as exc:
            return biz_error_response(exc)

    @router.post("/directory/cleanup-left")
    async def cleanup_directory_left_members(request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        if admin.get("role_level") != "sub_admin":
            return error_response(403, "SUPER_ADMIN_READONLY", "请由分级管理员清理自己的名册")
        body = await _read_json_body(request)
        plat = str(body.get("platform") or state.platform).strip().lower()
        if plat not in StateStore.ALL_PLATFORMS or not _platform_allowed(admin, plat):
            return error_response(403, "FORBIDDEN", "当前账号未授权该平台")
        phones = body.get("phones")
        if not isinstance(phones, list):
            return error_response(400, "VALIDATION_FAILED", "phones 必须是数组")
        try:
            return await asyncio.to_thread(state.cleanup_left_org_members, plat, int(admin["id"]), phones, sess["username"])
        except BizError as exc:
            return biz_error_response(exc)

    # ── 全平台成员池（2026-11-05）：超管按「人」管理的全局名册，操作全局同步到所有管理员名下 ──
    @router.get("/member-pool")
    async def list_member_pool(request: Request, q: Optional[str] = None, size: int = 50,
                               platform: Optional[str] = None, page: int = 1):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        return {"ok": True, **state.page_member_pool(q=q or "", size=size, platform=platform, page=page)}

    @router.put("/member-pool/{phone}/status")
    async def member_pool_set_status(phone: str, request: Request, platform: Optional[str] = None):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        body = await _read_json_body(request)
        try:
            res = state.member_pool_set_status(phone, bool(body.get("enabled")), actor=sess["username"], platform=platform)
        except BizError as exc:
            return biz_error_response(exc)
        return res

    @router.put("/member-pool/{phone}")
    async def member_pool_update_profile(phone: str, request: Request):
        _, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        return error_response(403, "MEMBER_PROFILE_FORBIDDEN", "姓名、手机号和部门由官方通讯录维护")

    @router.delete("/member-pool/{phone}")
    async def member_pool_delete(phone: str, request: Request, platform: Optional[str] = None):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        forbidden = _require_super(state, sess)
        if forbidden is not None:
            return forbidden
        try:
            res = state.member_pool_delete(phone, actor=sess["username"], platform=platform)
        except BizError as exc:
            return biz_error_response(exc)
        return res

    # ==================================================================
    # §9.3 角色与成员接口
    # ==================================================================
    @router.get("/roles")
    async def list_roles(request: Request, platform: Optional[str] = None, owner_id: Optional[str] = None):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        _admin = _admin_profile(state, sess)
        _owner = _owner_filter(_admin, owner_id)
        items = state.list_roles(platform=platform, owner_id=_owner)
        # 2026-11-05：在册人数按「人」去重（一人多角色只算一次；停用也算在册），
        # 替代前端把各角色人数加总的重复统计。
        return {"ok": True, "items": items, "member_distinct_total": state.member_distinct_total(platform=platform, owner_id=_owner)}

    @router.post("/roles")
    async def create_role(request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        _admin = _admin_profile(state, sess)
        _plat = str(body.get("platform") or "zdxlz")
        if not _platform_allowed(_admin, _plat):
            return error_response(403, "PLATFORM_NOT_ALLOWED", "当前账号未被授权该办公软件平台")
        try:
            role = state.create_role(
                name=str(body.get("name") or ""),
                note=body.get("note"),
                actor=sess["username"],
                platform=_plat,
                owner_id=int(_admin.get("id") or 0),
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "role_id": role["role_id"], "role": role}

    # ── 已激活待归纳人员：2026-11-03 新激活模型（后台先导入才能激活）后整块废弃 ──
    # 待归纳池、移入角色、移除绑定等接口全部下线；历史路由保留 410 提示，防止旧前端缓存误用。

    @router.get("/pending-members")
    @router.get("/unactivated-members")
    async def list_pending_members_removed(request: Request):
        return JSONResponse(status_code=410, content={
            "ok": False, "code": "GONE",
            "message": "待归纳机制已下线：请先在「角色与成员」中导入/添加成员，成员给机器人发消息后会收到登记链接完成激活",
        })

    # ── 数据快照（2026-10-27 春促数据看板 · 人工填数本期主通道）──

    @router.get("/data-snapshots")
    async def list_data_snapshots(
        request: Request,
        source_key: Optional[str] = None,
        period_key: Optional[str] = None,
        limit: int = 50,
        page: int = 1,
        size: Optional[int] = None,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        try:
            result = state.list_data_snapshots(
                source_key=source_key, period_key=period_key, limit=limit if size is None else size, page=page,
                owner_id=_owner_filter(_admin_profile(state, sess), None),
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, **result}

    @router.post("/data-snapshots")
    async def upsert_data_snapshot(request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        admin = _admin_profile(state, sess)
        if _is_super_admin(admin):
            return error_response(403, "SUPER_ADMIN_READONLY", "超级管理员不能修改数据快照")
        try:
            snap = state.upsert_data_snapshot(
                source_key=str(body.get("source_key") or ""),
                period_key=str(body.get("period_key") or ""),
                values=body.get("values") or {},
                note=body.get("note"),
                updated_by=sess["username"],
                owner_id=int(admin["id"]),
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "snapshot": snap}

    @router.put("/roles/{role_id}")
    async def update_role(role_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        try:
            role = state.update_role(
                role_id=role_id,
                name=str(body.get("name") or ""),
                note=body.get("note"),
                actor=sess["username"],
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "role": role}

    @router.delete("/roles/{role_id}")
    async def delete_role(role_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        try:
            # 2026-11-12 下午：删除分组 = 级联清除组内全部成员（返回明细供前端提示「需重新导入」）
            res = state.delete_role(role_id, actor=sess["username"])
        except BizError as exc:
            return biz_error_response(exc)
        return res

    @router.get("/roles/{role_id}/members")
    async def list_role_members(
        role_id: str,
        request: Request,
        q: Optional[str] = None,
        page: int = 1,
        size: int = 20,
        platform: Optional[str] = None,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        try:
            res = state.list_role_members(role_id=role_id, q=q, page=page, size=size, platform=platform)
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "total": res["total"], "items": res["items"]}

    @router.post("/roles/{role_id}/members")
    async def add_role_member(role_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        _admin = _admin_profile(state, sess)
        _phone = str(body.get("phone") or "").strip()
        try:
            member = await asyncio.to_thread(
                state.add_role_member,
                role_id=role_id,
                phone=_phone,
                name=str(body.get("name") or ""),
                source="manual",
                actor=sess["username"],
                owner_id=int(_admin.get("id") or 0),
                require_directory=require_directory,
            )
        except BizError as exc:
            return biz_error_response(exc)
        # 2026-11-04：成员激活关系全局共享 —— 别的管理员已激活过就无需二次激活
        _global_reused = member.pop("reused_binding")
        return {
            "ok": True,
            "member": member,
            "global_reused": _global_reused,
            "global_reused_count": 1 if _global_reused else 0,
            "global_reused_phones": [_phone] if _global_reused else [],
        }

    @router.post("/roles/{role_id}/members/wecom-bot")
    async def bind_wecom_bot_member(role_id: str, request: Request):
        from ..channels.wecom_mcp import WecomMcpError
        from ..state import MAX_DEPT_NAME_LEN, is_valid_phone

        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        admin = _admin_profile(state, sess)
        role = state.get_role(role_id)
        if (admin.get("role_level") != "sub_admin" or not _platform_allowed(admin, "wecom") or not role
                or role["platform"] != "wecom" or role["owner_id"] != admin["id"]):
            return error_response(403, "FORBIDDEN", "仅能绑定自己名下的企微角色")
        body = await _read_json_body(request)
        name = str(body.get("name") or "").strip()
        phone = str(body.get("phone") or "").strip()
        userid = str(body.get("userid") or "").strip()
        if not name or len(name) > 128 or len(userid) > 128:
            return error_response(400, "VALIDATION_FAILED", "请填写有效的企微姓名和账号")
        if userid and not is_valid_phone(phone):
            return error_response(400, "PHONE_INVALID", "绑定时请填写有效的手机号")
        mcp = getattr(getattr(state, "wecom_contacts", None), "mcp", None)
        if mcp is None:
            return error_response(503, "CONTACTS_QUERY_FAILED", "尚未配置企微机器人的通讯录授权")
        try:
            candidates = await asyncio.to_thread(mcp.member_candidates, name)
            if not userid:
                return {"ok": True, "candidates": candidates}
            matched = next((item for item in candidates if item["userid"] == userid), None)
            if matched is None:
                return error_response(409, "DIRECTORY_CHANGED", "所选企微账号已不在同名候选中，请重新查询")
            path = matched["dept_path"]
            department = path.rsplit("/", 1)[-1]
            if len(path) > 1024 or len(department) > MAX_DEPT_NAME_LEN:
                return error_response(503, "CONTACTS_QUERY_FAILED", "企微返回的部门信息超出名册存储长度")
            profile = {"external_id": userid, "name": matched["name"], "dept_path": path,
                       "department": department}
            member = await asyncio.to_thread(state.add_role_member, role_id, phone, matched["name"],
                                             source="wecom_mcp", owner_id=admin["id"], actor=sess["username"],
                                             require_directory=True, verified_wecom_user=profile)
            return {"ok": True, "member": member}
        except WecomMcpError as exc:
            return error_response(503, "CONTACTS_QUERY_FAILED", str(exc))
        except BizError as exc:
            return biz_error_response(exc)

    @router.get("/members/{phone}/roles")
    async def list_member_roles(phone: str, request: Request):
        """某人当前所在的全部角色（一人多角色：前端弹窗把已加入的角色置灰）。"""
        # GET 只读：与其它查询接口一致，不校验 CSRF（否则前端 api.get 不带 token 会 403）
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        admin = _admin_profile(state, sess)
        scope = {} if _is_super_admin(admin) else {
            "owner_id": int(admin["id"]), "allowed_platforms": admin["allowed_platforms"],
        }
        return {"ok": True, "items": state.list_roles_of_phone(phone, **scope)}

    @router.post("/members/{phone}/roles")
    async def assign_member_to_roles(phone: str, request: Request):
        """2026-10-29：把**已有成员**一次加入多个其他角色（一人多角色）。

        场景：张三已在「部门负责人」，还需要同时在「项目经理」。
        成员表的唯一约束是 UNIQUE(role_id, phone)，本来就允许同一手机号出现在多个角色；
        缺的只是一个显式入口（否则只能在目标角色里重新手填姓名+手机号）。
        这里逐角色调用 add_role_member，已在该角色的记为 skipped，不影响其他角色。
        """
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        raw_role_ids = body.get("role_ids")
        if not isinstance(raw_role_ids, list) or not raw_role_ids:
            return error_response(400, "VALIDATION_FAILED", "请至少选择 1 个目标角色")
        name = str(body.get("name") or "").strip()
        if not name:
            return error_response(400, "VALIDATION_FAILED", "成员姓名不能为空")
        admin = _admin_profile(state, sess)

        added: List[str] = []
        skipped: List[str] = []
        failed: List[Dict[str, Any]] = []
        for rid in [str(x).strip() for x in raw_role_ids if str(x).strip()]:
            role = state.get_role(rid)
            if not role or int(role["owner_id"]) != int(admin["id"]) or not _platform_allowed(admin, role["platform"]):
                failed.append({"role_id": rid, "message": "当前账号无权向该角色添加成员"})
                continue
            try:
                await asyncio.to_thread(
                    state.add_role_member, role_id=rid, phone=phone, name=name,
                    source="manual", actor=sess["username"], owner_id=int(admin["id"]),
                    require_directory=require_directory,
                )
                added.append(rid)
            except BizError as exc:
                if exc.code == "DUPLICATE":
                    skipped.append(rid)
                else:
                    failed.append({"role_id": rid, "message": exc.message})
        return {"ok": True, "added": added, "skipped": skipped, "failed": failed}

    @router.put("/roles/{role_id}/members/{phone}")
    async def update_role_member(role_id: str, phone: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        profile_fields = {"name", "phone", "dept", "dept_path"} & body.keys()
        if profile_fields:
            profile = state.conn.execute(
                "SELECT name, phone, dept, dept_path FROM member WHERE role_id = ? AND phone = ?",
                (role_id, phone),
            ).fetchone()
            if profile is None or any(str(body[key] or "").strip() != str(profile[key] or "").strip()
                                      for key in profile_fields):
                return error_response(403, "MEMBER_PROFILE_FORBIDDEN", "姓名、手机号和部门由官方通讯录维护")
        try:
            member = state.update_role_member(
                role_id=role_id, phone=phone, enabled=body.get("enabled"), actor=sess["username"],
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, "member": member}

    @router.delete("/roles/{role_id}/members/{phone}")
    async def delete_role_member(role_id: str, phone: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        try:
            state.delete_role_member(role_id=role_id, phone=phone, actor=sess["username"])
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True}

    @router.post("/roles/{role_id}/members/batch-delete")
    async def batch_delete_role_members(role_id: str, request: Request):
        """2026-11-12 下午：批量移除成员（用户要求「不要一个一个删」）。

        语义与单删完全同源（_delete_role_member_unlocked）；
        单个失败不影响其余，逐条回报。
        """
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        phones = body.get("phones")
        if not isinstance(phones, list):
            return error_response(400, "VALIDATION_FAILED", "phones 必须是数组")
        try:
            res = state.delete_role_members(role_id=role_id, phones=phones, actor=sess["username"])
        except BizError as exc:
            return biz_error_response(exc)
        return res

    @router.post("/roles/{role_id}/members/import")
    async def import_role_members(role_id: str, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        csv_rows = body.get("csv_rows")
        if isinstance(csv_rows, list):
            csv_rows = [
                {key: row.get(key) for key in ("row", "phone", "name")} if isinstance(row, dict) else row
                for row in csv_rows
            ]
        dry_run = bool(body.get("dry_run", True))
        _admin = _admin_profile(state, sess)
        try:
            # 2026-11-13：2600 人导入含通讯录核验（16 线程，几十秒级）→ 必须移出事件循环，
            # 否则核验期间 H5 提交/后台查询全部排队（调度器 tick 也会受影响）。
            res = await asyncio.to_thread(
                state.import_role_members,
                role_id=role_id,
                csv_rows=csv_rows,  # type: ignore[arg-type]
                dry_run=dry_run,
                actor=sess["username"],
                owner_id=int(_admin.get("id") or 0),
                require_directory=require_directory,
            )
        except BizError as exc:
            return biz_error_response(exc)
        return res

    # ==================================================================
    # 2026-11-11 任务二：组织架构选择器（Org Picker）
    # 数据源：密信 dept/get|children|parents|users/list（官方信封解密，实测定档）；
    #        企微 department/list + user/list（自建应用凭证；缺凭证时 configured=False）。
    # ==================================================================
    def _mask_phone_value(raw: Any) -> str:
        """手机号脱敏预览（173****1297）：列表展示用；全量 phone 仍随响应下发供导入。"""
        v = str(raw or "").strip()
        return (v[:3] + "****" + v[7:]) if len(v) == 11 else v

    def _org_platform(requested: Optional[str]) -> str:
        return (requested or "zdxlz").strip().lower()

    def _org_allowed_platform(admin: Dict[str, Any], plat: str) -> bool:
        plats = admin.get("allowed_platforms") or []
        return (not plats) or (plat in plats)

    @router.get("/org/departments")
    async def org_departments(request: Request, platform: Optional[str] = None,
                              parent_id: Optional[str] = None):
        """下钻子部门列表。parent_id 为空 → 返回根部门（密信走 IMT_ORG_ROOT_DEPT_ID）。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        _admin = _admin_profile(state, sess)
        plat = _org_platform(platform)
        if plat not in ("zdxlz", "wecom"):
            return error_response(400, "VALIDATION_FAILED", "platform 只能是 zdxlz 或 wecom")
        if not _org_allowed_platform(_admin, plat):
            return error_response(403, "FORBIDDEN", f"当前账号未授权 {plat} 平台")
        parent = str(parent_id or "").strip()

        if plat == "wecom":
            wecom_c = getattr(state, "wecom_contacts", None)
            if wecom_c is None or not wecom_c.org_available():
                return {"ok": True, "platform": plat, "configured": False, "items": [],
                        "message": "企微组织架构需要自建应用凭证（corpid+secret，通讯录权限）；当前未配置"}
            return {"ok": True, "platform": plat, "configured": True, "items": wecom_c.org_departments(parent)}

        zdxlz_c = getattr(state, "contacts", None)
        if zdxlz_c is None:
            return {"ok": True, "platform": plat, "configured": False, "items": [],
                    "message": "密信通讯录客户端未装配（检查通道凭证）"}
        if not parent:
            root_id = os.environ.get("IMT_ORG_ROOT_DEPT_ID", "").strip()
            if not root_id:
                return {"ok": True, "platform": plat, "configured": True, "items": [],
                        "message": "未配置根部门：请在 .env 增加 IMT_ORG_ROOT_DEPT_ID"
                                   "（可从任意部门的 dept/parents 链末尾取根 id）"}
            root = zdxlz_c.get_department(root_id)
            if not root:
                return {"ok": True, "platform": plat, "configured": True, "items": [],
                        "message": "根部门查询失败，请核对 IMT_ORG_ROOT_DEPT_ID"}
            return {"ok": True, "platform": plat, "configured": True,
                    "items": [{"dept_id": root["dept_id"], "name": root["name"],
                               "has_children": True, "user_count": root["user_count"]}]}
        from ..channels.zdxlz_contacts import DirectoryPaginationError
        try:
            children = zdxlz_c.department_children(parent)
        except DirectoryPaginationError as exc:
            return error_response(502, "DIRECTORY_INCOMPLETE", str(exc))
        # has_children：子部门 ≤30 个时并行探一层；超过则返回 None（前端下钻时判定）
        def _has_children(did: str) -> Optional[bool]:
            try:
                return bool(zdxlz_c.department_children(did))
            except Exception:  # noqa: BLE001
                return None
        has_map: Dict[str, Optional[bool]] = {}
        if children and len(children) <= 30:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                for d, flag in zip(children, pool.map(_has_children, [c["dept_id"] for c in children])):
                    has_map[d["dept_id"]] = flag
        items = [{"dept_id": c["dept_id"], "name": c["name"],
                  "has_children": has_map.get(c["dept_id"]),
                  "user_count": c["user_count"]} for c in children]
        return {"ok": True, "platform": plat, "configured": True, "items": items}

    @router.get("/org/department-users")
    async def org_department_users(request: Request, platform: Optional[str] = None,
                                   dept_id: Optional[str] = None,
                                   role_id: Optional[str] = None,
                                   dept_name: Optional[str] = None):
        """部门直属成员明细（含 already_in_role 判定；手机号给全量供导入，前端展示脱敏）。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        _admin = _admin_profile(state, sess)
        plat = _org_platform(platform)
        if plat not in ("zdxlz", "wecom"):
            return error_response(400, "VALIDATION_FAILED", "platform 只能是 zdxlz 或 wecom")
        if not _org_allowed_platform(_admin, plat):
            return error_response(403, "FORBIDDEN", f"当前账号未授权 {plat} 平台")
        dept = str(dept_id or "").strip()
        if not dept:
            return error_response(400, "VALIDATION_FAILED", "dept_id 必填")
        if role_id:
            role = state.get_role(role_id)
            if not role:
                return error_response(404, "NOT_FOUND", "角色不存在")
            if not _is_super_admin(_admin) and role["owner_id"] != int(_admin.get("id") or 0):
                return error_response(403, "FORBIDDEN_OWNER", "该角色分组不属于当前管理员")
            if role["platform"] != plat:
                return error_response(400, "VALIDATION_FAILED", "角色不属于所选办公软件")
        role_phones = state.role_member_phones(role_id) if role_id else set()
        label = str(dept_name or "").strip()

        if plat == "wecom":
            wecom_c = getattr(state, "wecom_contacts", None)
            if wecom_c is None or not wecom_c.org_available():
                return {"ok": True, "platform": plat, "configured": False, "items": [],
                        "message": "企微组织架构需要自建应用凭证（corpid+secret，通讯录权限）；当前未配置"}
            raw = wecom_c.org_department_users(dept)
            dept_path = wecom_c.dept_path(dept)
            items = [{"name": u.get("name"), "title": u.get("title"),
                      "phone": u.get("phone"), "masked_phone": _mask_phone_value(u.get("phone")),
                      "external_id": u.get("external_id"), "department": label,
                      "dept_path": dept_path,
                      "already_in_role": str(u.get("phone") or "").strip() in role_phones}
                     for u in raw]
            return {"ok": True, "platform": plat, "configured": True, "items": items, "total": len(items)}

        zdxlz_c = getattr(state, "contacts", None)
        if zdxlz_c is None:
            return {"ok": True, "platform": plat, "configured": False, "items": [],
                    "message": "密信通讯录客户端未装配（检查通道凭证）"}
        from ..channels.zdxlz_contacts import DirectoryPaginationError
        try:
            raw = zdxlz_c.dept_users_all(dept)
        except DirectoryPaginationError as exc:
            return error_response(502, "DIRECTORY_INCOMPLETE", str(exc))
        # 2026-11-11 部门口径：dept_path = 官方完整组织路径（dept/get.full_name，段分隔统一 "/"）；
        # 末级部门（department）用于展示，全路径用于层级统计归集（「云中台」要把直属+下级都卷进来）
        dept_info = zdxlz_c.get_department(dept) or {}
        dept_path = str(dept_info.get("full_name") or "").replace("|", "/").strip()
        items = [{"name": u.get("name"), "title": u.get("title"),
                  "phone": u.get("phone"), "masked_phone": _mask_phone_value(u.get("phone")),
                  "external_id": u.get("union_id"), "department": label,
                  "dept_path": dept_path,
                  "already_in_role": str(u.get("phone") or "").strip() in role_phones}
                 for u in raw]
        items.sort(key=lambda x: (str(x.get("name") or ""), str(x.get("phone") or ""), str(x.get("external_id") or "")))
        return {"ok": True, "platform": plat, "configured": True, "items": items, "total": len(items)}

    @router.post("/roles/{role_id}/import-from-org")
    async def import_from_org(role_id: str, request: Request):
        """方式 A（勾选人员）/ 方式 B（整部门打包）→ 成员入册 + 同步激活绑定（单事务）。"""
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        _admin = _admin_profile(state, sess)
        role = state.get_role(role_id)
        if not role:
            return error_response(404, "NOT_FOUND", "角色不存在")
        plat = str(role.get("platform") or "zdxlz").strip().lower()
        if not _org_allowed_platform(_admin, plat):
            return error_response(403, "FORBIDDEN", f"当前账号未授权 {plat} 平台")

        dept_id = str(body.get("dept_id") or "").strip()
        dept_name = str(body.get("dept_name") or "").strip()
        users: List[Dict[str, Any]] = []
        if dept_id:
            # 方式 B：整部门打包 —— 网络取人在事务外完成，写库在 state 单事务内
            dept_path = ""
            if plat == "wecom":
                wecom_c = getattr(state, "wecom_contacts", None)
                if wecom_c is None or not wecom_c.org_available():
                    return error_response(400, "NOT_CONFIGURED",
                                          "企微组织架构需要自建应用凭证（corpid+secret）；当前未配置")
                raw = wecom_c.org_department_users(dept_id)
                dept_path = wecom_c.dept_path(dept_id)
            else:
                zdxlz_c = getattr(state, "contacts", None)
                if zdxlz_c is None:
                    return error_response(400, "NOT_CONFIGURED", "密信通讯录客户端未装配")
                from ..channels.zdxlz_contacts import DirectoryPaginationError
                try:
                    raw = zdxlz_c.dept_users_all(dept_id)
                except DirectoryPaginationError as exc:
                    return error_response(502, "DIRECTORY_INCOMPLETE", str(exc))
                dept_path = str((zdxlz_c.get_department(dept_id) or {}).get("full_name") or "").replace("|", "/")
            for u in raw:
                users.append({"name": u.get("name"), "phone": u.get("phone"),
                              "external_id": u.get("external_id") if "external_id" in (u or {}) else u.get("union_id"),
                              "department": (dept_path.rsplit("/", 1)[-1] if require_directory else dept_name or plat),
                              "dept_path": dept_path})
        else:
            selected = body.get("selected_users")
            if not isinstance(selected, list) or not selected:
                return error_response(400, "VALIDATION_FAILED", "请选择成员或指定部门")
            if len(selected) > 5000:
                return error_response(400, "VALIDATION_FAILED", "单次最多导入 5000 人（超出请分批）")
            users = selected  # type: ignore[assignment]
            if not isinstance(users, list) or not all(isinstance(u, dict) for u in users):
                return error_response(400, "VALIDATION_FAILED", "selected_users 必须是对象数组")
            if require_directory:
                existing = state.role_member_phones(role_id)
                pending = [{"phone": u.get("phone"), "name": u.get("name")} for u in users
                           if str(u.get("phone") or "").strip() not in existing]
                try:
                    imported = await asyncio.to_thread(
                        state.import_role_members, role_id, pending, dry_run=False,
                        actor=sess["username"], owner_id=int(_admin["id"]), require_directory=True,
                    )
                except BizError as exc:
                    return biz_error_response(exc)
                return {
                    "ok": True, "added": imported["will_add"], "skipped": len(users) - len(pending),
                    "activated": imported["auto_activation"]["activated"], "invalid": imported["invalid"],
                }

        try:
            res = state.import_members_from_org(
                role_id=role_id,
                users=users,  # type: ignore[arg-type]
                actor=sess["username"],
                owner_id=int(_admin.get("id") or 0),
            )
        except BizError as exc:
            return biz_error_response(exc)
        return {"ok": True, **res}

    # ==================================================================
    # §9.4 任务实例、审核与附件查看接口
    # ==================================================================
    @router.get("/instances/export")
    def export_instances_csv(
        request: Request,
        template_id: Optional[str] = None,
        template_name: Optional[str] = None,
        period_key: Optional[str] = None,
        date: Optional[str] = None,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        role_id: Optional[str] = None,
        phone: Optional[str] = None,
        q: Optional[str] = None,
        platform: Optional[str] = None,
        owner_id: Optional[str] = None,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        _admin = _admin_profile(state, sess)
        res = _query_instances(
            state,
            template_id=template_id,
            template_name=template_name,
            period_key=date or period_key,
            status=status,
            kind=kind,
            role_id=role_id,
            phone=phone,
            q=q,
            platform=platform,
            owner_id=_owner_filter(_admin, owner_id),
            page=None,
        )
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow([
            "实例ID", "模板ID", "任务名称", "周期", "姓名", "部门", "手机号",
            "状态", "是否补交", "截止时间", "提交时间", "审核人", "驳回原因", "最新提交内容/附件",
        ])
        for item in res["items"]:
            sub = item.get("latest_submission") or {}
            sub_summary = ""
            if sub.get("fields_json"):
                sub_summary = str(sub["fields_json"])
            elif sub.get("file_name"):
                sub_summary = str(sub["file_name"])
            writer.writerow(_csv_row([
                item["id"],
                item["template_id"],
                item.get("template_name") or "",
                item["period_key"],
                item["name_snap"],
                item.get("dept_snap") or "",
                item["phone"],
                item["status"],
                "是" if item.get("late_submit") else "否",
                item["deadline_at"],
                item.get("submitted_at") or "",
                item.get("reviewer") or "",
                item.get("reject_reason") or "",
                sub_summary,
            ]))

        state.write_audit(
            username=sess["username"],
            action="instance.export_csv",
            target_type="task_instance",
            target_id=template_id or "all",
            detail={"period_key": date or period_key, "status": status, "count": res["total"]},
        )
        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="instances_export.csv"'},
        )

    @router.get("/instances")
    async def list_instances(
        request: Request,
        template_id: Optional[str] = None,
        template_name: Optional[str] = None,
        period_key: Optional[str] = None,
        date: Optional[str] = None,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        role_id: Optional[str] = None,
        phone: Optional[str] = None,
        q: Optional[str] = None,
        platform: Optional[str] = None,
        page: int = 1,
        size: int = 20,
        owner_id: Optional[str] = None,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        _admin = _admin_profile(state, sess)
        res = _query_instances(
            state,
            template_id=template_id,
            template_name=template_name,
            period_key=date or period_key,
            status=status,
            kind=kind,
            role_id=role_id,
            phone=phone,
            q=q,
            platform=platform,
            owner_id=_owner_filter(_admin, owner_id),
            page=page,
            size=size,
        )
        return {"ok": True, "total": res["total"], "page": page, "size": size, "items": res["items"]}

    @router.get("/instances/pending-reviews")
    async def pending_reviews(request: Request, days: int = 7, platform: Optional[str] = None,
                              owner_id: Optional[str] = None, page: int = 1, size: int = 100,
                              all_dates: bool = False, q: str = ""):
        """跨日期的「待我处理」聚合：用户提交待审。

        为什么需要单开一个接口：实例列表的 period_key 是**单日精确匹配**，
        这里按「提交时刻」跨日聚合，不看任务日期；只读，不改任何状态。
        2026-11-12 任务E3：原「补交申请待审」聚合段随申请补交链路一并下线（resubmit 字段不再下发）。
        """
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        admin = _admin_profile(state, sess)
        if not platform and not _is_super_admin(admin) and len(admin.get("allowed_platforms") or []) == 1:
            platform = admin["allowed_platforms"][0]
        if not _platform_allowed(admin, platform):
            return error_response(403, "PLATFORM_NOT_ALLOWED", "当前账号未被授权该办公软件平台")
        d = max(1, min(days or 7, 90))
        page, size = _clamp_page_size(page, size)
        start_s = None if all_dates else format_dt(
            (state.now() - timedelta(days=d - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        )
        filters = ["t.enabled = 1", "t.deleted = 0", "t.need_review = 1", "i.status = 'submitted'"]
        params: List[Any] = []
        if start_s:
            filters.append("COALESCE(i.submitted_at, i.created_at) >= ?")
            params.append(start_s)
        if (platform or "").strip():
            filters.append(f"EXISTS (SELECT 1 FROM role r WHERE r.platform = ? AND {TEMPLATE_ROLE_MATCH_SQL})")
            params.append(platform.strip().lower())
        scope = _owner_filter(admin, owner_id)
        if scope is not None:
            filters.append("i.owner_id = ?")
            params.append(scope)
        if q.strip():
            filters.append("(LOCATE(?, i.name_snap) > 0 OR LOCATE(?, i.phone) > 0 OR LOCATE(?, t.name) > 0)")
            params.extend([q.strip()] * 3)
        base = (
            " FROM task_instance i JOIN task_template t ON t.template_id = i.template_id WHERE " + " AND ".join(filters)
        )
        with state.conn:
            total = state.conn.execute("SELECT COUNT(*) AS n" + base, tuple(params)).fetchone()["n"]
            sub_rows = state.conn.execute(
                "SELECT i.*, i.name_snap AS member_name_snap, t.name AS template_name, t.kind AS template_kind, t.need_review"
                + base + " ORDER BY COALESCE(i.submitted_at, i.created_at) DESC, i.id DESC LIMIT ? OFFSET ?",
                (*params, size, (page - 1) * size),
            ).fetchall()

        def _row(r):
            d0 = dict(r)
            d0["kind"] = d0.get("template_kind") or "form"
            d0["late_submit"] = bool(d0.get("late_submit", 0))
            d0["need_review"] = bool(d0.get("need_review", 0))
            return d0

        return {
            "ok": True,
            "days": None if all_dates else d,
            "since": start_s,
            "limit": size, "size": size, "page": page, "has_more": page * size < total,
            "truncated": {"submitted": page * size < total},
            "submitted": [_row(r) for r in sub_rows],
            "total": total,
        }

    @router.get("/instances/{instance_id}")
    async def get_instance_detail(instance_id: int, request: Request, submission_id: Optional[int] = None):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        inst = state.get_instance(instance_id)
        if not inst:
            return error_response(404, "NOT_FOUND", "任务实例不存在")
        # 2026-11-23 安全审计修补（纵深防御第二层）：详情按管理员归属隔离——
        # 分级管理员只能查看自己 owner_id 名下的实例；超管保持全局只读放行
        # （与列表/统计的全局视角一致）。第一层在 register_admin_guard 中间件的
        # _check_path_ownership（403 FORBIDDEN_OWNER），但其查询异常时会静默放行，
        # 端点内必须再拦一次，保证单独依赖本层时也不越权。
        _detail_admin = _admin_profile(state, sess)
        if (not _is_super_admin(_detail_admin)
                and int(inst.get("owner_id") or 0) != int(_detail_admin.get("id") or 0)):
            return error_response(403, "FORBIDDEN_OWNER", "该任务实例不属于当前管理员")
        tpl = state.get_template(inst["template_id"], include_deleted=True)
        # 2026-10-30 详情补齐模板侧字段：
        # · kind / role_id：列表早就用模板补了，详情漏了，前端只能退化成「业务角色」
        # · need_review：决定状态文案是「已完成」还是「审核通过」
        # · modules：决定详情里显示哪些上传区块（管理员没勾文件就不该出现文件栏）
        _tpl = tpl or {}
        _role_ids = _tpl.get("role_ids") or []
        inst["kind"] = _tpl.get("kind") or "form"
        inst["template_name"] = _tpl.get("name") or inst["template_id"]
        inst["period"] = _tpl.get("period")
        inst["is_adhoc"] = inst["period_key"].startswith("adhoc-")
        # 2026-11-20：「立即推送」模板实例的执行时间取真实送达时间（published_at），
        # 与列表列共用同一判断，避免详情里继续显示计划时刻或「—」。
        inst["is_manual"] = bool(_tpl.get("is_manual"))
        inst["need_review"] = bool(_tpl.get("need_review"))
        inst["role_id"] = _role_ids[0] if _role_ids else ""
        inst["role_ids"] = list(_role_ids)
        inst["modules"] = effective_h5_modules(_tpl)
        inst["attachment_limits"] = task_attachment_limits(_tpl)
        submissions = state.list_submissions_for_instance(instance_id)
        # 2026-11-20 切期改造：手动重推的「已完成闭口副本」实例本身没有提交行 →
        # 回查同归属周期（含全部重推批次）内的原提交做展示（详情/时间线共用）。
        submission_from_family = False
        if not submissions and str(inst.get("status") or "") in ("submitted", "approved"):
            family_sub = state.latest_family_submission(
                inst["template_id"], inst["phone"], inst["period_key"],
                exclude_instance_id=int(instance_id),
            )
            if family_sub:
                submissions = [family_sub]
                submission_from_family = True
        if inst["is_adhoc"]:
            if not submissions:
                return error_response(404, "NOT_FOUND", "任务实例不存在")
            inst["submitted_at"] = inst["submitted_at"] or submissions[-1]["created_at"]
        reminders = [row for row in state.list_reminder_logs(instance_id=instance_id) if row['kind'] != 'submit_ack']
        inst["late_submit"] = bool(inst.get("late_submit", 0))
        # 2026-10-29：详情页的执行时间也要取模板计划时刻（原来拿 submitted_at 兜底，
        # 没提交就显示「待到达执行时刻」），与列表列共用同一份数据。
        inst["template_remind_at"] = (tpl or {}).get("remind_at")
        inst["published_at"] = None if inst["is_adhoc"] else state.instance_published_at(instance_id)
        inst["template_notice_times"] = (tpl or {}).get("notice_times")
        inst["resubmit_deadline"] = (
            calc_resubmit_deadline(inst["deadline_at"], inst.get("reviewed_at"))
            if inst.get("status") == "rejected"
            else None
        )
        # 2026-11-23：详情徽章与列表徽章共用同一份细分口径（含管理员代交判定），
        # latest_submission 与列表行结构保持一致（source 供前端兜底推导）。
        latest_valid = next(
            (s for s in reversed(submissions) if str(s.get("status") or "") != "rejected"),
            None,
        )
        inst["latest_submission"] = (
            {"id": latest_valid.get("id"), "source": latest_valid.get("source"),
             "status": latest_valid.get("status"), "created_at": latest_valid.get("created_at")}
            if latest_valid else None
        )
        inst["refined_status"] = compute_refined_status(
            kind=inst["kind"],
            status=inst.get("status") or "",
            need_review=inst["need_review"],
            is_adhoc=bool(inst.get("is_adhoc")),
            published_at=inst.get("published_at"),
            receipt_mode=inst.get("receipt_mode"),
            receipt_at=inst.get("receipt_at"),
            latest_submission_source=(latest_valid or {}).get("source"),
        )
        notice_view = (
            _build_notice_view(state, inst, tpl)
            if inst["kind"] == "notice" else None
        )

        # 2026-10-28：详情页要能直接看到「字段 / 文字说明 / 图片 / 文件」，
        # 前端只需要一份归一化的 submission（含每个附件的文件名、类型、能否预览）。
        latest = submissions[-1] if submissions else None
        if submission_id is not None:
            latest = next((s for s in submissions if s["id"] == submission_id), None)
            if latest is None:
                return error_response(404, "NOT_FOUND", "上报记录不存在")
        submission_view = None
        if latest:
            try:
                form_values = json.loads(latest.get("fields_json") or "{}") or {}
            except Exception:
                form_values = {}
            refs = state.submission_refs(latest)
            attachments: List[Dict[str, Any]] = []
            fields_meta: List[Dict[str, Any]] = []
            for r in refs:
                up = state.get_upload_ref(r)
                if not up:
                    continue
                mime = str(up.get("mime") or "")
                attachments.append({
                    "ref": up["ref"],
                    "file_name": up.get("file_name") or up["ref"],
                    "mime": mime,
                    "size": int(up.get("size") or 0),
                    "is_image": mime.startswith("image/"),
                    "url": f"/api/admin/uploads/{up['ref']}",
                })
            # 字段标签用模板 schema 映射回中文名，前端不用再自己去查
            label_map = {}
            for f in (tpl.get("schema_json") or []) if tpl else []:
                if isinstance(f, dict) and f.get("key"):
                    label_map[str(f["key"])] = str(f.get("label") or f["key"])
            for k, v in (form_values or {}).items():
                fields_meta.append({"key": str(k), "label": label_map.get(str(k), str(k)), "value": "" if v is None else str(v)})
            submission_view = {
                "id": latest.get("id"),
                "instance_id": latest.get("instance_id"),
                "form_values": form_values,
                "fields": fields_meta,
                "note": latest.get("note") or "",
                "attachments": attachments,
                "attachment_ref": latest.get("file_ref"),
                "attachment_name": latest.get("file_name"),
                "submitted_at": latest.get("created_at"),
                "status": latest.get("status"),
                "source": latest.get("source"),
                "revision": state.submission_revision(latest),
            }

        return {
            "ok": True,
            "instance": inst,
            "template": summarize_template(tpl),
            "submissions": submissions,
            "submission_timeline": state.submission_timeline(instance_id, submissions),
            "submission": submission_view,
            "submission_from_family": submission_from_family,
            "reminders": reminders,
            # 2026-11-23：通知类真实下发内容与附件（快照优先，模板当前正文/附件兜底）
            "notice_view": notice_view,
        }

    # ── 2026-10-29 逾期补交审核（2026-11-12 任务E3 整体下线）──────────────
    # 原 /instances/{id}/resubmit/approve|reject 与 _push_resubmit_message 已删除：
    # 驳回重交由审核接口更新状态，提交人可从个人工作台重新打开任务。

    @router.post("/channel-config/test-send")
    async def channel_test_send(request: Request):
        """给指定成员发一条测试消息（text / image），用于联调取证。

        为什么必须有这个端点：机器人**同一时间只能有一条长连接**，
        想在外面写脚本验证发图，一连接就会把线上连接踢掉。
        所以验证只能在**进程内**做 —— 复用 scheduler 正在用的那个 notifier。
        """
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        kind = str(body.get("kind") or "text").strip().lower()
        text = str(body.get("text") or "这是一条测试消息").strip()
        userid = str(body.get("userid") or "").strip()
        phone = str(body.get("phone") or "").strip()
        ext_type = "user"

        if not userid and phone:
            target = state.get_delivery_target(phone)
            userid = str((target or {}).get("external_id") or "").strip()
            ext_type = str((target or {}).get("external_type") or "user").strip().lower() or "user"
        if not userid:
            with state.lock:
                row = state.conn.execute(
                    "SELECT external_id, external_type FROM delivery_target WHERE platform = ? AND usable = 1 "
                    "ORDER BY activated_at DESC LIMIT 1",
                    (state.platform,),
                ).fetchone()
            userid = str(row["external_id"] if row else "")
            ext_type = str((row["external_type"] if row else "") or "user").strip().lower() or "user"
        if not userid:
            return error_response(400, "NO_TARGET", "没有可用的投递绑定：请先在机器人里发送「姓名 手机号」完成激活")

        if _notifier is None or not hasattr(_notifier, "send_text"):
            return error_response(400, "NO_NOTIFIER", "当前没有可用的消息通道（notifier 未注入）")

        if kind == "image":
            if not hasattr(_notifier, "send_image"):
                return error_response(
                    400, "NO_IMAGE_SUPPORT",
                    f"当前通道（{state.platform}）不支持图片消息；只有企业微信智能机器人支持",
                )
            # 找一张现成的图：优先今天刚发的附图副本，其次看板图
            data_dir = Path(state.data_dir)
            candidates = []
            for sub in ("public_img", "dashboards"):
                d = data_dir / sub
                if d.is_dir():
                    candidates.extend(sorted(d.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True)[:5])
            candidates = [c for c in candidates if c.is_file()]
            if not candidates:
                return error_response(404, "NO_IMAGE", "data 目录下没有可用的 png（public_img / dashboards 都是空的）")
            img_path = candidates[0]
            res = _notifier.send_image(userid, str(img_path), "test_send_image")
            detail = f"图片消息已发送（{img_path.name}，{img_path.stat().st_size} 字节）" if res.ok else f"发送失败：{res.error}"
            return {"ok": bool(res.ok), "kind": "image", "to": userid, "file": img_path.name, "detail": detail}

        res = _notifier.send_text(userid, text, "test_send_text", receive_type=ext_type)
        return {
            "ok": bool(res.ok), "kind": "text", "to": userid, "receive_type": ext_type,
            "detail": "文本已发送" if res.ok else f"发送失败：{res.error}",
        }

    @router.put("/instances/{instance_id}/submission")
    @router.post("/instances/{instance_id}/mark-submitted")
    async def mark_instance_submitted(instance_id: int, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        admin = _admin_profile(state, sess)
        if admin.get("role_level") != "sub_admin":
            return error_response(403, "SUPER_ADMIN_READONLY", "仅归属分级管理员可以维护提交内容")
        owner_id = int(admin["id"])
        editing = request.method == "PUT"

        async def save(raw, uploads=()):
            try:
                data = json.loads(raw or "{}")
            except (ValueError, TypeError):
                raise BizError(400, "VALIDATION_FAILED", "提交内容必须为合法 JSON 对象")
            if not isinstance(data, dict):
                raise BizError(400, "VALIDATION_FAILED", "提交内容必须为合法 JSON 对象")
            fields, note = data.get("fields"), data.get("note")
            if fields is not None and not isinstance(fields, dict):
                raise BizError(400, "VALIDATION_FAILED", "报数字段必须为对象")
            if note is not None and not isinstance(note, str):
                raise BizError(400, "VALIDATION_FAILED", "文字说明必须为文本")
            cfg = getattr(request.app.state, "config", None)
            uploads_dir = cfg.uploads_dir if cfg else state.data_dir / "uploads"
            if editing:
                revision, retained = data.get("revision"), data.get("retained_refs")
                if not isinstance(revision, str) or (retained is not None and
                        (not isinstance(retained, list) or any(not isinstance(ref, str) for ref in retained))):
                    raise BizError(400, "VALIDATION_FAILED", "提交版本或保留附件格式不正确")
                return await asyncio.to_thread(state.edit_submission, instance_id, owner_id, sess["username"],
                                               uploads_dir=uploads_dir, revision=revision, fields=fields, note=note,
                                               retained_refs=retained, uploads=uploads)
            return await asyncio.to_thread(
                state.manual_mark_submitted, instance_id, owner_id, sess["username"],
                uploads_dir=uploads_dir,
                fields=fields, note=note, uploads=uploads,
            )

        try:
            target = state.submission_edit_target if editing else state.manual_submission_target
            _, template, *_ = target(instance_id, owner_id)
            if request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
                async with request.form(max_files=20, max_fields=1) as form:
                    uploads = []
                    for key, part in form.multi_items():
                        if key == "payload" and isinstance(part, str):
                            continue
                        if key != "attachments" or not isinstance(part, UploadFile):
                            raise BizError(400, "VALIDATION_FAILED", "附件表单格式不正确")
                        limits = task_upload_limits(template, part.filename or "")
                        upload = await asyncio.to_thread(prepare_task_upload, part.file, part.size or 0, limits)
                        uploads.append(upload)
                    return await save(form.get("payload"), tuple(uploads))
            return await save(await request.body())
        except BizError as exc:
            return biz_error_response(exc)

    @router.post("/instances/{instance_id}/review")
    async def review_instance(instance_id: int, request: Request):
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        body = await _read_json_body(request)
        action = str(body.get("action") or "").strip().lower()
        reason = str(body.get("reason") or body.get("reject_reason") or "").strip()

        try:
            updated = state.review_instance(
                instance_id=instance_id,
                action=action,
                reviewer=sess["username"],
                reason=reason,
            )
        except BizError as exc:
            return biz_error_response(exc)

        return {"ok": True, "instance": updated}

    @router.get("/uploads/{ref}")
    async def download_upload_file(ref: str, request: Request):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        up = state.get_upload_ref(ref)
        if not up:
            return error_response(404, "NOT_FOUND", "附件不存在")
        admin = _admin_profile(state, sess)
        if not _is_super_admin(admin):
            template_id = up.get("template_id")
            template = state.get_template(template_id, include_deleted=True) if template_id else None
            if not template or int(template["owner_id"]) != int(admin["id"]):
                return error_response(404, "NOT_FOUND", "附件不存在")
        cfg = getattr(request.app.state, "config", None)
        uploads_dir = cfg.uploads_dir if cfg is not None else state.data_dir / "uploads"
        try:
            root = uploads_dir.resolve()
            disk_path = (root / up["rel_path"]).resolve()
            if not disk_path.is_relative_to(root) or not disk_path.is_file():
                return error_response(404, "NOT_FOUND", "附件文件不存在")
        except (OSError, ValueError, RuntimeError):
            return error_response(404, "NOT_FOUND", "附件文件不存在")
        # 2026-10-28：能在线看的（图片 / PDF / 纯文本）走 inline，浏览器直接打开；
        # 其余（docx/xlsx/zip…）才按附件下载，避免「点开图片却是下载」。
        mime = str(up["mime"] or "application/octet-stream")
        force_download = str(request.query_params.get("dl") or "") in ("1", "true", "yes")
        inline = (mime.startswith("image/") or mime in ("application/pdf", "text/plain")) and not force_download
        disposition = "inline" if inline else "attachment"
        # ⚠️ 中文文件名不能直接塞进 header（latin-1 编码会 500），
        # 按 RFC 5987 用 filename*=UTF-8'' 转义，另给 ASCII fallback。
        raw_name = str(up["file_name"] or "file").replace("\r", "").replace("\n", "")
        ascii_name = raw_name.encode("ascii", "ignore").decode() or "file"
        ascii_name = ascii_name.replace('"', "").replace("\\", "")
        return FileResponse(
            path=str(disk_path),
            media_type=mime,
            headers={
                "Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(raw_name)}",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )

    # ==================================================================
    # §9.5 提醒日志与操作审计日志接口
    # ==================================================================
    @router.get("/reminder-logs")
    @router.get("/reminders")
    async def list_reminder_logs(
        request: Request,
        template_id: Optional[str] = None,
        instance_id: Optional[int] = None,
        phone: Optional[str] = None,
        kind: Optional[str] = None,
        result: Optional[str] = None,
        page: int = 1,
        size: int = 20,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        _admin = _admin_profile(state, sess)

        p, s = _clamp_page_size(page, size)
        offset = (p - 1) * s
        where: List[str] = []
        params: List[Any] = []
        if template_id and template_id.strip():
            where.append("r.template_id = ?")
            params.append(template_id.strip())
        if instance_id is not None:
            where.append("r.instance_id = ?")
            params.append(int(instance_id))
        if phone and phone.strip():
            where.append(r"r.phone LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(phone.strip())}%")
        if kind and kind.strip():
            where.append("r.kind = ?")
            params.append(kind.strip())
        if result and result.strip():
            where.append("r.result = ?")
            params.append(result.strip())
        # 2026-11-04 多管理员分级：提醒日志按模板归属过滤（子账号只看自己的）
        _own = _owner_filter(_admin, None)
        if _own is not None:
            where.append("EXISTS (SELECT 1 FROM task_template t2 WHERE t2.template_id = r.template_id AND t2.owner_id = ?)")
            params.append(int(_own))

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        with state.lock:
            total = int(
                state.conn.execute(
                    f"SELECT COUNT(1) AS cnt FROM reminder_log r {where_sql}",
                    tuple(params),
                ).fetchone()["cnt"]
                or 0
            )
            rows = state.conn.execute(
                f"SELECT r.*, t.name AS template_name FROM reminder_log r "
                f"LEFT JOIN task_template t ON t.template_id = r.template_id "
                f"{where_sql} ORDER BY r.id DESC LIMIT ? OFFSET ?",
                tuple(params + [s, offset]),
            ).fetchall()
            items = [dict(r) for r in rows]
        return {"ok": True, "total": total, "items": items}

    @router.get("/audit-logs")
    @router.get("/audits")
    async def list_audit_logs(
        request: Request,
        username: Optional[str] = None,
        action: Optional[str] = None,
        page: int = 1,
        size: int = 20,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        p, s = _clamp_page_size(page, size)
        offset = (p - 1) * s
        where: List[str] = []
        params: List[Any] = []
        # 2026-11-04 多管理员分级：分级管理员只看得到自己的操作记录；超管看全部
        _admin = _admin_profile(state, sess)
        if not _is_super_admin(_admin):
            where.append("username = ?")
            params.append(str(sess.get("username") or ""))
        if username and username.strip():
            where.append(r"username LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(username.strip())}%")
        if action and action.strip():
            where.append(r"action LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(action.strip())}%")

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        with state.lock:
            total = int(
                state.conn.execute(
                    f"SELECT COUNT(1) AS cnt FROM admin_audit {where_sql}",
                    tuple(params),
                ).fetchone()["cnt"]
                or 0
            )
            rows = state.conn.execute(
                f"SELECT * FROM admin_audit {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
                tuple(params + [s, offset]),
            ).fetchall()
            items: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                if d.get("detail"):
                    try:
                        d["detail_json"] = json.loads(d["detail"])
                    except Exception:
                        d["detail_json"] = None
                items.append(d)
        return {"ok": True, "total": total, "items": items}

    # ==================================================================
    # §9.6 统计概览接口
    # ==================================================================
    @router.get("/stats")
    async def get_stats(
        request: Request,
        template_id: Optional[str] = None,
        template_name: Optional[str] = None,
        period_key: Optional[str] = None,
        date: Optional[str] = None,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        role_id: Optional[str] = None,
        phone: Optional[str] = None,
        q: Optional[str] = None,
        platform: Optional[str] = None,
        owner_id: Optional[str] = None,
    ):
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        _admin = _admin_profile(state, sess)
        # 2026-10-28：统计卡片与列表共用同一套筛选，避免「筛了列表但卡片数字不变」
        from_sql, where_sql, params = _instance_filter_sql(
            state,
            template_id=template_id,
            template_name=template_name,
            period_key=date or period_key,
            status=status,
            kind=kind,
            role_id=role_id,
            phone=phone,
            q=q,
            platform=platform,
            owner_id=_owner_filter(_admin, owner_id),
        )
        counts = {
            "total": 0,
            "pending": 0,
            "submitted": 0,
            "approved": 0,
            "rejected": 0,
            "overdue": 0,
            "expired": 0,
            "late_submit": 0,
            # 2026-10-28 方案A：通知类实例发送成功后的终态（计入 total，单独计数）
            "sent": 0,
        }
        with state.lock:
            rows = state.conn.execute(
                f"SELECT {_INSTANCE_STATUS_SQL} AS status, COUNT(1) AS cnt, "
                f"SUM(CASE WHEN i.late_submit = 1 THEN 1 ELSE 0 END) AS late_cnt "
                f"{from_sql} {where_sql} GROUP BY {_INSTANCE_STATUS_SQL}",
                tuple(params),
            ).fetchall()
            for r in rows:
                st = str(r["status"])
                cnt = int(r["cnt"] or 0)
                counts["total"] += cnt
                counts["late_submit"] += int(r["late_cnt"] or 0)
                if st in counts:
                    counts[st] = cnt
            # 2026-11-23：细分状态计数（通知 6 项 / 上传 9 项），KPI 卡片与
            # 下拉筛选的数字与列表行数完全同源（同一份 _REFINED_STATUS_SQL）。
            refined_counts = {
                key: 0 for key in _REFINED_CASE_ORDER
            }
            refined_rows = state.conn.execute(
                f"SELECT {refined_status_case_sql()} AS refined, COUNT(1) AS cnt "
                f"{from_sql} {where_sql} GROUP BY refined",
                tuple(params),
            ).fetchall()
            for r in refined_rows:
                refined_counts[str(r["refined"])] = int(r["cnt"] or 0)

        return {"ok": True, "stats": {**counts, "refined": refined_counts}}

    # ==================================================================
    # 任务数据统计面板：超管全局只读，分级管理员仅查看自己名下的统计。
    # ==================================================================
    def _stats_panel_owner(sess: Dict[str, Any], template_id: str) -> int:
        admin = _admin_profile(state, sess)
        if not _is_super_admin(admin):
            return int(admin["id"])
        tpl = state.get_template(template_id)
        if not tpl:
            raise BizError(404, "NOT_FOUND", "任务模板不存在")
        return int(tpl["owner_id"])

    @router.get("/stats-panel/tasks")
    async def stats_panel_tasks(request: Request, platform: Optional[str] = None,
                                owner_id: Optional[int] = None, variable_only: bool = False):
        """单任务选择器沿用模板的属主与平台范围。"""
        from ..notice_media import notice_receipt_config

        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        try:
            admin = _admin_profile(state, sess)
            res = state.list_templates(
                size=None,
                platform=platform, owner_id=_owner_filter(admin, owner_id), variable_only=variable_only,
            )
            items = []
            for t in res["items"]:
                is_receipt = bool(notice_receipt_config(t)[0])
                if not state.stats_panel_supports_template(t):
                    continue
                stats_period = state.stats_panel_period(t)
                items.append({
                    "template_id": t["template_id"], "name": t["name"],
                    "kind": t.get("kind"), "period": t.get("period"),
                    "is_receipt": is_receipt,
                    "statistics_period": stats_period,
                    "current_period_key": "once" if t.get("is_manual") else period_key(stats_period, state.now()),
                    "is_manual": bool(t.get("is_manual")),
                    "is_adhoc": bool(t.get("is_adhoc")),
                    "remind_at": t.get("remind_at"),
                    "anchor_weekday": t.get("anchor_weekday"),
                    "anchor_dom": t.get("anchor_dom"),
                    "exec_weekdays": t.get("exec_weekdays"),
                    "exec_dom_days": t.get("exec_dom_days"),
                    "has_deadline": bool(t.get("has_deadline")),
                    "deadline_type": t.get("deadline_type"),
                    "deadline_time": t.get("deadline_time"),
                    "need_review": bool(t.get("need_review")),
                })
            return {"ok": True, "items": items}
        except BizError as exc:
            return biz_error_response(exc)

    @router.get("/stats-panel/overview")
    async def stats_panel_overview(
        request: Request,
        template_id: str,
        period_key: str = "",
        dept_path: str = "",
    ):
        """面板总览：模板元信息 + 任务专属动态部门树 + KPI（模式A/B 自适应）。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        try:
            data = state.stats_panel_overview(
                template_id, period_key, _stats_panel_owner(sess, template_id),
                dept_path=(dept_path or "").strip(),
            )
            return data
        except BizError as exc:
            return biz_error_response(exc)

    @router.get("/stats-panel/instances")
    async def stats_panel_instances(
        request: Request,
        template_id: str,
        period_key: str = "",
        dept_path: str = "",
        status_group: str = "all",
        q: str = "",
        page: int = 1,
        size: int = 50,
    ):
        """模式A 员工明细：DB 层分页/状态组筛选/姓名手机号搜索/部门子树过滤。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        try:
            return state.stats_panel_instances(
                template_id, period_key, _stats_panel_owner(sess, template_id),
                dept_path=(dept_path or "").strip(),
                status_group=(status_group or "all").strip().lower(),
                q=(q or "").strip(), page=page, size=size,
            )
        except BizError as exc:
            return biz_error_response(exc)

    @router.get("/stats-panel/submissions-day")
    async def stats_panel_submissions_day(
        request: Request,
        template_id: str,
        date: str = "",
        dept_path: str = "",
        q: str = "",
        page: int = 1,
        size: int = 50,
    ):
        """模式B 当天上报流水：每条提交一行（支持部门树过滤 + 搜索 + 分页）。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        try:
            return state.stats_panel_submissions_day(
                template_id, date, _stats_panel_owner(sess, template_id),
                dept_path=(dept_path or "").strip(),
                q=(q or "").strip(), page=page, size=size,
            )
        except BizError as exc:
            return biz_error_response(exc)

    @router.get("/stats-panel/export")
    async def stats_panel_export(
        request: Request,
        template_id: str,
        period_key: str = "",
        dept_path: str = "",
    ):
        """导出当前任务、周期及部门范围的完整提交明细。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        try:
            bundle = await asyncio.to_thread(
                state.stats_panel_export_rows,
                template_id, period_key, _stats_panel_owner(sess, template_id), dept_path=dept_path,
            )
        except BizError as exc:
            return biz_error_response(exc)

        cfg = getattr(request.app.state, "config", None)
        uploads_dir = cfg.uploads_dir if cfg else state.data_dir / "uploads"
        payload = await asyncio.to_thread(build_stats_xlsx, bundle, uploads_dir)
        fname = export_filename(dept_path, bundle["template"]["name"], state.now())
        return Response(
            content=payload,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f"attachment; filename=\"stats.xlsx\"; filename*=UTF-8''{quote(fname, safe='')}",
                "Cache-Control": "no-store",
            },
        )

    @router.get("/stats-panel/batches")
    async def stats_panel_batches(request: Request, template_id: str):
        """2026-11-19 需求一：该模板的全部推送批次（period_key 维度聚合）。

        属主与任务类型校验沿用统计面板其它端点。
        """
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None
        try:
            state.stats_panel_guard_template(template_id, _stats_panel_owner(sess, template_id))
            return {"ok": True, "items": state.list_push_batches(template_id)}
        except BizError as exc:
            return biz_error_response(exc)


    # ==================================================================
    # 2026-10-30 通道配置向导（首次安装填表即用，⛔ 不写 .env）
    # ==================================================================
    def _channel_store():
        """按当前 state 拼一个配置读写门面；data_dir 取数据库同级的父目录。"""
        data_dir = Path(state.data_dir)
        return ChannelConfigStore(state.conn, state.lock, data_dir)

    def _env_fallback(cfg: Any, channel: str) -> Dict[str, str]:
        """库里没配时，把 env 里的现状当作「已配置」返回（掩码可见，证明当前在跑）。

        cfg 取 request.app.state.config；单测里单独组 router 时可能没有，直接当空处理。
        """
        if cfg is None:
            return {}
        out: Dict[str, str] = {}
        for src, dst in field_map(channel).items():
            val = str(getattr(cfg, dst, "") or "").strip()
            if val:
                out[src] = val
        return out

    @router.get("/channel-config")
    async def get_channel_config(request: Request):
        """返回每个通道的配置状态 + 掩码 + 回调地址（⛔ 永不回完整凭证）。"""
        sess, err = require_session(request, state, check_csrf=False)
        if err is not None:
            return err
        assert sess is not None

        cc = _channel_store()
        cfg_now = getattr(request.app.state, "config", None)
        db_all = cc.read_all()
        active = cc.read_active_channel() or (os.environ.get("IMT_CHANNEL", "").strip().lower() or "zdxlz")
        enabled = cc.read_enabled_channels()
        if enabled is None:
            enabled = [active] if active in CHANNEL_SCHEMA else ["zdxlz"]
        source_kind, source_desc = key_source()

        channels = []
        any_configured = False
        for name, meta in CHANNEL_SCHEMA.items():
            if meta.get("hidden"):
                continue  # 2026-11-02 用户口径：自建应用通道已停用，不在后台展示
            db_payload = db_all.get(name) or {}
            env_payload = _env_fallback(cfg_now, name)
            if db_payload:
                effective, source = db_payload, "db"
            elif env_payload:
                effective, source = env_payload, "env"
            else:
                effective, source = {}, "none"
            configured = channel_configured(name, effective)
            any_configured = any_configured or configured
            channels.append({
                "channel": name,
                "label": meta["label"],
                "configured": configured,
                "source": source,
                "masked": masked_view(name, effective),
                "fields": meta["fields"],
                "callback_url": build_callback_url(public_base_url, name),
                "callback_path": meta["callback_path"],
                "is_active": name == active,
                "enabled": name in enabled,
            })

        return {
            "ok": True,
            "channels": channels,
            "active_channel": active,
            "enabled_channels": enabled,
            "any_configured": any_configured,
            "public_base_url": public_base_url,
            "enc_key_source": source_kind,
            "enc_key_desc": source_desc,
        }

    @router.post("/channel-config")
    async def save_channel_config(request: Request):
        """保存凭证：校验必填 → AES-GCM 加密入库 → 回掩码。生效需重启服务。"""
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return error_response(400, "VALIDATION_FAILED", "请求体不是合法 JSON")
        if not isinstance(body, dict):
            return error_response(400, "VALIDATION_FAILED", "请求体格式错误")

        channel = str(body.get("channel") or "").strip().lower()
        payload = body.get("payload")
        if channel not in CHANNEL_SCHEMA:
            return error_response(400, "VALIDATION_FAILED", "请选择要配置的通道")
        if not isinstance(payload, dict):
            return error_response(400, "VALIDATION_FAILED", "payload 必须是对象")

        cc = _channel_store()
        try:
            merged = cc.save(channel, payload, now_str=state.now_str())
        except ValueError as exc:
            return error_response(400, "VALIDATION_FAILED", str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("保存通道配置失败")
            return error_response(500, "SAVE_FAILED", f"保存失败：{exc}")

        want_active = bool(body.get("set_active"))
        if want_active:
            try:
                cc.save_active_channel(channel, now_str=state.now_str())
                # 兼容旧前端：勾选启用 = 加入多通道启用列表（不再覆盖其他通道）
                current_enabled = cc.read_enabled_channels() or []
                if channel not in current_enabled:
                    cc.save_enabled_channels(current_enabled + [channel], now_str=state.now_str())
            except Exception:  # noqa: BLE001
                logger.exception("记录启用通道失败")

        logger.info(
            "通道配置已更新：channel=%s actor=%s set_active=%s",
            channel, sess.get("username"), want_active,
        )
        try:
            # 审计只记字段名，⛔ 不记任何凭证值
            state.write_audit(
                str(sess.get("username") or "admin"),
                "channel_config_save",
                "channel",
                channel,
                {"fields": sorted(merged.keys()), "set_active": want_active},
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响保存
            logger.warning("写审计日志失败（通道配置）")

        return {
            "ok": True,
            "channel": channel,
            "masked": masked_view(channel, merged),
            "is_active": want_active,
            "restart_required": True,
            "message": "重启服务后生效：systemctl restart imtask",
        }

    @router.post("/channel-config/enabled")
    async def set_enabled_channels(request: Request):
        """多通道启用开关（可多选）。与凭证保存分离：切开关不必重填凭证。"""
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None
        try:
            body = await _read_json_body(request)
        except Exception:  # noqa: BLE001
            return error_response(400, "VALIDATION_FAILED", "请求体不是合法 JSON")
        raw = body.get("channels")
        if not isinstance(raw, list):
            return error_response(400, "VALIDATION_FAILED", "channels 必须是数组")
        cc = _channel_store()
        try:
            saved = cc.save_enabled_channels(raw, now_str=state.now_str())
            if saved:
                active = cc.read_active_channel()
                if active not in saved:
                    cc.save_active_channel(saved[0], now_str=state.now_str())
        except Exception as exc:  # noqa: BLE001
            logger.exception("保存多通道启用列表失败")
            return error_response(500, "SAVE_FAILED", f"保存失败：{exc}")
        try:
            state.write_audit(
                str(sess.get("username") or "admin"), "channel_config_enabled",
                "channel", ",".join(saved) or "none", {"enabled_channels": saved},
            )
        except Exception:  # noqa: BLE001
            logger.warning("写审计日志失败（多通道启用）")
        return {
            "ok": True,
            "enabled_channels": saved,
            "restart_required": True,
            "message": "重启服务后生效：systemctl restart imtask",
        }

    @router.post("/channel-config/test")
    async def test_channel_config(request: Request):
        """用提交的临时凭证做连通性自检（⛔ 不入库），错误信息要人话。"""
        sess, err = require_session(request, state, check_csrf=True)
        if err is not None:
            return err
        assert sess is not None

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return error_response(400, "VALIDATION_FAILED", "请求体不是合法 JSON")
        if not isinstance(body, dict):
            return error_response(400, "VALIDATION_FAILED", "请求体格式错误")

        channel = str(body.get("channel") or "").strip().lower()
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        if channel not in CHANNEL_SCHEMA:
            return error_response(400, "VALIDATION_FAILED", "请选择要测试的通道（zdxlz / wecom）")

        # 允许「只测改动过的字段」：没填的项用库里已有值补全（与保存的合并语义一致）
        cfg_now = getattr(request.app.state, "config", None)
        existing = _channel_store().read(channel) or _env_fallback(cfg_now, channel)
        probe = {**existing, **normalize_payload(channel, payload)}
        verr = validate_payload(channel, probe)
        if verr:
            return {"ok": False, "detail": verr, "channel": channel}

        probe_notifier = _notifiers.get("wecom") if channel in ("wecom", "wecom_aibot") else _notifier
        ok, detail = _probe_channel(channel, probe, notifier=probe_notifier)
        return {"ok": ok, "detail": detail, "channel": channel}

    return router
