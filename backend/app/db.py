# -*- coding: utf-8 -*-
"""数据层：纯 MySQL（5.7.43 兼容；2026-11-16 方案B 彻底移除 SQLite 双引擎）。

架构（方案B，用户拍板 2026-11-16）：
  · 唯一引擎 = pymysql + dbutils.PooledDB 连接池（每事务借还，InnoDB 行级锁并发）；
  · `MySQLConnProxy` 是 state.py 的 `self.conn` 鸭子替身：
      - `with proxy:` 事务段（可重入计数；首个进入借连接，最后退出 commit/归还）；
      - execute / executemany 无事务段时：借连接 → 执行 → 立即 commit → 归还；
      - 连接按 threading.local 线程本地存储（FastAPI 线程池 + 调度线程各自独立事务）；
  · `_translate_sql`：SQL 适配层（? 占位符 → %s、INSERT OR IGNORE → INSERT IGNORE、
    ON CONFLICT(...) DO UPDATE → ON DUPLICATE KEY UPDATE、last_insert_rowid() → LAST_INSERT_ID()、
    :name → %(name)s；
  · 5.7 方言三坑规范（用户拍板）：索引列显式 VARCHAR(64/128)；TEXT 列禁 DEFAULT；
    索引行长在 innodb_large_prefix=ON + DYNAMIC 行格式下 3072 字节无忧。
  · ⛔ SQLite 双引擎分支（IMT_DB_ENGINE / DDL_SCRIPT / _ensure_column / _migrate_*
    / executescript / WAL PRAGMA）已于 2026-11-16 方案B 整体移除——
    彻底消灭「测试（sqlite）绿、上线（mysql）红」的方言差异隐患。
  · ⛔ 进程级全局写锁（threading.RLock）同步退役：并发安全改由
    **每线程独立连接事务 + InnoDB 行级锁 + 唯一键幂等（INSERT IGNORE）**兜底；
    `_NoLock` 仅保留 `with store.lock:` 语法兼容（空上下文，零排队）。

连接参数（.env）：IMT_MYSQL_HOST / IMT_MYSQL_PORT / IMT_MYSQL_USER /
IMT_MYSQL_PASSWORD / IMT_MYSQL_DATABASE（默认 im_task）。
池参数（可选）：IMT_MYSQL_MINCACHED（默认 2）/ IMT_MYSQL_MAXCONNECTIONS（默认 16）；
测试底座用小池（见 tests/conftest.py）。
"""
from __future__ import annotations

import logging
import os
import re
import threading

# state 层唯一键竞态兜底用的稳定异常名（pymysql.err.IntegrityError）。
# 2026-11-16 方案B：原 sqlite3.IntegrityError 捕获点统一改捕本名。
from pymysql.err import IntegrityError, ProgrammingError  # noqa: F401  (IntegrityError re-export)

logger = logging.getLogger(__name__)

# 只读语句判定（方案B 性能修复 2026-11-16）：autocommit=False 的连接上，
# 只读查询若也 commit 会白付一次 InnoDB fsync（本机实测 ~6ms/次，2665 条批量
# 投递的 prepare 段因此多耗 23s）——只读一律 rollback 收隐式事务（零 fsync）。
_READ_ONLY_RE = re.compile(r"^\s*(SELECT|SHOW|DESCRIBE|DESC|EXPLAIN|WITH)\b", re.IGNORECASE)


def _is_read_only(sql: str) -> bool:
    return bool(_READ_ONLY_RE.match(sql or ""))

# 2（2026-11-19）：task_instance 增加 role_name_snapshot（历史实例的角色名快照，
# 模板改绑角色后不再随当前 role_ids 漂移）。
# 3（2026-11-23）：任务实例物化冗余列 first_sent_at / latest_submit_source（消除
# admin 统计的逐行相关子查询）+ 4 张核心大表高选择性索引（MySQL 5.7.43 幂等补建）。
# 4：文件接入记录与定时批次恢复。
# 5：按数据源管理上传令牌。
# 6：管理员个人上传令牌。
# 7：按属主与数据源暂存动态媒体包。
SCHEMA_VERSION = 8

# §16 P6 台账约定：10 业务表 + 3 支撑表(admin_user/admin_session/admin_audit)
# + 1 版本门表(schema_version) + 4 功能表(channel_config/data_snapshot/pending_member/dept_option)
BUSINESS_TABLES = (
    "scope", "role", "member", "delivery_target", "task_template",
    "task_instance", "submission", "reminder_log", "upload_ref", "h5_token", "notice_asset", "notice_receipt_view",
    "admin_user", "admin_session", "admin_audit", "data_inbox_log", "data_inbox_token", "data_inbox_admin_token",
    "data_inbox_media_batch",
)
VERSION_TABLE = "schema_version"

DATA_INBOX_DDL = """
CREATE TABLE IF NOT EXISTS data_inbox_log (
  source_key      VARCHAR(64)   NOT NULL,
  template_id     VARCHAR(64)   NOT NULL,
  period_key      VARCHAR(64)   NOT NULL,
  planned_at      VARCHAR(32)   NOT NULL,
  file_name       VARCHAR(255)  DEFAULT NULL,
  sha256          VARCHAR(64)   DEFAULT NULL,
  row_count       INTEGER       DEFAULT NULL,
  status          VARCHAR(16)   NOT NULL,
  error_msg       VARCHAR(512)  DEFAULT NULL,
  created_at      VARCHAR(32)   NOT NULL,
  batch_key       VARCHAR(64)   DEFAULT NULL,
  wait_until      VARCHAR(32)   DEFAULT NULL,
  archive_pending INTEGER       NOT NULL DEFAULT 0,
  PRIMARY KEY (template_id, planned_at),
  UNIQUE (template_id, period_key, sha256, planned_at)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""".strip()

