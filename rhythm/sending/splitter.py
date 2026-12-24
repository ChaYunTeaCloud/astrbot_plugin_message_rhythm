"""把纯文本根据特定规则切分成段"""

import re

from astrbot.api import AstrBotConfig

# 将配置里常见的转义写法对应到真实字符。
# WebUI 的文本框/列表编辑器会把换行写成字面量 `\n`（反斜杠 + n），不能直接使用，故读取时统一还原。
# 只还原这三个；URL 正则不经过。
_ESCAPES: dict[str, str] = {"\\n": "\n", "\\r": "\r", "\\t": "\t"}


def _unescape(value: str) -> str:
    """把配置值里的 `\\n` / `\\r` / `\\t` 还原成真实字符

    Args:
        value: 配置里的原始字符串（可能含字面量转义写法）
    Returns:
        str: 还原后的字符串
    """
    for escaped, real in _ESCAPES.items():
        value = value.replace(escaped, real)
    return value


# 成对符号；注：因 ["] 与 ['] 这两个符号的开/闭符号相同，做起来比较复杂，且易导致像 don't 这样的字符串被切分，故暂不纳入成对符号列表
_PAIRS: dict[str, str] = {
    "（": "）",
    "(": ")",
    "【": "】",
    "[": "]",
    "{": "}",
    "「": "」",
    "『": "』",
    "《": "》",
    "〈": "〉",
    "“": "”",
    "‘": "’",
}


