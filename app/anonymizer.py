"""姓名遮盖核心算法（纯函数，不依赖数据库与 Web 框架）。

业务规则
--------
1. 一轮发言 = 同一发言人连续说的话，由若干条速记字幕拼接而成，
   姓名可能拆开跨多条字幕出现，因此按"整轮拼接文本"做匹配。
2. 全名命中即整词遮盖，每个字符替换为一个 ``█``，遮盖后长度不变，
   便于和原稿位置一一对应。
3. 流式录入时，只能发布"已经能判定"的字：
   - 完整命中的姓名：整段遮盖后可发（无论后面怎么续，这些字始终是遮盖的）；
   - 文本末尾恰好是某个姓名的前缀（如只打了"张"，可能是"张伟"开头）：
     这段"尚待确认的姓名开头"先扣留，不发；
   - 其余普通字立即可以发。
4. 一轮发言结束时，边界归零：末尾扣留的残缺前缀不再可能续成姓名，
   原样发出；下一轮重新匹配。

算法
----
- ``find_name_matches``：朴素扫描找出所有全名命中（支持包含/重叠关系，
  姓名表通常很短，无需 Aho-Corasick）。
- ``compute_safe_boundary``：返回
  ``safe_pos``（可以发布到的位置）与 ``tent_start``（扣留前缀的起点）。
  先取"最长的、等于某姓名前缀的后缀"作为初始扣留区；再把与扣留区
  相交（或越过安全线）的完整姓名命中整个并入安全区（遮盖发布），
  迭代到稳定为止。
"""

from __future__ import annotations

MASK = "█"


def normalize_names(names: list[str]) -> list[str]:
    """清洗姓名表：去空白、去空串、去重，保持给定顺序。"""
    seen: set[str] = set()
    result: list[str] = []
    for raw in names:
        name = (raw or "").strip()
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def all_prefixes(names: list[str]) -> set[str]:
    """姓名表中每个姓名的全部非空前缀集合。"""
    prefixes: set[str] = set()
    for name in names:
        for i in range(1, len(name) + 1):
            prefixes.add(name[:i])
    return prefixes


def find_name_matches(text: str, names: list[str]) -> list[tuple[int, int]]:
    """返回 ``text`` 中所有全名命中的 ``(start, end)``（左闭右开），按起点排序。"""
    matches: list[tuple[int, int]] = []
    n = len(text)
    for name in names:
        length = len(name)
        if length == 0 or length > n:
            continue
        start = 0
        while True:
            idx = text.find(name, start)
            if idx < 0:
                break
            matches.append((idx, idx + length))
            start = idx + 1
    matches.sort(key=lambda m: (m[0], m[1]))
    return matches


def longest_suffix_prefix_length(text: str, prefix_set: set[str]) -> int:
    """返回 ``text`` 末尾"恰好是某个姓名前缀"的最长后缀长度 L。"""
    n = len(text)
    upper = min(n, max((len(p) for p in prefix_set), default=0))
    for length in range(upper, 0, -1):
        if text[n - length :] in prefix_set:
            return length
    return 0


def compute_safe_boundary(
    text: str, names: list[str]
) -> tuple[int, int]:
    """计算可安全发布的边界。

    返回 ``(safe_pos, tent_start)``：
    - ``text[:safe_pos]`` 可以发布（其中的姓名已遮盖）；
    - ``text[tent_start:]`` 是尚待确认的姓名开头，先行扣留；
    - 一般 ``safe_pos <= tent_start``，当扣留区被完整姓名吸收时
      ``safe_pos`` 会向右推进并可能等于 ``tent_start``。
    """
    n = len(text)
    if not names:
        return n, n

    prefix_set = all_prefixes(names)
    tentative_len = longest_suffix_prefix_length(text, prefix_set)
    tent_start = n - tentative_len
    safe_pos = tent_start

    # 完整姓名命中只要越过当前安全线，就整体遮盖并并入安全区。
    # 可能连环推进（短姓名后面接着另一个姓名），迭代到稳定。
    changed = True
    while changed:
        changed = False
        for start, end in find_name_matches(text, names):
            if end > safe_pos and start < end:
                safe_pos = end
                changed = True
    return safe_pos, tent_start


def render_masked(text: str, names: list[str]) -> str:
    """把整段文本中所有姓名命中遮盖后的样子。"""
    return render_segment(text, 0, len(text), names)


def render_segment(text: str, start: int, end: int, names: list[str]) -> str:
    """渲染 ``text[start:end]`` 发布形态：落在姓名命中内的字逐字替换为 ``█``。"""
    if end <= start:
        return ""
    masked = list(text[start:end])
    for m_start, m_end in find_name_matches(text, names):
        lo = max(m_start, start)
        hi = min(m_end, end)
        for i in range(lo, hi):
            masked[i - start] = MASK
    return "".join(masked)