DATA_INBOX_MEDIA_DDL = """
CREATE TABLE IF NOT EXISTS data_inbox_media_batch (
  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  batch_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL UNIQUE,
  owner_id INT NOT NULL,
  source_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  stored_at VARCHAR(32) NOT NULL,
  sha256 CHAR(64) NOT NULL,
  manifest_json MEDIUMTEXT NOT NULL,
  KEY ix_inbox_media_latest (owner_id, source_key, id),
  KEY ix_inbox_media_stored (stored_at, id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
""".strip()

DATA_INBOX_TOKEN_DDL = """
CREATE TABLE IF NOT EXISTS data_inbox_token (
  source_key   VARCHAR(64) NOT NULL PRIMARY KEY,
  owner_id     INTEGER     NOT NULL,
  token_hash   VARCHAR(64) NOT NULL,
  token_prefix VARCHAR(16) NOT NULL,
  enabled      INTEGER     NOT NULL DEFAULT 1,
  created_at   VARCHAR(32) NOT NULL,
  updated_at   VARCHAR(32) NOT NULL,
  last_used_at VARCHAR(32) DEFAULT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""".strip()

DATA_INBOX_ADMIN_TOKEN_DDL = """
CREATE TABLE IF NOT EXISTS data_inbox_admin_token (
  admin_id     INTEGER     NOT NULL PRIMARY KEY,
  token_hash   VARCHAR(64) NOT NULL UNIQUE,
  token_prefix VARCHAR(16) NOT NULL,
  enabled      TINYINT     NOT NULL DEFAULT 1,
  created_at   VARCHAR(32) NOT NULL,
  updated_at   VARCHAR(32) NOT NULL,
  last_used_at VARCHAR(32) DEFAULT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""".strip()

