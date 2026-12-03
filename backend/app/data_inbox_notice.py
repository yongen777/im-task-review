"""动态图文的校验、持久队列与批次日志。"""
import hashlib
import json
import logging
import re
import struct
import uuid
from collections import Counter
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from threading import Lock

from PIL import Image

from .config import format_dt, parse_dt
from .data_inbox import MAX_UPLOAD_BYTES, checked_path, source_path
from .notice_media import LIMITS, validate_asset
from .state import BizError

logger = logging.getLogger(__name__)
MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_NOTICE_ITEMS = 32
MAX_MANIFEST_BYTES = 128 * 1024
DEFAULT_WAIT_MINUTES = 15
WAIT_FOR_MEDIA = {"DATA_INBOX_MEDIA_MISSING", "DATA_INBOX_MEDIA_STALE", "DATA_INBOX_MEDIA_ALREADY_SENT"}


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
    return metadata, payloads, hashlib.sha256(metadata).hexdigest(), media


def config_for(template):
    spec = template.get("spec_json") or {}
    return spec if (template["kind"] == "notice" and spec.get("data_source_key")
                    and spec.get("variable_notice") is None) else None


def normalize_dispatch_settings(spec):
    minutes = spec.get("media_wait_minutes", DEFAULT_WAIT_MINUTES)
    if type(minutes) is not int or not 1 <= minutes <= 60:
        raise BizError(400, "INVALID_DATA_INBOX_SETTING", "媒体等待窗口须为 1–60 分钟的整数")
    automatic = spec.get("auto_push_on_stage", False)
    if not isinstance(automatic, bool):
        raise BizError(400, "INVALID_DATA_INBOX_SETTING", "入库自动推送须为布尔值")
    return {"media_wait_minutes": minutes, "auto_push_on_stage": automatic}


def _batch_path(state, owner_id, key, batch_id, *parts):
    if not re.fullmatch(r"[a-f0-9]{32}", batch_id):
        raise _bad_upload("媒体包编号无效")
    return source_path(state, key, "media", str(int(owner_id)), batch_id, *parts)


def _remove_batch_files(folder):
    try:
        for path in folder.iterdir():
            if re.fullmatch(r"[0-9]+\.[a-z0-9]+", path.name):
                checked_path(folder, path.name).unlink(missing_ok=True)
        folder.rmdir()
    except FileNotFoundError:
        pass


def _batch(state, owner_id, key, batch_id=None, *, lock=False):
    sql = "SELECT * FROM data_inbox_media_batch WHERE owner_id=? AND source_key=?"
    params = (owner_id, key)
    if batch_id is not None:
        sql += " AND batch_id=?"
        params += (batch_id,)
    return state.conn.execute(sql + " ORDER BY id DESC LIMIT 1" + (" FOR UPDATE" if lock else ""), params).fetchone()


def _items(batch):
    metadata = batch["manifest_json"].encode("utf-8")
    if hashlib.sha256(metadata).hexdigest() != batch["sha256"]:
        raise OSError("媒体清单与入库记录不一致")
    return json.loads(metadata)


def _summary(batch):
    items = _items(batch)
    return {"batch_id": batch["batch_id"], "source_key": batch["source_key"], "stored_at": batch["stored_at"],
            "sha256": batch["sha256"], "media_count": len(items),
            "media_types": dict(Counter(item["kind"] for item in items)),
            "items": [{"name": item["name"], "kind": item["kind"], "size": item["size"],
                       "caption_summary": item["caption"][:120]} for item in items]}


