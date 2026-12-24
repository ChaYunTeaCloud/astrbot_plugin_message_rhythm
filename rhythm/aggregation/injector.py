"""平台事件快照与聚合事件合成。"""

import copy

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, Plain

from .aggregate import AggregationWindow
from ..extra_keys import SENDING_RUN_MARKERS

# 重注入标记：插件自己的合成事件会重走完整的 AstrBot pipeline，插件会根据此标记跳过对它的聚合
AGGREGATED_EXTRA = "_rhythm_aggregated"

# 已计算的 handler extras 与发送运行标记：不随快照进入重注入事件
_EXCLUDED_EXTRAS = (
    frozenset(
        {
            "activated_handlers",
            "handlers_parsed_params",
            "parsed_params",
        }
    )
    | SENDING_RUN_MARKERS
)


def snapshot_event(original: AstrMessageEvent) -> AstrMessageEvent:
    """复制平台事件，得到一份浅拷贝的事件快照。

    必须在截断开窗原事件之前调用，构造失败时抛异常。

    Args:
        original: 创建窗口的原平台事件
    Returns:
        AstrMessageEvent: 保留平台子类与平台资源、但公共运行状态独立的快照
    """
    snapshot = copy.copy(original)  # 保留平台子类及 bot/client/输出通道等属性
    snapshot.message_obj = copy.copy(original.message_obj)  # 浅复制消息对象
    snapshot.message_obj.message = list(original.message_obj.message)  # 新的组件列表

    # 重新初始化公共运行状态：独立 session / extras / trace / result / 停止标记
    AstrMessageEvent.__init__(
        snapshot,
        message_str=original.message_obj.message_str,  # 原始唤醒文本，尚未被剥前缀
        message_obj=snapshot.message_obj,
        platform_meta=original.platform_meta,
        session_id=original.session_id,
    )

    if snapshot.unified_msg_origin != original.unified_msg_origin:
        raise ValueError(
            "消息节拍器：聚合快照的 unified_msg_origin 与原事件不一致："
            f"{snapshot.unified_msg_origin!r} != {original.unified_msg_origin!r}"
        )

    # 复制筛选后的 extras 到快照自己的新字典
    for key, value in dict(original.get_extra() or {}).items():
        if key in _EXCLUDED_EXTRAS:
            continue
        snapshot.set_extra(key, value)

    return snapshot


def build_aggregated_event(
    snapshot: AstrMessageEvent, window: AggregationWindow
) -> AstrMessageEvent:
    """通过快照与窗口把多条文本聚合一个事件：新字符串、新组件列表。

    注：消息链只保留创建该窗口的消息里指向 bot 的 At 以及一个承载合并文本的 Plain。

    Args:
        snapshot: 应为由 `snapshot_event` 产出的隔离快照
        window: 待冲刷的聚合窗口
    Returns:
        AstrMessageEvent: 聚合后的合成事件，与形参 snapshot 是同一对象
    """
    continuations = list(window.texts[1:])  # 新列表，不别名窗口
    merged_text = "\n".join([snapshot.message_str, *continuations])

    self_id = str(snapshot.get_self_id())
    retained_ats = [
        component
        for component in snapshot.message_obj.message
        if isinstance(component, At) and str(getattr(component, "qq", "")) == self_id
    ]

    snapshot.message_obj.message = [*retained_ats, Plain(text=merged_text)]
    snapshot.message_str = merged_text
    # 同步消息对象上的文本
    snapshot.message_obj.message_str = merged_text
    # 设置重注入标记
    snapshot.set_extra(AGGREGATED_EXTRA, True)
    return snapshot
