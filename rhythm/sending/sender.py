"""分段发送器：退让条件 / 切分 / 逐段发送 / 中断控制。"""

import asyncio
import logging
import random
from collections.abc import Sequence

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, ResultContentType
from astrbot.api.message_components import At, BaseMessageComponent, Plain, Reply
from astrbot.api.platform import MessageType
from astrbot.api.star import Context

from ..extra_keys import (
    ALREADY_SENT_EXTRA,
    STREAMING_FINISHED_EXTRA,
    TAKEN_OVER_EXTRA,
)
from .interrupt import InterruptController, SendRound
from .splitter import split_segments

# AstrBot 框架 ResultDecorateStage 的默认转发阈值
_DEFAULT_FORWARD_THRESHOLD = 1500
# 退让条件 11：与 AstrBot 框架 ResultDecorateStage / RespondStage 的排除名单一致
_EXCLUDED_PLATFORMS = ("qq_official_webhook", "weixin_official_account", "dingtalk")


async def dispatch_after_message_sent(event: AstrMessageEvent) -> None:
    """补发 `OnAfterMessageSentEvent`。

    `event.clear_result()` 会让AstrBot框架的 `RespondStage` 提前返回
    导致跳过 `after_message_sent` 钩子，因此此处接管成功后本插件自己补发一次。
    """
    try:
        from astrbot.core.pipeline.context_utils import call_event_hook
        from astrbot.core.star.star_handler import EventType
    except ImportError:
        logger.warning(
            "消息节拍器：无法导入 astrbot.core 内部模块，跳过 after_message_sent 补发",
            exc_info=True,
        )
        return

    try:
        await call_event_hook(event, EventType.OnAfterMessageSentEvent)
    except Exception:
        logger.warning("消息节拍器：补发 after_message_sent 失败", exc_info=True)


