"""把入站事件、当前窗口以及配置映射成聚合决策，并提供窗口的创建/并入与到期判定纯函数。"""

from dataclasses import dataclass
from typing import NamedTuple

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, Plain


@dataclass
class AggregationWindow:
    """单个会话正在聚合的窗口。

    文本与源消息 id 按到达顺序保留；
    一个窗口的总消息条数就是 len(texts)。
    """

    umo: str
    """会话唯一标识符（UMO）"""
    sender_id: str
    """本轮窗口的发送者 id（创建此窗口的请求的消息发送者）"""
    texts: list[str]
    """本轮窗口的消息文本列表"""
    message_ids: list[str]
    """本轮窗口的消息源 id 列表（与 texts 一一对应，仅用于日志/调试）"""
    first_at: float
    """本轮窗口的第一条消息到达时间（单调时间，秒值）"""
    last_at: float
    """本轮窗口的最后一条消息到达时间（单调时间，秒值）"""


def deadline(window: AggregationWindow, config: AstrBotConfig) -> float:
    """计算何时到期（即窗口的下一个截止时间点），静默期与硬上限取先到者。

    静默期 0 表示立即到期；硬上限 0 表示不设硬上限，
    此时只取静默期。恒返回 float。

    Args:
        window: 聚合窗口
        config: 插件配置
    Returns:
        float: 下一截止时间（单调时间，秒值）
    """
    silence_due = window.last_at + config["aggregate"]["window_ms"] / 1000
    if config["aggregate"]["max_window_ms"] <= 0:
        return silence_due
    hard_due = window.first_at + config["aggregate"]["max_window_ms"] / 1000
    return min(silence_due, hard_due)


class Decision(NamedTuple):
    """当前消息的聚合决策：是否冲刷旧窗口、是否并入当前消息。"""

    flush_old: bool
    """是否先提交（冲刷）旧窗口"""
    buffer_current: bool
    """是否把当前消息并入窗口并截断原事件"""


def classify(
    event: AstrMessageEvent,
    window: AggregationWindow | None,
) -> Decision:
    """判断当前消息是否应冲刷旧窗口、是否应并入窗口，返回 `Decision`。

    判定顺序与重叠优先：命令、不可聚合组件、空正文、发送者与唤醒资格。
    命令或不可聚合组件先于空正文与发送者判定。

    Args:
        event: AstrBot 入站消息事件
        window: 该 UMO 当前的窗口；无窗口传 None
    Returns:
        Decision(flush_old, buffer_current): 是否冲刷旧窗口、是否并入当前消息
    """
    has_text = bool((event.message_str or "").strip())
    is_command = bool(event.get_extra("handlers_parsed_params") or {})

    # 只放行纯文本和对 bot 的 @，其它组件一律视为不可聚合
    self_id = str(event.get_self_id())
    eligible_components = True
    for component in list(event.message_obj.message or []):
        if isinstance(component, Plain):
            continue
        is_bot_at = (
            isinstance(component, At) and str(getattr(component, "qq", "")) == self_id
        )
        if is_bot_at:
            continue
        eligible_components = False
        break

    sender_id = event.get_sender_id()
    is_wake = bool(event.is_at_or_wake_command)

    # 无窗口：命令、不可聚合组件、空正文、非唤醒消息直接放行；其余开新窗口
    if window is None:
        if is_command:
            return Decision(flush_old=False, buffer_current=False)
        if not eligible_components:
            return Decision(flush_old=False, buffer_current=False)
        if not has_text:
            return Decision(flush_old=False, buffer_current=False)
        if not is_wake:
            return Decision(flush_old=False, buffer_current=False)
        return Decision(flush_old=False, buffer_current=True)

    # 已有窗口：任一发送者的命令或不可聚合组件都先冲刷再放行
    if is_command or not eligible_components:
        return Decision(flush_old=True, buffer_current=False)
    # 空正文放行：不并入、不刷新、不冲刷
    if not has_text:
        return Decision(flush_old=False, buffer_current=False)
    # 同一发送者续聊直接并入，不要求再次唤醒
    if sender_id == window.sender_id:
        return Decision(flush_old=False, buffer_current=True)
    # 异发送者：具备唤醒资格的文本先冲刷旧窗口再开新窗口，否则直接放行（不并入窗口）
    if is_wake:
        return Decision(flush_old=True, buffer_current=True)
    return Decision(flush_old=False, buffer_current=False)


def is_due(window: AggregationWindow, config: AstrBotConfig, now: float) -> bool:
    """窗口是否已到期：条数达上限或时间到期。

    Args:
        window: 窗口
        config: 聚合配置
        now: 单调时间（秒值）
    Returns:
        bool: 是否应当冲刷
    """
    if (
        config["aggregate"]["max_messages"] > 0
        and len(window.texts) >= config["aggregate"]["max_messages"]
    ):
        return True
    return now >= deadline(window, config)


def extend(
    window: AggregationWindow | None, event: AstrMessageEvent, now: float
) -> AggregationWindow:
    """用当前消息开新窗口或并入已有窗口，返回窗口对象。

    window 为 None 时创建一个新窗口；
    否则原地追加文本与源 id、刷新 last_at，并返回同一个窗口。
    续聊不覆盖 umo、sender_id、first_at。

    Args:
        window: 窗口对象；无窗口传 None
        event: AstrBot 入站消息事件
        now: 单调时间（秒值），用于窗口截止时间计算
    Returns:
        AggregationWindow: 新窗口或并入后的原窗口
    """
    text = event.message_str or ""
    message_id = str(getattr(event.message_obj, "message_id", "") or "")
    if window is None:
        return AggregationWindow(
            umo=event.unified_msg_origin,
            sender_id=event.get_sender_id(),
            texts=[text],
            message_ids=[message_id],
            first_at=now,
            last_at=now,
        )
    window.texts.append(text)
    window.message_ids.append(message_id)
    window.last_at = now
    return window