MYSQL_DDL = """
CREATE TABLE IF NOT EXISTS portal_event (
 event_key VARCHAR(64) NOT NULL, created_at VARCHAR(32) NOT NULL, PRIMARY KEY(event_key)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS portal_grant (
 owner_id INT NOT NULL, platform VARCHAR(16) NOT NULL, phone VARCHAR(32) NOT NULL,
 enabled TINYINT NOT NULL DEFAULT 0, scope_json MEDIUMTEXT NOT NULL, updated_at VARCHAR(32) NOT NULL,
 PRIMARY KEY(owner_id,platform,phone)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS portal_task (
 task_id VARCHAR(64) NOT NULL, platform VARCHAR(16) NOT NULL, creator_phone VARCHAR(32) NOT NULL,
 owner_id INT NOT NULL, template_json MEDIUMTEXT NOT NULL, recipients_json MEDIUMTEXT NOT NULL,
 created_at VARCHAR(32) NOT NULL, PRIMARY KEY(task_id), KEY ix_portal_creator(platform,creator_phone)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS schema_version (
  version     INT NOT NULL,
  updated_at  VARCHAR(32) NOT NULL
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS scope (
  scope_id   VARCHAR(64)  NOT NULL,
  name       VARCHAR(128) NOT NULL,
  type       VARCHAR(16)  NOT NULL DEFAULT 'dept',
  parent_id  VARCHAR(64)  DEFAULT NULL,
  created_at VARCHAR(32)  NOT NULL,
  PRIMARY KEY (scope_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS role (
  role_id    VARCHAR(64)  NOT NULL,
  name       VARCHAR(128) NOT NULL,
  note       VARCHAR(512) DEFAULT NULL,
  platform   VARCHAR(16)  NOT NULL DEFAULT 'zdxlz',
  owner_id   INT          NOT NULL DEFAULT 1,
  created_at VARCHAR(32)  NOT NULL,
  PRIMARY KEY (role_id),
  UNIQUE KEY uk_role_platform_name (platform, name)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS member (
  id         INT AUTO_INCREMENT,
  role_id    VARCHAR(64)  NOT NULL,
  phone      VARCHAR(32)  NOT NULL,
  name       VARCHAR(128) NOT NULL,
  dept       VARCHAR(200) DEFAULT NULL,
  dept_path  VARCHAR(1024) DEFAULT NULL,
  is_left_org TINYINT NOT NULL DEFAULT 0,
  directory_checked_at VARCHAR(32) DEFAULT NULL,
  enabled    TINYINT      NOT NULL DEFAULT 1,
  source     VARCHAR(32)  NOT NULL DEFAULT 'manual',
  owner_id   INT          NOT NULL DEFAULT 1,
  created_at VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_member_role_phone (role_id, phone),
  KEY ix_member_phone (phone)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS delivery_target (
  platform      VARCHAR(16)  NOT NULL DEFAULT 'zdxlz',
  phone         VARCHAR(32)  NOT NULL,
  external_id   VARCHAR(128) NOT NULL,
  external_type VARCHAR(16)  NOT NULL DEFAULT 'user',
  usable        TINYINT      NOT NULL DEFAULT 1,
  activated_at  VARCHAR(32)  NOT NULL,
  last_event_at VARCHAR(32)  NOT NULL,
  PRIMARY KEY (platform, phone),
  KEY ix_dt_plat_ext (platform, external_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS task_template (
  template_id     VARCHAR(64)  NOT NULL,
  name            VARCHAR(128) NOT NULL,
  kind            VARCHAR(16)  NOT NULL,
  role_ids        VARCHAR(512) NOT NULL,
  owner_id        INT          NOT NULL DEFAULT 1,
  schema_json     MEDIUMTEXT,
  allow_note      TINYINT      NOT NULL DEFAULT 0,
  text_tpl        MEDIUMTEXT   NOT NULL,
  remind_at       VARCHAR(8)   DEFAULT NULL,
  notice_times    VARCHAR(255) DEFAULT NULL,
  has_deadline    TINYINT      NOT NULL DEFAULT 1,
  deadline_type   VARCHAR(16)  DEFAULT NULL,
  deadline_time   VARCHAR(8)   DEFAULT NULL,
  deadline        VARCHAR(8)   DEFAULT NULL,
  period          VARCHAR(16)  NOT NULL,
  anchor_weekday  TINYINT      DEFAULT NULL,
  anchor_dom      TINYINT      DEFAULT NULL,
  deadline_offset INT          NOT NULL DEFAULT 0,
  need_review     TINYINT      NOT NULL DEFAULT 0,
  max_file_mb     INT          DEFAULT NULL,
  enabled         TINYINT      NOT NULL DEFAULT 1,
  deleted         TINYINT      NOT NULL DEFAULT 0,
  is_adhoc        TINYINT      NOT NULL DEFAULT 0,
  is_manual       TINYINT      NOT NULL DEFAULT 0,
  manual_deadline_at VARCHAR(32) DEFAULT NULL,
  attach_image         TINYINT      NOT NULL DEFAULT 0,
  data_keys            VARCHAR(1024) DEFAULT NULL,
  attach_image_path    VARCHAR(255)  DEFAULT NULL,
  attach_image_name    VARCHAR(128)  DEFAULT NULL,
  exec_weekdays        VARCHAR(64)   DEFAULT NULL,
  exec_dom_days        VARCHAR(64)   DEFAULT NULL,
  spec_json            MEDIUMTEXT,
  created_by     VARCHAR(64)  NOT NULL,
  created_at     VARCHAR(32)  NOT NULL,
  updated_at     VARCHAR(32)  NOT NULL,
  PRIMARY KEY (template_id),
  KEY ix_tpl_owner (owner_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS task_instance (
  id            INT AUTO_INCREMENT,
  template_id   VARCHAR(64)  NOT NULL,
  phone         VARCHAR(32)  NOT NULL,
  name_snap     VARCHAR(128) NOT NULL,
  dept_snap     VARCHAR(200),
  period_key    VARCHAR(64)  NOT NULL,
  role_name_snapshot VARCHAR(200) DEFAULT NULL,
  status        VARCHAR(16)  NOT NULL,
  deadline_at   VARCHAR(32)  NOT NULL,
  owner_id      INT          NOT NULL DEFAULT 1,
  created_at    VARCHAR(32)  NOT NULL,
  submitted_at  VARCHAR(32)  DEFAULT NULL,
  reviewed_at   VARCHAR(32)  DEFAULT NULL,
  reviewer      VARCHAR(64)  DEFAULT NULL,
  reject_reason VARCHAR(512) DEFAULT NULL,
  reject_count  INT          NOT NULL DEFAULT 0,
  late_submit   TINYINT      NOT NULL DEFAULT 0,
  receipt_phrase VARCHAR(80) DEFAULT NULL,
  receipt_platform VARCHAR(16) DEFAULT NULL,
  receipt_mode VARCHAR(8) DEFAULT NULL,
  receipt_prompt_at VARCHAR(32) DEFAULT NULL,
  receipt_at VARCHAR(32) DEFAULT NULL,
  receipt_text TEXT,
  resubmit_req_at       VARCHAR(32) DEFAULT NULL,
  resubmit_status       VARCHAR(16) DEFAULT NULL,
  resubmit_decided_by   VARCHAR(64) DEFAULT NULL,
  resubmit_decided_at   VARCHAR(32) DEFAULT NULL,
  resubmit_deadline     VARCHAR(32) DEFAULT NULL,
  first_sent_at VARCHAR(32) DEFAULT NULL,
  latest_submit_source VARCHAR(32) DEFAULT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_inst_tpl_phone_period (template_id(64), phone, period_key),
  KEY ix_inst_status (status, deadline_at),
  KEY ix_inst_period (period_key),
  KEY ix_inst_tpl_period_status (template_id(64), period_key, status),
  KEY ix_inst_owner_period (owner_id, period_key),
  KEY ix_inst_receipt (phone, receipt_platform, receipt_at),
  KEY ix_inst_phone_status_dl (phone, status, deadline_at)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notice_receipt_view (
  instance_id INT NOT NULL,
  content_json LONGTEXT NOT NULL,
  PRIMARY KEY (instance_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notice_asset (
  asset_id CHAR(32) NOT NULL PRIMARY KEY,
  owner_id INT NOT NULL,
  kind VARCHAR(12) NOT NULL,
  storage_name VARCHAR(64) NOT NULL,
  file_name VARCHAR(255) NOT NULL,
  mime VARCHAR(128) NOT NULL,
  size INT NOT NULL,
  created_at VARCHAR(32) NOT NULL,
  KEY ix_notice_asset_owner (owner_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS submission (
  id          INT AUTO_INCREMENT,
  instance_id INT         NOT NULL,
  fields_json MEDIUMTEXT,
  file_ref    VARCHAR(64)  DEFAULT NULL,
  file_name   VARCHAR(255) DEFAULT NULL,
  mime        VARCHAR(128) DEFAULT NULL,
  size        INT          DEFAULT NULL,
  note        TEXT,
  refs_json   MEDIUMTEXT,
  source      VARCHAR(16)  NOT NULL,
  status      VARCHAR(16)  NOT NULL,
  created_at  VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  KEY ix_sub_inst (instance_id, id),
  KEY ix_sub_inst_status_id (instance_id, status, id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS reminder_log (
  id           INT AUTO_INCREMENT,
  template_id  VARCHAR(64) NOT NULL,
  instance_id  INT         DEFAULT NULL,
  phone        VARCHAR(32) NOT NULL,
  kind         VARCHAR(16) NOT NULL,
  planned_at   VARCHAR(32) NOT NULL,
  attempted_at VARCHAR(32) DEFAULT NULL,
  sent_at      VARCHAR(32) DEFAULT NULL,
  result       VARCHAR(16) NOT NULL,
  error        VARCHAR(255) DEFAULT NULL,
  retry        INT         NOT NULL DEFAULT 0,
  idem_key     VARCHAR(64) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_rem_idem_retry (idem_key, retry),
  KEY ix_rem_idem (idem_key, result),
  KEY ix_rem_instance_sent (instance_id, result, kind, sent_at),
  KEY ix_rem_tpl_kind_id (template_id(64), kind, id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS upload_ref (
  ref         VARCHAR(64)  NOT NULL,
  phone       VARCHAR(32)  NOT NULL,
  template_id VARCHAR(64)  DEFAULT NULL,
  file_name   VARCHAR(255) NOT NULL,
  mime        VARCHAR(128) NOT NULL,
  size        INT          NOT NULL,
  rel_path    VARCHAR(255) NOT NULL,
  consumed    TINYINT      NOT NULL DEFAULT 0,
  created_at  VARCHAR(32)  NOT NULL,
  PRIMARY KEY (ref),
  KEY ix_upload_phone (phone)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS overdue_ack (
  id          BIGINT       NOT NULL AUTO_INCREMENT,
  template_id VARCHAR(64)  NOT NULL,
  period_key  VARCHAR(64)  NOT NULL,
  phone       VARCHAR(32)  NOT NULL,
  acked_at    VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_overdue_ack (template_id, period_key, phone)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS h5_token (
  token_id    VARCHAR(64) NOT NULL,
  phone       VARCHAR(32) NOT NULL,
  template_id VARCHAR(64) NOT NULL,
  period_key  VARCHAR(64) NOT NULL,
  instance_id INT         DEFAULT NULL,
  purpose     VARCHAR(16) NOT NULL,
  created_at  VARCHAR(32) NOT NULL,
  expires_at  VARCHAR(32) NOT NULL,
  consumed    TINYINT     NOT NULL DEFAULT 0,
  PRIMARY KEY (token_id),
  KEY ix_h5tok_phone_tpl (phone, template_id),
  KEY ix_h5tok_instance (instance_id),
  KEY ix_h5tok_expires (expires_at)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS admin_user (
  id               INT AUTO_INCREMENT,
  username         VARCHAR(64) NOT NULL,
  pwd_hash         VARCHAR(255) NOT NULL,
  must_change      TINYINT     NOT NULL DEFAULT 0,
  display_name     VARCHAR(128) NOT NULL DEFAULT '',
  phone            VARCHAR(11)  NOT NULL DEFAULT '',
  role_level       VARCHAR(16)  NOT NULL DEFAULT 'sub_admin',
  allowed_platforms VARCHAR(255) NOT NULL DEFAULT '["zdxlz","wecom"]',
  enabled          TINYINT      NOT NULL DEFAULT 1,
  last_login_at    VARCHAR(32)  DEFAULT NULL,
  created_at       VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_admin_username (username)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS admin_session (
  sid         VARCHAR(64) NOT NULL,
  user_id     INT         NOT NULL,
  csrf        VARCHAR(64) NOT NULL,
  parent_sid  VARCHAR(64) DEFAULT NULL,
  created_at  VARCHAR(32) NOT NULL,
  last_seen   VARCHAR(32) NOT NULL,
  expires_at  VARCHAR(32) NOT NULL,
  PRIMARY KEY (sid),
  KEY ix_adm_sess_user (user_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS channel_config (
  id         INT AUTO_INCREMENT,
  channel    VARCHAR(16)  NOT NULL,
  payload    MEDIUMTEXT   NOT NULL,
  updated_at VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_channel (channel)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS admin_audit (
  id          INT AUTO_INCREMENT,
  username    VARCHAR(64) NOT NULL,
  action      VARCHAR(64) NOT NULL,
  target_type VARCHAR(64) DEFAULT NULL,
  target_id   VARCHAR(64) DEFAULT NULL,
  detail      TEXT,
  created_at  VARCHAR(32) NOT NULL,
  PRIMARY KEY (id),
  KEY ix_audit_user_time (username, id),
  KEY ix_audit_target_action (target_type, target_id, action, id),
  KEY ix_audit_type_action_id (target_type(32), action(64), id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS data_snapshot (
  id          INT AUTO_INCREMENT,
  source_key  VARCHAR(128) NOT NULL,
  period_key  VARCHAR(64)  NOT NULL,
  values_json MEDIUMTEXT  NOT NULL,
  note        VARCHAR(512) DEFAULT NULL,
  updated_by  VARCHAR(64) DEFAULT NULL,
  updated_at  VARCHAR(32) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_data_snapshot (source_key(64), period_key)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS pending_member (
  id           INT AUTO_INCREMENT,
  external_id  VARCHAR(128) NOT NULL,
  platform     VARCHAR(16)  DEFAULT NULL,
  phone        VARCHAR(32)  DEFAULT NULL,
  name         VARCHAR(128) DEFAULT NULL,
  dept         VARCHAR(200) DEFAULT NULL,
  last_message TEXT,
  activated_at VARCHAR(32)  NOT NULL,
  updated_at   VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_pending_ext (external_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dept_option (
  id         INT AUTO_INCREMENT,
  name       VARCHAR(200) NOT NULL,
  created_at VARCHAR(32)  NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_dept_option (name)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
""".strip() + (
    f"\n{DATA_INBOX_DDL};"
    f"\n{DATA_INBOX_MEDIA_DDL};"
    f"\n{DATA_INBOX_TOKEN_DDL};"
    f"\n{DATA_INBOX_ADMIN_TOKEN_DDL};"
)


