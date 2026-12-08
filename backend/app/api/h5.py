# -*- coding: utf-8 -*-
"""H5 任务提交与身份绑定接口（严格对齐规格书 §3.2、§3.7、§8、§9.8、R28~R40）。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple

try:
    from fastapi import APIRouter, Request
    from starlette.datastructures import UploadFile
    from starlette.exceptions import HTTPException as StarletteHTTPException
    from starlette.formparsers import MultiPartException
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
except ImportError:  # pragma: no cover
    APIRouter = Request = UploadFile = HTMLResponse = JSONResponse = None  # type: ignore[assignment,misc]
    FileResponse = None  # type: ignore[assignment]

from ..config import Config, get_branding, parse_dt
from ..h5log import H5_ACCESS_META
from ..scheduler import NotifierProtocol, format_deadline_display
from ..state import (
    BizError, H5_TOKEN_TTL_BY_PURPOSE, StateStore, TaskUpload, effective_instance_deadline,
    format_deadline_rule, effective_h5_modules, h5_link_expired_message, is_rejected_submission, submission_expired_message,
    task_attachment_limits, task_upload_max_mb,
)
from .request_limits import content_length_exceeds


# 2026-10-28：补齐日常拍照格式——jpeg（Windows/相机常见）与 webp（微信转发常见）
ALLOWED_EXTENSIONS = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "zip", "jpg", "jpeg", "png", "webp", "bmp", "gif"}
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "bmp", "gif"}
UPLOAD_READ_CHUNK_BYTES = 64 * 1024
UPLOAD_MULTIPART_OVERHEAD_BYTES = 64 * 1024
UPLOAD_BODY_TOO_LARGE = "上传请求体超出大小上限"
NOTICE_ATTACHMENT_EXPIRED_MESSAGE = "附件链接已过期或不存在。"

# 2026-10-29 P2-2：绑定接口按 IP 限流（内存计数，单进程生效；默认 5 次/分钟，设 0 关闭）
_BIND_RATE_LOCK = threading.Lock()
_BIND_RATE_MAX_KEYS = 2000
_BIND_RATE: Dict[str, List[float]] = {}


def _legacy_bind_disabled() -> Optional[JSONResponse]:
    if os.getenv("IMT_ENABLE_LEGACY_H5_BIND", "0").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    return JSONResponse(
        status_code=404,
        content={"ok": False, "code": "LEGACY_BIND_DISABLED", "message": "登记入口已关闭"},
        headers={"Cache-Control": "no-store"},
    )


def _bind_rate_per_min() -> int:
    raw = os.environ.get("IMT_BIND_RATE_PER_MIN", "").strip()
    if not raw:
        return 5
    try:
        return max(0, int(raw))
    except ValueError:
        return 5


def reset_bind_rate() -> None:
    """测试用：清空绑定接口的 IP 限流计数。"""
    with _BIND_RATE_LOCK:
        _BIND_RATE.clear()


def _bind_rate_limited(client_ip: str) -> bool:
    limit = _bind_rate_per_min()
    if limit <= 0:
        return False
    key = client_ip or "unknown"
    with _BIND_RATE_LOCK:
        now = time.monotonic()
        hits = [t for t in _BIND_RATE.get(key, []) if now - t < 60.0]
        if len(hits) >= limit:
            return True
        # 字典按最后一次受理时间排序，过期键集中在表头。
        while _BIND_RATE:
            oldest = next(iter(_BIND_RATE))
            if _BIND_RATE[oldest] and now - _BIND_RATE[oldest][-1] < 60.0:
                break
            del _BIND_RATE[oldest]
        hits.append(now)
        _BIND_RATE.pop(key, None)
        _BIND_RATE[key] = hits
        if len(_BIND_RATE) > _BIND_RATE_MAX_KEYS:
            del _BIND_RATE[next(iter(_BIND_RATE))]
    return False

ZIP_BASED_MIMES = {
    "zip": "application/zip",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
OLE2_BASED_MIMES = {
    "doc": "application/msword",
    "xls": "application/vnd.ms-excel",
    "ppt": "application/vnd.ms-powerpoint",
}
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPG_MAGIC = b"\xff\xd8\xff"
PDF_MAGIC = b"%PDF-"
PK_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
GIF_MAGICS = (b"GIF87a", b"GIF89a")
# BMP 无唯一魔数（只有 "BM" 前缀），用 DIB 头尺寸字段（偏移 14~18 的合法枚举值）兜底防纯文本误判
BMP_DIB_HEADER_SIZES = {12, 40, 52, 56, 64, 108, 124}
MIME_TO_IMAGE_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/bmp": "bmp",
}
# iPhone 原图 HEIC/HEIF（ISO-BMFF 容器）的 ftyp brand
HEIC_BRANDS = (b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1", b"hevc", b"hevx")


def sniff_image_mime(header_bytes: bytes) -> Optional[str]:
    """2026-11-16 体验修复：按**内容**嗅探任意合法图片格式（JPEG/PNG/WEBP/GIF/BMP）。

    背景：微信/密信转存图、截图工具导出图、手机兼容图常出现「.jpg 里装 PNG/WEBP」——
    旧的「扩展名↔魔数一一硬绑定」把大量真实图片误杀（用户报障：文件头魔数与扩展名不匹配）。
    现在：扩展名在图片白名单内 + 内容嗅探出任意合法图片魔数 → 放行，真实 MIME 以嗅探为准；
    ⛔ 非图片魔数（HTML/脚本/ZIP/EXE 伪装成 .jpg）一律 None → 上层拒绝。
    """
    if not header_bytes:
        return None
    if header_bytes.startswith(JPG_MAGIC):
        return "image/jpeg"
    if header_bytes.startswith(PNG_MAGIC):
        return "image/png"
    if header_bytes[:4] == b"RIFF" and header_bytes[8:12] == b"WEBP":
        return "image/webp"
    if header_bytes[:6] in GIF_MAGICS:
        return "image/gif"
    if (
        header_bytes[:2] == b"BM"
        and len(header_bytes) >= 18
        and int.from_bytes(header_bytes[14:18], "little") in BMP_DIB_HEADER_SIZES
    ):
        return "image/bmp"
    return None


def sniff_heic_like(header_bytes: bytes) -> bool:
    """识别 iPhone 原图 HEIC/HEIF（ISO-BMFF 容器，ftyp brand）——只用于给出友好提示，绝不放行。"""
    if len(header_bytes) >= 12 and header_bytes[4:8] == b"ftyp":
        return header_bytes[8:12] in HEIC_BRANDS
    return False


def sniff_magic_mime(ext: str, header_bytes: bytes) -> Optional[str]:
    """R35：通过文件头魔数嗅探真实 MIME，绝不信任客户端上传的 Content-Type。

    2026-11-16 体验修复：图片白名单（jpg/jpeg/png/webp/bmp/gif）改为**按内容判定**——
    内容为任意合法图片格式即放行（返回真实 MIME），非图片魔数一律拒绝。
    PDF / ZIP / Office 文档仍保持「扩展名↔魔数一一对应」的严格绑定。
    """
    e = (ext or "").lower().lstrip(".")
    if not header_bytes:
        return None
    if e in IMAGE_EXTENSIONS:
        return sniff_image_mime(header_bytes)
    if e == "pdf":
        return "application/pdf" if header_bytes.startswith(PDF_MAGIC) else None
    if e in ZIP_BASED_MIMES:
        return ZIP_BASED_MIMES[e] if header_bytes.startswith(PK_MAGICS) else None
    if e in OLE2_BASED_MIMES:
        return OLE2_BASED_MIMES[e] if header_bytes.startswith(OLE2_MAGIC) else None
    return None


def _extract_token_from_request(request: Request, body_token: Optional[str] = None) -> str:
    if body_token and str(body_token).strip():
        return str(body_token).strip()
    hdr = request.headers.get("X-H5-Token") or ""
    if hdr.strip():
        return hdr.strip()
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _check_submission_window(
    state: StateStore, inst: Dict[str, Any], tok: Optional[Dict[str, Any]] = None
) -> Tuple[bool, Optional[str]]:
    if inst["status"] == "approved":
        return False, "任务已审核通过，无需重复提交"
    # 2026-11-12 任务C：cancelled（成员移出分组后作废）——旧链接进来窗口即关，
    # H5 显示只读提示；提交侧 submit_h5_task 还有服务端硬拦截兜底。
    if inst["status"] == "cancelled":
        return False, "该任务已被取消（成员已移出分组），无需提交"
    # 令牌仍有效时，超过业务截止只关闭提交窗口。
    if state.is_instance_window_closed(inst):
        return False, submission_expired_message(inst)
    return True, None


def load_h5_html(filename: str, config: Optional[Config] = None, **fields: str) -> str:
    """以一次替换填充 HTML 文本和属性，页面脚本从 DOM 读取品牌。"""
    target = Path(__file__).resolve().parent.parent / "h5" / filename
    if not target.is_file():
        return f"<!DOCTYPE html><html><body><h1>{escape(filename)}</h1></body></html>"
    branding = get_branding(config)
    values = {"{{BOT_NAME}}": branding["bot_name"], "{{BRAND_NAME}}": branding["brand_name"], **fields}
    pattern = "|".join(re.escape(key) for key in values)
    return re.sub(pattern, lambda match: escape(values[match.group()]), target.read_text(encoding="utf-8"))


def process_h5_bind(
    *, state: StateStore, data: Any,
    notifier: Optional[NotifierProtocol] = None,
    notifiers: Optional[Dict[str, NotifierProtocol]] = None,
    contacts: Optional[Any] = None,
) -> Tuple[int, Dict[str, Any]]:
    """按请求平台绑定成员，结果在 H5 展示。通知器参数保留给现有调用方。"""
    if not isinstance(data, dict):
        return 400, {"code": "VALIDATION_FAILED", "message": "请求体必须为 JSON 对象"}
    phone = str(data.get("phone") or "").strip()
    external_id = str(data.get("external_id") or data.get("uid") or data.get("user_id") or data.get("userId") or "").strip()
    platform = str(data.get("platform") or "").strip().lower() or state.platform

    # 2026-11-03 新激活模型（用户/组长拍板）：后台先导入，用户才能激活。
    #   唯一路径：管理员把人员导入角色 → 用户发消息收链接 → 填表与后台名册比对：
    #   · 手机号+姓名都一致（部门不拦截）→ 绑定成功；
    #   · 手机号在名册但姓名不符 → 提示「信息与后台不一致」；
    #   · 手机号不在本平台名册 → 提示「管理员尚未在后台导入你的信息，请联系管理员」。
    #   ⛔ 不再有待归纳池流程。
    name = str(data.get("name") or "").strip()
    dept = str(data.get("dept") or "").strip()
    if not external_id:
        return 400, {"code": "VALIDATION_FAILED", "message": "链接缺少用户标识，请从机器人下发的链接进入"}
    if not name or len(name) > 20:
        return 400, {"code": "VALIDATION_FAILED", "message": "请填写姓名（1~20 个字）"}
    if not dept:
        return 400, {"code": "VALIDATION_FAILED", "message": "请选择部门"}

    # 防重复提交：已绑定的账号不允许「退出重进再提交覆盖」（同号回执、换号拒绝）
    bound = state.get_binding_by_external_id(external_id, platform=platform)
    if bound:
        bound_phone = str(bound.get("phone") or "")
        masked_bound = bound_phone[:3] + "****" + bound_phone[-4:] if len(bound_phone) == 11 else ""
        if bound_phone and bound_phone != phone:
            return 409, {"code": "DUPLICATE",
                        "message": f"该账号已绑定手机号 {masked_bound}，请勿重复登记；如需更换手机号请联系管理员"}
        return 200, {"ok": True, "path": "C", "bound": True, "already_same": True,
                    "phone": bound_phone, "masked_phone": masked_bound, "phone_masked": masked_bound,
                    "message": f"当前账号已关联手机号 {masked_bound}，无需重复登记。"}

    # 防冒绑：该手机号在本平台已被别的账号绑定时拒绝（与原护栏一致）
    existing = state.get_delivery_target(phone, platform=platform)
    owner = str((existing or {}).get("external_id") or "") if existing else ""
    if existing and owner and owner != external_id:
        return 409, {"code": "DUPLICATE", "message": "该手机号已被其他账号绑定，禁止覆盖；如非本人操作请联系管理员申诉"}
    if existing and owner == external_id:
        masked = phone[:3] + "****" + phone[-4:]
        return 200, {"ok": True, "path": "C", "bound": True, "already_same": True,
                    "phone": phone, "masked_phone": masked, "phone_masked": masked,
                    "message": f"当前账号已关联手机号 {masked}，无需重复登记。"}

    # 与后台名册比对：手机号必须在册，姓名必须一致（部门不拦截）
    if not state.phone_in_roster(phone, platform=platform):
        return 400, {"code": "NOT_IN_ROSTER",
                    "message": "管理员尚未在后台导入你的信息，请联系管理员"}
    matched = state.match_roster_member(phone, name, platform=platform)
    if matched is None:
        return 400, {"code": "ROSTER_MISMATCH",
                    "message": "你填写的信息与后台导入的信息不一致，请核对姓名与手机号后重新提交"}

    # 比对通过：完成绑定（H5 链接里的 uid 是 IM userId，先按旧口径写入）
    try:
        res = state.bind_member_with_guardrails(
            phone=phone, external_id=external_id, path="C", platform=platform
        )
    except BizError as exc:
        return exc.status_code, {"code": exc.code, "message": exc.message}

    # 2026-11-10 方案A：官方通讯录能按手机号查到 union_id 时，改写为 union_id 绑定
    # （此后推送不再要求该用户先跟机器人说过话）；查不到则保持 IM 绑定
    # （外部人员 / 通讯录降级时仍可用 —— 但依赖会话，行为同旧版）。
    if contacts is not None and platform == "zdxlz":
        try:
            user = contacts.search_by_phone(phone)
            union_id = str((user or {}).get("union_id") or "").strip()
            if union_id:
                state.upsert_delivery_target(phone, union_id, platform="zdxlz", external_type="union_id")
        except Exception:  # noqa: BLE001 - 改写失败不影响登记结果（上一行已按 IM 绑定成功）
            pass

    return 200, {
        "ok": True, "path": "C", "bound": True, "phone": res["phone"],
        "masked_phone": res["masked_phone"], "phone_masked": res["masked_phone"], "message": res["receipt"],
    }


def _resolve_token_and_instance(
    state: StateStore, raw_token: str, on_instance_resolved: Optional[Callable[[int], None]] = None,
    *, allow_history: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Tuple[int, Dict[str, Any]]]]:
    token_str = (raw_token or "").strip()
    if not token_str:
        return None, None, (401, {"code": "TOKEN_INVALID", "message": "缺少 H5 访问令牌"})
    tok = state.get_h5_token(token_str)
    purposes = {"submit", "adhoc_submit"} | ({"report_history"} if allow_history else set())
    if not tok or tok.get("purpose") not in purposes:
        return None, None, (401, {"code": "TOKEN_INVALID", "message": "无效的 H5 访问令牌"})
    if on_instance_resolved is not None and tok.get("instance_id") is not None:
        on_instance_resolved(int(tok["instance_id"]))
    if tok["expires_at"] <= state.now_str():
        return None, None, (401, {"code": "TOKEN_EXPIRED", "message": h5_link_expired_message()})

    inst: Optional[Dict[str, Any]] = None
    if tok.get("instance_id") is not None:
        inst = state.get_instance(int(tok["instance_id"]))
    elif tok["purpose"] == "adhoc_submit" and not tok["consumed"]:
        draft = state.adhoc_report_draft(tok, state.get_template(tok["template_id"]))
        if draft:
            return tok, draft, None
    if inst is None and tok.get("template_id") and tok.get("period_key"):
        inst = state.get_instance_by_key(tok["template_id"], tok["phone"], tok["period_key"])
    if inst is None or any(str(tok[key]) != str(inst[key]) for key in ("phone", "template_id", "period_key")):
        # 2026-11-12 下午（四）：令牌有效但实例已不存在（模板物理删除/移除角色清理）→
        # 统一「任务已关闭」（不暴露「任务实例不存在」技术报错）
        return None, None, (403, {"code": "TASK_CLOSED", "message": "任务已关闭"})
    if on_instance_resolved is not None and tok.get("instance_id") is None:
        on_instance_resolved(int(inst["id"]))
    return tok, inst, None


def _manually_completed(state: StateStore, instance: Dict[str, Any]) -> bool:
    if instance["status"] not in ("submitted", "approved"):
        return False
    return (state.get_latest_valid_submission(instance["id"]) or {}).get("source") == "admin"


COMPLETED_NO_REVIEW_MESSAGE = "本任务已提交完成，无需重复提交"


def _completed_message(state: StateStore, inst: Dict[str, Any], tpl: Dict[str, Any]) -> Optional[str]:
    if inst["status"] not in ("submitted", "approved"):
        return None
    if _manually_completed(state, inst):
        label = "已提交" if tpl["need_review"] else "已完成"
        return f"该任务已由管理员标记为{label}"
    if tpl.get("is_adhoc"):
        return "您已完成本次提交"
    if inst["status"] == "submitted":
        return "本任务已提交，正在等待管理员审核"
    if tpl["need_review"]:
        return "本任务已审核通过，无需重复提交"
    return COMPLETED_NO_REVIEW_MESSAGE


def _completed_submission(state: StateStore, instance: Dict[str, Any], *, history=False) -> Optional[Dict[str, Any]]:
    """Expose saved values and attachment metadata for this instance only."""
    completed = instance["status"] in ("submitted", "approved")
    rejected = is_rejected_submission(instance)
    if not history and not completed and not rejected:
        return None
    if completed:
        saved = state.get_latest_valid_submission(instance["id"])
    else:
        records = state.list_submissions_for_instance(instance["id"])
        saved = records[-1] if records else None
    if not saved and not rejected:
        # 2026-11-20 切期改造：手动重推的「已完成闭口副本」实例自身没有提交行 →
        # 回查同归属周期（含全部重推批次）内该成员的原提交做只读回看。
        saved = state.latest_family_submission(
            instance["template_id"], instance["phone"], instance["period_key"],
            exclude_instance_id=int(instance["id"]),
        )
    if not saved:
        return None
    try:
        refs = json.loads(saved.get("refs_json") or "[]")
    except ValueError:
        refs = []
    refs = [ref for ref in refs if isinstance(ref, str)] if isinstance(refs, list) else []
    if saved.get("file_ref"):
        refs.append(saved["file_ref"])
    attachments = []
    for ref in dict.fromkeys(refs):
        upload = state.get_upload_ref(ref)
        if not upload or upload["phone"] != instance["phone"] or upload["template_id"] != instance["template_id"]:
            continue
        attachments.append({key: upload[key] for key in ("ref", "file_name", "mime", "size")})
    return {
        "fields": saved.get("fields") or {}, "note": saved.get("note"),
        "submitted_at": saved["created_at"], "source": saved["source"], "attachments": attachments,
        "revision": state.submission_revision(saved),
    }


def _resolve_upload_target(
    state: StateStore, raw_token: str, on_instance_resolved: Optional[Callable[[int], None]] = None,
    *, editing=False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Tuple[int, Dict[str, Any]]]]:
    if editing:
        try:
            token = state.get_h5_token(raw_token)
            instance, template, _ = state.h5_edit_target(token)
            if on_instance_resolved:
                on_instance_resolved(instance["id"])
            return {**instance, "period_key": state.h5_edit_upload_key(token)}, template, None
        except BizError as exc:
            return None, None, (exc.status_code, {"code": exc.code, "message": exc.message})
    tok, inst, err = _resolve_token_and_instance(state, raw_token, on_instance_resolved)
    if err:
        return None, None, err
    tpl = state.get_template(inst["template_id"], include_deleted=True)
    close_reason = state.instance_close_reason(inst, tpl)
    if close_reason:
        return None, None, (403, {"code": "TASK_CLOSED", "message": close_reason})
    completed = _completed_message(state, inst, tpl)
    if completed:
        return None, None, (400, {"code": "ALREADY_SUBMITTED", "message": completed})
    window_open, window_reason = _check_submission_window(state, inst, tok)
    if not window_open:
        return None, None, (400, {"code": "SUBMISSION_CLOSED", "message": window_reason or "当前任务提交窗口已关闭"})
    if not any(module in effective_h5_modules(tpl) for module in ("image", "file")):
        return None, None, (400, {"code": "VALIDATION_FAILED", "message": "当前任务类型不支持上传文件"})
    return inst, tpl, None


def _validate_upload_target_and_limits(
    state: StateStore, raw_token: str, filename: str, on_instance_resolved: Optional[Callable[[int], None]] = None,
    *, editing=False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str, str, int, int, Optional[Tuple[int, Dict[str, Any]]]]:
    """校验任务状态和附件限制。"""
    inst, tpl, err = _resolve_upload_target(state, raw_token, on_instance_resolved, editing=editing)
    if err:
        return None, None, "", "", 0, 0, err

    try:
        orig_name, ext, max_mb, max_bytes = task_upload_limits(tpl, filename)
    except BizError as exc:
        return None, None, "", "", 0, 0, (exc.status_code, {"code": exc.code, "message": exc.message})
    return inst, tpl, orig_name, ext, max_mb, max_bytes, None


def task_upload_limits(template: Dict[str, Any], filename: str) -> Tuple[str, str, int, int]:
    orig_name = os.path.basename((filename or "").replace("\\", "/")).strip()
    if "." not in orig_name or len(orig_name) > 255:
        msg = "文件名不能超过 255 字" if len(orig_name) > 255 else "文件缺少扩展名"
        raise BizError(400, "FILE_TYPE_REJECTED", msg)
    ext = orig_name.rsplit(".", 1)[-1].lower().strip()
    if ext in ("heic", "heif"):
        raise BizError(400, "HEIC_NOT_SUPPORTED", "暂不支持 HEIC 原图格式，请截图或转为 JPG/PNG 后上传")
    if ext not in ALLOWED_EXTENSIONS:
        raise BizError(400, "FILE_TYPE_REJECTED", f"不支持的文件类型: .{ext}")
    if template["kind"] == "image" and "file" not in effective_h5_modules(template) and ext not in IMAGE_EXTENSIONS:
        raise BizError(400, "FILE_TYPE_REJECTED", "图片类任务仅允许上传 jpg/png/webp/bmp/gif 格式")
    max_mb = task_upload_max_mb(template)
    return orig_name, ext, max_mb, max_mb * 1024 * 1024


def prepare_task_upload(
    stream: BinaryIO, size: int, limits: Tuple[str, str, int, int],
) -> TaskUpload:
    orig_name, ext, max_mb, max_bytes = limits
    if not size:
        raise BizError(400, "FILE_TYPE_REJECTED", "禁止上传空文件")
    if size > max_bytes:
        raise BizError(400, "FILE_TOO_LARGE", f"文件大小超出上限（最大 {max_mb}MB）")
    stream.seek(0)
    header = stream.read(32)
    mime = sniff_magic_mime(ext, header)
    if not mime:
        if sniff_heic_like(header):
            raise BizError(400, "HEIC_NOT_SUPPORTED", "暂不支持 HEIC 原图格式，请截图或转为 JPG/PNG 后上传")
        raise BizError(
            400, "FILE_TYPE_REJECTED",
            "文件内容校验未通过（内容与扩展名不符或格式暂不支持），"
            "请改用 JPG/PNG/WEBP/BMP/GIF 图片或 PDF/Office 文档后重试",
        )
    return TaskUpload(orig_name, MIME_TO_IMAGE_EXT.get(mime, ext), mime, size, stream)


async def read_upload_file_bounded(file: UploadFile, max_bytes: int) -> Tuple[Optional[bytes], bool]:
    """分块读取上传流（每块 64KB），一旦累计字节数超过 max_bytes 立即中止读取，防止大文件撑爆内存。"""
    buf = bytearray()
    while True:
        chunk = await file.read(UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None, True
    return bytes(buf), False


def process_h5_task_info(
    *, state: StateStore, raw_token: str, on_instance_resolved: Optional[Callable[[int], None]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """返回最新任务详情，已提交或已完成的实例仍可读取但禁止再次上传。"""
    tok, inst, err = _resolve_token_and_instance(state, raw_token, on_instance_resolved, allow_history=True)
    if err:
        return err
    tpl = state.get_template(inst["template_id"], include_deleted=True)
    history = tok["purpose"] == "report_history"
    can_edit = False
    if history:
        try:
            state.h5_edit_target(tok)
            can_edit = True
        except BizError:
            pass
    # 2026-11-12 下午（四）：五类失效统一拦截「任务已关闭」（先于过期窗口判断）
    close_reason = state.instance_close_reason(inst, tpl) if not history else None
    if close_reason:
        return 403, {"code": "TASK_CLOSED", "message": close_reason}

    window_open, window_reason = _check_submission_window(state, inst, tok)
    completed = _completed_message(state, inst, tpl)
    if completed or history:
        window_open = False
        window_reason = completed or "正在查看历史上报"
    if window_reason == COMPLETED_NO_REVIEW_MESSAGE:
        window_reason = None
    # 2026-10-28：驳回后重交场景，前端要显示「重交截止」；统一在这里算好下发，
    # 避免页面自己猜重交窗口（与服务端 is_instance_window_closed 保持同一算法）。
    if is_rejected_submission(inst):
        inst["resubmit_deadline"] = effective_instance_deadline(inst)
    adhoc = bool(tpl.get("is_adhoc") or inst["period_key"].startswith("adhoc-"))
    submission = _completed_submission(state, inst, history=history)
    show_edit_guidance = bool(
        submission and effective_instance_deadline(inst) > state.now_str()
        and (can_edit if history else state.h5_submission_editable(inst, tpl))
    )
    if history and submission and not inst.get("submitted_at"):
        inst["submitted_at"] = submission["submitted_at"]
    return 200, {
        "ok": True,
        "window_open": window_open,
        "window_reason": window_reason,
        "instance": inst,
        "readonly_history": history,
        "can_edit": can_edit,
        "show_edit_guidance": show_edit_guidance,
        "submission": submission,
        "published_at": None if adhoc or inst.get("submitted_at") else state.instance_published_at(inst["id"]),
        "template": {
            "template_id": tpl["template_id"],
            "name": tpl["name"],
            "kind": tpl["kind"],
            "is_adhoc": adhoc,
            "text_tpl": tpl.get("text_tpl") if tpl.get("portal_task") else "",
            "period": tpl["period"],
            "deadline": tpl["deadline"],
            # 2026-11-12 下午：统一截止规则样式（旧链接保存模板后顶部徽章随最新配置实时更新）；
            # 2026-11-13 用户拍板：展示**具体日期**（M月D日 HH:MM），不再出现「本月月底」等规则词。
            "deadline_rule": format_deadline_rule(tpl),
            # 2026-11-13：实例级具体截止（"11月30日 17:00" / "不限"）——前端徽章优先用它，
            # 避免月末任务在 12 月打开的 11 月旧周期链接顶部漂成「12月31日」。
            "deadline_display": format_deadline_display(effective_instance_deadline(inst)),
            "has_deadline": tpl.get("has_deadline"),
            "deadline_type": tpl.get("deadline_type"),
            "deadline_time": tpl.get("deadline_time"),
            "allow_note": tpl["allow_note"],
            "schema_json": tpl.get("schema_json"),
            "spec_json": tpl.get("spec_json"),
            # 2026-10-28：H5 要按后台勾选的模块（字段 / 文字说明 / 图片 / 文件）逐个渲染，
            # 之前只读 schema_json，导致勾了图片和文字说明也只有一个数字输入框。
            "upload_modules": list(((tpl.get("spec_json") or {}) if isinstance(tpl.get("spec_json"), dict) else {}).get("upload_modules") or []),
            "attachment_limits": task_attachment_limits(tpl),
            "text_label": ((tpl.get("spec_json") or {}) if isinstance(tpl.get("spec_json"), dict) else {}).get("text_label") or "文字情况说明",
            "text_placeholder": ((tpl.get("spec_json") or {}) if isinstance(tpl.get("spec_json"), dict) else {}).get("text_placeholder") or "请填写补充说明…",
            "max_file_mb": tpl.get("max_file_mb"),
            "need_review": tpl.get("need_review"),
        },
    }


def process_h5_task_upload(
    *, state: StateStore, uploads_dir: Path, raw_token: str, filename: str, content_bytes: bytes, editing=False,
) -> Tuple[int, Dict[str, Any]]:
    """§3.7 & §9.8 H5 附件上传（扩展名白名单 + 大小限制 + 魔数嗅探 MIME + 校验失败磁盘零残留）。"""
    inst, tpl, orig_name, ext, max_mb, max_bytes, err = _validate_upload_target_and_limits(state, raw_token, filename, editing=editing)
    if err:
        return err
    assert inst is not None and tpl is not None

    try:
        upload = prepare_task_upload(BytesIO(content_bytes), len(content_bytes), (orig_name, ext, max_mb, max_bytes))
        module = "image" if upload.mime.startswith("image/") else "file"
        if module not in effective_h5_modules(tpl):
            raise BizError(400, "FILE_TYPE_REJECTED", "任务模板未启用此类附件")
        rec = state.store_task_upload(inst, upload, uploads_dir)
    except BizError as exc:
        return exc.status_code, {"code": exc.code, "message": exc.message}

    return 200, {
        "ok": True, "ref": rec["ref"], "file_name": rec["file_name"], "orig_name": rec["file_name"],
        "mime": rec["mime"], "size": rec["size"], "rel_path": rec["rel_path"],
    }


def process_h5_task_submit(
    *, state: StateStore, raw_token: str, data: Any,
    on_instance_resolved: Optional[Callable[[int], None]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """§8 & §9.8 H5 任务提交核心逻辑。"""
    if not isinstance(data, dict):
        return 400, {"code": "VALIDATION_FAILED", "message": "请求体必须为 JSON 对象"}

    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    fields = data.get("fields") if isinstance(data.get("fields"), dict) else payload.get("fields")
    file_ref = data.get("file_ref") or payload.get("file_ref")
    refs_raw = data.get("refs") if isinstance(data.get("refs"), list) else payload.get("refs")
    refs = [str(r) for r in (refs_raw or []) if str(r or "").strip()]
    if not file_ref and refs:
        file_ref = refs[0]
    note = data.get("note") if data.get("note") is not None else payload.get("note")

    try:
        # ⭐ 2026-10-28：上报类模板可同时提交「字段 + 文字说明 + 多张图片/文件」，
        # 之前只透传单个 file_ref，勾了图片/文件模块也存不下来。
        res = state.submit_h5_task(raw_token=raw_token, fields=fields, file_ref=file_ref, note=note, refs=refs,
                                   on_instance_resolved=on_instance_resolved)
    except BizError as exc:
        return exc.status_code, {"code": exc.code, "message": exc.message}

    tok = state.get_h5_token(raw_token)
    inst = state.get_instance(int(tok["instance_id"])) if tok and tok.get("instance_id") else None
    return 200, {**res, "instance": inst}


def create_h5_router(
    state: StateStore, uploads_dir: Path,
    notifier: Optional[NotifierProtocol] = None,
    notifiers: Optional[Dict[str, NotifierProtocol]] = None,
    contacts: Optional[Any] = None,
    scheduler=None,
) -> APIRouter:
    router = APIRouter()
    from .notice_receipts import create_notice_receipt_router
    from .portal import create_portal_router
    router.include_router(create_notice_receipt_router(state))
    router.include_router(create_portal_router(state, scheduler=scheduler, uploads_dir=uploads_dir))

    def track_instance(request: Request) -> Callable[[int], None]:
        metadata = request.scope.setdefault(H5_ACCESS_META, {})

        def remember(instance_id: int) -> None:
            metadata["instance_id"] = instance_id

        return remember

    @router.get("/h5/task", response_class=HTMLResponse)
    @router.get("/h5/task/", response_class=HTMLResponse)
    async def h5_task_page(request: Request):
        page = load_h5_html("task.html", getattr(request.app.state, "config", None))
        return HTMLResponse(content=page, headers={"Cache-Control": "no-store"})

    @router.get("/h5/bind", response_class=HTMLResponse)
    async def h5_bind_page(request: Request):
        if (disabled := _legacy_bind_disabled()) is not None:
            return disabled
        page = load_h5_html("bind.html", getattr(request.app.state, "config", None))
        return HTMLResponse(content=page, headers={"Cache-Control": "no-store"})

    @router.get("/h5/notice-media")
    async def h5_notice_media(token: str = "", raw: bool = False, download: bool = False):
        from ..notice_media import asset_path, get_asset

        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Referrer-Policy": "no-referrer"}
        tok = state.get_h5_token(token) if re.fullmatch(r"[A-Za-z0-9_-]{32}", token) else None
        if not tok or tok["purpose"] != "notice_asset" or tok["consumed"] or tok["expires_at"] <= state.now_str():
            return HTMLResponse(NOTICE_ATTACHMENT_EXPIRED_MESSAGE, status_code=401, headers=headers)
        instance = state.get_instance(tok["instance_id"]) if tok["instance_id"] else None
        tpl = state.get_template(tok["template_id"])
        asset = get_asset(state, tok["period_key"])
        if (not instance or not tpl or instance["phone"] != tok["phone"]
                or instance["template_id"] != tpl["template_id"] or tpl["kind"] != "notice"
                or not asset or asset["owner_id"] != tpl["owner_id"]
                or state.instance_close_reason(instance, tpl)):
            return HTMLResponse("附件不可用", status_code=404, headers=headers)
        path = asset_path(state, asset)
        if path is None:
            return HTMLResponse("附件不可用", status_code=404, headers=headers)
        if download or raw or asset["kind"] != "video":
            inline = not download and (raw and asset["kind"] == "video" or asset["kind"] == "image")
            return FileResponse(path, filename=asset["file_name"], media_type=asset["mime"],
                                content_disposition_type="inline" if inline else "attachment", headers=headers)
        title = escape(asset["file_name"])
        return HTMLResponse(
            f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title}</title>
<style>body{{margin:0;background:#f3f5f7;color:#192630;font:16px system-ui,sans-serif}}
main{{box-sizing:border-box;max-width:640px;margin:auto;padding:16px 16px max(20px,env(safe-area-inset-bottom))}}
h1{{font-size:18px;overflow-wrap:anywhere}}video{{display:block;width:100%;background:#111;border-radius:8px}}
a{{display:inline-flex;align-items:center;min-height:44px;margin-top:12px;color:#15558a}}</style>
<main><h1>{title}</h1><video controls playsinline preload="metadata" src="?token={token}&amp;raw=1"></video>
<a href="?token={token}&amp;download=1">下载原视频文件</a></main></html>""",
            headers={**headers, "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; media-src 'self'"},
        )

    # 2026-11-03：H5 登记表单的部门下拉选项（后台管理员配置，公开只读）
    @router.get("/api/h5/departments")
    async def api_h5_departments():
        if (disabled := _legacy_bind_disabled()) is not None:
            return disabled
        return {"ok": True, "items": state.list_departments()}

    # 2026-11-03：登记页打开时查询是否已绑定（已绑定则页面直接锁定，防重复提交）
    @router.get("/api/h5/bind/status")
    async def api_h5_bind_status(uid: str = "", platform: str = ""):
        if (disabled := _legacy_bind_disabled()) is not None:
            return disabled
        ext = (uid or "").strip()
        plat = (platform or "").strip().lower() or state.platform
        if not ext:
            return {"ok": True, "registered": False}
        bound = state.get_binding_by_external_id(ext, platform=plat)
        if bound:
            p = str(bound.get("phone") or "")
            masked = p[:3] + "****" + p[-4:] if len(p) == 11 else ""
            return {"ok": True, "registered": True, "bound": True, "phone_masked": masked}
        return {"ok": True, "registered": False}

    # 2026-10-29：通知附图的「公网直链」。平台 CDN 返回 application/octet-stream、
    # 且 32KB 的图要 5s+ 才下发完，手机端量子密信的图片消息一直转圈打不开（PC 端因有缓存才正常）。
    # 这里提供一条我们自己的直链：文件名是 uuid4（不可枚举），Content-Type 由扩展名推断，
    # 同域同端口，员工手机点开即看。仅供兜底，不影响原有图片消息。
    #
    # 2026-10-29 下午 H5 图文页改造（用户确认方案）：
    # - 不带 ?raw=1 时返回 HTML 页面：标题 = 发布时写入的同名 .title 文件（管理员填的图片名称），
    #   页面内 <img> 指向本 URL 的 ?raw=1 原图；无 .title 文件（旧直链）回退「数据图片」。
    # - ?raw=1 时返回原始图片字节（保留给直接引图的场景）。
    @router.get("/h5/img/{name}")
    async def h5_public_image(name: str, request: Request, raw: Optional[str] = None):
        if FileResponse is None or HTMLResponse is None:  # pragma: no cover
            return JSONResponse(status_code=500, content={"code": "UNAVAILABLE", "message": "服务未就绪"})
        clean = (name or "").strip().lower()
        unavailable = HTMLResponse(NOTICE_ATTACHMENT_EXPIRED_MESSAGE, status_code=404, headers={"Cache-Control": "no-store"})
        if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp)", clean):
            return unavailable
        img_dir = (uploads_dir.parent / "public_img").resolve()
        target = (img_dir / clean).resolve()
        if not target.is_file() or not target.is_relative_to(img_dir):
            return unavailable
        # 旧图片链接按发布副本的写入时间计算，与令牌版通知附件共用 7 天期限。
        try:
            expires = target.stat().st_mtime + H5_TOKEN_TTL_BY_PURPOSE["notice_asset"] * 3600
        except OSError:
            return unavailable
        remaining = expires - parse_dt(state.now_str()).timestamp()
        if remaining <= 0:
            return unavailable
        if (raw or "").strip().lower() in ("1", "true", "yes"):
            return FileResponse(str(target), headers={"Cache-Control": f"public, max-age={min(86400, int(remaining))}"})
        # H5 图文页：标题取发布时写入的同名 .title 文件（管理员填写的图片名称）
        title = "数据图片"
        try:
            title_file = img_dir / f"{clean}.title"
            if title_file.is_file():
                t = title_file.read_text(encoding="utf-8").strip()
                if t:
                    title = t
        except OSError:  # noqa: BLE001
            pass
        src_url = f"/h5/img/{clean}?raw=1"
        # 2026-10-30 用户口径：
        # 1) **不再渲染页面内的白色标题**——顶部浏览器/聊天窗已经显示 <title>，两个标题重复；
        # 2) **允许缩放**——原 viewport 写了 maximum-scale=1，把双指缩放彻底禁掉了；
        #    同时支持「点一下放大到原始尺寸、再点还原」，方便看报表细节。
        page = load_h5_html("image.html", getattr(request.app.state, "config", None),
                            __IMAGE_SRC__=src_url, __IMAGE_TITLE__=title)
        return HTMLResponse(content=page, headers={"Cache-Control": "no-store"})

    @router.post("/api/h5/bind")
    async def api_h5_bind(request: Request):
        if (disabled := _legacy_bind_disabled()) is not None:
            return disabled
        # 2026-10-29 P2-2：绑定接口无令牌、只有手机号，按 IP 限流，挡批量撞号
        client_ip = request.client.host if getattr(request, "client", None) else "unknown"
        if _bind_rate_limited(client_ip):
            return JSONResponse(status_code=429, content={"code": "RATE_LIMITED", "message": "操作过于频繁，请稍后重试"})
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"code": "VALIDATION_FAILED", "message": "请求体必须为合法 JSON"})
        status_code, content = process_h5_bind(state=state, data=data, contacts=contacts)
        return JSONResponse(status_code=status_code, content=content)

    @router.post("/api/h5/info", include_in_schema=False)
    @router.post("/api/h5/task/info")
    async def api_h5_task_info(request: Request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        raw_token = _extract_token_from_request(request, data.get("token") if isinstance(data, dict) else None)
        status_code, content = process_h5_task_info(state=state, raw_token=raw_token, on_instance_resolved=track_instance(request))
        return JSONResponse(status_code=status_code, content=content)

    @router.post("/api/h5/upload", include_in_schema=False)
    @router.post("/api/h5/task/upload")
    @router.post("/api/h5/task/edit-upload")
    async def api_h5_task_upload(request: Request):
        editing = request.url.path.endswith("/edit-upload")
        raw_token = _extract_token_from_request(request) or request.query_params.get("token", "").strip()
        _, template, err = _resolve_upload_target(state, raw_token, track_instance(request), editing=editing)
        if err:
            return JSONResponse(status_code=err[0], content=err[1])
        assert template is not None
        body_limit = task_upload_max_mb(template) * 1024 * 1024 + UPLOAD_MULTIPART_OVERHEAD_BYTES
        too_large_response = {"code": "FILE_TOO_LARGE", "message": UPLOAD_BODY_TOO_LARGE}
        if content_length_exceeds(request, body_limit):
            return JSONResponse(status_code=413, content=too_large_response)

        bytes_received = 0

        async def receive_bounded():
            nonlocal bytes_received
            message = await request.receive()
            bytes_received += len(message.get("body", b""))
            if bytes_received > body_limit:
                # 让 multipart 解析器关闭已创建的临时文件。
                raise MultiPartException(UPLOAD_BODY_TOO_LARGE)
            return message

        try:
            upload_request = Request(request.scope, receive=receive_bounded)
            async with upload_request.form(max_files=1) as form:
                file = form.get("file")
                if not isinstance(file, UploadFile):
                    return JSONResponse(status_code=422, content={"code": "VALIDATION_FAILED", "message": "请选择上传文件"})
                filename = file.filename or ""
                metadata = request.scope.setdefault(H5_ACCESS_META, {})
                basename = os.path.basename(filename.replace("\\", "/"))
                ext = basename.rsplit(".", 1)[1].lower().strip() if "." in basename else ""
                metadata["upload_ext"] = ext if re.fullmatch(r"[a-z0-9]{1,12}", ext) else "-"
                metadata["upload_bytes"] = file.size
                _, _, _, _, max_mb, max_bytes, err = _validate_upload_target_and_limits(state, raw_token, filename, track_instance(request), editing=editing)
                if err:
                    return JSONResponse(status_code=err[0], content=err[1])

                content_bytes, too_large = await read_upload_file_bounded(file, max_bytes)
                if file.size is None:
                    metadata["upload_bytes"] = file.file.tell()
                if too_large or content_bytes is None:
                    return JSONResponse(
                        status_code=400,
                        content={"code": "FILE_TOO_LARGE", "message": f"文件大小超出上限（最大 {max_mb}MB）"},
                    )

                status_code, content = process_h5_task_upload(
                    state=state, uploads_dir=uploads_dir, raw_token=raw_token, filename=filename, content_bytes=content_bytes, editing=editing,
                )
                return JSONResponse(status_code=status_code, content=content)
        except StarletteHTTPException as exc:
            if exc.detail == UPLOAD_BODY_TOO_LARGE:
                return JSONResponse(status_code=413, content=too_large_response)
            return JSONResponse(status_code=exc.status_code, content={"code": "VALIDATION_FAILED", "message": "上传请求格式错误"})

    @router.post("/api/h5/task/attachment")
    async def api_h5_task_attachment(request: Request):
        tok, instance, err = _resolve_token_and_instance(state, _extract_token_from_request(request), track_instance(request), allow_history=True)
        if err:
            return JSONResponse(status_code=err[0], content=err[1])
        template = state.get_template(instance["template_id"], include_deleted=True)
        history = tok["purpose"] == "report_history"
        if not history and state.instance_close_reason(instance, template):
            return JSONResponse(status_code=403, content={"code": "TASK_CLOSED", "message": "任务已关闭"})
        try:
            data = await request.json()
        except ValueError:
            data = None
        ref = data.get("ref") if isinstance(data, dict) else None
        saved = _completed_submission(state, instance, history=history)
        if saved and isinstance(ref, str) and any(item["ref"] == ref for item in saved["attachments"]):
            upload = state.get_upload_ref(ref)
            if upload:
                base = uploads_dir.resolve()
                path = (base / upload["rel_path"]).resolve()
                if path.is_relative_to(base) and path.is_file():
                    return FileResponse(path, media_type=upload["mime"], filename=upload["file_name"],
                                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "附件不存在"})

    @router.post("/api/h5/task/save-edit")
    async def api_h5_task_save_edit(request: Request):
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
            revision, fields = data.get("revision"), data.get("fields")
            note = "" if data.get("note") is None else data.get("note")
            retained, refs = data.get("retained_refs"), data.get("refs")
            if (not isinstance(revision, str) or not isinstance(fields, dict) or not isinstance(note, str)
                    or any(not isinstance(items, list) or len(items) > 20
                           or any(not isinstance(item, str) for item in items) for items in (retained, refs))):
                raise ValueError
        except ValueError:
            return JSONResponse(status_code=400, content={"code": "VALIDATION_FAILED", "message": "提交格式不正确"})
        token = state.get_h5_token(_extract_token_from_request(request))
        try:
            if not token or token["purpose"] != "report_history" or not token["instance_id"]:
                raise BizError(401, "TOKEN_INVALID", "请从工作台的已提交记录打开")
            track_instance(request)(token["instance_id"])
            return await asyncio.to_thread(state.edit_submission, token["instance_id"], None, "h5:" + token["phone"],
                                           uploads_dir=uploads_dir, revision=revision, fields=fields, note=note,
                                           retained_refs=retained, new_refs=refs, h5_token=token)
        except BizError as exc:
            return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})

    @router.post("/api/h5/submit", include_in_schema=False)
    @router.post("/api/h5/task/submit")
    async def api_h5_task_submit(request: Request):
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"code": "VALIDATION_FAILED", "message": "请求体必须为合法 JSON"})
        if not isinstance(data, dict):
            return JSONResponse(status_code=400, content={"code": "VALIDATION_FAILED", "message": "请求体必须为 JSON 对象"})
        raw_token = _extract_token_from_request(request, data.get("token"))
        status_code, content = process_h5_task_submit(
            state=state, raw_token=raw_token, data=data, on_instance_resolved=track_instance(request),
        )
        return JSONResponse(status_code=status_code, content=content)

    return router
