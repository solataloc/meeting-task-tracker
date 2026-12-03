# -*- coding: utf-8 -*-
"""SQLite 连接 + 建表 + 迁移（PRAGMA user_version）。

V3 变更（schema v2）：
- meetings: +audio_file / +duration_sec / +content_hash（唯一索引兜底重复导入 F11）
- tasks:    +creator / +progress / +delay_reason / +comments / +deleted_at
- 新表：task_events（变更历史）/ reminder_logs（提醒幂等）/ notify_channels / settings

V3 变更（schema v3，企微提醒与回执闭环）：
- users:         +wecom_userid / +mobile / +leader_id（升级链；禁止按姓名推断 userid）
- reminder_logs: +batch_id（聚合批次）/ +response_code（L2 卡片）/ +owner_id
- 新表：reminder_receipts（一次性签名回执 token，PRIMARY KEY 即唯一约束）
- settings: 提醒策略（安静时段/逾期间隔/升级天数/周报）+ receipt_secret

V3 变更（schema v4，邮件精准收件）：
- users: +email（个人收件地址；为空时邮件提醒走全局 default_to 兜底）

V3 变更（schema v5，会议背景 + 公司模板纪要 BDRD-XZ-002）：
- meetings: +bg_topic / +bg_directions / +bg_logic（会议背景约束，抽取与纪要共用）
- meetings: +minutes_meta / +minutes_content / +minutes_updated_at（纪要 JSON 与编辑时间）
规则：结构变更一律走 migrate() 按 user_version 递增追加，禁止手改表。
"""
import sqlite3
import logging
import hashlib
import secrets
from pathlib import Path

import config

SCHEMA_VERSION = 6