def store_notice(state, key, owner_id, manifest, files):
    metadata, payloads, digest, media = parse_notice(manifest, files)
    batch_id = uuid.uuid4().hex
    folder = None
    commit_started = False
    try:
        with state.lock, state.conn:
            state._lock_template_owner_unlocked(owner_id)
            state.require_data_inbox_notice_owner(key, state._active_inbox_token_admin(owner_id))
            stored_at = state.now_str()
            target = _batch_path(state, owner_id, key, batch_id)
            target.mkdir(parents=True, exist_ok=False)
            folder = target
            for item, data in zip(media, payloads):
                checked_path(folder, item["file"]).write_bytes(data)
            batch = {"batch_id": batch_id, "source_key": key, "stored_at": stored_at,
                     "sha256": digest, "manifest_json": metadata.decode("utf-8")}
            receipt = _summary(batch)
            # 递增主键决定最新批次。目录与内容写齐后才提交这一行。
            state.conn.execute(
                "INSERT INTO data_inbox_media_batch(batch_id,owner_id,source_key,stored_at,sha256,manifest_json) "
                "VALUES(?,?,?,?,?,?)", (batch_id, owner_id, key, stored_at, digest, batch["manifest_json"]),
            )
            _enqueue_on_stage(state, owner_id, batch)
            commit_started = True
            state.conn.commit()
    except Exception:
        if commit_started:
            # 提交应答丢失时先查实际结果，避免移除已被最新记录引用的快照。
            try:
                with state.lock:
                    committed = _batch(state, owner_id, key, batch_id)
            except Exception:
                logger.exception("媒体包提交结果暂不可核对 batch=%s", batch_id)
                raise
            if committed:
                return {"ok": True, "stored": True, **receipt}
        if folder is not None:
            try:
                _remove_batch_files(folder)
            except OSError:
                logger.exception("未入库的媒体包文件清理失败 batch=%s", batch_id)
        raise
    return {"ok": True, "stored": True, **receipt}


def latest_media(state, template):
    spec = config_for(template)
    if not spec:
        return None
    with state.lock:
        batch = _batch(state, template["owner_id"], spec["data_source_key"])
    if not batch:
        return None
    result = _summary(batch)
    url = f"/api/admin/templates/{template['template_id']}/data-inbox-media/{batch['batch_id']}"
    for index, item in enumerate(result["items"]):
        item["preview_url"] = f"{url}/{index}"
    return result


def preview_media(state, template, batch_id, index):
    spec = config_for(template)
    if not spec or not re.fullmatch(r"[a-f0-9]{32}", batch_id):
        return None
    with state.lock:
        batch = _batch(state, template["owner_id"], spec["data_source_key"], batch_id)
    if not batch:
        return None
    items = _items(batch)
    if not 0 <= index < len(items):
        return None
    item = items[index]
    path = _batch_path(state, template["owner_id"], spec["data_source_key"], batch_id, item["file"])
    return (path, item, media_filename(item, path)) if path.is_file() else None


def media_filename(item, path):
    suffix = path.suffix
    return item["name"] if item["name"].lower().endswith(suffix) else item["name"] + suffix


def _check_fresh(batch, spec, now):
    if not batch:
        raise BizError(409, "DATA_INBOX_MEDIA_MISSING", "该数据源尚未入库媒体包，请先上传")
    hours = spec.get("max_file_age_hours", 24)
    if (parse_dt(format_dt(now)) - parse_dt(batch["stored_at"])).total_seconds() >= hours * 3600:
        raise BizError(409, "DATA_INBOX_MEDIA_STALE", f"最新媒体包已超过 {hours} 小时有效期，请上传新媒体包")


def check_latest_media(state, template, now):
    spec = config_for(template)
    with state.lock:
        _check_fresh(_batch(state, template["owner_id"], spec["data_source_key"]), spec, now)


def _media_hash_seen(state, template_id, sha256):
    return state.conn.execute(
        "SELECT 1 FROM data_inbox_log j WHERE j.template_id=? AND j.sha256=? AND j.file_name LIKE 'media-%' "
        "AND (j.status IN ('media_pending','media_sending') OR (j.row_count>0 AND EXISTS (SELECT 1 FROM task_instance i "
        "JOIN reminder_log r ON r.instance_id=i.id WHERE i.template_id=j.template_id AND i.period_key=j.batch_key "
        "AND r.result IN ('sent','pending')))) LIMIT 1", (template_id, sha256),
    ).fetchone() is not None


def _job(state, template_id, planned_at):
    return state.conn.execute("SELECT * FROM data_inbox_log WHERE template_id=? AND planned_at=?",
                              (template_id, planned_at)).fetchone()