def mysql_config_from_env() -> dict:
    """MySQL 连接参数（.env 由 config 加载；此处只读 os.environ）。"""
    host = os.environ.get("IMT_MYSQL_HOST", "").strip() or "127.0.0.1"
    port = int(os.environ.get("IMT_MYSQL_PORT", "3306").strip() or "3306")
    user = os.environ.get("IMT_MYSQL_USER", "").strip()
    password = os.environ.get("IMT_MYSQL_PASSWORD", "")
    database = os.environ.get("IMT_MYSQL_DATABASE", "").strip() or "im_task"
    if not user:
        raise RuntimeError("未配置 IMT_MYSQL_USER（检查 .env）")
    return {
        "host": host, "port": port, "user": user, "password": password,
        "database": database, "charset": "utf8mb4",
    }


def _translate_sql(sql: str, *, has_params: bool = False) -> str:
    """SQL 适配层（业务层 SQL → MySQL 方言，语句边界内在线翻译）。

    六族规则（覆盖 state.py 的既有用法，grep 实证过）：
      1. ? 占位符 → %s（跳过引号内字符——文本里可能带 ?，如 JSON）；
      2. INSERT OR IGNORE INTO t → INSERT IGNORE INTO t；
      3. ON CONFLICT(cols) DO UPDATE SET a=excluded.a,... →
         ON DUPLICATE KEY UPDATE a=VALUES(a),...（全库唯一键已在表上，冲突集等价）；
      4. last_insert_rowid() → LAST_INSERT_ID()（业务 SQL 已全部改用 MySQL 合法列，
       ⛔ 不再翻译 rowid：2026-11-16 方案B 实测 task_template 等无自增主键表用 rowid 排序会 1054）；
      6. :name 命名占位符 → %(name)s（参数 dict 两边原生兼容）。
    """
    out: list[str] = []
    i, n = 0, len(sql)
    in_str: str | None = None
    while i < n:
        ch = sql[i]
        if in_str:
            # 方案B 补丁（2026-11-16）：pymysql 对带参 SQL 做 % 格式化，
            # 字符串字面量里的 %（LIKE 模式等）必须转义为 %%，否则
            # "not enough arguments for format string"。占位符都在引号外，不受影响。
            out.append("%%" if has_params and ch == "%" else ch)
            if ch == in_str:
                in_str = None
            elif ch == "\\" and in_str == "'" and i + 1 < n:
                out.append(sql[i + 1])
                i += 1
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        # 规则 2
        if sql.startswith("INSERT OR IGNORE INTO", i):
            out.append("INSERT IGNORE INTO")
            i += len("INSERT OR IGNORE INTO")
            continue
        # 规则 6（2026-11-13 member-pool 实锤补丁）：命名占位符 :name → %(name)s；
        # 参数 dict 两边原生兼容（业务层认 :name，pymysql 认 %(name)s），无需转换参数结构。
        if ch == ":" and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            out.append("%(" + sql[i + 1:j] + ")s")
            i = j
            continue
        # 规则 3
        if sql.startswith("ON CONFLICT", i):
            j = sql.find("DO UPDATE SET", i)
            if j == -1:
                raise ValueError(f"ON CONFLICT 无 DO UPDATE 分支（暂不支持）: {sql[:80]}")
            cols = sql[i + len("ON CONFLICT"): j].strip()
            set_part = sql[j + len("DO UPDATE SET"):]
            sets = [s.strip() for s in set_part.split(",") if s.strip()]
            mysql_sets = []
            for s in sets:
                if "=" not in s:
                    raise ValueError(f"ON CONFLICT 不认识的 SET 片段: {s}")
                col, expr = s.split("=", 1)
                col = col.strip()
                mysql_sets.append(f"{col}=VALUES({col})" if "excluded." in expr else f"{col}={expr.strip()}")
            out.append("ON DUPLICATE KEY UPDATE " + ", ".join(mysql_sets))
            i = j + len("DO UPDATE SET") + len(set_part)
            continue
        # 规则 5（2026-11-16 方案B：rowid 翻译已移除——业务 SQL 全部改用 MySQL 合法列；
        # 仅保留 last_insert_rowid() → LAST_INSERT_ID() 的历史兼容）
        if sql.startswith("last_insert_rowid()", i):
            out.append("LAST_INSERT_ID()")
            i += len("last_insert_rowid()")
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class RowLike(dict):
    """pymysql 行 → sqlite3.Row 的鸭子形态（支持 ['k']、[0]、dict()、keys()、tuple(row)）。

    2026-11-16 方案B 补丁：`tuple(row)`/`list(row)` 在 sqlite3.Row 下得到**值**序列，
    而 dict 子类默认迭代键名 —— 这里 override __iter__ 返回值迭代以对齐旧语义
    （dict(row) 的 fast-path / **row 解包 / json.dumps 都不受影响）。
    """

    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)

    def __iter__(self):  # noqa: D401 - 对齐 sqlite3.Row 的迭代语义
        return iter(self.values())


