"""消息节拍器：出站消息分段发送、可被中断；入站消息按窗口聚合的插件。"""

import sys

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

from .rhythm.aggregation.injector import AGGREGATED_EXTRA
from .rhythm.aggregation.service import AggregationService
from .rhythm.sending.sender import SegmentSender


class Main(Star):
    """插件主类"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        # 分段发送器：退让条件 / 切分 / 逐段发送 / 中断控制
        self.sender = SegmentSender(context, self.logger, config)
        """分段发送器"""

        # 聚合服务：聚合窗口 / 快照 / 定时器 / 重注入
        self.aggregation = AggregationService(context, self.logger, config)
        """聚合服务"""

    async def initialize(self) -> None:
        """启动期提示"""
        try:
            platform = self.context.get_config().get("platform_settings")
            native = (
                platform.get("segmented_reply") if isinstance(platform, dict) else None
            )
            if isinstance(native, dict) and native.get("enable"):
                self.logger.info(
                    "消息节拍器：本插件的分段功能开启时，将由本插件接管切分与发送，原生分段不再生效"
                )
        except Exception:
            self.logger.warning("消息节拍器：读取全局分段配置失败，跳过启动提示")

    # priority=maxsize：尽可能抢在所有 Handler 之前拦截消息，避免被其它 Handler 提前或重复处理原消息
    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize)
    async def observe_incoming(self, event: AstrMessageEvent) -> None:
        """消息接收侧入口：放行合成事件、触发中断信号、委托聚合服务。"""
        if event.get_extra(AGGREGATED_EXTRA):  # 过滤掉聚合服务的合成事件，避免无限聚合
            return
        self.sender.note_incoming(event)  # 原生事件触发中断，聚合的合成事件不触发
        await self.aggregation.observe(event)

    # priority=-100：尽可能在其它插件的 on_decorating_result 之后，以获取最终链，避免与其他插件冲突
    @filter.on_decorating_result(priority=-100)
    async def on_decorating_result(self, event: AstrMessageEvent) -> None:
        """接管发送；任一退让条件命中或异常就取消本次接管。

        注：接管成功后 take_over 会 clear_result()，原生 RespondStage 会提前返回，连带跳过 after_message_sent。
        跳过 after_message_sent 会导致其它插件的 after_message_sent 不执行，因此本插件补发：
        见 rhythm/sending/sender.dispatch_after_message_sent，补发失败只记 warning 日志，不影响已经发出去的消息
        """
        try:
            await self.sender.take_over(event)
        except Exception:
            self.logger.exception("消息节拍器：接管消息发送失败，取消本次接管")

    @filter.on_llm_request()
    async def inject_interrupt_notice(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """若有分段发送的信息被打断，将提醒信息注入到本轮用户消息的内容块。

        注入提醒信息 LLM 才会认知到自己的信息被中断。
        """
        try:
            if not event.get_sender_id():
                return
            notice = self.sender.take_notice(event.unified_msg_origin)
            if notice is None:
                return
            req.extra_user_content_parts.append(
                {"type": "text", "text": notice}  # type: ignore[arg-type]
            )
            self.logger.debug("消息节拍器：已注入中断提醒")
        except Exception:
            self.logger.warning("消息节拍器：注入中断提醒失败，已忽略", exc_info=True)

    async def terminate(self) -> None:
        await self.aggregation.terminate()
        self.sender.clear()
