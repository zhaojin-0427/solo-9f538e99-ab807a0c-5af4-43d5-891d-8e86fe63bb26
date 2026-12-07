"""遮盖算法单元测试：跨条姓名、前缀扣留、完整姓名吸收、轮末放行。"""

from app.anonymizer import (
    MASK,
    compute_safe_boundary,
    find_name_matches,
    longest_suffix_prefix_length,
    all_prefixes,
    normalize_names,
    render_masked,
    render_segment,
)

NAMES = ["张伟", "李娜", "王建国", "张"]


def test_normalize_dedup_and_strip():
    assert normalize_names([" 张伟 ", "", "张伟", "李娜"]) == ["张伟", "李娜"]


def test_find_matches_basic_and_overlap():
    assert find_name_matches("张伟说张伟", ["张伟"]) == [(0, 2), (3, 5)]
    # 包含关系：短姓名是长姓名的子串时，两个命中都要保留（按起点、终点排序）
    assert find_name_matches("王建国来了", ["王建国", "王建"]) == [(0, 2), (0, 3)]


def test_suffix_prefix_length():
    pfx = all_prefixes(["张伟", "李娜"])
    assert longest_suffix_prefix_length("我是张", pfx) == 1
    assert longest_suffix_prefix_length("我是张伟", pfx) == 2
    assert longest_suffix_prefix_length("我是张伟啊", pfx) == 0
    assert longest_suffix_prefix_length("", pfx) == 0


def test_split_name_held_then_released_masked():
    # 姓名拆在两条字幕里：第一条末尾"张"本身是表内单字姓名（完整命中），
    # 遮盖后可以发；但它同时也是"张伟"的前缀，未遮盖的明文绝不能发。
    safe, tent = compute_safe_boundary("我是张", NAMES)
    assert tent == 2                       # 扣留区起点：末尾"张"
    assert safe == 3                       # 完整命中被吸收，安全线推进到末尾
    assert render_segment("我是张", 0, safe, NAMES) == "我是" + MASK

    # 第二条补齐"伟"：完整姓名"张伟"整体遮盖
    full = "我是张伟"
    safe, tent = compute_safe_boundary(full, NAMES)
    assert (safe, tent) == (4, 2)
    assert render_segment(full, 0, safe, NAMES) == "我是" + MASK * 2


def test_pending_prefix_never_leaks_name():
    # 用不含单字"张"的姓名表，才能观察到纯前缀扣留
    names = ["张伟", "李娜", "王建国"]
    safe, _ = compute_safe_boundary("下面请张", names)
    assert safe == 3
    assert render_segment("下面请张", 0, safe, names) == "下面请"
    # 续上不相关的字："张"不再是姓名前缀，明文放行
    full = "下面请张三发言"
    safe, tent = compute_safe_boundary(full, names)
    assert (safe, tent) == (len(full), len(full))
    assert render_segment(full, 0, safe, names) == "下面请张三发言"


def test_long_name_split_three_parts():
    names = ["王建国"]
    s1, t1 = compute_safe_boundary("请王", names)
    assert (s1, t1) == (1, 1)          # "王"扣留
    s2, t2 = compute_safe_boundary("请王建", names)
    assert (s2, t2) == (1, 1)          # "王建"继续扣留
    s3, t3 = compute_safe_boundary("请王建国发言", names)
    assert (s3, t3) == (6, 6)              # 全名命中被吸收，整体可发
    assert render_segment("请王建国发言", 0, s3, names) == "请" + MASK * 3 + "发言"
    assert render_segment("请王建国发言", 0, s3, names) == "请" + MASK * 3 + "发言"


def test_turn_end_releases_residual_prefix_raw():
    # 轮末仍残缺的前缀（不可能再续成姓名）：原样发，不遮盖
    names = ["张伟"]
    full = "我姓张"
    safe, _ = compute_safe_boundary(full, names)
    assert safe == 2                   # "张"扣留中
    # end_turn 的行为等价于直接渲染整段（无完整命中则无遮盖）
    assert render_masked(full, names) == "我姓张"


def test_two_names_in_one_stream():
    names = ["张伟", "李娜"]
    full = "张伟和李娜"
    safe, tent = compute_safe_boundary(full, names)
    assert safe == 5 and tent == 3         # "李娜"吸收扣留区后整体放行
    assert render_masked(full, names) == MASK * 2 + "和" + MASK * 2


def test_name_at_very_start_held():
    names = ["张伟"]
    safe, tent = compute_safe_boundary("张", names)
    assert safe == 0 and tent == 0
    safe, tent = compute_safe_boundary("张伟", names)
    assert safe == 2 and tent == 0


def test_no_names_means_everything_safe():
    assert compute_safe_boundary("随便说点什么", []) == (6, 6)
