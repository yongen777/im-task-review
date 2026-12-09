"""持久化知识库异步 OCR 预处理任务与临时文件治理。"""
from __future__ import annotations

import logging
import re
import secrets
import shutil
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from ..config import format_dt
from ..state import StateStore
from .storage import KnowledgeBotStore, _table_exists

logger = logging.getLogger(__name__)

OCR_DOC_ID_PREFIX = "ocr_"
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TABLE = "kb_ocr_job"
_CREATE = """
CREATE TABLE IF NOT EXISTS kb_ocr_job (
    job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
    engine_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    actor VARCHAR(128) NOT NULL,
    orig_filename VARCHAR(255) NOT NULL,
    target_filename VARCHAR(255) NOT NULL,
    ocr_mode VARCHAR(16) NOT NULL,
    replace_document_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
    uploaded_document_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
    upload_started_at VARCHAR(32) NOT NULL DEFAULT '',
    status VARCHAR(32) NOT NULL,
    total_pages INT NOT NULL DEFAULT 0,
    done_pages INT NOT NULL DEFAULT 0,
    progress TINYINT UNSIGNED NOT NULL DEFAULT 0,
    error VARCHAR(512) DEFAULT NULL,
    created_at VARCHAR(32) NOT NULL,
    updated_at VARCHAR(32) NOT NULL,
    KEY ix_kb_ocr_engine_source (engine_key, source_id),
    KEY ix_kb_ocr_updated_at (updated_at)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


@dataclass(frozen=True)
class OcrJob:
    job_id: str
    engine_key: str
    source_id: str
    actor: str
    orig_filename: str
    target_filename: str
    ocr_mode: str
    replace_document_id: str = ""
    uploaded_document_id: str = ""
    upload_started_at: str = ""
    status: str = "ocr_pending"
    total_pages: int = 0
    done_pages: int = 0
    progress: int = 0
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def virtual_document_id(self) -> str:
        return f"{OCR_DOC_ID_PREFIX}{self.job_id}"


def new_ocr_job_id() -> str:
    return secrets.token_hex(12)


def extract_ocr_job_id(document_id: str) -> str | None:
    if not document_id.startswith(OCR_DOC_ID_PREFIX):
        return None
    job_id = document_id[len(OCR_DOC_ID_PREFIX):]
    return job_id if _JOB_ID_RE.fullmatch(job_id) else None


def ocr_tmp_root(data_dir: Path) -> Path:
    return data_dir / "kb_ocr_tmp"


def ocr_job_dir(data_dir: Path, job_id: str) -> Path:
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("invalid ocr job_id")
    return ocr_tmp_root(data_dir) / job_id


def remove_job_dir(data_dir: Path, job_id: str) -> None:
    try:
        target = ocr_job_dir(data_dir, job_id)
    except ValueError:
        return
    try:
        if target.is_symlink():
            return
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
    except OSError:
        logger.warning("清理 OCR 临时目录失败 job_id=%s", job_id)


def ocr_job_document_view(job: OcrJob) -> dict:
    stage = "ocr_converting" if job.status in {"ocr_pending", "ocr_processing"} else "ocr_failed"
    return {
        "id": job.virtual_document_id,
        "source_id": job.source_id,
        "filename": job.orig_filename,
        "status": job.status,
        "size_bytes": None,
        "chunk_count": None,
        "event_count": None,
        "error": job.error,
        "updated_at": job.updated_at or job.created_at,
        "progress": job.progress,
        "processing_stage": stage,
        "deletion_job": None,
        "warning": None,
        "replacement": None,
        "ocr": {
            "mode": job.ocr_mode,
            "target_filename": job.target_filename,
            "done_pages": job.done_pages,
            "total_pages": job.total_pages,
            "replace_document_id": job.replace_document_id or None,
        },
    }


class OcrJobStore:
    def __init__(self, repository: KnowledgeBotStore) -> None:
        self.repository = repository
        self.state = repository.state
        self._ready = False

    def _ensure_table_unlocked(self, conn) -> None:
        if not self._ready:
            conn.execute(_CREATE)
            existing_cols = {
                row["COLUMN_NAME"]
                for row in conn.execute(
                    "SELECT COLUMN_NAME FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = 'kb_ocr_job'"
                ).fetchall()
            }
            if "uploaded_document_id" not in existing_cols:
                conn.execute(
                    "ALTER TABLE kb_ocr_job ADD COLUMN uploaded_document_id "
                    "VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT ''"
                )
            if "upload_started_at" not in existing_cols:
                conn.execute(
                    "ALTER TABLE kb_ocr_job ADD COLUMN upload_started_at "
                    "VARCHAR(32) NOT NULL DEFAULT ''"
                )
            # 每次初始化均幂等回填升级前已走到上传阶段（progress >= 95 且尚无 uploaded_document_id）的旧行；
            # 使用 created_at 作最保守下界，既不怕 ALTER TABLE 隐式提交后中断，也不受旧版恢复改写 updated_at 影响。
            conn.execute(
                "UPDATE kb_ocr_job "
                "SET upload_started_at = created_at "
                "WHERE uploaded_document_id = '' AND progress >= 95 AND upload_started_at = ''"
            )
            self._ready = True

    def _ensure_existing_table_unlocked(self, conn) -> bool:
        """若表已存在则确保完成全部列迁移后再置 _ready=True；绝不跳过列迁移。"""
        if self._ready:
            return True
        if not _table_exists(conn, _TABLE):
            return False
        self._ensure_table_unlocked(conn)
        return True

    def list_jobs(self, engine_key: str, source_id: str | None = None) -> list[OcrJob]:
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return []
            sql = (
                "SELECT job_id, engine_key, source_id, actor, orig_filename, target_filename, ocr_mode, "
                "replace_document_id, uploaded_document_id, upload_started_at, status, total_pages, "
                "done_pages, progress, error, created_at, updated_at FROM kb_ocr_job WHERE engine_key = ?"
            )
            params: tuple = (engine_key,)
            if source_id is not None:
                sql += " AND source_id = ?"
                params = (engine_key, source_id)
            sql += " ORDER BY created_at DESC, job_id DESC"
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
        return [OcrJob(**row) for row in rows]

    def get(self, engine_key: str, source_id: str, job_id: str) -> OcrJob | None:
        if not _JOB_ID_RE.fullmatch(job_id):
            return None
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return None
            row = conn.execute(
                "SELECT job_id, engine_key, source_id, actor, orig_filename, target_filename, ocr_mode, "
                "replace_document_id, uploaded_document_id, upload_started_at, status, total_pages, "
                "done_pages, progress, error, created_at, updated_at "
                "FROM kb_ocr_job WHERE job_id = ? AND engine_key = ? AND source_id = ?",
                (job_id, engine_key, source_id),
            ).fetchone()
            conn.commit()
        return OcrJob(**row) if row else None

    def create(self, job: OcrJob) -> OcrJob:
        now_s = self.state.now_str()
        stored = OcrJob(
            **{**job.__dict__, "created_at": job.created_at or now_s, "updated_at": job.updated_at or now_s}
        )
        conn = self.state.conn
        with self.state.lock, conn:
            self._ensure_table_unlocked(conn)
            conn.execute(
                "INSERT INTO kb_ocr_job (job_id, engine_key, source_id, actor, orig_filename, target_filename, "
                "ocr_mode, replace_document_id, uploaded_document_id, upload_started_at, status, total_pages, "
                "done_pages, progress, error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (stored.job_id, stored.engine_key, stored.source_id, stored.actor, stored.orig_filename,
                 stored.target_filename, stored.ocr_mode, stored.replace_document_id, stored.uploaded_document_id,
                 stored.upload_started_at, stored.status, stored.total_pages, stored.done_pages, stored.progress,
                 stored.error, stored.created_at, stored.updated_at),
            )
            conn.commit()
        return stored

    def mark_upload_started(self, job_id: str) -> str:
        """持久化记录最早一次发起 SAG 上传 POST 的时刻，保留已有更早值不缩窄对账窗口。"""
        now_s = self.state.now_str()
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return now_s
            conn.execute(
                "UPDATE kb_ocr_job "
                "SET upload_started_at = CASE WHEN upload_started_at <> '' THEN upload_started_at ELSE ? END, "
                "updated_at = ? WHERE job_id = ?",
                (now_s, now_s, job_id),
            )
            row = conn.execute(
                "SELECT upload_started_at FROM kb_ocr_job WHERE job_id = ?", (job_id,),
            ).fetchone()
            conn.commit()
        return (row["upload_started_at"] if row and row["upload_started_at"] else now_s)

    def clear_upload_started(self, job_id: str) -> bool:
        """仅在确认未发出有效上传请求（如 401 刷新令牌超时）时回滚刚打上的上传标记。"""
        now_s = self.state.now_str()
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return False
            res = conn.execute(
                "UPDATE kb_ocr_job SET upload_started_at = '', updated_at = ? "
                "WHERE job_id = ? AND uploaded_document_id = ''",
                (now_s, job_id),
            )
            conn.commit()
            return res.rowcount > 0

    def mark_uploaded(self, job_id: str, document_id: str) -> bool:
        now_s = self.state.now_str()
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return False
            res = conn.execute(
                "UPDATE kb_ocr_job SET uploaded_document_id = ?, updated_at = ? WHERE job_id = ?",
                (document_id, now_s, job_id),
            )
            conn.commit()
            return res.rowcount > 0

    def claim_retry(self, engine_key: str, source_id: str, job_id: str) -> OcrJob | None:
        """原子抢占 failed 状态任务进入重试，避免与凌晨清理并发竞争同一行。"""
        if not _JOB_ID_RE.fullmatch(job_id):
            return None
        now_s = self.state.now_str()
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return None
            res = conn.execute(
                "UPDATE kb_ocr_job SET status = 'ocr_pending', error = NULL, updated_at = ? "
                "WHERE job_id = ? AND engine_key = ? AND source_id = ? AND status = 'failed'",
                (now_s, job_id, engine_key, source_id),
            )
            if res.rowcount != 1:
                conn.commit()
                return None
            row = conn.execute(
                "SELECT job_id, engine_key, source_id, actor, orig_filename, target_filename, ocr_mode, "
                "replace_document_id, uploaded_document_id, upload_started_at, status, total_pages, "
                "done_pages, progress, error, created_at, updated_at FROM kb_ocr_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            conn.commit()
        return OcrJob(**row) if row else None

    def update_state(
        self, job_id: str, *, status: str, total_pages: int | None = None,
        done_pages: int | None = None, progress: int | None = None, error: str | None = None,
    ) -> bool:
        now_s = self.state.now_str()
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return False
            fields = ["status = ?", "error = ?", "updated_at = ?"]
            params: list = [status, (error[:500] if error else None), now_s]
            if total_pages is not None:
                fields.append("total_pages = ?")
                params.append(max(0, int(total_pages)))
            if done_pages is not None:
                fields.append("done_pages = ?")
                params.append(max(0, int(done_pages)))
            if progress is not None:
                fields.append("progress = ?")
                params.append(max(0, min(100, int(progress))))
            params.append(job_id)
            res = conn.execute(f"UPDATE kb_ocr_job SET {', '.join(fields)} WHERE job_id = ?", tuple(params))
            conn.commit()
            return res.rowcount > 0

    def delete(self, job_id: str) -> bool:
        remove_job_dir(self.state.data_dir, job_id)
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return False
            res = conn.execute("DELETE FROM kb_ocr_job WHERE job_id = ?", (job_id,))
            conn.commit()
        return res.rowcount > 0

    def delete_for_source(self, engine_key: str, source_id: str) -> int:
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return 0
            rows = conn.execute(
                "SELECT job_id FROM kb_ocr_job WHERE engine_key = ? AND source_id = ?",
                (engine_key, source_id),
            ).fetchall()
            if not rows:
                conn.commit()
                return 0
            conn.execute("DELETE FROM kb_ocr_job WHERE engine_key = ? AND source_id = ?", (engine_key, source_id))
            conn.commit()
        for row in rows:
            remove_job_dir(self.state.data_dir, row["job_id"])
        return len(rows)

    def fail_interrupted_jobs(self, engine_key: str) -> int:
        """进程启动时把上次中断遗留的处理中 OCR 任务标记为失败，便于管理员一键重试。"""
        now_s = self.state.now_str()
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ensure_existing_table_unlocked(conn):
                return 0
            res = conn.execute(
                "UPDATE kb_ocr_job SET status = 'failed', error = ?, updated_at = ? "
                "WHERE engine_key = ? AND status IN ('ocr_pending', 'ocr_processing')",
                ("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理", now_s, engine_key),
            )
            conn.commit()
            return res.rowcount


def cleanup_expired_ocr_jobs(state: StateStore, retain_days: int = 7) -> int:
    """清理超期未处理的失败 OCR 任务及孤儿临时目录（按条件行级删除，防与重试并发竞争）。"""
    cutoff = format_dt(state.now() - timedelta(days=max(1, int(retain_days))))
    removed = 0
    active_ids: set[str] = set()
    claimed_expired_ids: list[str] = []
    conn = state.conn
    with state.lock, conn:
        if _table_exists(conn, _TABLE):
            rows = conn.execute("SELECT job_id, status, updated_at FROM kb_ocr_job").fetchall()
            candidate_ids = []
            for row in rows:
                if row["status"] == "failed" and (row["updated_at"] or "") < cutoff:
                    candidate_ids.append(row["job_id"])
                else:
                    active_ids.add(row["job_id"])
            for job_id in candidate_ids:
                res = conn.execute(
                    "DELETE FROM kb_ocr_job WHERE job_id = ? AND status = 'failed' AND updated_at < ?",
                    (job_id, cutoff),
                )
                if res.rowcount == 1:
                    claimed_expired_ids.append(job_id)
                else:
                    active_ids.add(job_id)
            conn.commit()
    for job_id in claimed_expired_ids:
        remove_job_dir(state.data_dir, job_id)
        removed += 1

    root = ocr_tmp_root(state.data_dir)
    if root.exists() and not root.is_symlink() and root.is_dir():
        cutoff_ts = (state.now() - timedelta(days=max(1, int(retain_days)))).timestamp()
        for entry in root.iterdir():
            if entry.is_symlink():
                continue
            if entry.name in active_ids:
                continue
            try:
                if entry.stat().st_mtime < cutoff_ts:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink()
                    removed += 1
            except OSError:
                continue
    return removed
