"""聚合服务：聚合判定 / 窗口 / 定时器 / 重注入（合成事件塞回事件队列）。"""

import asyncio
import logging
from dataclasses import dataclass
from functools import cached_property

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent
from astrbot.api.platform import MessageType
from astrbot.api.star import Context

from .aggregate import (
    AggregationWindow,
    classify,
    deadline,
    extend,
    is_due,
)
from .injector import build_aggregated_event, snapshot_event


@dataclass
class _WindowEntry:
    """一个会话的窗口条目：窗口本体、创建窗口时的快照、当前定时器句柄。"""

    window: AggregationWindow
    """聚合窗口本体"""
    snapshot: AstrMessageEvent
    """创建窗口时的事件快照（用于重注入）"""
    handle: asyncio.TimerHandle | None
    """当前定时器句柄（None 表示窗口应立即冲刷）"""


class AggregationService:
    """把同会话同发送者的短文本合并为一次处理。"""

    def __init__(
        self,
        context: Context,
        logger: logging.Logger,
        config: AstrBotConfig,
    ) -> None:
        self._context = context
        self._logger = logger
        self._config = config

        self._windows: dict[str, _WindowEntry] = {}
        """窗口条目字典：key 为 umo，value 为该会话的窗口条目"""

    @cached_property
    def _loop(self) -> asyncio.AbstractEventLoop:
        """AstrBot 事件循环，懒加载（__init__ 时 AstrBot 可能还没进入循环运行状态）；用于取单调时钟与排窗口定时器"""
        return asyncio.get_running_loop()

    async def observe(self, event: AstrMessageEvent) -> None:
        """处理一条入站消息；聚合异常记 warning。"""
        try:
            self._observe_aggregation(event)
        except Exception:
            self._logger.warning(
                "消息节拍器：聚合处理失败，已忽略：umo=%s",
                event.unified_msg_origin,
                exc_info=True,
            )

    def _observe_aggregation(self, event: AstrMessageEvent) -> None:
        """聚合判定与窗口动作。"""
        if not self._config["aggregate"]["enabled"]:
            return

        # 不支持聚合的消息（仅对私聊或群聊的消息聚合）直接返回，不聚合也不修改已有窗口
        if not event.get_sender_id() or event.get_message_type() not in (
            MessageType.GROUP_MESSAGE,
            MessageType.FRIEND_MESSAGE,
        ):
            return

        now = self._loop.time()  # 单调时间（秒值），用于窗口截止时间计算

        # 取该 umo 的窗口条目；已到期的旧窗先冲刷，再视为无窗判断当前消息
        entry = self._windows.get(event.unified_msg_origin)
        if entry is not None and is_due(entry.window, self._config, now):
            self._flush(event.unified_msg_origin, entry.window)
            entry = None

        # 根据 classify 的决策执行该消息应采取的动作
        decision = classify(event, entry.window if entry else None)
        if decision.flush_old and entry is not None:
            self._flush(event.unified_msg_origin, entry.window)
        if decision.buffer_current:
            self._buffer(event.unified_msg_origin, event, now)

    def _buffer(
        self,
        umo: str,
        event: AstrMessageEvent,
        now: float,
    ) -> None:
        """把当前消息并入窗口：无条目时创建新窗口、有条目时并入。

        Args:
            umo: 聚合窗口所属会话的 umo
            event: AstrBot 入站消息事件
            now: 单调时间（秒值），用于窗口截止时间计算
        """
        entry = self._windows.get(umo)
        if entry is None:   # 无条目（不存在旧窗口）：创建新窗口、排定定时器、登记条目、到期则立即冲刷
            try:
                snapshot = snapshot_event(event)
            except Exception:
                self._logger.warning(
                    "消息节拍器：聚合快照构造失败，放行原事件：umo=%s",
                    umo,
                    exc_info=True,
                )
                return

            window = extend(None, event, now)
            due = is_due(window, self._config, now)
            handle: asyncio.TimerHandle | None = None
            if not due:
                handle = self._loop.call_at(
                    deadline(window, self._config), self._on_timeout, umo, window
                )

            self._windows[umo] = _WindowEntry(window, snapshot, handle)
            event.stop_event()

            if due:
                self._flush(umo, window)
            return

        # 续聊并入：追加、到期判断与排定时器、截断、取消旧句柄、登记、到期则立即冲刷
        window = extend(entry.window, event, now)
        due = is_due(window, self._config, now)
        handle = None
        if not due:
            handle = self._loop.call_at(
                deadline(window, self._config), self._on_timeout, umo, window
            )

        event.stop_event()
        if entry.handle is not None:
            entry.handle.cancel()
        self._windows[umo] = _WindowEntry(window, entry.snapshot, handle)

        if due:
            self._flush(umo, window)

    def _on_timeout(self, umo: str, window: AggregationWindow) -> None:
        """窗口定时器回调：核对窗口身份与截止时间；到期则冲刷，否则重排定时器。

        Args:
            umo: 聚合窗口所属会话的 umo
            window: 聚合窗口
        """
        try:
            entry = self._windows.get(umo)
            if entry is None or entry.window is not window:
                # 若窗口已被更晚的续聊替换，直接返回
                return
            now = self._loop.time()
            if is_due(window, self._config, now):
                self._flush(umo, window)
            else:
                # 续聊把截止时间后移，重排当前窗口的计时器（重新挂一个回调）
                handle = self._loop.call_at(
                    deadline(entry.window, self._config),
                    self._on_timeout,
                    umo,
                    entry.window,
                )
                if entry.handle is not None:
                    entry.handle.cancel()
                entry.handle = handle
        except Exception:
            self._logger.warning(
                "消息节拍器：聚合定时器回调异常：umo=%s", umo, exc_info=True
            )

    def _flush(self, umo: str, window: AggregationWindow) -> None:
        """冲刷窗口：校验窗口身份、清零窗口信息、取消计时器、重注入合成事件。

        Args:
            umo: 聚合窗口所属会话的 umo
            window: 聚合窗口
        """
        entry = self._windows.get(umo)
        if entry is None or entry.window is not window:
            return
        del self._windows[umo]
        if entry.handle is not None:
            entry.handle.cancel()
        self._enqueue(entry.snapshot, window)

    def _enqueue(self, snapshot: AstrMessageEvent, window: AggregationWindow) -> None:
        """取共用事件队列，把快照与窗口聚合为合成事件后重注入。

        取队列或重注入失败都直接丢弃窗口并记录日志；无重试机制、无返回值。

        Args:
            snapshot: 创建窗口时的事件快照
            window: 聚合窗口
        """
        umo = window.umo
        try:
            queue = self._context.get_event_queue()
        except Exception:
            self._logger.error(
                "消息节拍器：获取事件队列失败，已丢弃聚合窗口：umo=%s",
                umo,
                exc_info=True,
            )
            return
        try:
            queue.put_nowait(build_aggregated_event(snapshot, window))
        except Exception:
            self._logger.error(
                "消息节拍器：重注入聚合事件失败，已丢弃窗口：umo=%s",
                umo,
                exc_info=True,
            )

    async def terminate(self) -> None:
        pending = list(self._windows.values())
        self._windows.clear()
        for entry in pending:
            if entry.handle is not None:
                try:
                    entry.handle.cancel()
                except Exception:
                    pass
            try:
                self._enqueue(entry.snapshot, entry.window)
            except Exception:
                self._logger.warning(
                    "消息节拍器：终止时冲刷聚合窗口失败：umo=%s",
                    entry.window.umo,
                    exc_info=True,
                )
