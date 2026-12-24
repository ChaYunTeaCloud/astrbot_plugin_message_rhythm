"""跨链共享的 event extra 键名契约。"""

# 发送运行标记，接管成功后置位，防止同一事件被二次接管
TAKEN_OVER_EXTRA = "_rhythm_taken_over"
# AstrBot 框架 RespondStage 的流式收尾标记
STREAMING_FINISHED_EXTRA = "_streaming_finished"
# `send_message_to_user` 类工具已发纯文本清单（AstrBot框架）
ALREADY_SENT_EXTRA = "_send_message_to_user_current_session_plain_texts"

# 发送运行标记全集：重注入必须整体排除
SENDING_RUN_MARKERS = frozenset(
    {TAKEN_OVER_EXTRA, STREAMING_FINISHED_EXTRA, ALREADY_SENT_EXTRA}
)
