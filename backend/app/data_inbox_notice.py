"""动态图文的校验、持久队列与批次日志。"""
import hashlib
import json
import logging
import re
import struct
import uuid
from datetime import timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image

from .config import format_dt
from .data_inbox import MAX_UPLOAD_BYTES, checked_path, source_path
from .notice_media import LIMITS, validate_asset
from .state import BizError

logger = logging.getLogger(__name__)
MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_NOTICE_ITEMS = 32
MAX_MANIFEST_BYTES = 128 * 1024
DEBOUNCE_SECONDS = 60
NOTICE_LOOKUP = "file_name LIKE 'notice-%'"
KEY_PATTERN = ("BINARY JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(spec_json),spec_json,NULL),"
               "'$.data_source_key')) = BINARY ?")


def _bad_upload(reason):
    return BizError(400, "INVALID_DATA_INBOX_NOTICE", reason)


def _verify_image(raw, extension):
    expected = {"png": "PNG", "jpg": "JPEG", "webp": "WEBP"}.get(extension)
    if not expected:
        raise _bad_upload("图片内容须为 PNG、JPEG 或 WEBP")
    try:
        with Image.open(BytesIO(raw), formats=(expected,)) as image:
            image.verify()
    except (OSError, EOFError, SyntaxError, ValueError, struct.error, Image.DecompressionBombError) as exc:
        raise _bad_upload("无法读取上传图片，请检查文件是否损坏") from exc


