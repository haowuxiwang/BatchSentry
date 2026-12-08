# -*- mode: python ; coding: utf-8 -*-
"""
# PyInstaller spec for BatchSentry backend (pbc-server.exe).

Produces pbc-server.exe — a standalone executable containing:
- Python 3.12 runtime
- uvicorn + FastAPI
- All app code (main.py, api/, core/, db/, models/, llm/, config.py, etc.)
- Templates and static assets (templates/, static/)
- sqlite3 module (for aiosqlite)

Build:
  pyinstaller pbc-server.spec

Output:
  dist/pbc-server/pbc-server.exe  (one-dir bundle, ~150-200MB)
"""

import sys
import os
from pathlib import Path

block_cipher = None

# Phase 5B: use absolute paths for datas — PyInstaller resolves relative
# paths against CWD which may differ when invoked via `python -m PyInstaller`.
# SPECPATH is the directory containing this .spec file (project root).
_PROJECT_ROOT = Path(SPECPATH).resolve()

# Collect everything from the project that isn't auto-detected by PyInstaller.
# datas format: (source, destination_relative_to_bundle_root)
datas = [
    (str(_PROJECT_ROOT / "templates"), "templates"),
    (str(_PROJECT_ROOT / "static"), "static"),
    (str(_PROJECT_ROOT / "db" / "schema.sql"), "db"),
    # M5: the knowledge base is multi-source — every core/kb/data/*.json must
    # ship (gmp2010 正文 + 附录 + NMPA 记录规范 + ALCOA+ + 21 CFR Part 11).
    # 源 .doc 不入包；raw/*.md 只作 dev 溯源，也不入包。
    # release_gate::kb_packaging 校验此清单与实际语料一一对应，防漏源漂移。
    *[
        (str(p), "core/kb/data")
        for p in sorted((_PROJECT_ROOT / "core" / "kb" / "data").glob("*.json"))
    ],
]

