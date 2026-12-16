"""从 OpenAI 兼容模型端点自动获取工作台可用模型目录。

主接口为 ``GET {base_url}/models``（vLLM 直通时通常带 ``max_model_len``；
Bifrost 直通通道会透传 ``context_length`` / ``max_input_tokens``）。主接口
缺少上下文或图片元数据时，依次尝试管理接口 ``GET /api/models/details`` 与
单模型 ``GET {base_url}/models/{id}``；这两个兜底接口不可用、鉴权失败或
格式不符时静默跳过，不影响主列表结果。

API Key 只用于本次请求的 Authorization 头，不写入日志、异常或返回值。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

FETCH_TIMEOUT_SECONDS = 15.0
# 与 dsh/config.py 的 MAX_TOKEN_LIMIT_TOKENS 保持一致；元数据异常大时视为不可用。
_MAX_TOKEN_LIMIT = 10_000_000
_CONTEXT_KEYS = ("context_window", "context_length", "max_input_tokens", "max_model_len")
_OUTPUT_KEYS = ("max_output_tokens", "max_completion_tokens")


@dataclass
class _ModelEntry:
    id: str
    context_window: int = 0
    max_output_tokens: int = 0
    supports_vision: bool | None = None
    context_source: str = "none"

    def apply_metadata(self, source: dict[str, Any], *, source_name: str) -> None:
        if not self.context_window:
            window = _context_window(source)
            if window:
                self.context_window = window
                self.context_source = source_name
        if not self.max_output_tokens:
            self.max_output_tokens = _first_positive(source, _OUTPUT_KEYS)
        if self.supports_vision is None:
            self.supports_vision = _supports_vision(source)

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "context_window": self.context_window,
            "context_source": self.context_source,
        }
        if self.max_output_tokens:
            result["max_output_tokens"] = self.max_output_tokens
        if self.supports_vision is not None:
            result["supports_vision"] = self.supports_vision
        return result


def _positive_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        return 0
    return number if 0 < number <= _MAX_TOKEN_LIMIT else 0


def _first_positive(entry: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        value = _positive_int(entry.get(key))
        if value:
            return value
    return 0


def _context_window(entry: dict[str, Any]) -> int:
    return _first_positive(entry, _CONTEXT_KEYS)


def _supports_vision(entry: dict[str, Any]) -> bool | None:
    for modalities_key, list_keys in (
        ("modalities", ("input",)),
        ("architecture", ("input_modalities",)),
    ):
        modalities = entry.get(modalities_key)
        if not isinstance(modalities, dict):
            continue
        for list_key in list_keys:
            inputs = modalities.get(list_key)
            if isinstance(inputs, list):
                values = {item.strip().lower() for item in inputs if isinstance(item, str) and item.strip()}
                if values:
                    return "image" in values
        modality = modalities.get("modality")
        if isinstance(modality, str) and modality.strip():
            return "image" in modality.lower()
    direct = entry.get("input_modalities")
    if isinstance(direct, list):
        values = {item.strip().lower() for item in direct if isinstance(item, str) and item.strip()}
        if values:
            return "image" in values
    return None


def _model_id(entry: dict[str, Any]) -> str:
    for key in ("id", "model_id", "model", "name"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _primary_entries(payload: Any) -> list[tuple[str, dict[str, Any]]]:
    raw = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        raise ValidationError("模型列表响应格式不符合 OpenAI 兼容接口约定")
    entries: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            identifier = item.strip()
            source: dict[str, Any] = {}
        elif isinstance(item, dict):
            identifier = _model_id(item)
            source = item
        else:
            continue
        if not identifier or identifier in seen:
            continue
        seen.add(identifier)
        entries.append((identifier, source))
    return entries


def _detail_entries(payload: Any) -> dict[str, dict[str, Any]]:
    """把管理接口或单模型响应的多种包装形态归一化为``模型 ID -> 元数据``。"""
    if isinstance(payload, list):
        candidates: list[Any] = payload
    elif isinstance(payload, dict):
        if _model_id(payload):
            candidates = [payload]
        else:
            wrapped = next(
                (
                    payload[key]
                    for key in ("data", "models", "items", "details", "result")
                    if key in payload and isinstance(payload[key], (list, dict))
                ),
                None,
            )
            if wrapped is not None:
                return _detail_entries(wrapped)
            candidates = [
                {"id": key, **value} if isinstance(value, dict) else {"id": key}
                for key, value in payload.items()
                if isinstance(key, str)
            ]
    else:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        identifier = _model_id(entry)
        if identifier:
            result[identifier] = entry
    return result


def _single_detail_entry(payload: Any, model_id: str) -> dict[str, Any] | None:
    entries = _detail_entries(payload)
    entry = entries.get(model_id) or next(iter(entries.values()), None)
    if entry is not None:
        return entry
    if isinstance(payload, dict) and _context_window(payload):
        return payload
    return None


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _optional_json(client: httpx.Client, url: str, headers: dict[str, str], *, label: str) -> Any:
    try:
        response = client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.debug("模型元数据兜底接口不可用 label=%s error=%s", label, type(exc).__name__)
        return None
    if response.status_code < 200 or response.status_code >= 300:
        logger.debug("模型元数据兜底接口跳过 label=%s status=%s", label, response.status_code)
        return None
    try:
        return response.json()
    except ValueError:
        logger.debug("模型元数据兜底接口响应不是 JSON label=%s", label)
        return None


def _fetch_primary(client: httpx.Client, endpoint: str, headers: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    url = f"{endpoint}/models"
    try:
        response = client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        logger.warning("获取工作台模型列表超时 base_url=%s", endpoint)
        raise ValidationError("获取模型列表超时，请检查 Base URL 与网络连通性") from exc
    except httpx.HTTPError as exc:
        logger.warning("获取工作台模型列表失败 base_url=%s error=%s", endpoint, type(exc).__name__)
        raise ValidationError("无法连接模型端点，请检查 Base URL 与网络连通性") from exc
    if response.status_code < 200 or response.status_code >= 300:
        logger.warning("获取工作台模型列表失败 base_url=%s status=%s", endpoint, response.status_code)
        if response.status_code in {401, 403}:
            raise ValidationError(
                f"获取模型列表失败：鉴权失败（HTTP {response.status_code}），请检查 API Key"
            )
        if response.status_code == 404:
            raise ValidationError("获取模型列表失败：上游返回 HTTP 404，请检查 Base URL 是否为 OpenAI 兼容接口")
        raise ValidationError(f"获取模型列表失败：上游返回 HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ValidationError("模型列表响应不是合法 JSON") from exc
    return _primary_entries(payload)


def fetch_workspace_models(base_url: str, *, api_key: str = "") -> list[dict[str, Any]]:
    """拉取端点模型列表并解析上下文长度、输出上限与图片输入元数据。"""
    endpoint = base_url.rstrip("/")
    if not endpoint:
        raise ValidationError("请填写 Base URL，或先在运行配置中设置公共 Base URL")
    key = str(api_key or "").strip()
    headers = _headers(key)
    with httpx.Client(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
        primary = _fetch_primary(client, endpoint, headers)
        entries = [_ModelEntry(id=identifier) for identifier, _ in primary]
        for model, (_, source) in zip(entries, primary, strict=True):
            model.apply_metadata(source, source_name="models")

        if entries and any(model.context_window == 0 or model.supports_vision is None for model in entries):
            parsed = urlparse(endpoint)
            origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else endpoint
            details_payload = _optional_json(
                client, f"{origin}/api/models/details", headers, label="details"
            )
            if details_payload is not None:
                details = _detail_entries(details_payload)
                for model in entries:
                    detail = details.get(model.id)
                    if detail is not None:
                        model.apply_metadata(detail, source_name="details")

        for model in entries:
            if model.context_window:
                continue
            payload = _optional_json(
                client,
                f"{endpoint}/models/{quote(model.id, safe='')}",
                headers,
                label="model",
            )
            if payload is None:
                continue
            detail = _single_detail_entry(payload, model.id)
            if detail is not None:
                model.apply_metadata(detail, source_name="model")

    return [model.as_dict() for model in sorted(entries, key=lambda item: item.id.lower())]