class SegmentSender:
    """分段发送器：退让条件 / 切分 / 逐段发送 / 中断控制"""

    def __init__(
        self,
        context: Context,
        logger: logging.Logger,
        config: AstrBotConfig,
    ) -> None:
        self.context = context
        self.logger = logger
        self._interrupt = InterruptController(logger)
        """中断控制器"""
        self.config = config

    def note_incoming(self, event: AstrMessageEvent) -> None:
        """记录一条入站消息：同发送者的新消息会打断正在发送的这一轮。"""
        self._interrupt.note_incoming(event)

    def take_notice(self, umo: str) -> str | None:
        """取出该会话待注入的中断提醒，并标记为已注入。"""
        return self._interrupt.take_notice(umo)

    def clear(self) -> None:
        """清空全部发送轮次。"""
        self._interrupt.clear()

    async def take_over(self, event: AstrMessageEvent) -> None:
        """尝试接管本次事件的发送。

        接管成功：逐段发送、`clear_result()`、补发 `after_message_sent`。
        接管失败：无回复结果 / 退让条件命中 / 切分后不足两段 / 全段发送失败 / 切分或准备异常：取消本次接管。

        Args:
            event: 发送事件对象
        """
        result = event.get_result()  # 获取事件的回复结果
        if result is None:
            self.logger.debug(
                "消息节拍器：事件没有回复结果，取消接管 umo=%s",
                event.unified_msg_origin,
            )
            return

        try:
            global_cfg = self.context.get_config(event.unified_msg_origin)

            # 判定是否接管
            reason = self._yield_reason(event, result, global_cfg)
            if reason is not None:
                self.logger.debug(
                    "消息节拍器：退让条件命中 %s, 取消接管 umo=%s",
                    reason,
                    event.unified_msg_origin,
                )
                return

            try:
                # 注：原生 get_plain_text() 在多个 Plain 之间插空格，会改动文本
                text = self._plain_text(result)
                self.logger.debug(
                    "消息节拍器：接管成功，原文 %d 字，开始切分 umo=%s",
                    len(text),
                    event.unified_msg_origin,
                )
                # 切分成多段
                segments = split_segments(
                    text,
                    self.config,
                )
                self.logger.debug(
                    "消息节拍器：切分完成，%d 段（各段长度 %s）umo=%s",
                    len(segments),
                    [len(segment) for segment in segments],
                    event.unified_msg_origin,
                )
            except Exception:
                self.logger.exception(
                    "消息节拍器：切分失败，取消接管 umo=%s",
                    event.unified_msg_origin,
                )
                return

            # 切分后仅一段就没必要接管了，直接取消本次接管
            if len(segments) < 2:
                self.logger.debug(
                    "消息节拍器：切分后仅 %d 段，取消接管 umo=%s",
                    len(segments),
                    event.unified_msg_origin,
                )
                return

            header, prepend_newline, prefix = self._build_decoration(event, global_cfg)
            payloads = self._build_segment_payloads(
                segments,
                prefix=prefix,
                prepend_newline=prepend_newline,
                header=header,
            )
        except Exception:
            self.logger.exception(
                "消息节拍器：分段准备失败，取消接管 umo=%s",
                event.unified_msg_origin,
            )
            return

        # 中断功能启用时才使用控制器创建一轮发送的状态
        round_ = (
            self._interrupt.begin(event.unified_msg_origin, event.get_sender_id())
            if self.config["segment"]["interrupt_enabled"]
            else None
        )
        # 标记本轮是否被打断
        interrupted = False
        # 记录真正发成功的段下标，用于计算已发/未发文本数
        sent_indices: list[int] = []

        # 逐段发送：每段之间随机等待一段时间，等待期间若被新消息打断则停下
        for index, payload in enumerate(payloads):
            if index > 0:
                delay = (
                    random.uniform(
                        self.config["segment"]["interval_min_ms"],
                        self.config["segment"]["interval_max_ms"],
                    )
                    / 1000
                )
                # 中断功能启用时，唤醒来源由轮次句柄负责；关闭时这里就只是一次普通等待
                if await self._wait_before_next_segment(round_, delay):
                    interrupted = True
                    break
            try:
                await event.send(result.derive(payload))
            except Exception:
                # 与原生一致：单段失败不中断后续分段；但它不算「已发出」
                self.logger.error(
                    "消息节拍器：第 %d 段发送失败，继续后续分段 umo=%s",
                    index + 1,
                    event.unified_msg_origin,
                    exc_info=True,
                )
                continue
            sent_indices.append(index)

        # 一段都没发出去且未被打断，取消本次接管
        if not sent_indices and not interrupted:
            if round_ is not None:
                round_.settle(
                    interrupted=False,
                    sent_text="",
                    remaining="\n".join(segments),
                )
            self.logger.error(
                "消息节拍器：全部 %d 段发送失败，取消接管 umo=%s",
                len(segments),
                event.unified_msg_origin,
            )
            return

        sent = len(sent_indices)
        # 记录本轮发送结果，已发/未发文本、是否被打断
        if round_ is not None:
            sent_set = frozenset(sent_indices)
            round_.settle(
                interrupted=interrupted,
                sent_text="\n".join(segments[index] for index in sent_indices),
                remaining="\n".join(
                    segments[index]
                    for index in range(len(segments))
                    if index not in sent_set
                ),
            )
        if interrupted:
            self.logger.info(
                "消息节拍器：已被新消息打断，已发 %d/%d 段 umo=%s",
                sent,
                len(segments),
                event.unified_msg_origin,
            )

        event.clear_result()
        event.set_extra(TAKEN_OVER_EXTRA, True)  # 标记本次事件已被接管
        await dispatch_after_message_sent(event)  # 补发 after_message_sent 钩子

    async def _wait_before_next_segment(
        self, round_: SendRound | None, delay: float
    ) -> bool:
        """段与段之间等待 `delay` 秒，返回是否被打断

        Args:
            round_: 本轮轮次句柄；`None` 表示本轮未启用中断
            delay: 等待秒数
        Returns:
            bool: 是否被打断
        """
        if round_ is None:
            await asyncio.sleep(delay)
            return False
        return await round_.wait_or_interrupt(delay)

    @staticmethod
    def _plain_text(result: MessageEventResult) -> str:
        """精确拼接链中的 Plain 文本

        Args:
            result: 事件的回复结果
        Returns:
            str: 用户可见文本
        """
        return "".join(
            component.text
            for component in (result.chain or [])
            if isinstance(component, Plain)
        )

    def _yield_reason(
        self,
        event: AstrMessageEvent,
        result: MessageEventResult,
        global_cfg: AstrBotConfig,
    ) -> str | None:
        """判断本次事件是否接管。

        Args:
            event: 发送事件对象
            result: 事件的回复结果
            global_cfg: AstrBot 全局配置
        Returns:
            str | None: 退让条件 id 或 None
        """
        # 1：插件分段功能开关
        if not self.config["segment"]["enabled"]:
            return "disabled"

        # 2：已被本插件接管过
        if bool(event.get_extra(TAKEN_OVER_EXTRA, False)):
            return "taken_over"

        # 3：非 LLM 回复（工具直发、插件直发、原生流式收尾等）
        if not result.is_llm_result():
            return "not_llm"

        # 4：原生 RespondStage 流式收尾
        if result.result_content_type == ResultContentType.STREAMING_FINISH or bool(
            event.get_extra(STREAMING_FINISHED_EXTRA, False)
        ):
            return "streaming"

        # 5：消息链里有非 Plain 组件（图片/语音/At/Json 等），暂不接管此类信息
        chain = list(result.chain or [])
        if not all(isinstance(component, Plain) for component in chain):
            return "not_all_plain"

        # 6：去掉两侧空白后纯文本长度不足最小阈值
        plain_text = self._plain_text(result)
        if len(plain_text.strip()) < self.config["segment"]["min_total_chars"]:
            return "too_short"

        # 7：纯文本长度超过最大阈值（0 = 不设阈值）
        max_total_chars = self.config["segment"]["max_total_chars"]
        too_long = max_total_chars and (len(plain_text) > max_total_chars)
        if too_long:
            return "too_long"

        # 8：平台 TTS 启用 —— TTS 会把每一段各自转成一条语音，暂不接管此类信息
        if (global_cfg.get("provider_tts_settings") or {}).get("enable"):
            return "tts"

        # 9：平台 t2i 启用（或本条结果自己要求转图）—— t2i 每段会各自转成图片，暂不接管此类信息
        if global_cfg.get("t2i") or getattr(result, "use_t2i_", None):
            return "t2i"

        # 10：纯文本长度超过 AstrBot 框架的合并转发阈值 —— 框架会将其包装成成转发节点，暂不接管此类信息
        if len(plain_text) > (
            (global_cfg.get("platform_settings") or {}).get("forward_threshold")
            or _DEFAULT_FORWARD_THRESHOLD
        ):
            return "forward"

        # 11：AstrBot 框架 ResultDecorateStage / RespondStage 的排除名单 —— 暂不接管此类信息
        if event.get_platform_name() in _EXCLUDED_PLATFORMS:
            return "platform"

        # 12：LLM 可能会自己调用 send_message_to_user 工具发送文本，
        # 本插件接管后，因为绕过了 AstrBot 框架的 RespondStage 去重，会把这段多发一遍，故本插件在此取消接管行为
        # 比对键必须用 get_plain_text().strip()，否则会漏判
        dedup_text = result.get_plain_text().strip()
        already_sent = frozenset(event.get_extra(ALREADY_SENT_EXTRA, []) or [])
        if dedup_text and dedup_text in already_sent:
            return "duplicate"

        return None

    def _build_decoration(
        self,
        event: AstrMessageEvent,
        global_cfg: AstrBotConfig,
    ) -> tuple[list[BaseMessageComponent], bool, str]:
        """按原生 `platform_settings` 规则组装首段前缀组件。

        Args:
            event: 发送事件对象
            global_cfg: AstrBot 全局配置
        Returns:
            `(header, prepend_newline, prefix)`：
            - `header` 是随首段发送的前置组件（最终顺序 `[Reply, At]`，与AstrBot框架原生保持一致）；
            - `prepend_newline` 表示首段正文前是否要补一个换行（如 `@` 提及后用）；
            - `prefix` 即 `reply_prefix` 文本。
        """
        platform = global_cfg.get("platform_settings") or {}
        header: list[BaseMessageComponent] = []
        prepend_newline = False

        if (
            platform.get("reply_with_mention")
            and event.get_message_type() != MessageType.FRIEND_MESSAGE
        ):
            header.append(At(qq=event.get_sender_id(), name=event.get_sender_name()))
            prepend_newline = True

        if platform.get("reply_with_quote"):
            header.insert(0, Reply(id=event.message_obj.message_id))

        prefix = platform.get("reply_prefix", "") or ""
        return header, prepend_newline, prefix

    def _build_segment_payloads(
        self,
        segments: list[str],
        *,
        prefix: str = "",
        prepend_newline: bool = False,
        header: Sequence[BaseMessageComponent] = (),
    ) -> list[list[BaseMessageComponent]]:
        """把分段文本组装成依次发送的载荷链列表。

        Args:
            segments: 已切分好的分段文本。
            prefix: `platform_settings.reply_prefix` 的文本（默认空串，仅作用于首段）。
            prepend_newline: 首段前是否补一个换行，用于 `@` 提及后与正文隔开。
            header: 原消息链中位于文本之前的组件（如 `Reply` / `At`），只随首段发送。

        Returns:
            每段一条消息链。空输入返回 `[]`；首段为 `[*header, Plain(...)]`，
            其余段只含本段文本。
        """
        if not segments:
            return []

        first_text = ("\n" if prepend_newline else "") + prefix + segments[0]
        payloads: list[list[BaseMessageComponent]] = [[*header, Plain(first_text)]]
        payloads.extend([Plain(segment)] for segment in segments[1:])
        return payloads