DDL = [
    """
    CREATE TABLE IF NOT EXISTS meetings (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      topic TEXT NOT NULL,
      held_at TEXT NOT NULL,              -- ISO8601 本地时间，解析基准
      raw_text TEXT NOT NULL,
      source_type TEXT DEFAULT 'paste',
      created_at TEXT DEFAULT (datetime('now','localtime')),
      llm_status TEXT DEFAULT 'ok'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      meeting_id INTEGER NOT NULL REFERENCES meetings(id),
      title TEXT NOT NULL,
      action_type TEXT,
      owner_id INTEGER REFERENCES users(id),
      owner_original TEXT,
      owner_confirmed INTEGER DEFAULT 0,
      priority TEXT CHECK(priority IN ('P0','P1','P2',NULL)),
      status TEXT DEFAULT 'pending' CHECK(status IN
        ('pending','todo','doing','done','cancelled','blocked')),
      deadline TEXT,
      deadline_expr TEXT,
      deadline_confidence TEXT DEFAULT 'high' CHECK(deadline_confidence IN ('high','medium','low',NULL)),
      source_text TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now','localtime')),
      completed_at TEXT,
      reminder_status TEXT DEFAULT 'none'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL UNIQUE,
      department TEXT,
      position TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS user_aliases (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL REFERENCES users(id),
      alias TEXT NOT NULL UNIQUE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      meeting_id INTEGER REFERENCES meetings(id),
      stage TEXT NOT NULL,
      prompt_ver TEXT,
      model TEXT,
      input_hash TEXT,
      status TEXT NOT NULL,
      reason TEXT,
      detail TEXT,
      created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS meeting_extras (
      meeting_id INTEGER PRIMARY KEY REFERENCES meetings(id),
      decisions TEXT NOT NULL DEFAULT '[]',
      risks TEXT NOT NULL DEFAULT '[]',
      pendings TEXT NOT NULL DEFAULT '[]',
      updated_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """,
    # --- V3 新增 ---
    """
    CREATE TABLE IF NOT EXISTS task_events (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      task_id INTEGER NOT NULL REFERENCES tasks(id),
      event TEXT NOT NULL,
      from_value TEXT,
      to_value TEXT,
      summary TEXT,
      user TEXT DEFAULT 'system',
      at TEXT DEFAULT (datetime('now','localtime'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS reminder_logs (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      task_id INTEGER REFERENCES tasks(id),
      channel TEXT NOT NULL,
      remind_type TEXT NOT NULL,
      to_user TEXT,
      title TEXT,
      payload TEXT,
      result TEXT NOT NULL,
      reason TEXT,
      dedup_key TEXT NOT NULL,
      at TEXT DEFAULT (datetime('now','localtime'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS notify_channels (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      type TEXT NOT NULL UNIQUE,
      config_json TEXT NOT NULL DEFAULT '{}',
      enabled INTEGER NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
      key TEXT PRIMARY KEY,
      value TEXT
    );
    """,
    # --- v3：一次性签名回执（L1 群机器人回执闭环）---
    """
    CREATE TABLE IF NOT EXISTS reminder_receipts (
      token TEXT PRIMARY KEY,
      task_id INTEGER NOT NULL REFERENCES tasks(id),
      action TEXT NOT NULL,                -- done | delay_1d | renegotiate
      remind_type TEXT,
      channel TEXT,
      expires_at TEXT NOT NULL,
      used_at TEXT,
      used_by TEXT,
      created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_tasks_meeting ON tasks(meeting_id);",
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);",
    "CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id);",
    "CREATE INDEX IF NOT EXISTS idx_audit_meeting ON audit_log(meeting_id);",
    "CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id);",
    "CREATE INDEX IF NOT EXISTS idx_remind_at ON reminder_logs(at);",
    "CREATE INDEX IF NOT EXISTS idx_receipt_task ON reminder_receipts(task_id);",
    "CREATE INDEX IF NOT EXISTS idx_receipt_exp ON reminder_receipts(expires_at);",
]

# v1 -> v2 增量迁移（ADD COLUMN 幂等：已存在则跳过）
MIGRATIONS = {
    6: [
        # V4.2：会议状态。draft=抽取成功但未确认入库（草稿箱）；
        # reviewed=已确认入库（进入会议回顾）。历史数据默认 reviewed 由迁移回填。
        ("meetings", "status", "TEXT NOT NULL DEFAULT 'reviewed'"),
    ],
    2: [
        ("meetings", "audio_file", "TEXT"),
        ("meetings", "duration_sec", "INTEGER"),
        ("meetings", "content_hash", "TEXT"),
        ("tasks", "creator", "TEXT"),
        ("tasks", "progress", "INTEGER NOT NULL DEFAULT 0"),
        ("tasks", "delay_reason", "TEXT"),
        ("tasks", "comments", "TEXT NOT NULL DEFAULT '[]'"),
        ("tasks", "deleted_at", "TEXT"),
    ],
    3: [
        # 企微身份：手工绑定，禁止按姓名推断（同名会错发，错发比不发更糟）
        ("users", "wecom_userid", "TEXT"),
        ("users", "mobile", "TEXT"),
        ("users", "leader_id", "INTEGER"),
        # 提醒日志：聚合批次 / L2 卡片更新码 / 负责人冗余（便于按人统计）
        ("reminder_logs", "batch_id", "TEXT"),
        ("reminder_logs", "response_code", "TEXT"),
        ("reminder_logs", "owner_id", "INTEGER"),
    ],
    4: [
        # 邮件精准收件：成员个人邮箱（为空时走全局 default_to 兜底）
        ("users", "email", "TEXT"),
    ],
    5: [
        # 会议背景（黄婧需求#3）：中心主题 / 讨论方向 / 梳理逻辑要求，
        # 抽取与纪要生成共用；背景仅作理解辅助，禁止被当成任务来源
        ("meetings", "bg_topic", "TEXT"),
        ("meetings", "bg_directions", "TEXT"),
        ("meetings", "bg_logic", "TEXT"),
        # 公司模板纪要（BDRD-XZ-002）：meta 存 JSON、content 为正文文本
        ("meetings", "minutes_meta", "TEXT"),
        ("meetings", "minutes_content", "TEXT"),
        ("meetings", "minutes_updated_at", "TEXT"),
    ],
}

# 唯一索引兜底重复导入（F11）：NULL 不参与唯一性判定，历史数据不受影响
UNIQUE_INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_meetings_dup"
    " ON meetings(topic, held_at, content_hash);",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_reminder_dedup"
    " ON reminder_logs(dedup_key);",
]


def get_conn(db_path=None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else Path(config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")   # 多线程/多进程写冲突时等待而非立刻报错
    return conn


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _table_columns(conn, table: str) -> set:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_column_if_missing(conn, table, column, decl) -> None:
    if column in _table_columns(conn, table):
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl};")


def migrate(conn: sqlite3.Connection) -> None:
    """迁移入口：按 user_version 递增追加，幂等可重复执行。"""
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver >= SCHEMA_VERSION:
        return
    with conn:
        for stmt in DDL:                       # 建表（含新增表）
            conn.execute(stmt)
        for target in sorted(MIGRATIONS):      # 按版本顺序补列
            if ver < target:
                for table, column, decl in MIGRATIONS[target]:
                    _add_column_if_missing(conn, table, column, decl)
        for stmt in UNIQUE_INDEXES:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version = %d;" % SCHEMA_VERSION)


def init_db(db_path=None) -> sqlite3.Connection:
    conn = get_conn(db_path)
    with conn:
        for stmt in DDL:
            conn.execute(stmt)
        migrate(conn)          # F4：迁移接入启动，幂等
        _demote_empty_meetings(conn)   # V4.2：历史悬空会议降级为草稿
        _seed_users(conn)
        _seed_settings(conn)
    return conn


def _demote_empty_meetings(conn: sqlite3.Connection) -> None:
    """V4.2：把「无任务」的会议从回顾降级为草稿（幂等，每次启动跑一次）。

    历史脏数据来源：抽取成功但用户没确认就离开 / 任务全被删光后确认。
    回顾只放分析完成的会议，这些一律降级进草稿箱，避免空壳污染。
    """
    try:
        conn.execute(
            "UPDATE meetings SET status='draft' WHERE COALESCE(status,'reviewed')='reviewed'"
            " AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.meeting_id=meetings.id"
            "                 AND t.deleted_at IS NULL)")
        conn.commit()
    except sqlite3.Error as e:
        # 此前静默 pass：降级失败 -> 历史空壳会议持续留在「会议回顾」里，
        # 且无任何迹象可查（又一次「数量不对但查不出原因」）。
        logging.warning("空壳会议降级失败（回顾列表可能残留空壳）：%s", e)


def _seed_users(conn: sqlite3.Connection) -> None:
    """种子成员（演示/回归用）。同名唯一；昵称走 user_aliases。"""
    seed = [
        ("王小明", "研发部", "后端工程师", ["小王"]),
        ("张伟", "研发部", "后端工程师", ["张哥", "老张"]),
        ("张三", "研发部", "前端工程师", []),
        ("李四", "测试部", "测试工程师", []),
        ("赵敏", "产品部", "产品经理", ["敏姐"]),
        ("刘强", "运营部", "运营专员", []),
        ("陈静", "设计部", "UI 设计师", []),
        ("王伟", "研发部", "算法工程师", []),
    ]
    for name, dep, pos, aliases in seed:
        cur = conn.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
        if cur:
            uid = cur["id"]
        else:
            cur2 = conn.execute(
                "INSERT INTO users(name, department, position) VALUES(?,?,?)",
                (name, dep, pos),
            )
            uid = cur2.lastrowid
        for a in aliases:
            conn.execute(
                "INSERT OR IGNORE INTO user_aliases(user_id, alias) VALUES(?,?)",
                (uid, a),
            )


DEFAULT_SETTINGS = {
    "remind_hour": "9",
    "remind_enabled": "1",
    # --- v3：提醒策略（§3.4 节奏表与静默规则）---
    "quiet_start": "22",                 # 安静时段起点（含）
    "quiet_end": "8",                    # 安静时段终点（不含）
    "overdue_interval_days": "2",        # 逾期提醒间隔
    "max_overdue_pushes": "3",           # 同一任务逾期最多推几次
    "escalate_days": "3",                # 逾期几天升级
    "escalate_enabled": "1",             # 升级抄送开关
    "weekly_report": "1",                # 周报开关
    "receipt_ttl_hours": "72",           # 回执链接有效期（与企微卡片 code 对齐）
    "receipt_secret": "",                # 回执签名密钥，_ensure_secret 首次生成
}

# 数值型提醒策略（设置页可改；与 DEFAULT_SETTINGS 默认值保持一致）
DEFAULT_POLICY = {
    "quiet_start": 22,
    "quiet_end": 8,
    "overdue_interval_days": 2,
    "max_overdue_pushes": 3,
    "escalate_days": 3,
}


def _ensure_secret(conn: sqlite3.Connection) -> None:
    """回执签名密钥：首次启动随机生成并落库，重启不失效。"""
    row = conn.execute("SELECT value FROM settings WHERE key='receipt_secret'").fetchone()
    cur = (row["value"] if row else "") or ""
    if len(cur) < 16:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('receipt_secret', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (secrets.token_hex(32),))


def _seed_settings(conn: sqlite3.Connection) -> None:
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (k, v))
    _ensure_secret(conn)


def get_setting(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def log_task_event(conn, task_id: int, event: str, summary: str = "",
                   from_value=None, to_value=None, user: str = "system") -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, event, from_value, to_value, summary, user)"
        " VALUES(?,?,?,?,?,?)",
        (task_id, event,
         None if from_value is None else str(from_value),
         None if to_value is None else str(to_value),
         (summary or "")[:500], user))


if __name__ == "__main__":
    conn = init_db()
    n = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    print(f"DB ready: {config.DB_PATH} (users={n}, schema=v{v})")
    conn.close()
