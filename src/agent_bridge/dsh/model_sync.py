"""LiteLLM 模型目录定时同步的纯合并与默认值规则。

本模块不读写数据库与网络，只负责把拉取结果合并进现有工作台模型目录、计算
新增模型的默认输出上限以及回落失效的默认模型，便于集中测试。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from agent_bridge.agent_workspace.models import WorkspaceModel, workspace_model

# 新增模型的单次输出上限兜底规则（常量集中定义）：
# - LiteLLM 给出正值：min(输出上限, MAX_NEW_MODEL_MAX_TOKENS)
# - 未给出且 context_window > 0：clamp(floor(context_window * 0.125), 16384, 65536)
# - 均缺失：16384
MAX_NEW_MODEL_MAX_TOKENS = 65536
MIN_FALLBACK_OUTPUT_TOKENS = 16384
CONTEXT_WINDOW_OUTPUT_RATIO = 0.125
MAX_MODEL_CONTEXT_WINDOW = 10_000_000


@dataclass(frozen=True)
class CatalogMerge:
    """一次目录合并的结果与变更摘要。"""

    models: list[WorkspaceModel]
    added: int
    removed: int
    changed: bool


def _positive_integer(value: Any) -> int:
    """把上游元数据规范化为正整数；非法/非正数按 0 处理。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return 0
        number = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text.isdecimal():
            return 0
        try:
            number = int(text)
        except ValueError:
            return 0
    elif isinstance(value, int):
        number = value
    else:
        return 0
    return number if number > 0 else 0


def _safe_token_count(value: Any) -> int:
    """上下文长度元数据：只接受 1..10,000,000，非法值按 0 处理。"""
    number = _positive_integer(value)
    return number if number <= MAX_MODEL_CONTEXT_WINDOW else 0


def default_max_tokens(context_window: Any, max_output_tokens: Any = 0) -> int:
    """计算新增模型的单次输出上限（token）。"""
    output = _positive_integer(max_output_tokens)
    if output > 0:
        return min(output, MAX_NEW_MODEL_MAX_TOKENS)
    window = _safe_token_count(context_window)
    if window > 0:
        estimated = math.floor(window * CONTEXT_WINDOW_OUTPUT_RATIO)
        return max(MIN_FALLBACK_OUTPUT_TOKENS, min(MAX_NEW_MODEL_MAX_TOKENS, estimated))
    return MIN_FALLBACK_OUTPUT_TOKENS


def _new_model(entry: dict[str, Any], model_id: str) -> WorkspaceModel:
    window = _safe_token_count(entry.get("context_window"))
    output = _positive_integer(entry.get("max_output_tokens"))
    vision_raw = entry.get("supports_vision")
    vision = vision_raw if isinstance(vision_raw, bool) else False
    return workspace_model(
        model_id,
        context_window=window,
        max_tokens=default_max_tokens(window, output),
        supports_vision=vision,
    )


def merge_catalog(
    current_models: list[WorkspaceModel], fetched_models: list[dict[str, Any]]
) -> CatalogMerge:
    """按模型 ID 合并现有目录与最新拉取结果。

    - 已有模型保留全部人工配置与原相对顺序，只随列表去留；
    - 新增模型按拉取顺序追加，元数据非法的字段回落 0 / False；
    - 新列表缺失的模型直接删除。
    """
    current_by_id = {str(model["id"]): model for model in current_models}
    fetched_by_id: dict[str, dict[str, Any]] = {}
    fetched_order: list[str] = []
    for entry in fetched_models:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id")
        if not isinstance(raw_id, str):
            continue
        model_id = raw_id.strip()
        if not model_id or model_id in fetched_by_id:
            continue
        fetched_by_id[model_id] = entry
        fetched_order.append(model_id)

    retained_ids = set(fetched_by_id)
    models: list[WorkspaceModel] = []
    for model in current_models:
        if str(model["id"]) in retained_ids:
            models.append(dict(model))
    for model_id in fetched_order:
        if model_id in current_by_id:
            continue
        models.append(_new_model(fetched_by_id[model_id], model_id))

    added = sum(1 for model_id in fetched_order if model_id not in current_by_id)
    removed = sum(1 for model in current_models if str(model["id"]) not in retained_ids)
    return CatalogMerge(
        models=models,
        added=added,
        removed=removed,
        changed=models != [dict(model) for model in current_models],
    )


def fallback_default_model(current_default: str, models: list[WorkspaceModel]) -> str:
    """目录变更后回落失效的全局默认模型。

    仍在目录中或原值为空则保持不变；失效时选择 ``context_window`` 最大的模型，
    并列取目录中靠前者；目录为空时返回空串。
    """
    current = str(current_default or "")
    if not current:
        return ""
    ids = {str(model["id"]) for model in models}
    if current in ids:
        return current
    if not models:
        return ""
    best = models[0]
    for model in models[1:]:
        if int(model.get("context_window") or 0) > int(best.get("context_window") or 0):
            best = model
    return str(best["id"])