class _CursorWrap:
    """保留缓冲游标的结果和元数据，数据库游标可立即关闭。"""

    def __init__(self, cur, *, executed: bool) -> None:
        self.lastrowid = cur.lastrowid
        self.rowcount = cur.rowcount
        self.description = cur.description
        rows = cur.fetchall() if self.description is not None else ()
        self._rows = map(RowLike, rows) if executed else None

    def _remaining_rows(self):
        if self._rows is None:
            raise ProgrammingError("execute() first")
        return self._rows

    def fetchone(self):
        return next(self._remaining_rows(), None)

    def fetchall(self):
        return list(self._remaining_rows())

    def __iter__(self):
        yield from self._remaining_rows()

    def close(self):
        pass  # 底层游标已经关闭


class MySQLConnProxy:
    """state.py 的 `self.conn` 鸭子替身（纯 MySQL，方案B 后的唯一连接层）。

    事务模型：
      · `with proxy:` —— 事务段（可重入计数；首个进入借连接，最后退出 commit/归还，
        异常路径整体回滚再归还）；
      · execute / executemany —— 无事务段时：借连接 → 执行 → 立即 commit → 归还；
      · 翻译在每条语句边界内完成（参数无需处理——占位符顺序两边一致）。
    线程模型：连接栈按 threading.local（FastAPI 线程池 + 调度线程各自独立事务），
    池由 dbutils.PooledDB 管理（默认 mincached=2 / maxconnections=16，
    可用 IMT_MYSQL_MINCACHED / IMT_MYSQL_MAXCONNECTIONS 调整——测试底座用小池）。
    """

    def __init__(self, cfg: dict) -> None:
        import pymysql
        from dbutils.pooled_db import PooledDB

        self._cfg = cfg
        self._tls = threading.local()
        mincached = int(cfg.get("mincached") or os.environ.get("IMT_MYSQL_MINCACHED", "2"))
        maxconnections = int(cfg.get("maxconnections") or os.environ.get("IMT_MYSQL_MAXCONNECTIONS", "16"))
        shared_pool = cfg.get("pool")
        if shared_pool is not None:
            # 2026-11-16 方案B：测试底座注入共享池（500+ 用例复用同一池，防连接爆量）
            self._pool = shared_pool
            self._owns_pool = False
            return
        self._owns_pool = True
        self._pool = PooledDB(
            creator=pymysql,
            mincached=mincached, maxconnections=maxconnections, blocking=True,
            ping=1,  # 每次借出 ping 检活（8 小时断连自愈）
            host=cfg["host"], port=cfg["port"], user=cfg["user"], password=cfg["password"],
            database=cfg["database"], charset=cfg["charset"],
            cursorclass=pymysql.cursors.DictCursor, autocommit=False,
            connect_timeout=int(os.getenv("IMT_MYSQL_CONNECT_TIMEOUT", "5")),
            read_timeout=int(os.getenv("IMT_MYSQL_READ_TIMEOUT", "30")),
            write_timeout=int(os.getenv("IMT_MYSQL_WRITE_TIMEOUT", "30")),
            # 方案B 语义对齐（2026-11-16）：默认 rowcount=实际改变行；SQLite 时代
            # 业务/用例按「匹配行数」口径（如全局停用返回 rows=3）。
            # FOUND_ROWS 让 UPDATE 的 rowcount 等于命中行数，行为与旧引擎一致。
            client_flag=pymysql.constants.CLIENT.FOUND_ROWS,
        )

    # ---- 连接借还 ----
    def _borrow(self):
        return self._pool.connection()

    def _release(self, conn, *, rollback: bool) -> None:
        try:
            if rollback:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            logger.exception("MySQL 事务%s失败", "回滚" if rollback else "提交")
            # PooledDB 的 close() 只归还包装器。先关闭物理连接，下次借出时重新连接。
            try:
                close_physical = getattr(conn, "_close", None)
                if close_physical is not None:
                    close_physical()
            except Exception:
                logger.exception("关闭损坏的 MySQL 连接失败")
            finally:
                try:
                    conn.close()
                except Exception:
                    logger.exception("归还损坏的 MySQL 连接失败")
            raise
        conn.close()

    # ---- 事务段 ----
    def __enter__(self):
        st = getattr(self._tls, "stack", None)
        if st:
            self._tls.stack = st + [st[-1]]
            return self
        conn = self._borrow()
        self._tls.stack = [conn]
        self._tls.rollback_only = False
        return self

    def __exit__(self, exc_type, exc, tb):
        st = getattr(self._tls, "stack", None)
        if not st:
            return False
        if exc_type is not None:
            self._tls.rollback_only = True
        conn = st.pop()
        if st:
            return False  # 嵌套：最外层负责提交
        rollback = self._tls.rollback_only
        self._tls.rollback_only = False
        try:
            self._release(conn, rollback=rollback)
        except Exception:
            if exc_type is None:
                raise
        return False

    # ---- 执行 ----
    def execute(self, sql: str, params=()):
        msql = _translate_sql(sql, has_params=bool(params))
        # 空参时省略参数，保留 SQL 中的字面百分号。
        args = (msql, params) if params else (msql,)
        return self._execute_cursor("execute", args, read_only=_is_read_only(msql))

    def executemany(self, sql: str, seq_of_params):
        seq = list(seq_of_params or [])
        msql = _translate_sql(sql, has_params=bool(seq and seq[0]))
        args = (msql, seq) if seq else ()
        return self._execute_cursor("executemany", args)

    def _execute_cursor(self, method, args, *, read_only=False):
        st = getattr(self._tls, "stack", None)
        conn = st[-1] if st else self._borrow()
        try:
            cur = conn.cursor()
            try:
                if args:
                    getattr(cur, method)(*args)
                wrapped = _CursorWrap(cur, executed=bool(args))
            finally:
                cur.close()
        except BaseException:
            if not st:
                try:
                    self._release(conn, rollback=True)
                except Exception:
                    pass  # _release 已记录，保留语句异常
            raise
        if not st:
            self._release(conn, rollback=read_only)
        return wrapped

    # 事务段之外的手动 commit/rollback（对齐 sqlite3.Connection 旧语法）
    def commit(self):
        st = getattr(self._tls, "stack", None)
        if st and len(st) == 1 and not self._tls.rollback_only:
            st[-1].commit()

    def rollback(self):
        st = getattr(self._tls, "stack", None)
        if st:
            st[-1].rollback()

    def close(self):
        # 共享池（测试底座注入）绝不由单个 store 关闭
        if getattr(self, "_owns_pool", True):
            self._pool.close()  # 关池（进程退出/测试清理）