# Hidden imports — modules PyInstaller can't detect via static analysis
# (dynamic imports, entry points, etc.)
# Phase 8 adversarial review: added python-multipart, openai, anthropic,
# jinja2, httpx, email.mime — these are frequently missed by PyInstaller's
# static analysis but required at runtime (file upload, LLM SDK, templating).
hiddenimports = [
    # uvicorn internals — not auto-detected
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    # FastAPI / Starlette / pydantic
    "fastapi",
    "fastapi.middleware",
    "fastapi.middleware.cors",
    "starlette",
    "starlette.routing",
    "starlette.templating",
    "starlette.staticfiles",
    "pydantic",
    "pydantic._internal._core_utils",
    "pydantic._internal._validators",
    "pydantic._internal._fields",
    "pydantic._internal._config",
    "pydantic._internal._generate_schema",
    "pydantic._internal._generics",
    "pydantic._internal._signature",
    "pydantic._internal._typing_extra",
    # Phase 8: python-multipart — required by FastAPI for multipart/form-data
    # file uploads (POST /api/jobs). PyInstaller misses this because it's
    # imported dynamically by Starlette on first file upload request.
    "multipart",
    "multipart.multipart",
    "multipart.exceptions",
    # Phase 8: Jinja2 templating engine (templates/*.html)
    "jinja2",
    "jinja2.ext",
    "jinja2.parsers",
    "jinja2.runtime",
    "jinja2.utils",
    "jinja2.compiler",
    # Our app modules (2026-08: pipeline/jobs/settings/cross_page_analyzer
    # split into packages — hiddenimports must list the leaf modules,
    # PyInstaller does not recurse into packages from a bare package name)
    "main",
    "server",
    "config",
    "api.jobs",
    "api.jobs.upload",
    "api.jobs.listings",
    "api.jobs.page_image",
    "api.jobs.status",
    "api.jobs.actions",
    "api.review",
    "api.review_write",  # Round 139: 复核写路径拆分（api/review.py 尾部挂载）
    "api.report",
    "api.settings",
    "api.settings.read",
    "api.settings.write",
    "api.settings.rules",
    "api.settings.provider",
    "api.settings.probe",
    "db.client",
    "core.pipeline",
    "core.procpool",  # 2026-08-24: CPU 重活子进程池（300dpi 规范化 GIL 隔离）
    "core.watchdog",  # v12: 运行时看门狗（lifespan 内延迟导入 → 静态分析漏检）
    "core.pipeline.locks",
    "core.pipeline.state",
    "core.pipeline.ocr_support",
    "core.pipeline.self_heal",
    "core.pipeline.stage1",
    "core.pipeline.stage2",
    "core.pipeline.stage3",
    "core.pipeline.vision_gate",  # Round 139: stage3.py 函数内延迟导入 → 静态分析漏检
    "core.vision_config",  # Round 147: config.py 上帝文件拆分的 vision 配置叶子（显式登记保清单完整）
    "core.pipeline.engine",
    "core.rules",
    "core.rules.base",
    "core.rules.parsing",
    "core.rules.rule_time",
    "core.rules.rule_spec",
    "core.rules.rule_doc",
    "core.rules.llm_checks",
    "core.rules.gmp_basis",  # Round 14 GMP 法规依据映射（v7 findings.gmp_basis）
    # Round 141 (F8)：以下 guard 模块在生产路径全部为函数内延迟导入
    # （stage2.py / stage3.py / stage3_persisted.py）。PyInstaller 通常能静态
    # 抓到函数级 from-import，此处显式登记为预防性冗余 —— 打包后冒烟必须
    # 覆盖规格/LLM 护栏路径，不能只凭本清单声称已打包。
    "core.rules.spec_guard",
    "core.rules.llm_finding_guard",
    "core.rules.llm_guard_checks",
    "core.rules.llm_guard_dates",
    "core.rules.llm_guard_values",
    # 披露：core.pipeline.stage3_persisted / core.finding_fingerprint 未单列，
    # 经顶层 import 静态可达（Round 141 核验）；若未来改为延迟导入须补登记。
    "core.kb.store",  # v8 知识库：种子装载 + kb_entries 镜像
    "core.kb.retriever",  # v8 知识库：bigram-BM25 检索 + findings.kb_refs 富集
    "api.settings.kb",  # v8 知识库只读浏览端点
    "core.page_analyzer",
    "core.hw_signal",  # Round 7 OCR handwriting-signal extraction
    "core.cross_page_analyzer",  # shim — kept for apps importing the old name
    "core.ocr_client",
    "core.mineru_client",  # pipeline.py 动态导入（_get_ocr_backend）
    "core.mineru_markdown",  # Round 139: mineru markdown 解析（mineru_client 引用）
    "core.notify",  # Phase 12 Feishu job notifications
    "core.security",
    "core.health",
    "core.zh_map",
    "core.review_view",  # Round 139: 复核视图聚合（main.py 引用）
    "core.finding_types",  # Round 139: findings 类型常量单一真值
    "llm.client",
    "llm.router",  # Round 139: 多供应商路由（health/client 函数内延迟导入）
    # Phase 7: LLM adapter layer (dynamic import via get_adapter)
    "llm.adapters",
    "llm.adapters.base",
    "llm.adapters.openai_adapter",
    "llm.adapters.anthropic_adapter",
    "models.schemas",
    "logging_config",
    # Phase 8: LLM SDKs — imported by adapters but PyInstaller misses them
    # because adapter selection is dynamic (config-driven).
    "openai",
    "openai.types",
    "openai.types.chat",
    "openai.resources",
    "openai.resources.chat",
    "openai.resources.chat.completions",
    "anthropic",
    "anthropic.types",
    "anthropic.resources",
    "anthropic.resources.messages",
    # Phase 8: httpx — used by openai/anthropic SDKs for HTTP
    "httpx",
    "httpx._transports",
    "httpx._transports.default",
    "httpcore",
    "h11",
    "h2",
    "hpack",
    "hyperframe",
    # SQLite (used by aiosqlite)
    "sqlite3",
    "aiosqlite",
    # dotenv (config.py loads .env)
    "dotenv",
    # markupsafe (Jinja2 dep, sometimes missed)
    "markupsafe",
    # json (used everywhere)
    "json",
    # logging config file support
    "logging.config",
    "logging.handlers",
    # Phase 8: email.mime — used by report.py for DOCX generation if needed
    "email.mime",
    "email.mime.text",
    "email.mime.multipart",
    "email.mime.base",
    # Phase 8: requests + urllib3 (ocr_client.py, mineru_client.py)
    "requests",
    "urllib3",
    "urllib3.util",
    "urllib3.util.retry",
    "urllib3.connection",
    "urllib3.connectionpool",
    # Phase 8: certifi — SSL certificates for HTTPS requests to LLM/OCR APIs
    "certifi",
    "ssl",
    # Phase 8: anyio — used by Starlette/httpx for async I/O
    "anyio",
    "anyio._backends",
    "anyio._backends._asyncio",
    "sniffio",
    # Phase 8: PyMuPDF (optional, used by report.py if installed)
    "fitz",
]

# Filters to exclude unnecessary files
excludes = [
    # docling 是可选本地 OCR 后端（缺失即降级，见 core/docling_client.py）。
    # 冻结产物按设计不含 docling（其依赖 numpy 等重库均被排除，装了也跑不了）；
    # 开发机若安装了 docling，字面 `import docling` 会被静态收集并拉起 torch
    # （hook-torch collect_submodules 在本机崩溃 0xC0000409）⇒ 显式排除。
    "docling",
    "torch",
    "tkinter",
    "matplotlib",
    "numpy",
    "pandas",
    "scipy",
    "pytest",
    "IPython",
    "jupyter",
    "pylint",
    "mypy",
    "black",
    "flake8",
]

a = Analysis(
    ["server.py"],
    pathex=[str(_PROJECT_ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="pbc-server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # Keep console for log output (Electron captures stdout)
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="pbc-server",
)
