"""SQLite 存储层。

表结构：
- sample_groups       样组（登记后固定）：读数总和、独立测量方差之和
- group_blank_usages  样组对各空白样的使用次数（每次测量只用一份空白样，
                      因此一个样组的使用次数之和即其测量总数）
- blanks              空白样：扣减值与方差，可另行登记、更正
- replacements        样组替代登记：每个原样组只登记一套替代（original_group_id 唯一）
- replacement_groups  一笔替代收录的复测样组：每个复测组只归入一笔替代
                      （group_id 全表唯一）；复测组可再作为原组被其他组替代
- summaries           汇总结果快照（生成时的计算结果）
- summary_groups      汇总实际收录的样组（沿替代关系解析后去重的最终采用组）
- summary_blanks      汇总生成时采用的空白样数据快照（查旧汇总时原样返回）
- summary_resolutions 汇总生成时各输入组（直接选的 + 旧汇总展开的）实际采用的样组
"""
from __future__ import annotations

import os
import sqlite3

DB_PATH = os.environ.get("DB_PATH", "data/app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sample_groups (
    group_id     TEXT PRIMARY KEY,
    analyte      TEXT NOT NULL,
    unit         TEXT NOT NULL,
    reading_sum  REAL NOT NULL,
    variance_sum REAL NOT NULL CHECK (variance_sum >= 0),
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_blank_usages (
    group_id    TEXT NOT NULL REFERENCES sample_groups (group_id),
    blank_id    TEXT NOT NULL,
    usage_count INTEGER NOT NULL CHECK (usage_count > 0),
    PRIMARY KEY (group_id, blank_id)
);

CREATE TABLE IF NOT EXISTS blanks (
    blank_id   TEXT PRIMARY KEY,
    deduction  REAL NOT NULL,
    variance   REAL NOT NULL CHECK (variance >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS summaries (
    summary_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    analyte               TEXT NOT NULL,
    unit                  TEXT NOT NULL,
    total_measurements    INTEGER NOT NULL,
    reading_sum           REAL NOT NULL,
    variance_sum          REAL NOT NULL,
    blank_deduction_total REAL NOT NULL,
    corrected_mean        REAL NOT NULL,
    standard_error        REAL NOT NULL,
    source_group_ids      TEXT NOT NULL,
    source_summary_ids    TEXT NOT NULL,
    created_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS summary_groups (
    summary_id INTEGER NOT NULL REFERENCES summaries (summary_id),
    group_id   TEXT NOT NULL,
    PRIMARY KEY (summary_id, group_id)
);

CREATE TABLE IF NOT EXISTS summary_blanks (
    summary_id  INTEGER NOT NULL REFERENCES summaries (summary_id),
    blank_id    TEXT NOT NULL,
    usage_count INTEGER NOT NULL,
    deduction   REAL NOT NULL,
    variance    REAL NOT NULL,
    PRIMARY KEY (summary_id, blank_id)
);

CREATE TABLE IF NOT EXISTS replacements (
    replacement_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    original_group_id TEXT NOT NULL UNIQUE REFERENCES sample_groups (group_id),
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replacement_groups (
    replacement_id INTEGER NOT NULL REFERENCES replacements (replacement_id),
    group_id       TEXT NOT NULL UNIQUE REFERENCES sample_groups (group_id),
    PRIMARY KEY (replacement_id, group_id)
);

CREATE TABLE IF NOT EXISTS summary_resolutions (
    summary_id       INTEGER NOT NULL REFERENCES summaries (summary_id),
    input_group_id   TEXT NOT NULL,
    adopted_group_id TEXT NOT NULL,
    PRIMARY KEY (summary_id, input_group_id, adopted_group_id)
);
"""


def connect() -> sqlite3.Connection:
    # timeout：写锁繁忙时等待（并发替代登记在 BEGIN IMMEDIATE 上串行化）
    # check_same_thread=False：FastAPI 的依赖收尾可能在另一个线程池线程执行
    # conn.close()；每个连接仍只属一个请求、使用是顺序的，跨线程关闭安全
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL：读事务持有一致快照且不阻塞写事务 —— 汇总核算期间，
    # 新的替代登记 / 空白样更正可并发完成并生效
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    directory = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(directory, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
