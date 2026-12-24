<div align="center">

  <img src="https://count.getloli.com/@astrbot_message_rhythm?theme=minecraft&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="Counter">

# 消息节拍器 · Message Rhythm

_✨ 分段发送 · 可被打断 · 消息聚合 —— 让机器人的对话节奏更像真人 ✨_

[![License](https://img.shields.io/badge/License-MIT-green.svg)](https://opensource.org/licenses/MIT)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.29%2B-orange.svg)](https://github.com/Soulter/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![Version](https://img.shields.io/badge/Version-v0.1.0-purple.svg)](#)

</div>

---

## 📖 简介

「消息节拍器」是一个为 AstrBot 打造的分段回复增强插件：

- 把 LLM 的长回复切成多段、允许被打断；
- 同一消息来源（umo）短时间内连续发送的多条消息聚合成一次请求。

本插件的起点是 [本地智能分段](https://github.com/LinJohn8/astrbot_plugin_custome_segment_reply)，分段的思路（标点断句、成对符号保护、短尾合并、纯本地计算）与它同源，特此致谢。

两者分段功能重叠，都会接管 AstrBot 的发送行为。若不需要中断和聚合的功能，只想要轻量、最基础的分段功能，仍推荐去用它。

---

## 🚀 功能

- 基础切分：按句末终止字符切分，标点保留在段尾
- 硬分隔字符串：如默认的 `\n`、`\n\n`，为硬性切分点 —— 这些切分点强制切分，不受「单段最少字符数」「最多分几段」限制，但仍被保护区间以及超长跳过阈值限制。
- 保护区间：URL 与成对符号（`（）()【】[]{}「」『』《》〈〉“”‘’`）内部不切分。
- 过短合并：过短的段与相邻段合并；
- 段数上限：段数超限时合并「最短的相邻对」；
- 超长跳过：整条回复内容超过阈值（默认 200 字）就原样一次发出，适用于代码块、列表这类内容；
- 半角句点（实验性）：对英文句点的特化，如 `3.14`、`e.g. this` 不会被分段。
- 中断：同一消息来源（umo）发来新消息时，打断正在发送的剩余分段 —— 并通过注入的方式让 LLM 知道"自己说的话被用户打断了"。
- 消息聚合（默认关）：同一消息来源（umo）短时间内连发的多条消息，合并成一次 LLM 请求。

---

## ⚙️ 设置项说明

### `segment` 组（分段）

| 配置项 | 默认 | 作用 |
|---|---|---|
| `enabled` | 开 | 分段总开关；关掉后本组其余各项都不生效 |
| `interrupt_enabled` | 开 | 分段中断开关；关掉后新消息不再打断正在发送的剩余分段 |
| `hard_separators` | `["\n", "\n\n"]` | 硬性切分字符串，命中处必须分段（换行按字面量 `\n` 写） |
| `terminators` | `。！？…～!?~` | 句末终止字符；留空则不按标点切分 |
| `ascii_period_boundary` | 关 | 半角句点是否算终止字符（实验性） |
| `protect_pairs` | 开 | 成对符号内部不分段 |
| `url_pattern` | 内置受限字符类 | URL 保护正则；留空则不保护 URL |
| `min_segment_chars` | 8 | 单段最少字符数，更短的段与相邻段合并（`0` = 不合并） |
| `max_segments` | 8 | 最多分几段（`0` = 不限段数） |
| `min_total_chars` | 0 | 整条少于该长度就不分段（`0` = 不拦短回复） |
| `max_total_chars` | 200 | 整条超过该长度就原样发送（`0` = 不拦长） |
| `interval_min_ms` | 700 | 每段之间的随机间隔下限（毫秒） |
| `interval_max_ms` | 1600 | 每段之间的随机间隔上限（毫秒） |

### `aggregate` 组（消息聚合）

| 配置项 | 默认 | 作用 |
|---|---|---|
| `enabled` | 关 | 消息聚合总开关 |
| `window_ms` | 1500 | 静默期：这么久没有新消息就提交（`0` = 立即提交） |
| `max_window_ms` | 5000 | 硬上限：最多等这么久（`0` = 不限总等待时间） |
| `max_messages` | 8 | 一个窗口最多合并几条（`0` = 不限条数） |

---

## ✂️ 分段说明

一次分段是这样的：

1. 划出保护区间（URL + 成对符号），区间内部不切分；
2. 找出候选切分点，硬分隔字符串优先，其次是句末终止字符与换行，以及半角句点；
3. 把过短的段向后并入相邻段（硬性切分点不会被跨过）；
4. 段数超过 `max_segments` 时，反复合并最短的相邻对，直到上限；
5. 整条过短或过长就不分段。

---

## ⏸ 中断说明

- 被打断后，会通过注入的方式告知模型：自己被打断了、用户没看到后面，并附上未发出的原文。这份提醒只注入一次、并写进对话历史。

---

## 🧵 聚合说明

- 只有已唤醒的纯文本能创建聚合窗口：被唤醒的文本、或「文本 + `@机器人`」可以创建窗口；
- 引用、`@`其它人、`@`全体以及媒体消息不聚合；收到命令或这类消息时，会先把已缓存的文本提交，再放行；
- 默认关闭，在 WebUI 的 `aggregate` 组里开启。

---

## 🚦 分段回复的退让条件说明

任一条件命中，整条回复就回退到原生流程，本插件取消接管：

| # | 情形 |
|---|---|
| 1 | 关闭了「启用分段」开关 |
| 2 | 此回复已经被本插件接管过 |
| 3 | 不是 LLM 回复（工具直发 / 其它插件直发 / 原生流式收尾） |
| 4 | 原生流式收尾 |
| 5 | 消息链里有非纯文本组件（图片 / 语音 / `@` / JSON 等） |
| 6 | 纯文本（去空白后）短于 `min_total_chars` |
| 7 | 纯文本超过 `max_total_chars`（该值为 `0` 时此条不触发） |
| 8 | 平台开了 TTS |
| 9 | 平台开了 t2i，或这条结果要转成图片 |
| 10 | 纯文本超过框架的合并转发阈值（默认 1500 字，框架会把它包成转发节点） |
| 11 | 平台在框架的排除名单里（`qq_official_webhook` / `weixin_official_account` / `dingtalk`） |
| 12 | 模型已用 `send_message_to_user` 工具发过同一段文本（此时再接管会多发一遍） |

---

## 📄 许可证

[MIT License](LICENSE)

## 🙏 致谢

- [AstrBot](https://github.com/Soulter/AstrBot)
- [astrbot_plugin_custome_segment_reply](https://github.com/LinJohn8/astrbot_plugin_custome_segment_reply) （作者 [LinJohn8](https://github.com/LinJohn8)）

---

让回复有呼吸。Message Rhythm