class _NoLock:
    """方案B（2026-11-16）：进程级全局锁退役——并发安全改由
    每线程独立连接事务 + InnoDB 行级锁 + 唯一键幂等（INSERT IGNORE，主发送路径
    task_instance / reminder_log / dept_option 全走唯一键兜底）承担。

    保留 `with store.lock:` 魔法上下文（state / admin / tests 约 220 处调用面）：
    空实现、零排队，语义 = 「这里曾经是个临界区，现在由数据库自己保证」。
    """

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _upgrade_mysql_schema(proxy: "MySQLConnProxy") -> None:
    """列宽升级（幂等）：业务演进中 VARCHAR 上限不够的列自动扩宽。

    2026-11-16 方案B 首批（SQLite TEXT 时代无感、MySQL 严格模式 1406 拒绝写入）：
      · period_key 16 → 64——adhoc 一次性任务 period_key 为
        `adhoc-<YYYYmmdd-HHMMSS>-<hex6>`（28 字符），16 装不下。
    按当前库实际列宽对比后才 ALTER，已是目标宽度则零操作（生产热库无感）。
    """
    upgrades = (
        # (table, column, 目标宽度, 空值语义) —— ⚠️ MODIFY 不带空值说明会重置为 NOT NULL（实测踩坑）
        ("task_instance", "period_key", 64, "NOT NULL"),
        ("h5_token", "period_key", 64, "NOT NULL"),
        ("data_snapshot", "period_key", 64, "NOT NULL"),
        # 2026-11-16 方案B 第二批：部门名业务上限 200 字（MAX_DEPT_NAME_LEN），
        # SQLite TEXT 时代无感；首批 DDL 误设 VARCHAR(128) → 1406 拒绝 200 字部门名。
        ("member", "dept", 200, "DEFAULT NULL"),
        ("member", "dept_path", 1024, "DEFAULT NULL"),
        ("task_instance", "dept_snap", 200, "DEFAULT NULL"),
        ("pending_member", "dept", 200, "DEFAULT NULL"),
        ("dept_option", "name", 200, "NOT NULL"),
    )
    for table, col, want, null_spec in upgrades:
        row = proxy.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH AS maxlen FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = ? AND column_name = ?",
            (table, col)).fetchone()
        if row is None:
            continue  # 表不存在（DDL 阶段失败会先行抛出）
        cur_len = int(row["maxlen"] or 0)
        if cur_len < want:
            proxy.execute(
                f"ALTER TABLE `{table}` MODIFY COLUMN `{col}` VARCHAR({want}) {null_spec}")


    member_columns = {
        row[0] for row in proxy.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = 'member'"
        ).fetchall()
    }
    if "is_left_org" not in member_columns:
        proxy.execute("ALTER TABLE member ADD COLUMN is_left_org TINYINT NOT NULL DEFAULT 0")
    if "directory_checked_at" not in member_columns:
        proxy.execute("ALTER TABLE member ADD COLUMN directory_checked_at VARCHAR(32) DEFAULT NULL")

    if not proxy.execute("SHOW COLUMNS FROM admin_user LIKE 'phone'").fetchone():
        proxy.execute("ALTER TABLE admin_user ADD COLUMN phone VARCHAR(11) NOT NULL DEFAULT ''")
    if not proxy.execute("SHOW COLUMNS FROM task_template LIKE 'is_manual'").fetchone():
        proxy.execute("ALTER TABLE task_template ADD COLUMN is_manual TINYINT NOT NULL DEFAULT 0")
    if not proxy.execute("SHOW COLUMNS FROM task_template LIKE 'manual_deadline_at'").fetchone():
        proxy.execute("ALTER TABLE task_template ADD COLUMN manual_deadline_at VARCHAR(32) DEFAULT NULL")
    if not proxy.execute("SHOW COLUMNS FROM data_inbox_log LIKE 'wait_until'").fetchone():
        proxy.execute("ALTER TABLE data_inbox_log ADD COLUMN wait_until VARCHAR(32) DEFAULT NULL")
    for column, definition in (
        ("receipt_phrase", "VARCHAR(80) DEFAULT NULL"), ("receipt_platform", "VARCHAR(16) DEFAULT NULL"),
        ("receipt_prompt_at", "VARCHAR(32) DEFAULT NULL"), ("receipt_at", "VARCHAR(32) DEFAULT NULL"),
        ("receipt_text", "TEXT"), ("receipt_mode", "VARCHAR(8) DEFAULT NULL"),
        ("role_name_snapshot", "VARCHAR(200) DEFAULT NULL"),
    ):
        if not proxy.execute("SHOW COLUMNS FROM task_instance LIKE ?", (column,)).fetchone():
            proxy.execute(f"ALTER TABLE task_instance ADD COLUMN {column} {definition}")
    if not proxy.execute("SHOW INDEX FROM task_instance WHERE Key_name='ix_inst_receipt'").fetchone():
        proxy.execute("ALTER TABLE task_instance ADD INDEX ix_inst_receipt (phone, receipt_platform, receipt_at)")

    if not proxy.execute("SHOW INDEX FROM reminder_log WHERE Key_name='ix_rem_instance_sent'").fetchone():
        proxy.execute("ALTER TABLE reminder_log ADD INDEX ix_rem_instance_sent (instance_id, result, kind, sent_at)")
    if not proxy.execute("SHOW INDEX FROM admin_audit WHERE Key_name='ix_audit_target_action'").fetchone():
        proxy.execute("ALTER TABLE admin_audit ADD INDEX ix_audit_target_action (target_type, target_id, action, id)")

    # ── 2026-11-23 SCHEMA_VERSION=3：物化冗余列 + 高选择性索引（幂等，MySQL 5.7.43 兼容）──
    # ⛔ 不用 CREATE INDEX IF NOT EXISTS（MySQL 8.0 专属）；统一查 information_schema.statistics。
    # 索引字节核算（utf8mb4 每字符 4 字节，5.7 DYNAMIC 行格式 + innodb_large_prefix 上限 3072）：
    #   ix_inst_phone_status_dl 128+64+128=320B；ix_dt_plat_ext 64+512=576B；其余 ≤ 128B，全部远低于上限。
    _materialized_cols = []
    for column, definition in (
        ("first_sent_at", "VARCHAR(32) DEFAULT NULL"),
        ("latest_submit_source", "VARCHAR(32) DEFAULT NULL"),
    ):
        if not proxy.execute("SHOW COLUMNS FROM task_instance LIKE ?", (column,)).fetchone():
            proxy.execute(f"ALTER TABLE task_instance ADD COLUMN {column} {definition}")
            _materialized_cols.append(column)

    # 首次新增列时对生产既有历史行做一次性回填（ correlated 子查询查 reminder_log /
    # submission 两张外表，MySQL 5.7 合法；再次启动时列已存在，零操作）。
    # kind 清单与 state._FIRST_SENT_KINDS 保持一致（admin 细分口径的单一事实源，测试锁定）。
    if "first_sent_at" in _materialized_cols:
        proxy.execute(
            "UPDATE task_instance i SET first_sent_at = ("
            "SELECT MIN(l.sent_at) FROM reminder_log l WHERE l.instance_id = i.id "
            "AND l.result = 'sent' AND l.kind IN ('remind','manual_push','notice','notice_img',"
            "'notice_img_link','notice_file','notice_file_link','notice_video','notice_vid_link','portal')"
            ") WHERE i.first_sent_at IS NULL")
    if "latest_submit_source" in _materialized_cols:
        proxy.execute(
            "UPDATE task_instance i SET latest_submit_source = ("
            "SELECT s.source FROM submission s WHERE s.instance_id = i.id "
            "AND s.status != 'rejected' ORDER BY s.id DESC LIMIT 1)")

    for table, index_name, ddl in (
        ("task_instance", "ix_inst_phone_status_dl",
         "ALTER TABLE task_instance ADD INDEX ix_inst_phone_status_dl (phone, status, deadline_at)"),
        ("member", "ix_member_phone",
         "ALTER TABLE member ADD INDEX ix_member_phone (phone)"),
        ("delivery_target", "ix_dt_plat_ext",
         "ALTER TABLE delivery_target ADD INDEX ix_dt_plat_ext (platform, external_id)"),
        ("h5_token", "ix_h5tok_instance",
         "ALTER TABLE h5_token ADD INDEX ix_h5tok_instance (instance_id)"),
        ("h5_token", "ix_h5tok_expires",
         "ALTER TABLE h5_token ADD INDEX ix_h5tok_expires (expires_at)"),
        ("submission", "ix_sub_inst_status_id",
         "ALTER TABLE submission ADD INDEX ix_sub_inst_status_id (instance_id, status, id)"),
        ("data_inbox_log", "ix_inbox_recovery",
         "ALTER TABLE data_inbox_log ADD INDEX ix_inbox_recovery (status, archive_pending, planned_at)"),
        ("data_inbox_log", "ix_inbox_media_ref",
         "ALTER TABLE data_inbox_log ADD INDEX ix_inbox_media_ref (file_name(43), status)"),
        # utf8mb4 下分别最多 640、260、388、388 字节，均低于 767 字节。
        ("task_instance", "ix_inst_tpl_period_status",
         "ALTER TABLE task_instance ADD INDEX ix_inst_tpl_period_status (template_id(64), period_key, status)"),
        ("task_instance", "ix_inst_owner_period",
         "ALTER TABLE task_instance ADD INDEX ix_inst_owner_period (owner_id, period_key)"),
        ("reminder_log", "ix_rem_tpl_kind_id",
         "ALTER TABLE reminder_log ADD INDEX ix_rem_tpl_kind_id (template_id(64), kind, id)"),
        ("admin_audit", "ix_audit_type_action_id",
         "ALTER TABLE admin_audit ADD INDEX ix_audit_type_action_id (target_type(32), action(64), id)"),
    ):
        exists = proxy.execute(
            "SELECT COUNT(1) AS cnt FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?",
            (table, index_name)).fetchone()
        if not exists or int(exists["cnt"] or 0) == 0:
            proxy.execute(ddl)


