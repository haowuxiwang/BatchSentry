"""视觉互证 (VLM) 配置载入 — config.py 的叶子拆分（2026-12-08）。

上帝文件门禁（test_repo_hygiene::TestNoGodFiles）要求 config.py ≤1200
物理行；本块按「纯判据下沉 + 入口逐名 re-export + 新模块叶子化」先例
（release_gate→gate_facts 等）搬出。config.py 仍 re-export
VisionConfig / load_vision_config，调用方与测试面（monkeypatch
config.load_vision_config）不变。

叶子化：模块级不 import config（避免循环导入）；运行期依赖在函数内
局部导入 —— 与 core/pipeline/vision_gate.py 的调用期读 env 语义一致。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from config import ProviderConfig

logger = logging.getLogger(__name__)


@dataclass
class VisionConfig:
    """定向视觉互证配置。

    provider 是临时 ProviderConfig：复用某个**已注册** provider 的
    protocol/base_url/api_key，模型独立指定（VISION_MODEL）——
    文本主力模型未必能读图，互证模型必须单独选。
    """
    provider: ProviderConfig
    max_pages: int
    max_cells: int


def load_vision_config() -> VisionConfig | None:
    """读取视觉互证配置；缺任一必填项返回 None（整个门禁 no-op）。

    env:
      VISION_PROVIDER: 已注册 provider 名（复用其端点与 Key）
      VISION_MODEL:    视觉模型标识（必填）
      VISION_MAX_PAGES / VISION_MAX_CELLS: 成本上限（默认 3 页 / 每页 8 格）

    与 _env_int 同策略：误配置不崩、只是不生效。日志不打印端点/模型名。
    """
    from config import ProviderConfig, _env_int, _load_all_providers

    name = os.getenv("VISION_PROVIDER", "").strip().lower()
    model = os.getenv("VISION_MODEL", "").strip()
    if not name or not model:
        return None
    base = _load_all_providers().get(name)
    if base is None or not base.api_key:
        logger.warning(
            "VISION_PROVIDER 未注册或缺少 API Key — 视觉互证不启用"
        )
        return None
    return VisionConfig(
        provider=ProviderConfig(
            name="_vision_gate",
            protocol=base.protocol,
            api_key=base.api_key,
            base_url=base.base_url,
            model=model,
        ),
        max_pages=max(1, _env_int("VISION_MAX_PAGES", 3)),
        max_cells=max(1, _env_int("VISION_MAX_CELLS", 8)),
    )