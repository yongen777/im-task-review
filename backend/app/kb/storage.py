"""知识库授权及问答记录。仅在独立机器人启用时初始化。"""
from __future__ import annotations

import json

from ..state import StateStore

# 两个 utf8mb4 主键列最宽 768 字节，MySQL 5.7 的 COMPACT 行格式只允许 767。
_CREATE_GRANTS = """
CREATE TABLE IF NOT EXISTS kb_source_grant (
    role_id VARCHAR(64) NOT NULL,
    source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    PRIMARY KEY (role_id, source_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_CREATE_LOG = """
CREATE TABLE IF NOT EXISTS kb_question_log (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    created_at VARCHAR(32) NOT NULL,
    question_length SMALLINT UNSIGNED NOT NULL,
    elapsed_ms INT UNSIGNED NOT NULL DEFAULT 0,
    source_ids JSON NOT NULL,
    status VARCHAR(24) NOT NULL,
    UNIQUE KEY uk_kb_event (event_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


class KnowledgeBotStore:
    def __init__(self, state: StateStore) -> None:
        self.state = state

    def init_schema(self) -> None:
        conn = self.state.conn
        with self.state.lock, conn:
            conn.execute(_CREATE_GRANTS)
            conn.execute(_CREATE_LOG)

    def grants(self) -> list[dict]:
        with self.state.lock:
            rows = self.state.conn.execute(
                "SELECT g.role_id, g.source_id FROM kb_source_grant g "
                "LEFT JOIN role r ON r.role_id = g.role_id AND r.platform = 'zdxlz' "
                "WHERE g.role_id = '' OR r.role_id IS NOT NULL ORDER BY g.role_id, g.source_id"
            ).fetchall()
        return [{"role_id": row["role_id"] or None, "source_id": row["source_id"]} for row in rows]

    def replace_grants(self, role_id: str | None, source_ids: list[str], actor: str) -> None:
        conn = self.state.conn
        scope_id = role_id or ""
        with self.state.lock, conn:
            conn.execute("DELETE FROM kb_source_grant WHERE role_id = ?", (scope_id,))
            if source_ids:
                conn.executemany(
                    "INSERT INTO kb_source_grant(role_id, source_id) VALUES (?, ?)",
                    [(scope_id, source_id) for source_id in sorted(set(source_ids))],
                )
            self.state.write_audit(actor, "kb.grants.replace", "kb_scope", role_id,
                                   {"source_ids": sorted(set(source_ids))})
            conn.commit()

    def access(self, user_id: str, union_id: str) -> tuple[str | None, list[str]]:
        conn = self.state.conn
        with self.state.lock, conn:
            bindings = conn.execute(
                "SELECT DISTINCT phone FROM delivery_target "
                "WHERE platform = 'zdxlz' AND usable = 1 AND external_id IN (?, ?) AND ("
                "(external_type = 'user' AND BINARY external_id = BINARY ?) OR "
                "(external_type = 'union_id' AND BINARY external_id = BINARY ?))",
                (user_id, union_id, user_id, union_id),
            ).fetchall()
            if len(bindings) != 1:
                return None, []
            phone = bindings[0]["phone"]
            rows = conn.execute(
                "SELECT DISTINCT g.source_id FROM member m "
                "JOIN role r ON r.role_id = m.role_id AND r.owner_id = m.owner_id "
                "LEFT JOIN kb_source_grant g ON (g.role_id = '' OR g.role_id = r.role_id) "
                "WHERE m.phone = ? AND m.enabled = 1 AND m.is_left_org = 0 "
                "AND r.platform = 'zdxlz' ORDER BY g.source_id",
                (phone,),
            ).fetchall()
            return phone, [row["source_id"] for row in rows if row["source_id"]]

    def claim(self, event_hash: str, question_length: int) -> bool:
        # 独立事务先提交唯一键，成功后才允许问答或发送。
        conn = self.state.conn
        with self.state.lock, conn:
            result = conn.execute(
                "INSERT IGNORE INTO kb_question_log(event_hash, created_at, question_length, source_ids, status) "
                "VALUES (?, ?, ?, '[]', 'processing')",
                (event_hash, self.state.now_str(), question_length),
            )
            conn.commit()
            return result.rowcount == 1

    def finish(self, event_hash: str, status: str, elapsed_ms: int, source_ids: list[str]) -> None:
        conn = self.state.conn
        with self.state.lock, conn:
            conn.execute(
                "UPDATE kb_question_log SET status = ?, elapsed_ms = ?, source_ids = ? WHERE event_hash = ?",
                (status, elapsed_ms, json.dumps(source_ids, ensure_ascii=False), event_hash),
            )
            conn.commit()

    def recent(self) -> list[dict]:
        with self.state.lock:
            rows = self.state.conn.execute(
                "SELECT created_at, question_length, elapsed_ms, source_ids, status "
                "FROM kb_question_log ORDER BY id DESC LIMIT 50"
            ).fetchall()
        return [
            {"created_at": row["created_at"], "summary": f'问题 · {row["question_length"]} 字',
             "elapsed_ms": row["elapsed_ms"], "source_ids": json.loads(row["source_ids"]), "status": row["status"]}
            for row in rows
        ]
