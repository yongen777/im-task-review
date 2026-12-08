"""持久化需要等待 SAG 完成的信源删除和文档替换。"""
from __future__ import annotations

from dataclasses import dataclass

from .storage import KnowledgeBotStore, _table_exists

_TABLE = "kb_management_operation"
_CREATE = """
CREATE TABLE IF NOT EXISTS kb_management_operation (
    engine_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    document_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    actor VARCHAR(128) NOT NULL,
    filename VARCHAR(255) NOT NULL,
    new_document_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    job_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    error VARCHAR(512) DEFAULT NULL,
    PRIMARY KEY (engine_key, source_id, document_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


@dataclass(frozen=True)
class Operation:
    engine_key: str
    source_id: str
    document_id: str
    actor: str
    filename: str = ""
    new_document_id: str = ""
    job_id: str = ""
    error: str | None = None


class ManagementStore:
    def __init__(self, repository: KnowledgeBotStore) -> None:
        self.repository = repository
        self.state = repository.state
        self._ready = False

    def operations(self, engine_key: str, source_id: str | None = None) -> list[Operation]:
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ready:
                self._ready = _table_exists(conn, _TABLE)
            if not self._ready:
                return []
            rows = conn.execute(
                "SELECT engine_key, source_id, document_id, actor, filename, new_document_id, job_id, error "
                "FROM kb_management_operation WHERE engine_key = ?" +
                (" AND source_id = ?" if source_id is not None else ""),
                (engine_key, source_id) if source_id is not None else (engine_key,),
            ).fetchall()
            conn.commit()
        return [Operation(**row) for row in rows]

    def save(self, operation: Operation, action: str | None = None) -> None:
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ready:
                conn.execute(_CREATE)
                self._ready = True
            conn.execute(
                "INSERT INTO kb_management_operation "
                "(engine_key, source_id, document_id, actor, filename, new_document_id, job_id, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON DUPLICATE KEY UPDATE actor = VALUES(actor), "
                "filename = VALUES(filename), new_document_id = VALUES(new_document_id), "
                "job_id = VALUES(job_id), error = VALUES(error)",
                (operation.engine_key, operation.source_id, operation.document_id, operation.actor,
                 operation.filename, operation.new_document_id, operation.job_id, operation.error),
            )
            if action:
                self._audit(operation, action)
            conn.commit()

    def save_if_absent(self, operation: Operation, action: str | None = None) -> bool:
        """条件登记替换任务：仅当无进行中或已存在的同键记录时写入，防止覆盖并发替换。"""
        conn = self.state.conn
        with self.state.lock, conn:
            if not self._ready:
                conn.execute(_CREATE)
                self._ready = True
            res = conn.execute(
                "INSERT IGNORE INTO kb_management_operation "
                "(engine_key, source_id, document_id, actor, filename, new_document_id, job_id, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (operation.engine_key, operation.source_id, operation.document_id, operation.actor,
                 operation.filename, operation.new_document_id, operation.job_id, operation.error),
            )
            inserted = res.rowcount == 1
            if inserted and action:
                self._audit(operation, action)
            conn.commit()
            return inserted

    def finish(self, operation: Operation) -> None:
        if not operation.document_id:
            self.repository.init_schema()
        conn = self.state.conn
        with self.state.lock, conn:
            if operation.document_id:
                self._audit(operation, "kb.document.replace.completed")
                conn.execute(
                    "DELETE FROM kb_management_operation WHERE engine_key = ? AND source_id = ? AND document_id = ?",
                    (operation.engine_key, operation.source_id, operation.document_id),
                )
            else:
                self._audit(operation, "kb.source.delete.completed")
                conn.execute("DELETE FROM kb_source_scope WHERE source_id = ?", (operation.source_id,))
                # 一期启动兼容逻辑会补迁旧授权，同步清掉该信源的旧行。
                if _table_exists(conn, "kb_source_grant"):
                    conn.execute("DELETE FROM kb_source_grant WHERE source_id = ?", (operation.source_id,))
                conn.execute("DELETE FROM kb_management_operation WHERE engine_key = ? AND source_id = ?",
                             (operation.engine_key, operation.source_id))
            conn.commit()

    def _audit(self, operation: Operation, action: str) -> None:
        detail = {"source_id": operation.source_id}
        if operation.document_id:
            detail.update(document_id=operation.document_id, filename=operation.filename,
                          new_document_id=operation.new_document_id)
        self.state._insert_audit_unlocked(operation.actor, action, "kb_source", operation.source_id, detail)
