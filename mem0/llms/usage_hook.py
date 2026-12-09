"""可插拔的模型用量采集钩子。

SDK 自身不采集任何用量，也不依赖服务层。宿主进程（如 ksc-mem0）在启动时通过
`set_usage_recorder()` 注册回调，即可在每次模型调用后收到原始响应与元信息。

设计约束：
- 未注册回调时零开销（仅一次 None 判断）；
- 回调异常永不上抛，绝不影响模型调用本身；
- 只传原始 response / exception，字段解析由宿主侧完成（SDK 不持有计量口径）。
"""

import logging
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

# (call_kind, payload) -> None；call_kind ∈ chat / embedding / rerank
UsageRecorder = Callable[[str, Dict[str, Any]], None]

_recorder: Optional[UsageRecorder] = None


def set_usage_recorder(recorder: Optional[UsageRecorder]) -> None:
    """注册（或清除）用量采集回调。"""
    global _recorder
    _recorder = recorder


def clear_usage_recorder() -> None:
    set_usage_recorder(None)


def has_usage_recorder() -> bool:
    return _recorder is not None


def record_usage(call_kind: str, **payload: Any) -> None:
    """投递一次调用记录；任何异常都只记 debug 日志。"""
    recorder = _recorder
    if recorder is None:
        return
    try:
        recorder(call_kind, payload)
    except Exception as exc:  # noqa: BLE001
        logger.debug("usage recorder failed for %s: %s", call_kind, exc)