def _log_job(state, template_id, key, canonical, planned, batch, count, status, now, *,
             batch_key=None, reason=None, wait_until=None):
    state.conn.execute(
        "INSERT INTO data_inbox_log(source_key,template_id,period_key,planned_at,file_name,sha256,"
        "row_count,status,created_at,batch_key,error_msg,wait_until) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (key, template_id, canonical, planned, f"media-{batch['batch_id']}.json" if batch else None,
         batch["sha256"] if batch else None, count, status, now, batch_key, reason, wait_until),
    )


def _enqueue_on_stage(state, owner_id, batch):
    key, stored_at = batch["source_key"], batch["stored_at"]
    rows = state.conn.execute(
        "SELECT * FROM task_template WHERE owner_id=? AND enabled=1 AND deleted=0 AND kind='notice' "
        "AND BINARY JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(spec_json),spec_json,NULL),'$.data_source_key'))=BINARY ? "
        "AND JSON_TYPE(JSON_EXTRACT(IF(JSON_VALID(spec_json),spec_json,NULL),'$.auto_push_on_stage'))='BOOLEAN'",
        (owner_id, key),
    ).fetchall()
    planned = f"{stored_at}.{batch['batch_id'][:12]}"
    for row in rows:
        spec = config_for(state._deserialize_template_row(row))
        if not spec or not spec.get("auto_push_on_stage"):
            continue
        _log_job(state, row["template_id"], key, "once" if row["is_manual"] else stored_at[:10],
                 planned, batch, None, "media_staged", stored_at)


def close_changed_queue(state, template_id, existing, current, now_s):
    """与模板修改同事务提交，短时间停用再启用也不会恢复旧等待。"""
    previous = config_for(existing)
    if not previous:
        return
    spec = config_for(current) if current["enabled"] else None
    if not spec or spec["data_source_key"] != previous["data_source_key"]:
        condition, reason = "status IN ('media_waiting','media_staged')", "模板已停用或媒体数据源已变更"
    elif previous.get("auto_push_on_stage") and not spec.get("auto_push_on_stage"):
        condition, reason = "status='media_staged'", "模板已关闭新媒体包入库后自动推送"
    else:
        return
    state.conn.execute(
        f"UPDATE data_inbox_log SET status='skipped', error_msg=?, created_at=? WHERE template_id=? AND {condition}",
        (reason, now_s, template_id),
    )


def _skip_job(state, job, now_s, reason):
    state.conn.execute(
        "UPDATE data_inbox_log SET status='skipped', error_msg=?, created_at=? WHERE template_id=? AND planned_at=?",
        (reason, now_s, job["template_id"], job["planned_at"]),
    )
    state.conn.commit()
    return {"media_skipped": True}