def _init_mysql_schema(proxy: "MySQLConnProxy", now_str_fn) -> None:
    """建库初始化：DDL（幂等）+ 列宽升级 + 种子行。"""
    stmts = [s.strip() for s in MYSQL_DDL.split(";") if s.strip()]
    # CREATE TABLE ... 独立事务执行（DDL 隐式提交，逐条执行即可）
    for stmt in stmts:
        proxy.execute(stmt)
    _upgrade_mysql_schema(proxy)
    with proxy as conn_tx:
        now_str = now_str_fn()
        row = conn_tx.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        if row is None:
            conn_tx.execute(
                "INSERT INTO schema_version(version, updated_at) VALUES (?, ?)",
                (SCHEMA_VERSION, now_str))
        elif int(row["version"]) < SCHEMA_VERSION:
            conn_tx.execute(
                "UPDATE schema_version SET version = ?, updated_at = ?",
                (SCHEMA_VERSION, now_str))
        if conn_tx.execute("SELECT scope_id FROM scope WHERE scope_id = 'root'").fetchone() is None:
            conn_tx.execute(
                "INSERT INTO scope(scope_id, name, type, parent_id, created_at) "
                "VALUES ('root', ?, 'dept', NULL, ?)", ("默认组织", now_str))


class Database:
    """纯 MySQL 连接管理（PooledDB 连接池 + 每线程独立事务）。"""

    def __init__(self, now_str_fn, *, mysql_cfg: dict | None = None,
                 db_path=None) -> None:
        # db_path 为历史签名兼容位（纯 MySQL 无文件库概念，传入即忽略）
        self._now_str_fn = now_str_fn
        cfg = dict(mysql_cfg) if mysql_cfg else mysql_config_from_env()
        self.conn = MySQLConnProxy(cfg)
        # 方案B：全局写锁退役（并发由行级锁 + 唯一键兜底；_NoLock 仅保语法兼容）
        self.lock = _NoLock()
        self.init_schema()

    def init_schema(self) -> None:
        _init_mysql_schema(self.conn, self._now_str_fn)

    def get_schema_version(self) -> int:
        row = self.conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        return int(row["version"]) if row else 0

    def close(self) -> None:
        self.conn.close()  # 关闭连接池
