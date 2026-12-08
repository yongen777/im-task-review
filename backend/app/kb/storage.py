"""知识库信源范围及消息去重。"""
from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from threading import Lock

from ..config import format_dt, parse_dt
from ..state import StateStore

_CREATE_SCOPE = """
CREATE TABLE IF NOT EXISTS kb_source_scope (
    source_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
    mode ENUM('all_except', 'allow_only') NOT NULL,
    departments JSON NOT NULL,
    roles JSON NOT NULL,
    members JSON NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_CREATE_LOG = """
CREATE TABLE IF NOT EXISTS kb_question_log (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    created_at VARCHAR(32) NOT NULL,
    UNIQUE KEY uk_kb_event (event_hash),
    KEY ix_kb_event_created_at (created_at)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""
_CREATE_SNAPSHOT = """
CREATE TABLE IF NOT EXISTS kb_answer_snapshot (
    token VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
    owner_phone VARCHAR(32) NOT NULL DEFAULT '',
    source_ids_json JSON NOT NULL,
    question TEXT NOT NULL,
    answer_text MEDIUMTEXT NOT NULL,
    references_json JSON NOT NULL,
    created_at VARCHAR(32) NOT NULL,
    expires_at VARCHAR(32) NOT NULL,
    KEY ix_kb_snapshot_expires_at (expires_at)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def department_path(path: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in path.replace("|", "/").split("/") if part.strip())


@dataclass(frozen=True)
class MemberScope:
    phone: str
    departments: set[tuple[str, ...]]
    role_ids: frozenset[str] = frozenset()


def _default_scope() -> dict:
    return {"mode": "allow_only", "departments": [], "roles": [], "members": []}


def _decode_scope(row) -> dict:
    raw_roles = row.get("roles") if isinstance(row, dict) else row["roles"]
    return {
        "mode": row["mode"],
        "departments": json.loads(row["departments"]),
        "roles": json.loads(raw_roles) if raw_roles else [],
        "members": json.loads(row["members"]),
    }


def _table_exists(conn, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = ?",
        (name,),
    ).fetchone())


class KnowledgeBotStore:
    def __init__(self, state: StateStore) -> None:
        self.state = state
        self._schema_lock = Lock()
        self._initialized = False

    def init_schema(self) -> None:
        with self._schema_lock:
            if self._initialized:
                return
            conn = self.state.conn
            with self.state.lock, conn:
                conn.execute(_CREATE_SCOPE)
                scope_columns = {row["name"]: row["nullable"] for row in conn.execute(
                    "SELECT COLUMN_NAME AS name, IS_NULLABLE AS nullable FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = 'kb_source_scope'"
                ).fetchall()}
                if "roles" not in scope_columns:
                    # MySQL 5.7 的 JSON 列不支持 DEFAULT，先补齐旧行再收紧约束。
                    conn.execute("ALTER TABLE kb_source_scope ADD roles JSON NULL AFTER departments")
                if scope_columns.get("roles") != "NO":
                    conn.execute("UPDATE kb_source_scope SET roles = '[]' WHERE roles IS NULL")
                    conn.execute("ALTER TABLE kb_source_scope MODIFY roles JSON NOT NULL")
                conn.execute(_CREATE_LOG)
                conn.execute(_CREATE_SNAPSHOT)
                snapshot_columns = {row["name"]: row["nullable"] for row in conn.execute(
                    "SELECT COLUMN_NAME AS name, IS_NULLABLE AS nullable FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = 'kb_answer_snapshot'"
                ).fetchall()}
                if "owner_phone" not in snapshot_columns:
                    conn.execute("ALTER TABLE kb_answer_snapshot ADD owner_phone VARCHAR(32) NOT NULL DEFAULT ''")
                if "source_ids_json" not in snapshot_columns:
                    # MySQL 5.7 的 JSON 列不支持 DEFAULT，先补齐旧行再收紧约束。
                    conn.execute("ALTER TABLE kb_answer_snapshot ADD source_ids_json JSON NULL")
                if snapshot_columns.get("source_ids_json") != "NO":
                    conn.execute("UPDATE kb_answer_snapshot SET source_ids_json = '[]' WHERE source_ids_json IS NULL")
                    conn.execute("ALTER TABLE kb_answer_snapshot MODIFY source_ids_json JSON NOT NULL")
                old_log = conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kb_question_log' AND column_name = 'question_length'"
                ).fetchone()
                if old_log:
                    conn.execute(
                        "ALTER TABLE kb_question_log ROW_FORMAT=DYNAMIC, DROP COLUMN question_length, "
                        "DROP COLUMN elapsed_ms, DROP COLUMN source_ids, DROP COLUMN status, "
                        "ADD INDEX ix_kb_event_created_at (created_at)"
                    )
                if _table_exists(conn, "kb_source_grant"):
                    self._migrate_grants(conn)
                conn.commit()
            self._initialized = True

    def _migrate_grants(self, conn) -> None:
        # 生效过的角色授权迁移为成员白名单。保留旧表，已保存的范围始终优先。
        rows = conn.execute(
            "SELECT g.source_id, g.role_id, m.phone, m.name FROM kb_source_grant g "
            "LEFT JOIN role r ON r.role_id = g.role_id AND r.platform = 'zdxlz' "
            "LEFT JOIN member m ON m.role_id = r.role_id AND m.owner_id = r.owner_id "
            "LEFT JOIN kb_source_scope s ON s.source_id = g.source_id WHERE s.source_id IS NULL "
            "ORDER BY g.source_id, g.role_id, m.id"
        ).fetchall()
        global_sources = {row["source_id"] for row in rows if not row["role_id"]}
        by_source: dict[str, dict[str, str]] = {}
        for row in rows:
            members = by_source.setdefault(row["source_id"], {})
            if row["phone"]:
                members.setdefault(row["phone"], row["name"] or "")
        for source_id, members in by_source.items():
            global_access = source_id in global_sources
            conn.execute(
                "INSERT IGNORE INTO kb_source_scope(source_id, mode, departments, roles, members) VALUES (?, ?, '[]', '[]', ?)",
                (source_id, "all_except" if global_access else "allow_only", json.dumps(
                    [] if global_access else [{"phone": phone, "name": name} for phone, name in members.items()],
                    ensure_ascii=False,
                )),
            )

    def scopes(self) -> dict[str, dict]:
        self.init_schema()
        conn = self.state.conn
        with self.state.lock, conn:
            rows = conn.execute(
                "SELECT source_id, mode, departments, roles, members FROM kb_source_scope"
            ).fetchall()
            conn.commit()
        return {row["source_id"]: _decode_scope(row) for row in rows}

    def replace_scope(
        self, source_id: str, mode: str, departments: list[dict], members: list[dict], actor: str,
        roles: list[dict] | None = None,
    ) -> None:
        self.init_schema()
        role_items = list(roles or [])
        conn = self.state.conn
        with self.state.lock, conn:
            conn.execute(
                "INSERT INTO kb_source_scope(source_id, mode, departments, roles, members) VALUES (?, ?, ?, ?, ?) "
                "ON DUPLICATE KEY UPDATE mode = VALUES(mode), departments = VALUES(departments), "
                "roles = VALUES(roles), members = VALUES(members)",
                (
                    source_id,
                    mode,
                    json.dumps(departments, ensure_ascii=False),
                    json.dumps(role_items, ensure_ascii=False),
                    json.dumps(members, ensure_ascii=False),
                ),
            )
            self.state._insert_audit_unlocked(actor, "kb.scope.replace", "kb_source", source_id, {
                "mode": mode,
                "department_count": len(departments),
                "role_count": len(role_items),
                "member_count": len(members),
            })
            conn.commit()

    def ensure_default_scope(self, source_id: str) -> None:
        self.init_schema()
        conn = self.state.conn
        with self.state.lock, conn:
            conn.execute(
                "INSERT IGNORE INTO kb_source_scope(source_id, mode, departments, roles, members) "
                "VALUES (?, 'allow_only', '[]', '[]', '[]')",
                (source_id,),
            )
            conn.commit()

    def scope(self, source_id: str) -> dict:
        self.init_schema()
        conn = self.state.conn
        with self.state.lock, conn:
            row = conn.execute(
                "SELECT mode, departments, roles, members FROM kb_source_scope WHERE source_id = ?", (source_id,),
            ).fetchone()
            conn.commit()
        return _decode_scope(row) if row else _default_scope()

    def scope_options(self) -> dict:
        conn = self.state.conn
        with self.state.lock, conn:
            rows = conn.execute(
                "SELECT m.phone, m.name, m.dept_path FROM member m "
                "JOIN role r ON r.role_id = m.role_id AND r.owner_id = m.owner_id "
                "JOIN delivery_target d ON d.phone = m.phone AND d.platform = r.platform AND d.usable = 1 "
                "WHERE r.platform = 'zdxlz' AND m.enabled = 1 AND m.is_left_org = 0 "
                "ORDER BY m.id DESC"
            ).fetchall()
            role_rows = conn.execute(
                "SELECT r.role_id, r.name, r.owner_id, "
                "COALESCE(NULLIF(TRIM(u.display_name), ''), u.username, '') AS owner_name, "
                "COUNT(DISTINCT CASE "
                "WHEN m.enabled = 1 AND m.is_left_org = 0 AND d.phone IS NOT NULL THEN m.phone "
                "ELSE NULL END) AS member_count "
                "FROM role r "
                "LEFT JOIN admin_user u ON u.id = r.owner_id "
                "LEFT JOIN member m ON m.role_id = r.role_id AND m.owner_id = r.owner_id "
                "LEFT JOIN delivery_target d ON d.phone = m.phone AND d.platform = r.platform AND d.usable = 1 "
                "WHERE r.platform = 'zdxlz' "
                "GROUP BY r.role_id, r.name, r.owner_id, u.display_name, u.username "
                "ORDER BY owner_name ASC, r.name ASC, r.role_id ASC"
            ).fetchall()
            conn.commit()
        members: dict[str, dict] = {}
        tree_rows = []
        for row in rows:
            phone = row["phone"]
            path = "/".join(department_path(row["dept_path"] or ""))
            member = members.setdefault(phone, {"phone": phone, "name": row["name"], "department_paths": []})
            if path and path not in member["department_paths"]:
                member["department_paths"].append(path)
                tree_rows.append({"phone": phone, "dept_path": path})
        roles = [
            {
                "role_id": row["role_id"],
                "name": row["name"],
                "owner_id": int(row["owner_id"]),
                "owner_name": row["owner_name"] or "",
                "member_count": int(row["member_count"] or 0),
            }
            for row in role_rows
        ]
        return {
            "departments": self.state.dept_tree_from_members(tree_rows),
            "roles": roles,
            "members": sorted(members.values(), key=lambda member: (member["name"], member["phone"])),
        }

    def member(self, user_id: str, union_id: str) -> MemberScope | None:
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
                conn.commit()
                return None
            phone = bindings[0]["phone"]
            member = self._member_by_phone(conn, phone)
            conn.commit()
        return member

    def member_by_phone(self, phone: str) -> MemberScope | None:
        conn = self.state.conn
        with self.state.lock, conn:
            member = self._member_by_phone(conn, phone)
            conn.commit()
        return member

    @staticmethod
    def _member_by_phone(conn, phone: str) -> MemberScope | None:
        rows = conn.execute(
            "SELECT DISTINCT m.dept_path, m.role_id FROM member m "
            "JOIN role r ON r.role_id = m.role_id AND r.owner_id = m.owner_id "
            "WHERE m.phone = ? AND m.enabled = 1 AND m.is_left_org = 0 AND r.platform = 'zdxlz' "
            "AND EXISTS (SELECT 1 FROM delivery_target d "
            "WHERE d.phone = m.phone AND d.platform = 'zdxlz' AND d.usable = 1)",
            (phone,),
        ).fetchall()
        if not rows:
            return None
        return MemberScope(
            phone,
            {department_path(row["dept_path"] or "") for row in rows},
            frozenset(row["role_id"] for row in rows if row.get("role_id")),
        )

    def allowed_sources(self, member: MemberScope, source_ids: list[str]) -> list[str]:
        if not source_ids:
            return []
        conn = self.state.conn
        with self.state.lock, conn:
            rows = conn.execute(
                "SELECT source_id, mode, departments, roles, members FROM kb_source_scope "
                f"WHERE source_id IN ({','.join('?' for _ in source_ids)})",
                tuple(source_ids),
            ).fetchall()
            conn.commit()
        scopes = {row["source_id"]: _decode_scope(row) for row in rows}
        ancestors = {path[:length] for path in member.departments for length in range(1, len(path) + 1)}
        allowed = []
        for source_id in source_ids:
            scope = scopes.get(source_id)
            if scope is None:
                # 未配置授权范围的信源默认按最小权限 allow_only（空名单）拒绝访问。
                continue
            matched = (
                any(item["phone"] == member.phone for item in scope["members"])
                or any(item["role_id"] in member.role_ids for item in scope["roles"])
                or any(department_path(item["path"]) in ancestors for item in scope["departments"])
            )
            if matched == (scope["mode"] == "allow_only"):
                allowed.append(source_id)
        return allowed

    def claim(self, event_hash: str) -> bool:
        # 独立事务先提交唯一键，成功后才允许问答或发送。
        conn = self.state.conn
        with self.state.lock, conn:
            result = conn.execute(
                "INSERT IGNORE INTO kb_question_log(event_hash, created_at) VALUES (?, ?)",
                (event_hash, self.state.now_str()),
            )
            conn.commit()
            return result.rowcount == 1

    def cleanup_replays(self) -> int:
        conn = self.state.conn
        cutoff = format_dt(self.state.now() - timedelta(days=7))
        with self.state.lock, conn:
            if not _table_exists(conn, "kb_question_log"):
                return 0
            removed = conn.execute("DELETE FROM kb_question_log WHERE created_at < ?", (cutoff,)).rowcount
            conn.commit()
        return removed

    def save_answer_snapshot(
        self, owner_phone: str, source_ids: list[str], question: str, answer_text: str, references: list[dict],
        *, ttl_days: int = 7,
    ) -> str:
        self.init_schema()
        now = self.state.now()
        token = secrets.token_urlsafe(32)
        created_at = format_dt(now)
        expires_at = format_dt(now + timedelta(days=max(1, int(ttl_days))))
        conn = self.state.conn
        with self.state.lock, conn:
            conn.execute(
                "INSERT INTO kb_answer_snapshot(token, owner_phone, source_ids_json, question, answer_text, "
                "references_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (token, owner_phone, json.dumps(source_ids), question[:4000], answer_text,
                 json.dumps(references, ensure_ascii=False), created_at, expires_at),
            )
            conn.commit()
        return token

    def get_answer_snapshot(self, token: str) -> tuple[str, dict | None]:
        cleaned = (token or "").strip()
        if not cleaned or len(cleaned) > 64 or not cleaned.isascii():
            return "not_found", None
        self.init_schema()
        conn = self.state.conn
        with self.state.lock, conn:
            row = conn.execute(
                "SELECT owner_phone, source_ids_json, question, answer_text, references_json, created_at, expires_at "
                "FROM kb_answer_snapshot WHERE token = ?",
                (cleaned,),
            ).fetchone()
            conn.commit()
        if not row:
            return "not_found", None
        try:
            expires_dt = parse_dt(row["expires_at"])
        except Exception:
            return "expired", None
        if self.state.now() >= expires_dt:
            return "expired", None
        return "ok", {
            "owner_phone": row["owner_phone"],
            "source_ids": json.loads(row["source_ids_json"]),
            "question": row["question"],
            "answer_text": row["answer_text"],
            "references": json.loads(row["references_json"] or "[]"),
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }

    def cleanup_answer_snapshots(self) -> int:
        conn = self.state.conn
        now_s = format_dt(self.state.now())
        with self.state.lock, conn:
            if not _table_exists(conn, "kb_answer_snapshot"):
                return 0
            removed = conn.execute("DELETE FROM kb_answer_snapshot WHERE expires_at <= ?", (now_s,)).rowcount
            conn.commit()
        return removed
