# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATA = Path(os.environ.get("MALFRAME_DATA") or "/data")
DB_PATH = DATA / "malframe.sqlite3"

SCHEMA = """

CREATE TABLE IF NOT EXISTS sample_inbound(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sample_tag TEXT NOT NULL,
  blob_kind TEXT NOT NULL,
  size_bytes REAL NOT NULL,
  fixture_path TEXT,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS frame_parse(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  frame_no TEXT NOT NULL,
  sample_tag TEXT NOT NULL,
  magic_hex TEXT NOT NULL,
  payload_len REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS inflate_job(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_no TEXT NOT NULL,
  frame_no TEXT NOT NULL,
  algo TEXT NOT NULL,
  ratio REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS archive_expand(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  arc_no TEXT NOT NULL,
  job_no TEXT NOT NULL,
  inner_count REAL NOT NULL,
  depth REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS checksum_verify(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chk_no TEXT NOT NULL,
  arc_no TEXT NOT NULL,
  algo TEXT NOT NULL,
  expect_hex TEXT NOT NULL,
  got_hex TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS fight_report(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rpt_no TEXT NOT NULL,
  chk_no TEXT NOT NULL,
  score REAL NOT NULL,
  verdict TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS release_sign(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rel_no TEXT NOT NULL,
  rpt_no TEXT NOT NULL,
  signer TEXT NOT NULL,
  seal TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT, row_id INTEGER, action TEXT, detail TEXT, actor TEXT, created_at TEXT
);

-- 出报锁台账：同一核验单(chk_no)只允许一条“主出报边”。
-- UNIQUE(chk_no) 是跨线程/跨进程抢出报的硬保证，与进程内条纹锁共同构成双保险。
CREATE TABLE IF NOT EXISTS report_issue_lock(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chk_no TEXT NOT NULL UNIQUE,
  rpt_no TEXT NOT NULL,
  report_id INTEGER NOT NULL,
  holder TEXT,
  lock_token TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'bound',
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

-- 签发锁台账：同一报告(rpt_no)只允许一条正式签发边。
CREATE TABLE IF NOT EXISTS release_sign_lock(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rpt_no TEXT NOT NULL UNIQUE,
  rel_no TEXT NOT NULL,
  release_id INTEGER NOT NULL,
  holder TEXT,
  lock_token TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'bound',
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_checksum_chk ON checksum_verify(chk_no);
CREATE INDEX IF NOT EXISTS idx_report_chk ON fight_report(chk_no);
CREATE INDEX IF NOT EXISTS idx_report_rpt ON fight_report(rpt_no);
CREATE INDEX IF NOT EXISTS idx_release_rpt ON release_sign(rpt_no);
CREATE INDEX IF NOT EXISTS idx_audit_table ON audit_log(table_name, row_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    # 并发写入压测：遇到写锁等待而不是立刻撞 “database is locked”。
    conn.execute("PRAGMA busy_timeout=8000")
    # WAL 让持续写入与页面读取互不阻塞；NORMAL 在 WAL 下安全且更快。
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_db() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            # 某些只读/特殊文件系统不支持 WAL，退回默认日志仍可正确串行化。
            pass
        conn.commit()


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    # 审计是旁路口径：任何审计失败都不得把已提交的主写口拖成 5xx。
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
                (table, row_id, action, detail, actor, now_iso()),
            )
            conn.commit()
    except Exception:
        pass
