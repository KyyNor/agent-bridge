"""从 OpenAI 兼容模型端点自动获取工作台可用模型目录。

主接口为 ``GET {base_url}/models``（vLLM 直通时通常带 ``max_model_len``；
Bifrost 直通通道会透传 ``context_length`` / ``max_input_tokens``）。主接口
缺少上下文或图片元数据时，依次尝试 LiteLLM 详情接口 ``GET /model/info``
（仅定时同步路径启用）、管理接口 ``GET /api/models/details`` 与单模型
``GET {base_url}/models/{id}``；兜底查询受总时限与次数上限约束，这些接口
不可用、鉴权失败或格式不符时静默跳过，不影响主列表结果。

API Key 只用于本次请求的 Authorization 头，不写入日志、异常或返回值。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import re
import time
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

FETCH_TIMEOUT_SECONDS = 15.0
# 整个拉取（主列表 + 兜底）的总预算，避免条数多时串行请求阻塞数分钟。
TOTAL_DEADLINE_SECONDS = 30.0
# 单模型兜底查询上限；其余模型保持 context_window=0，不阻塞管理请求。
MAX_SINGLE_MODEL_FALLBACKS = 20
# 与 dsh/config.py 的 MAX_TOKEN_LIMIT_TOKENS 保持一致；元数据异常大时视为不可用。
_MAX_TOKEN_LIMIT = 10_000_000
_CONTEXT_KEYS = ("context_window", "context_length", "max_input_tokens", "max_model_len")
_OUTPUT_KEYS = ("max_output_tokens", "max_completion_tokens")
_monotonic = time.monotonic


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

    def apply_litellm_info(self, entry: dict[str, Any]) -> None:
        """应用 LiteLLM ``/model/info`` 条目：元数据位于 ``model_info`` 子对象。"""
        info = entry.get("model_info")
        info = info if isinstance(info, dict) else {}
        if not self.context_window:
            window = _context_window(info) or _context_window(entry)
            if window:
                self.context_window = window
                self.context_source = "model_info"
        if not self.max_output_tokens:
            output = _first_positive(
                info, ("max_output_tokens", "max_completion_tokens", "max_tokens")
            ) or _first_positive(
                entry, ("max_output_tokens", "max_completion_tokens", "max_tokens")
            )
            if output:
                self.max_output_tokens = output
        if self.supports_vision is None:
            vision = info.get("supports_vision")
            if isinstance(vision, bool):
                self.supports_vision = vision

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


def redact_base_url(value: str) -> str:
    """日志脱敏：只保留 scheme、host（含端口）与 path，去掉凭据、查询串与片段。"""
    raw = str(value or "").strip()
    try:
        parsed = urlparse(raw)
    except ValueError:
        return "<invalid>"
    if not parsed.scheme or not parsed.netloc:
        return "<invalid>"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    return f"{parsed.scheme}://{netloc}{parsed.path or ''}"


def _positive_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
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


def _modality_tokens(value: str) -> set[str]:
    """只解析 ``->`` 左侧的输入模态；右侧是输出模态，不代表支持图片输入。"""
    input_part = value.split("->", 1)[0]
    return {
        token.strip().lower()
        for token in re.split(r"[+,/\s]+", input_part)
        if token.strip()
    }


def _vision_from_modalities(value: Any) -> bool | None:
    if isinstance(value, list):
        tokens = {item.strip().lower() for item in value if isinstance(item, str) and item.strip()}
        return "image" in tokens if tokens else None
    if isinstance(value, str) and value.strip():
        tokens = _modality_tokens(value)
        return "image" in tokens if tokens else None
    return None


def _supports_vision(entry: dict[str, Any]) -> bool | None:
    for key in ("modalities", "architecture"):
        section = entry.get(key)
        if not isinstance(section, dict):
            continue
        for field in ("input", "input_modalities"):
            if field not in section:
                continue
            verdict = _vision_from_modalities(section.get(field))
            if verdict is not None:
                return verdict
        modality = section.get("modality")
        if isinstance(modality, str) and modality.strip():
            return "image" in _modality_tokens(modality)
    direct = entry.get("input_modalities")
    return _vision_from_modalities(direct)


def _model_id(entry: dict[str, Any]) -> str:
    for key in ("id", "model_id", "model_name", "model", "name"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _looks_like_model_entry(entry: dict[str, Any]) -> bool:
    if any(key in entry for key in (*_CONTEXT_KEYS, *_OUTPUT_KEYS)):
        return True
    return any(key in entry for key in ("modalities", "architecture", "input_modalities"))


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
            if _looks_like_model_entry(payload):
                candidates = [payload]
            else:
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
    """只接受请求的模型 ID 匹配，或响应本身不带模型 ID 的元数据对象。"""
    entries = _detail_entries(payload)
    if model_id in entries:
        return entries[model_id]
    if entries:
        return None
    candidate = payload
    if isinstance(candidate, dict):
        for key in ("data", "result"):
            value = candidate.get(key)
            if isinstance(value, dict):
                candidate = value
                break
            if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
                candidate = value[0]
                break
    if isinstance(candidate, dict) and not _model_id(candidate) and _looks_like_model_entry(candidate):
        return candidate
    return None


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _remaining_timeout(deadline: float) -> float:
    remaining = deadline - _monotonic()
    if remaining <= 0:
        return 0.0
    return min(FETCH_TIMEOUT_SECONDS, remaining)


def _optional_json(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    *,
    label: str,
    deadline: float,
) -> Any:
    timeout = _remaining_timeout(deadline)
    if timeout <= 0:
        logger.debug("模型元数据兜底查询达到总时限 label=%s", label)
        return None
    try:
        response = client.get(url, headers=headers, timeout=timeout)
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


def _fetch_primary(
    client: httpx.Client,
    endpoint: str,
    headers: dict[str, str],
    *,
    timeout: float,
) -> list[tuple[str, dict[str, Any]]]:
    url = f"{endpoint}/models"
    safe_endpoint = redact_base_url(endpoint)
    try:
        response = client.get(url, headers=headers, timeout=timeout)
    except httpx.TimeoutException as exc:
        logger.warning("获取工作台模型列表超时 base_url=%s", safe_endpoint)
        raise ValidationError("获取模型列表超时，请检查 Base URL 与网络连通性") from exc
    except httpx.HTTPError as exc:
        logger.warning("获取工作台模型列表失败 base_url=%s error=%s", safe_endpoint, type(exc).__name__)
        raise ValidationError("无法连接模型端点，请检查 Base URL 与网络连通性") from exc
    if response.status_code < 200 or response.status_code >= 300:
        logger.warning("获取工作台模型列表失败 base_url=%s status=%s", safe_endpoint, response.status_code)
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


def _management_base(endpoint: str) -> str:
    """保留 Base URL 的反向代理前缀，去掉末尾 OpenAI ``/v1`` 段。"""
    parsed = urlparse(endpoint)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        prefix = path[:-3]
    elif "/v1/" in path:
        prefix = path.split("/v1/", 1)[0]
    else:
        prefix = path
    prefix = prefix.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{prefix}"


def _management_details_url(endpoint: str) -> str:
    """保留 Base URL 的反向代理前缀，只把 OpenAI ``/v1`` 段换成管理接口。"""
    return f"{_management_base(endpoint)}/api/models/details"


def _model_info_urls(endpoint: str) -> list[str]:
    """LiteLLM 详情接口候选地址：优先剥掉 ``/v1``，404 时回退 ``/v1/model/info``。"""
    urls = [f"{_management_base(endpoint)}/model/info"]
    fallback = f"{endpoint}/model/info"
    if fallback not in urls:
        urls.append(fallback)
    return urls


def _is_meaningful(value: Any) -> bool:
    """合并同名 deployment 时判断字段是否可覆盖缺失值。"""
    if isinstance(value, bool):
        return True
    if value is None or value == "" or value == 0:
        return False
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _merge_info_entry(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """确定性合并同名 deployment：已有非空字段优先，缺失字段由后续条目补齐。"""
    merged = dict(existing)
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_info_entry(merged[key], value)
        elif key not in merged or (not _is_meaningful(merged[key]) and _is_meaningful(value)):
            merged[key] = value
    return merged


def _model_info_entries(payload: Any) -> dict[str, dict[str, Any]]:
    """解析 LiteLLM ``/model/info`` 响应，按 ``model_name`` 合并多个 deployment。"""
    raw = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        identifier = _model_id(item)
        if not identifier:
            continue
        existing = result.get(identifier)
        result[identifier] = _merge_info_entry(existing, item) if existing else dict(item)
    return result


def _fetch_model_info(
    client: httpx.Client,
    endpoint: str,
    headers: dict[str, str],
    *,
    deadline: float,
) -> dict[str, dict[str, Any]]:
    """拉取 LiteLLM ``/model/info``；任何失败只告警并降级为空字典。"""
    urls = _model_info_urls(endpoint)
    for index, url in enumerate(urls):
        timeout = _remaining_timeout(deadline)
        if timeout <= 0:
            logger.warning("LiteLLM /model/info 查询达到总时限，降级为 /models 元数据")
            return {}
        safe_url = redact_base_url(url)
        try:
            response = client.get(url, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            logger.warning(
                "LiteLLM /model/info 查询失败，降级为 /models 元数据 url=%s error=%s",
                safe_url,
                type(exc).__name__,
            )
            return {}
        if 200 <= response.status_code < 300:
            try:
                payload = response.json()
            except ValueError:
                logger.warning(
                    "LiteLLM /model/info 响应不是合法 JSON，降级为 /models 元数据 url=%s",
                    safe_url,
                )
                return {}
            entries = _model_info_entries(payload)
            raw = payload.get("data", payload) if isinstance(payload, dict) else payload
            if not isinstance(raw, list):
                logger.warning(
                    "LiteLLM /model/info 响应格式不符合预期，降级为 /models 元数据 url=%s",
                    safe_url,
                )
                return {}
            logger.info(
                "LiteLLM /model/info 详情获取完成 url=%s models=%d", safe_url, len(entries)
            )
            return entries
        if response.status_code == 404 and index + 1 < len(urls):
            continue
        logger.warning(
            "LiteLLM /model/info 查询失败 status=%s url=%s，降级为 /models 元数据",
            response.status_code,
            safe_url,
        )
        return {}
    return {}


def _single_model_url(endpoint: str, model_id: str) -> str:
    # 部分网关用 provider/model 作为 ID，斜杠应保留在路径中而不是编码成 %2F。
    return f"{endpoint}/models/{quote(model_id, safe='/:@-._~')}"


def fetch_workspace_models(
    base_url: str, *, api_key: str = "", include_model_info: bool = False
) -> list[dict[str, Any]]:
    """拉取端点模型列表并解析上下文长度、输出上限与图片输入元数据。

    ``include_model_info`` 仅在定时同步路径启用：带 API Key 时额外读取 LiteLLM
    ``/model/info`` 补充 ``supports_vision`` 与输出上限；失败时告警并继续降级。
    """
    endpoint = base_url.rstrip("/")
    if not endpoint:
        raise ValidationError("请填写 Base URL，或先在运行配置中设置公共 Base URL")
    key = str(api_key or "").strip()
    headers = _headers(key)
    deadline = _monotonic() + TOTAL_DEADLINE_SECONDS
    with httpx.Client(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
        primary = _fetch_primary(
            client, endpoint, headers, timeout=_remaining_timeout(deadline) or FETCH_TIMEOUT_SECONDS
        )
        entries = [_ModelEntry(id=identifier) for identifier, _ in primary]
        for model, (_, source) in zip(entries, primary, strict=True):
            model.apply_metadata(source, source_name="models")

        if include_model_info and key and entries:
            info_entries = _fetch_model_info(client, endpoint, headers, deadline=deadline)
            for model in entries:
                detail = info_entries.get(model.id)
                if detail is not None:
                    model.apply_litellm_info(detail)

        if entries and any(model.context_window == 0 or model.supports_vision is None for model in entries):
            details_payload = _optional_json(
                client,
                _management_details_url(endpoint),
                headers,
                label="details",
                deadline=deadline,
            )
            if details_payload is not None:
                details = _detail_entries(details_payload)
                for model in entries:
                    detail = details.get(model.id)
                    if detail is not None:
                        model.apply_metadata(detail, source_name="details")

        missing_context = [model for model in entries if not model.context_window]
        for index, model in enumerate(missing_context):
            if index >= MAX_SINGLE_MODEL_FALLBACKS:
                logger.warning(
                    "模型元数据单模型兜底查询达到上限 limit=%d remaining=%d",
                    MAX_SINGLE_MODEL_FALLBACKS,
                    len(missing_context) - index,
                )
                break
            if _remaining_timeout(deadline) <= 0:
                logger.warning(
                    "模型元数据兜底查询达到总时限 deadline_seconds=%s remaining=%d",
                    TOTAL_DEADLINE_SECONDS,
                    len(missing_context) - index,
                )
                break
            payload = _optional_json(
                client,
                _single_model_url(endpoint, model.id),
                headers,
                label="model",
                deadline=deadline,
            )
            if payload is None:
                continue
            detail = _single_detail_entry(payload, model.id)
            if detail is not None:
                model.apply_metadata(detail, source_name="model")

    return [model.as_dict() for model in sorted(entries, key=lambda item: item.id.lower())]
