"""托管模型的压缩预算：总预留为窗口的 15%，至少 35,000 tokens。"""

# DSH compaction-basic 加载时要求 thresholdRatio > 默认 retainRatio(0.16)；
# thresholdRatio = (window - reserve) / window，窗口 <= 35000 时预留 35000 会导致
# 阈值不大于 0（插件拒绝加载或没有可用压力预算）。因此显式声明的小窗口在注入
# 侧统一抬升到满足 35000 预留与 16% 留存的最小兼容窗口，再按正常口径计算。
MIN_COMPACTION_RESERVE = 35_000
MIN_MANAGED_CONTEXT_WINDOW = 41_667


def compaction_reserve(context_window: int) -> int:
    """向上取整预留量；0 表示沿用上游，小窗口仍预留至少 35,000 tokens。"""
    if context_window <= 0:
        return 0
    return max((context_window * 15 + 99) // 100, MIN_COMPACTION_RESERVE)


def effective_context_window(context_window: int) -> int:
    """注入侧实际使用的上下文窗口；0 保持不声明。"""
    if context_window <= 0:
        return 0
    return max(context_window, MIN_MANAGED_CONTEXT_WINDOW)
