"""DSH 与 Pi 共用的托管模型配置。"""

from typing import TypedDict

from agent_bridge.agent_workspace.compaction import effective_context_window


class WorkspaceModel(TypedDict):
    id: str
    context_window: int
    max_tokens: int
    supports_vision: bool | None


def workspace_model(
    model_id: str, *, context_window: int = 0, max_tokens: int = 0, supports_vision: bool | None = None,
) -> WorkspaceModel:
    return WorkspaceModel(id=model_id, context_window=context_window, max_tokens=max_tokens, supports_vision=supports_vision)


def model_declaration(model: WorkspaceModel) -> dict[str, object]:
    """两种 Agent 共用的逐模型字段。未声明的值不能写成 0。"""
    entry: dict[str, object] = {"id": model["id"], "name": model["id"]}
    vision = model["supports_vision"]
    if vision is not None:
        entry["input"] = ["text", "image"] if vision else ["text"]
    if window := effective_context_window(model["context_window"]):
        entry["contextWindow"] = window
    if output := model["max_tokens"]:
        entry["maxTokens"] = output
    return entry
