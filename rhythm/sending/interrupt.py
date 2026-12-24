"""发送轮次的中断控制"""

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass

from astrbot.api.event import AstrMessageEvent


@dataclass
class SendRound:
    """一次发送轮次；结束后若被打断，它同时承载『待注入提醒』（同一对象）。"""

    sender_id: str
    """触发本轮回复的那条消息的发送者 id（本轮请求发起者）"""
    interrupt: asyncio.Event
    """中断信号"""
    # 中断信号若使用 bool 会导致叫不醒上一轮的等待，需要等上一轮的等待时间结束才会检测 bool
    # 即用户在打断 bot 的发送时，会话会被上一轮占用直到其 sleep 结束
    # 使用 asyncio.Event 则可以让上一轮的 sleep 提前结束
    active: bool = True
    """本轮是否仍在发送"""
    interrupted: bool = False
    """本轮是否被打断"""
    sent_text: str = ""
    """实际已发出内容"""
    remaining: str = ""
    """剩余未发出内容"""
    notice_injected: bool = False
    """本轮中断提醒是否已注入（到上下文中）"""

    async def wait_or_interrupt(self, delay: float) -> bool:
        """等 `delay` 秒，或本轮在此期间被 `set`；
        等待期间被 `set` 返回 `True` 表示被中断，等待正常结束则返回 `False`

        Args:
            delay: 等待秒数
        Returns:
            bool: 是否被打断
        """
        # 此处必须先单独判一次 `is_set()`
        # 直接用 `wait_for` 会漏掉已经 set 的事件，导致本轮发送被新消息打断却没收到中断信号
        # 且 `asyncio.wait_for(..., timeout=0)` 对已经 set 的事件也可能抛 `TimeoutError`（超时判定先于回调调度）
        if self.interrupt.is_set():
            return True
        try:
            await asyncio.wait_for(
                self.interrupt.wait(), timeout=delay
            )  # 等待中断信号被 set 或超时
        except asyncio.TimeoutError:
            return False
        return True

    def settle(self, *, interrupted: bool, sent_text: str, remaining: str) -> None:
        """收尾本轮发送：记录本轮此的结果并将本轮此标记为非活跃（`active` 置 False）

        Args:
            interrupted: 是否被新消息打断
            sent_text: 已发出的那些段的拼接文本（提醒里写清边界用）
            remaining: 剩余未发文本（被打断后随提醒注入一次并写进对话历史）
        """
        # 记录本轮的发送结果：是否被中断、已发出的文本、剩余未发文本，并且更新状态
        self.interrupted = interrupted
        self.sent_text = sent_text
        self.remaining = remaining
        self.active = False


_MAX_STATES = 512
"""轮次上限（非空闲轮次不受限，允许超出阈值）"""


class InterruptController:
    """中断控制器：按会话维护中断状态，并提供可被新消息唤醒的段间等待"""

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        # 使用 OrderedDict 记录最近使用顺序，超上限时删除最旧的空闲轮次
        # 插件在实例内是串行，无需加锁
        self._rounds: OrderedDict[str, SendRound] = OrderedDict()
        """发送轮次字典：key 为 umo，value 为该会话最近一轮"""

    def _del_idle(self, *, lock_umo: str) -> None:
        """超过上限时从最旧的一条开始删除空闲轮次；非空闲轮次及手动指定的 lock_umo 将不受上限限制

        Args:
            lock_umo: 手动指定不要删除的轮次（一般指定最新建的那条，防止误删）
        """

        def _is_idle(round_: SendRound) -> bool:
            """该轮次是否空闲"""
            if round_.active:
                return False
            pending_notice = (
                round_.interrupted
                and not round_.notice_injected
                and bool(round_.remaining)
            )  # 被中断且提醒未注入且仍有剩余未发文本则不视为空闲
            return not pending_notice

        for umo in list(self._rounds):
            if len(self._rounds) <= _MAX_STATES:
                break
            if umo == lock_umo:
                continue
            if _is_idle(self._rounds[umo]):  # 非空闲轮次不受上限限制
                del self._rounds[umo]

    def note_incoming(self, event: AstrMessageEvent) -> None:
        """记录一条入站消息，同一个发送者的新消息会打断正在进行的分段发送

        异常记 warning

        Args:
            event: 入站消息事件对象
        """
        try:
            round_ = self._rounds.get(event.unified_msg_origin)
            if round_ is None:  # 该会话没有正在管的轮次，就无所谓打断
                return
            sender_id = event.get_sender_id()
            # 只有同一发送者才中断，群聊中用户 A 在等自己的回复时，用户 B 的消息与他等的那个回复无关
            # 判定必须用 `sender_id`，不能用最近一条入站消息的发送者，它已被本次入站消息覆盖，比对必然匹配失败
            if round_.active and sender_id == round_.sender_id:
                round_.interrupt.set()
        except Exception:
            self.logger.warning(
                "消息节拍器：记录入站消息失败，已忽略该消息", exc_info=True
            )

    def begin(self, umo: str, sender_id: str) -> SendRound:
        """开启该会话新一轮发送，返回本轮轮次句柄

        新一轮会整对象替换上一轮：上一轮对象随即移出表外，其后的收尾只写到死对象，不影响新轮次。

        Args:
            umo: 会话标识
            sender_id: 触发本轮的那条消息的发送者 id（请求发起者）；供入站消息判定是否打断
        Returns:
            SendRound: 本轮轮次句柄
        """
        previous = self._rounds.get(umo)
        if previous is not None:
            previous.interrupt.set()  # 唤醒上一轮的等待（上一轮的 wait_or_interrupt 会据此立刻返回 True）

        round_ = SendRound(sender_id=sender_id, interrupt=asyncio.Event())
        self._rounds[umo] = round_
        self._rounds.move_to_end(umo)  # 取出后移动到末尾标记为最近使用
        if previous is None:
            self._del_idle(lock_umo=umo)
        return round_

    def take_notice(self, umo: str) -> str | None:
        """取出该会话待注入的中断提醒，并标记为已注入。

        Args:
            umo: 会话标识
        Returns:
            str | None: 提醒文本；无轮次 / 未中断 / 无剩余文本 / 已注入过时均为 `None`
        """
        round_ = self._rounds.get(umo)
        if round_ is None or round_.notice_injected:
            return None
        notice = (
            None
            if not round_.interrupted or not round_.remaining
            else (
                "<system_reminder>\n"
                "你之前有一条回复在发送过程中被用户手动打断了。"
                "这是正常的。在用户看来，你只是话说到一半。"
                "不要把“分段发送”、“被打断”、“没发出去”这类机制说给用户听；"
                "用户提起时，结合上下文自然回应，必要时重新组织内容。\n"
                "已经发出去的是：\n"
                + round_.sent_text
                + "\n\n还没发出去的是：\n"
                + round_.remaining
                + "\n</system_reminder>"
            )
        )
        if notice is None:
            return None
        round_.notice_injected = True
        return notice

    def clear(self) -> None:
        """清空全部发送轮次"""
        self._rounds.clear()
