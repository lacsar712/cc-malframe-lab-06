# -*- coding: utf-8 -*-
"""pytest 引导：保证从任意目录启动都能导入 backend 下的应用代码。

- 把 /workspace/backend 加入 sys.path（测试里直接 ``import db`` /
  ``from services import chain_gate`` / ``import http_core``）。
- 在任何应用模块导入前给 MALFRAME_DATA 一个默认目录，避免误写 /data；
  每个需要隔离数据库的用例再通过 fixture monkeypatch ``db.DATA/DB_PATH``。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
FRONTEND_DIR = REPO_ROOT / "frontend"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("MALFRAME_DATA", tempfile.mkdtemp(prefix="malframe-pytest-"))
os.environ.setdefault("LAB_FRONTEND", str(FRONTEND_DIR))
os.environ.setdefault("MALFRAME_PORT", "15000")