def prepare_push(scheduler, template_id, now, *, scheduled_at=None, resume_waiting=False, staged_job_at=None,
                 actor="system", skip_completed=False):
    state, now_s = scheduler.state, format_dt(now)
    timed = scheduled_at is not None
    automatic = staged_job_at is not None
    manual = not (timed or automatic)
    planned = format_dt(scheduled_at) if timed else (staged_job_at or f"{now_s}.{uuid.uuid4().hex[:12]}")
    with state.lock, state.conn:
        # 定时、入库和手推按同一模板行串行准备。哈希检查和投递占位在同一事务内。
        row = state.conn.execute("SELECT * FROM task_template WHERE template_id=? AND deleted=0 FOR UPDATE",
                                 (template_id,)).fetchone()
        job = _job(state, template_id, planned) if not manual else None
        if resume_waiting or automatic:
            expected = "media_waiting" if resume_waiting else "media_staged"
            if not job or job["status"] != expected:
                return None
        elif job:
            return None
        if not row or not row["enabled"]:
            if job:
                return _skip_job(state, job, now_s, "模板已停用或删除")
            if not manual:
                return None
            raise BizError(404, "NOT_FOUND", "任务模板不存在或未启用")
        template = state._deserialize_template_row(row)
        spec = config_for(template)
        if not spec or (job and spec["data_source_key"] != job["source_key"]):
            if job:
                return _skip_job(state, job, now_s, "模板的媒体数据源已变更")
            if not manual:
                return None
            raise BizError(409, "DATA_INBOX_MEDIA_CHANGED", "媒体数据源配置已变更，请刷新后重试")
        if automatic and not spec.get("auto_push_on_stage"):
            return _skip_job(state, job, now_s, "模板已关闭新媒体包入库后自动推送")
        owner, key = template["owner_id"], spec["data_source_key"]
        canonical = job["period_key"] if job else ("once" if template["is_manual"] else planned[:10])
        wait_until = None
        if timed:
            from .scheduler import is_template_anchor_day
            if (template["is_manual"] or scheduled_at.strftime("%H:%M") not in (template["notice_times"] or [])
                    or not is_template_anchor_day(template, scheduled_at)):
                return _skip_job(state, job, now_s, "模板的定时计划已变更") if job else None
            cutoff = parse_dt(job["wait_until"]) if job else (
                parse_dt(planned) + timedelta(minutes=spec.get("media_wait_minutes", DEFAULT_WAIT_MINUTES)))
            wait_until = format_dt(cutoff)
        batch_id = job["file_name"][6:-5] if automatic else None
        batch = _batch(state, owner, key, batch_id, lock=True)
        try:
            state.require_data_inbox_notice_owner(key, state._active_inbox_token_admin(owner))
            _check_fresh(batch, spec, now)
            if timed and batch["stored_at"] >= wait_until:
                raise BizError(409, "DATA_INBOX_MEDIA_MISSING", "等待窗口内尚未入库新媒体包")
            if not manual and _media_hash_seen(state, template_id, batch["sha256"]):
                raise BizError(409, "DATA_INBOX_MEDIA_ALREADY_SENT", "媒体包内容已发送或正在投递，等待数据源更新")
            platform = scheduler._template_platform(template)
            if platform not in state._owner_allowed_platforms(owner) or not scheduler.supports_inbox_notice(platform):
                raise BizError(503, "PUSH_UNAVAILABLE", "当前办公软件平台的投递通道未就绪")
        except BizError as exc:
            if manual:
                raise
            reason = exc.message
            if timed and exc.code in WAIT_FOR_MEDIA:
                if now_s < wait_until:
                    if not job:
                        _log_job(state, template_id, key, canonical, planned, None, None, "media_waiting", now_s,
                                 reason=reason, wait_until=wait_until)
                        state.conn.commit()
                    return None
                minutes = int((cutoff - parse_dt(planned)).total_seconds() // 60)
                reason = f"超过 {minutes} 分钟等待窗口仍未收到新媒体包"
            if job:
                return _skip_job(state, job, now_s, reason)
            _log_job(state, template_id, key, canonical, planned, None, 0, "skipped", now_s,
                     reason=reason, wait_until=wait_until)
            state.conn.commit()
            return {"media_skipped": True}
        only_phones = None
        if skip_completed:
            deliverable = {member["phone"] for member in state.template_deliverable_members(template)}
            only_phones = deliverable - state.push_excluded_phones(template, canonical)
            if not only_phones:
                raise BizError(409, "ALL_SENT", "当前没有需要补发的可投递成员")
        if manual:
            state.check_manual_push_cooldown(template_id, actor=actor, now_dt=now)
        batch_key = scheduler._next_batch_period_key(template_id, canonical, now)
        deadline = format_dt(now + timedelta(hours=24))
        instances = state.ensure_template_instances(template_id, batch_key, deadline, now_s,
                                                   trigger_at=now_s, track_receipt=False, only_phones=only_phones)
        if job:
            state.conn.execute(
                "UPDATE data_inbox_log SET status='media_pending', file_name=?, sha256=?, row_count=?, "
                "batch_key=?, error_msg=NULL WHERE template_id=? AND planned_at=?",
                (f"media-{batch['batch_id']}.json", batch["sha256"], len(instances), batch_key, template_id, planned),
            )
        else:
            _log_job(state, template_id, key, canonical, planned, batch, len(instances), "media_pending", now_s,
                     batch_key=batch_key)
        state.conn.commit()
        return {"template_id": template_id, "media_planned_at": planned, "period_key": batch_key,
                "pushed_at": now_s, "deadline_at": deadline, "new_batch": True,
                "instance_count": len(instances), "skip_completed": skip_completed, "auto_on_stage": automatic}


def _fully_delivered(state, job):
    return state.conn.execute(
        "SELECT COUNT(DISTINCT i.id) n FROM task_instance i JOIN reminder_log r ON r.instance_id=i.id "
        "WHERE i.template_id=? AND i.period_key=? "
        "AND r.kind IN ('inbox_image_end','inbox_media_end','inbox_link_end') AND r.result='sent'",
        (job["template_id"], job["batch_key"]),
    ).fetchone()["n"]


def _finish_job(state, job, delivered, reason=None):
    total = job["row_count"] or 0
    state.conn.execute(
        "UPDATE data_inbox_log SET status=?,error_msg=?,created_at=? WHERE template_id=? AND planned_at=?",
        ("success" if delivered == total and not reason else "failed",
         reason or (f"完整送达 {delivered}/{total} 人" if delivered < total else None),
         state.now_str(), job["template_id"], job["planned_at"]),
    )


def execute_push(scheduler, template_id, prep, now):
    state, planned = scheduler.state, prep["media_planned_at"]
    stats = {"sent": 0, "failed": 0, "skipped": 0, "missed": 0, "pushed_instances": 0}
    lock = scheduler._broadcast_push_locks.setdefault(template_id, Lock())
    with lock:
        with state.lock, state.conn:
            job = _job(state, template_id, planned)
            if not job or job["status"] != "media_pending":
                return stats
            claimed = state.conn.execute(
                "UPDATE data_inbox_log SET status='media_sending' WHERE template_id=? AND planned_at=? "
                "AND status='media_pending'", (template_id, planned),
            ).rowcount
            state.conn.commit()
        if not claimed:
            return stats

        reason = None
        try:
            template = state.get_template(template_id)
            spec = config_for(template) if template else None
            if not template or not template["enabled"] or not spec or spec["data_source_key"] != job["source_key"]:
                raise BizError(409, "DATA_INBOX_MEDIA_CHANGED", "模板已停用或媒体数据源已变更")
            if prep.get("auto_on_stage") and not spec.get("auto_push_on_stage"):
                raise BizError(409, "DATA_INBOX_MEDIA_CHANGED", "模板已关闭新媒体包入库后自动推送")
            if not re.fullmatch(r"media-[a-f0-9]{32}\.json", job["file_name"] or ""):
                raise OSError("媒体包引用无效")
            batch_id = job["file_name"][6:-5]
            owner, key = template["owner_id"], job["source_key"]
            with state.lock:
                batch = _batch(state, owner, key, batch_id)
            _check_fresh(batch, spec, now)
            if batch["sha256"] != job["sha256"]:
                raise OSError("媒体包与投递记录不一致")
            items = _items(batch)
            for item in items:
                path = _batch_path(state, owner, key, batch_id, item["file"])
                with path.open("rb") as stream:
                    raw = stream.read(MAX_MEDIA_BYTES + 1)
                if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
                    raise OSError("附件与入库记录不一致")
                item["path"] = str(path)
            stats["pushed_instances"] = scheduler.deliver_inbox_notice(job, items, now, stats,
                                                                       push_note=prep.get("push_note", ""))
        except BizError as exc:
            reason = exc.message
        except Exception:
            reason = "媒体包读取或投递失败，请核对入库内容与投递日志"
            logger.exception("动态媒体批次投递失败 template=%s", template_id)
        with state.lock, state.conn:
            if reason:
                stats["pushed_instances"] = _fully_delivered(state, job)
                stats["failed"] = max(stats["failed"], job["row_count"] - stats["pushed_instances"])
            _finish_job(state, job, stats["pushed_instances"], reason)
            state.conn.commit()
    return stats


def _deliver_prepared(scheduler, template_id, prep, now, stats):
    if not prep:
        return
    if prep.get("media_skipped"):
        stats["skipped"] += 1
        return
    stats["generated_instances"] += prep["instance_count"]
    result = execute_push(scheduler, template_id, prep, now)
    for key in ("sent", "failed", "skipped", "missed"):
        stats[key] += result[key]


def dispatch_queued(scheduler, now, stats, *, source_key=None, owner_id=None):
    """主动唤醒和定时兜底都从已提交的队列恢复，优先处理定时等待。"""
    sql = "SELECT j.template_id,j.planned_at,j.status FROM data_inbox_log j"
    condition = " WHERE j.status IN ('media_waiting','media_staged')"
    params = ()
    if source_key is not None:
        sql += " JOIN task_template t ON t.template_id=j.template_id"
        condition += " AND BINARY j.source_key=BINARY ? AND t.owner_id=?"
        params = (source_key, owner_id)
    with scheduler.state.lock:
        jobs = scheduler.state.conn.execute(
            sql + condition + " ORDER BY (j.status='media_waiting') DESC, j.planned_at, j.template_id", params,
        ).fetchall()
    for job in jobs:
        template_id, planned = job["template_id"], job["planned_at"]
        try:
            if job["status"] == "media_waiting":
                prep = prepare_push(scheduler, template_id, now, scheduled_at=parse_dt(planned), resume_waiting=True)
            else:
                prep = prepare_push(scheduler, template_id, now, staged_job_at=planned)
            _deliver_prepared(scheduler, template_id, prep, now, stats)
        except Exception:
            logger.exception("媒体调度队列处理失败 template=%s planned_at=%s", template_id, planned)


def wake_source(scheduler, key, owner_id):
    stats = dict.fromkeys(("generated_instances", "sent", "failed", "skipped", "missed"), 0)
    try:
        dispatch_queued(scheduler, scheduler.now(), stats, source_key=key, owner_id=owner_id)
    except Exception:
        logger.exception("媒体入库唤醒失败 source_key=%s", key)


def dispatch_scheduled(scheduler, template, now, stats):
    max_delay = max(scheduler.COMPENSATION_WINDOW_SECONDS, config_for(template).get(
        "media_wait_minutes", DEFAULT_WAIT_MINUTES) * 60)
    template_id = template["template_id"]
    for at in sorted(template["notice_times"] or []):
        planned = scheduler._build_planned_dt(now, at)
        if not 0 <= (now - planned).total_seconds() <= max_delay:
            continue
        prep = prepare_push(scheduler, template_id, now, scheduled_at=planned)
        _deliver_prepared(scheduler, template_id, prep, now, stats)


def fail_interrupted_pushes(state):
    """服务启动只收口旧进程的未完成任务，保留发送占位和历史记录。"""
    with state.lock, state.conn:
        rows = state.conn.execute(
            "SELECT * FROM data_inbox_log WHERE status IN ('media_pending','media_sending','queued','sending') "
            "AND (file_name LIKE 'media-%' OR file_name LIKE 'notice-%') FOR UPDATE"
        ).fetchall()
        for job in rows:
            _finish_job(state, job, _fully_delivered(state, job), "服务重启或接入模式升级，未完成投递已中止")
        if rows:
            state.conn.commit()


def cleanup_media_batches(state):
    cutoff = format_dt(parse_dt(state.now_str()) - timedelta(days=7))
    with state.lock, state.conn:
        rows = state.conn.execute(
            "SELECT b.* FROM data_inbox_media_batch b WHERE b.stored_at < ? "
            "AND EXISTS (SELECT 1 FROM data_inbox_media_batch newer WHERE newer.owner_id=b.owner_id "
            "AND newer.source_key=b.source_key AND newer.id>b.id) "
            "AND NOT EXISTS (SELECT 1 FROM data_inbox_log j WHERE j.file_name=CONCAT('media-',b.batch_id,'.json') "
            "AND j.status IN ('media_staged','media_pending','media_sending')) ORDER BY b.stored_at,b.id LIMIT 200 FOR UPDATE",
            (cutoff,),
        ).fetchall()
        # 候选查询等行锁期间可能已有准备事务提交，删除前用当前读再确认引用。
        rows = [row for row in rows if not state.conn.execute(
            "SELECT 1 FROM data_inbox_log WHERE file_name=? AND status IN ('media_staged','media_pending','media_sending') "
            "LIMIT 1 FOR UPDATE", (f"media-{row['batch_id']}.json",),
        ).fetchone()]
        if rows:
            state.conn.executemany("DELETE FROM data_inbox_media_batch WHERE id=?", [(row["id"],) for row in rows])
            state.conn.commit()
    for row in rows:
        try:
            _remove_batch_files(_batch_path(state, row["owner_id"], row["source_key"], row["batch_id"]))
        except (BizError, OSError):
            logger.exception("历史媒体包文件清理失败 batch=%s", row["batch_id"])
    return len(rows)