def parse_notice(manifest, files):
    if not isinstance(manifest, str) or len(manifest.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise _bad_upload("请提供有效的 manifest JSON 字段")
    try:
        data = json.loads(manifest)
    except (ValueError, RecursionError) as exc:
        raise _bad_upload("manifest 不是有效的 JSON") from exc
    if not isinstance(data, dict) or ("images" in data and "items" in data):
        raise _bad_upload("manifest 须只提供 items 或 images 中的一组")
    items = data.get("items", data.get("images"))
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_NOTICE_ITEMS:
        raise _bad_upload(f"manifest.items 须包含 1–{MAX_NOTICE_ITEMS} 项媒体")
    if len(files) != len(items):
        raise _bad_upload("上传文件与 manifest 媒体数量不一致")
    seen, media, payloads = set(), [], []
    total = len(manifest.encode("utf-8"))
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise _bad_upload("图文条目格式错误")
        field, name = (item.get(key) for key in ("file_field", "name"))
        kind, caption = item.get("kind", "image"), item.get("caption", "")
        if not isinstance(kind, str) or kind not in LIMITS:
            raise _bad_upload("kind 须为 image、file 或 video")
        if (not isinstance(field, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", field)
                or field in seen or field not in files):
            raise _bad_upload("file_field 须唯一且与上传字段一一对应")
        seen.add(field)
        if (not isinstance(name, str) or not name.strip() or len(name) > 128
                or any(c in "/\\:" or ord(c) < 32 or ord(c) == 127 or 0xd800 <= ord(c) <= 0xdfff for c in name)):
            raise _bad_upload("图文名称须为 1–128 字的单行文本")
        if (not isinstance(caption, str) or len(caption) > 4000
                or any((ord(c) < 32 and c not in "\r\n\t") or 0xd800 <= ord(c) <= 0xdfff for c in caption)):
            raise _bad_upload("导语须为不超过 4000 字的纯文本")
        filename, stream = files[field]
        if (not filename or len(filename) > 255 or filename in (".", "..")
                or any(c in "/\\:" or ord(c) < 32 for c in filename)):
            raise _bad_upload("上传文件名不得包含路径")
        raw = stream.read(MAX_MEDIA_BYTES + 1)
        total += len(raw)
        if total > MAX_UPLOAD_BYTES:
            raise BizError(413, "DATA_INBOX_FILE_TOO_LARGE", "图文总包不得超过 20 MB")
        _, extension, mime = validate_asset(kind, filename, BytesIO(raw), len(raw), max_bytes=MAX_MEDIA_BYTES)
        if kind == "image":
            _verify_image(raw, extension)
        relative = f"{index}.{extension}"
        media.append({"name": name, "caption": caption, "file": relative,
                      "sha256": hashlib.sha256(raw).hexdigest(), "kind": kind, "mime": mime, "size": len(raw)})
        payloads.append(raw)
    metadata = json.dumps(media, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(metadata).hexdigest()
    legacy_digest = digest
    if all(item["kind"] == "image" for item in media):
        legacy = [{key: item[key] for key in ("name", "caption", "file", "sha256")} for item in media]
        legacy_digest = hashlib.sha256(json.dumps(legacy, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return metadata, payloads, digest, legacy_digest, media


def _package_dir(state, key, file_name):
    if not re.fullmatch(r"notice-[a-f0-9]{32}\.json", file_name):
        raise _bad_upload("图文接入路径无效")
    return source_path(state, key, "notice", Path(file_name).stem)


def _clear_package(state, key, file_name):
    folder = _package_dir(state, key, file_name)
    try:
        for path in folder.iterdir():
            if path.name == "manifest.json" or re.fullmatch(r"[0-9]+\.[a-z0-9]+", path.name):
                checked_path(folder, path.name).unlink(missing_ok=True)
        folder.rmdir()
    except FileNotFoundError:
        pass


def _receipt(state, key, file_name, *, duplicate):
    jobs = state.conn.execute(
        "SELECT template_id, batch_key, row_count, status FROM data_inbox_log "
        "WHERE source_key=? AND file_name=?", (key, file_name),
    ).fetchall()
    queued = delivered = failed = 0
    for job in jobs:
        if job["status"] in ("queued", "sending"):
            queued += job["row_count"]
        elif job["status"] == "success":
            delivered += job["row_count"]
        else:
            count = _fully_delivered(state, job)
            delivered += count
            failed += job["row_count"] - count
    return {"ok": True, "source_key": key, "log_id": Path(file_name).stem.removeprefix("notice-"),
            "duplicate": duplicate, "templates": len(jobs), "queued": queued, "delivered": delivered,
            "failed": failed}


def _fully_delivered(state, job):
    return state.conn.execute(
        "SELECT COUNT(DISTINCT i.id) n FROM task_instance i JOIN reminder_log r ON r.instance_id=i.id "
        "WHERE i.template_id=? AND i.period_key=? "
        "AND r.kind IN ('inbox_image_end','inbox_media_end','inbox_link_end') AND r.result='sent'",
        (job["template_id"], job["batch_key"]),
    ).fetchone()["n"]


def enqueue_notice(scheduler, key, owner_id, manifest, files):
    metadata, payloads, digest, legacy_digest, media = parse_notice(manifest, files)
    state, now = scheduler.state, scheduler.now()
    now_s = format_dt(now)
    file_name = f"notice-{uuid.uuid4().hex}.json"
    folder = None
    try:
        with state.lock, state.conn:
            state._lock_template_owner_unlocked(owner_id)
            state.require_data_inbox_notice_owner(key, state._active_inbox_token_admin(owner_id))
            duplicate = state.conn.execute(
                "SELECT j.file_name FROM data_inbox_log j JOIN task_template t ON t.template_id=j.template_id "
                "WHERE t.owner_id=? AND BINARY j.source_key=BINARY ? AND j.sha256 IN (?,?) "
                "AND j.file_name LIKE 'notice-%' AND (j.planned_at >= ? OR j.status IN ('queued','sending')) "
                "ORDER BY j.planned_at DESC, j.template_id DESC LIMIT 1 FOR UPDATE",
                (owner_id, key, digest, legacy_digest, format_dt(now - timedelta(seconds=DEBOUNCE_SECONDS))),
            ).fetchone()
            if duplicate:
                return _receipt(state, key, duplicate["file_name"], duplicate=True)
            rows = state.conn.execute(
                "SELECT * FROM task_template WHERE owner_id=? AND kind='notice' AND enabled=1 AND deleted=0 "
                f"AND {KEY_PATTERN} ORDER BY template_id FOR UPDATE", (owner_id, key),
            ).fetchall()
            allowed = state._owner_allowed_platforms(owner_id)
            templates = []
            for row in rows:
                tpl = state._deserialize_template_row(row)
                if (tpl["spec_json"].get("variable_notice") is not None or not tpl["role_ids"]):
                    continue
                platform = scheduler._template_platform(tpl)
                if platform in allowed and scheduler.supports_inbox_notice(platform):
                    templates.append((tpl, platform))
            if not templates:
                raise BizError(409, "DATA_INBOX_NO_NOTICE_TEMPLATE", "没有已启用且投递通道可用的角色通知模板")
            planned = f"{now_s}.{now.microsecond:06d}.{file_name[7:12]}"
            deadline = format_dt(now + timedelta(hours=24))
            queued = 0
            seen_by_platform = {}
            for tpl, platform in templates:
                template_id = tpl["template_id"]
                canonical = "once" if tpl["is_manual"] else now_s[:10]
                batch = scheduler._next_batch_period_key(template_id, canonical, now)
                seen = seen_by_platform.setdefault(platform, set())
                instances = state.ensure_template_instances(
                    template_id, batch, deadline, now_s, trigger_at=now_s, track_receipt=False, exclude_phones=seen,
                )
                seen.update(inst["phone"] for inst in instances)
                count = len(instances)
                queued += count
                state.conn.execute(
                    "INSERT INTO data_inbox_log(source_key,template_id,period_key,planned_at,file_name,sha256,"
                    "row_count,status,created_at,batch_key) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (key, template_id, canonical, planned, file_name, digest, count,
                     "queued" if count else "success", now_s, batch),
                )
            if queued:
                folder = _package_dir(state, key, file_name)
                folder.mkdir(parents=True, exist_ok=False)
                for item, data in zip(media, payloads):
                    checked_path(folder, item["file"]).write_bytes(data)
                checked_path(folder, "manifest.json").write_bytes(metadata)
            receipt = _receipt(state, key, file_name, duplicate=False)
            state.conn.commit()
            return receipt
    except Exception:
        if folder is not None:
            _clear_package(state, key, file_name)
        raise


def _finish_notice(state, job, delivered, now_s):
    total = job["row_count"]
    state.conn.execute(
        "UPDATE data_inbox_log SET status=?, error_msg=?, created_at=? "
        "WHERE template_id=? AND planned_at=? AND status='sending'",
        ("success" if delivered == total else "failed",
         None if delivered == total else f"完整送达 {delivered}/{total} 人",
         now_s, job["template_id"], job["planned_at"]),
    )
    active = state.conn.execute(
        "SELECT 1 FROM data_inbox_log WHERE source_key=? AND file_name=? "
        "AND status IN ('queued','sending') LIMIT 1", (job["source_key"], job["file_name"]),
    ).fetchone()
    if not active:
        try:
            _clear_package(state, job["source_key"], job["file_name"])
        except (OSError, BizError):
            logger.exception("动态图文临时文件清理失败 template=%s", job["template_id"])


def dispatch_notice(scheduler):
    """一次认领一个持久化批次。中途退出的批次保留发前占位，避免重启后重复触达。"""
    state, now = scheduler.state, scheduler.now()
    cutoff = format_dt(now - timedelta(hours=1))
    stale = state.conn.execute(
        f"SELECT * FROM data_inbox_log WHERE status='sending' AND {NOTICE_LOOKUP} AND created_at < ? "
        "ORDER BY planned_at, template_id LIMIT 20", (cutoff,),
    ).fetchall()
    for job in stale:
        _finish_notice(state, job, _fully_delivered(state, job), format_dt(now))
    job = state.conn.execute(
        f"SELECT * FROM data_inbox_log WHERE status='queued' AND archive_pending=0 AND {NOTICE_LOOKUP} "
        "ORDER BY planned_at, template_id LIMIT 1"
    ).fetchone()
    if not job or not state.conn.execute(
        "UPDATE data_inbox_log SET status='sending', created_at=? "
        "WHERE template_id=? AND planned_at=? AND status='queued'",
        (format_dt(now), job["template_id"], job["planned_at"]),
    ).rowcount:
        return False
    delivered = 0
    try:
        if job["planned_at"] >= cutoff:
            folder = _package_dir(state, job["source_key"], job["file_name"])
            data = checked_path(folder, "manifest.json").read_bytes()
            if hashlib.sha256(data).hexdigest() != job["sha256"]:
                raise OSError("图文清单与接入记录不一致")
            items = json.loads(data)
            for item in items:
                path = checked_path(folder, item["file"])
                with path.open("rb") as stream:
                    raw = stream.read(MAX_MEDIA_BYTES + 1)
                if len(raw) > MAX_MEDIA_BYTES or hashlib.sha256(raw).hexdigest() != item["sha256"]:
                    raise OSError("附件与接入记录不一致")
                if "kind" not in item:  # 升级前已排队的图片
                    _, _, mime = validate_asset("image", path.name, BytesIO(raw), len(raw))
                    item.update(kind="image", size=len(raw), mime=mime)
                item["path"] = str(path)
            delivered = scheduler.deliver_inbox_notice(job, items, now)
    except Exception:
        logger.exception("动态图文批次投递失败 template=%s", job["template_id"])
        delivered = _fully_delivered(state, job)
    _finish_notice(state, job, delivered, format_dt(scheduler.now()))
    return True