def _pair_spans(
    text: str, protected_spans: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """扫出成对符号的区间（栈匹配）

    未闭合的开符号不产生区间

    Args:
        text: 待切分的纯文本
        protected_spans: 受保护区间，已落在受保护区间内的位置不进行配对
    Returns:
        list[tuple[int, int]]: 成对符号半开区间
    """
    stack: list[tuple[str, int]] = []

    # 成对符号半开区间
    spans: list[tuple[int, int]] = []

    pair_closers = set(_PAIRS.values())
    for index, char in enumerate(text):
        if _is_protected(index, protected_spans):  # 在受保护区间内直接跳过
            continue
        if char in _PAIRS:  # 开符号入栈
            stack.append((char, index))
        elif char in pair_closers:  # 闭符号出栈配对
            for depth in reversed(range(len(stack))):  # 从栈顶往下找最近的匹配开符号
                opener, start = stack[depth]
                if _PAIRS[opener] == char:
                    del stack[depth:]
                    # 记录成对符号区间，闭符号下标 +1 形成半开区间
                    spans.append((start, index + 1))
                    break
    return spans


def _url_spans(text: str, url_re: re.Pattern[str] | None) -> list[tuple[int, int]]:
    """扫出所有 URL 半开区间

    Args:
        text: 待切分的纯文本
        url_re: URL 正则表达式，`None` 表示不做 URL 保护
    Returns:
        list[tuple[int, int]]: URL 半开区间列表
    """
    if url_re is None:
        return []
    return [(match.start(), match.end()) for match in url_re.finditer(text)]


def _merge_spans(
    spans: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """把重叠或相邻的半开区间合并后排序

    目前的受保护区间有两类：URL 与成对符号（括号 / 引号），二者可能互相嵌套，故此方法将它们合并后统一判定

    Args:
        spans: 待合并的半开区间列表
    Returns:
        list[tuple[int, int]]: 合并后的互不相交的受保护半开区间列表，按 `start` 升序排列
    """
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            # 相邻（start == last_end）或重叠（start < last_end），合并成一个区间
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _is_protected(index: int, spans: list[tuple[int, int]]) -> bool:
    """`index` 是否落在 `spans` 任一区间内

    Args:
        index: 待检查的下标
        spans: 受保护区间列表，半开区间 `[start, end)`
    Returns:
        bool: `index` 是否落在 `spans` 任一区间内
    """
    return any(start <= index < end for start, end in spans)


def _is_ascii_period_boundary(index: int, text: str) -> bool:
    """半角句点是否构成边界：文本末尾，或后接「连续空白 + 大写 ASCII 字母」。

    原生分段的正则只认全角标点、不认半角句点，这里放宽到「英文句子也应可切分」，
    于是要自己决定什么算句末。三个条件：

    1. `.` 后必须是空白——否则 `3.14`、`a.txt`、`U.S.` 这类会被切坏；
    2. 空白之后必须是大写 ASCII 字母——用它把「句末句点」和「缩写里的点」区分开
       （后接小写的 `e.g. this`、`i.e. it`、`etc. and` 都不切）；不认 `Ä` 这类非 ASCII 大写；
    3. `.` 位于文本末尾——也算边界。

    已知问题：
        - 误切：`Dr. Smith said hello.` 会在 `Dr.` 后切一刀；
        - 漏切：`Hello. world`（小写开头）、`First. 然后中文`（后接 CJK）都不切。

    跳过连续空白（而非只跳过单个字符），避免 `Ok.  Fine.` 这类多空格写法被漏切。

    仅当配置 `ascii_period_boundary` 为真时才被调用；关掉它跟把 `.` 写进 terminators 是两种不同的东西：
    前者是不再调用此规则函数，后者是无条件终止字符。

    Args:
        index: 待检查的句点下标
        text: 待切分的纯文本
    Returns:
        bool: 半角句点是否构成边界
    """
    length = len(text)
    if index == length - 1:
        return True
    if not text[index + 1].isspace():
        return False
    cursor = index + 1
    while cursor < length and text[cursor].isspace():
        cursor += 1
    if cursor >= length:
        # 句点之后为空白，没有内容即不构成边界
        return False
    # 只认 ASCII 大写（`.isupper()` 会把 Ä 这类也算进来）
    return "A" <= text[cursor] <= "Z"


def _match_hard_separator(
    text: str, index: int, hard_separators: tuple[str, ...]
) -> str | None:
    """在 `index` 处匹配硬分隔字符串

    Args:
        text: 待切分的纯文本
        index: 待检查的下标
        hard_separators: 硬分隔字符串列表，应按长度从长到短排序
    Returns:
        str | None: 命中的硬分隔字符串，`None` 表示未命中
    """
    for separator in hard_separators:
        if text.startswith(separator, index):
            return separator
    return None


def _find_cut_points(
    text: str,
    protected_spans: list[tuple[int, int]],
    terminators: str,
    hard_separators: tuple[str, ...],
    ascii_period_boundary: bool,
) -> tuple[list[int], set[int]]:
    """从左到右扫描，找出所有切分点下标与硬切分点

    每个切分点下标是归入当前段的最后一个字符的下标（半开区间 `[start, end)` 的 `end - 1`）
    硬分隔字符串命中即切分，记入硬性切分点集合

    Args:
        text: 待切分的纯文本
        protected_spans: 受保护区间，命中即跳过
        terminators: 终止字符集合，连续的终止字符整体视作一个边界
        hard_separators: 硬分隔字符串列表，应按长度从长到短排序
        ascii_period_boundary: 半角句点是否算终止字符（仅当其后是空白 + 大写 ASCII 字母）
    Returns:
        tuple[list[int], set[int]]: 切分点下标列表、硬性切分点集合（后续合并不得跨过），且硬切分点包含于切分点列表
    """
    points: list[int] = []
    hard_cut_points: set[int] = set()
    index = 0
    length = len(text)
    while index < length:
        # 是否落在受保护区间
        if _is_protected(index, protected_spans):
            index += 1
            continue

        # 匹配硬分隔字符串
        matched = _match_hard_separator(text, index, hard_separators)
        if matched:  # 命中硬分隔字符串，记入切分点及硬性切分点
            cut = index + len(matched) - 1
            points.append(cut)
            hard_cut_points.add(cut)
            index = cut + 1  # 跳过整个分隔字符串
            continue

        char = text[index]
        cut = -1
        if char == "\n":
            cut = index
        elif char in terminators:
            # 连续的终止字符整体视作一个边界，取最后一个位置
            last = index
            while last + 1 < length and text[last + 1] in terminators:
                last += 1
            cut = last
            index = last
        elif char == ".":
            if ascii_period_boundary and _is_ascii_period_boundary(index, text):
                cut = index

        if cut >= 0:
            points.append(cut)
            index = cut + 1
        else:
            index += 1
    return points, hard_cut_points


def _split_by_points(text: str, points: list[int]) -> list[tuple[int, int]]:
    """按切分点切出各段的原文区间，半开区间 `[start, end)`。

    只丢弃 `strip()` 后为空的区间（连续边界因此不产生空段）；
    区间本身保留原文，段间的空白留待合并时按原文拼接。

    Args:
        text: 待切分的纯文本
        points: 切分点下标列表，应为升序排序且不重复
    Returns:
        list[tuple[int, int]]: 各段的原文区间，半开区间 `[start, end)`，不含空段
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for point in points:
        end = point + 1
        if text[start:end].strip():
            spans.append((start, end))
        start = end
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _span_chars(text: str, span: tuple[int, int]) -> int:
    """区间有效字符数：`strip()` 之后的长度，不含段外沿空白。

    Args:
        text: 待切分的纯文本
        span: 待计算的区间，半开区间 `[start, end)`
    Returns:
        int: 区间「有效字符数」
    """
    start, end = span
    return len(text[start:end].strip())


def _has_hard_cut_point_between(
    left: tuple[int, int], right: tuple[int, int], hard_cut_points: set[int]
) -> bool:
    """两个相邻区间之间是否隔着硬性切分点（用于判断是否应合并）

    只看 `left` 的末尾下标的话，纯空白分隔符（如 `\n\n`）会被 `_split_by_points`
    当成空段丢弃，硬性切分点会落在两段之间的空隙里，故按区间 `[left 末尾, right 末尾)` 判定。

    Args:
        left: 左侧区间，半开区间 `[start, end)`
        right: 右侧区间，半开区间 `[start, end)`
        hard_cut_points: 硬性切分点集合（后续合并不得跨过）
    Returns:
        bool: 两个相邻区间之间是否隔着硬性切分点
    """
    return any(left[1] - 1 <= point < right[1] - 1 for point in hard_cut_points)


def _merge_short_spans(
    text: str,
    spans: list[tuple[int, int]],
    min_segment_chars: int,
    hard_cut_points: set[int],
) -> list[tuple[int, int]]:
    """反复把过短的段向后并入下一段；末段则向前并入上一段。

    合并只扩大原文区间，因此段间原有的空白会被保留。
    **硬性切分点两侧不合并**

    Args:
        text: 待切分的纯文本
        spans: 待合并的区间列表，半开区间 `[start, end)`
        min_segment_chars: 单段最少字符数，低于该值的段会被合并
        hard_cut_points: 硬性切分点集合
    Returns:
        list[tuple[int, int]]: 合并后的区间列表，半开区间 `[start, end)`
    """
    while len(spans) > 1:
        merged = False
        for index in range(len(spans)):
            if _span_chars(text, spans[index]) >= min_segment_chars:
                continue
            if index + 1 < len(spans):
                if _has_hard_cut_point_between(
                    spans[index], spans[index + 1], hard_cut_points
                ):
                    continue
                spans[index] = (spans[index][0], spans[index + 1][1])
                del spans[index + 1]
            else:
                if _has_hard_cut_point_between(
                    spans[index - 1], spans[index], hard_cut_points
                ):
                    continue
                spans[index - 1] = (spans[index - 1][0], spans[index][1])
                del spans[index]
            merged = True
            break
        if not merged:
            break
    return spans


def _limit_span_count(
    text: str,
    spans: list[tuple[int, int]],
    max_segments: int,
    hard_cut_points: set[int],
) -> list[tuple[int, int]]:
    """段数超限时，反复合并「字符数之和最小」的相邻对（并列取最左）。

    `max_segments` 为 `0` 表示不限段数；只处理非硬性切分点的相邻对；
    若剩下的相邻对之间全是硬性切分点，就停止处理并保留超限段数——硬分隔字符串优先于段数上限。

    Args:
        text: 待切分的纯文本
        spans: 待合并的区间列表，半开区间 `[start, end)`
        max_segments: 最多分几段，0 表示不限段数
        hard_cut_points: 硬性切分点集合（后续合并不得跨过）
    Returns:
        list[tuple[int, int]]: 合并后的区间列表，半开区间 `[start, end)`
    """
    if max_segments <= 0:
        return spans
    while len(spans) > max_segments:
        candidates = [
            index
            for index in range(len(spans) - 1)
            if not _has_hard_cut_point_between(
                spans[index], spans[index + 1], hard_cut_points
            )
        ]
        if not candidates:
            break
        best = min(
            candidates,
            key=lambda i: _span_chars(text, spans[i]) + _span_chars(text, spans[i + 1]),
        )
        spans[best] = (spans[best][0], spans[best + 1][1])
        del spans[best + 1]
    return spans


def split_segments(text: str, cfg: AstrBotConfig) -> list[str]:
    """把纯文本根据特定规则切分成段

    Args:
        text: 待切分的纯文本
        cfg: 插件配置

    Returns:
        list[str]: 切分后的段列表，空输入返回空列表[]
    """
    # 先找出受保护区间，再按规则找切分点，最后切段并合并过短段

    # `\n` 还原与最长优先排序在此本地完成，写回共享的 cfg 貌似偶尔会导致破坏配置文件
    terminators = _unescape(cfg["segment"]["terminators"])
    hard_separators = tuple(
        sorted(
            (_unescape(s) for s in cfg["segment"]["hard_separators"]),
            key=len,
            reverse=True,
        )
    )

    # 编译 URL 正则表达式
    url_re = (
        re.compile(cfg["segment"]["url_pattern"])
        if cfg["segment"]["url_pattern"]
        else None
    )

    # 找出受保护区间（URL / 成对符号）
    url_spans = _merge_spans(_url_spans(text, url_re))
    if cfg["segment"]["protect_pairs"]:
        pair_spans = _pair_spans(text, url_spans)
    else:
        pair_spans = []

    # 合并重叠及相邻区间
    protected_spans = _merge_spans(url_spans + pair_spans)

    # 找切分点
    points, hard_cut_points = _find_cut_points(
        text,
        protected_spans,
        terminators,
        hard_separators,
        cfg["segment"]["ascii_period_boundary"],
    )

    # 按切分点切段
    spans = _split_by_points(text, points)
    if not spans:
        return []

    # 合并过短段，限制段数（max_segments = 0 表示不限段数）
    spans = _merge_short_spans(
        text, spans, cfg["segment"]["min_segment_chars"], hard_cut_points
    )
    spans = _limit_span_count(
        text, spans, cfg["segment"]["max_segments"], hard_cut_points
    )

    if len(spans) == 1:
        return [text]
    return [text[start:end].strip() for start, end in spans]
