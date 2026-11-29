# -*- coding: utf-8 -*-
"""
score.py — 决策先锋打分（纯函数实现，不联网、不调模型、不读环境变量）
=====================================================================
存在意义：二次精筛原来是「0~+10」这种区间，同一份证据两次可能给不同分，
A/B/C 会飘。本脚本把全部打分口径固化成常量与校验，**同一输入必然得到同一输出**。

设计约束（改这个文件时别破坏）：
  1. 纯函数：不 import 网络库、不读文件、不看当前时间、不用随机数。
  2. 封闭取值域：每一项只允许取文档定义的那几个档位值，其余一律 ValueError，
     不允许「差不多给 7 分」——插值是分档不稳的根源。
  3. 口径唯一来源：常量块与 `references/scoring-rubric.md` 第一、三、四、五节一一对应，
     改权重必须两边同时改，并跑 `--selftest`。

用法：
    from score import score
    score(gs="G", purple=40, fund="double_in", board=10, hardtech=5,
          leader=10, lhb=5, winrate=2)

命令行自检（验收用）：
    D:/Python3.11/python.exe score.py --selftest
"""

from __future__ import annotations

# ---------------------------------------------------------------- 口径常量 --
# 共振三要素（scoring-rubric 第一节）——改动需同步文档并重跑校准
GS_POINTS = {"G": 15, "": 0, "S": -30}
# "unknown" = 该维度读不到（如暗盘数据取不到）。按 SKILL.md 的纪律：不可得则不加分，
# 绝不用「大概是这样」去填一个数。它不等价于「空档」，报告里必须写明哪一项缺。
#
# 资金项四档（2026-11-29 由三档扩为四档，原因见下）：
#   原先是 double_in / single_in / double_out 三档，暗盘只有「流入」能抬分（+12→+20），
#   「流出」在数值上不产生任何后果——明盘流入 + 暗盘净卖被照旧记成 single_in 拿 12 分。
#   实测代价：药明康德机构专用净卖 2.02 亿、三环集团净卖 2014 万、东方财富 100% 折价成交，
#   三只分数一分没动，等于暗盘数据白取。
#   新增 divergent（分歧）：明盘与暗盘**方向相反**时用，取负分——比同向双流出（−15）轻，
#   因为明盘那边确实是流入的；但必须为负，否则「暗盘流出」永远只是备注、不是权重。
FUND_POINTS = {
    "double_in": 20,     # 明盘流入 + 暗盘流入
    "single_in": 12,     # 明盘流入 + 暗盘中性 / 无大宗
    "divergent": -5,     # 明盘与暗盘方向相反（任一方向相反都算）
    "double_out": -15,   # 明盘流出 + 暗盘流出（同向）
    "unknown": 0,        # 明盘不可得，无法判定方向
}
# 暗盘方向枚举（与 pass3_block.judge() 的 bk_dir 对应）
DARK_DIRS = ("流入", "分歧", "中性", "流出", "无大宗")

# 二次精筛五个加分项（scoring-rubric 第一节 2.）——只允许取这三档，不插值
REFINE_ANCHORS = {
    "board":     {"label": "板块持续性与主线赛道", "max": 10, "anchors": (0, 6, 10)},
    "hardtech":  {"label": "硬科技主线加权",       "max": 5,  "anchors": (0, 3, 5)},
    "leader":    {"label": "主力抱团度/龙头潜力",  "max": 10, "anchors": (0, 6, 10)},
    "lhb":       {"label": "龙虎点睛情绪/游资效应", "max": 10, "anchors": (0, 5, 10)},
    "winrate":   {"label": "历史回测胜率",         "max": 5,  "anchors": (0, 2, 5)},
}
REFINE_MAX = sum(v["max"] for v in REFINE_ANCHORS.values())   # 40

# 负面减分项（scoring-rubric 第一节减分表）
# 注意 "high_volume" 这一项在减分表里叫「高位放量」，定义是**合取**：
#   股价处近一年 ≥80% 分位  **且**  当日量 > 20 日均量 2 倍。
# 只高位不放量（缩量滞涨）不扣、只放量不高位（低位突破）也不扣。
# 它和第四节的降级触发条件宽严不同——降级看「任一」，扣分看「同时」，这是文档原意，不是笔误。
PENALTY = {"continuous_outflow": 15, "high_volume": 10, "bad_news": 15}
PENALTY_LABEL = {
    "continuous_outflow": "持续资金流出（连续≥3日同向）",
    "high_volume": "高位放量（近一年≥80%分位 且 量比>2）",
    "bad_news": "利空公告",
}

# 第四节第 3 条的「追高强特征」——任一命中即 A 降 B（标 ⚠️情绪风险）。
# 四个读数各自独立：能拿到数值的（涨幅、乖离）把**数值**传进来，由脚本按阈值判定，
# 不要让调用方在外部先比一遍再合并成布尔——那样「谁被判了、判的什么」就无从追溯。
# 高位/放量用布尔（位置分位要 250 根历史、量比要当日量，调用方算完只剩一个结论）。
SURGE_5D_PCT = 30.0     # 5 日涨幅 > 30%（第七节 5. 叠加条件）
BIAS_20_PCT = 15.0      # 20 日乖离率 > 15%（同上）
RISK_FEATURES = (
    ("high_position", "高位（收盘处近一年 ≥80% 分位）"),
    ("high_volume", "放量（当日量 > 20 日均量 2 倍）"),
)

# 情绪周期六阶段 → 候选池处理（scoring-rubric 第七节 1.）
# ceiling 是**单票可判定**的那部分：该阶段下 A 档还能不能存在。
# cap 是**池级**只数上限，脚本只把它传出去，排序截断由调用方在第二步按总分执行——
# 单票函数看不见同批其它候选，「压到 1 只」这种事它物理上做不到，装懂反而会算错。
EMOTION_PHASES = {
    "冰点": {"ceiling": "B", "cap": 1,    "rule": "E2", "no_entry": False,
             "note": "冰点：A 档清空，候选池压到 1 只（cap=1），只做极少量试探"},
    "启动": {"ceiling": "A", "cap": 3,    "rule": None, "no_entry": False,
             "note": "启动：A 档保留，候选池上限 2~3 只（cap=3）"},
    "主升": {"ceiling": "A", "cap": 5,    "rule": None, "no_entry": False,
             "note": "主升：A 档保留，候选池上限 3~5 只（cap=5）"},
    "高潮": {"ceiling": "B", "cap": None, "rule": "E3", "no_entry": False,
             "note": "高潮：A 档降一档 + 追高惩罚标记"},
    "退潮": {"ceiling": "B", "cap": 0,    "rule": "E1", "no_entry": True,
             "note": "退潮：只出不进，A 档清空（cap=0）"},
    "修复": {"ceiling": "A", "cap": None, "rule": None, "no_entry": False,
             "note": "修复：重新试探，A 档保留"},
}

# 档位门槛（scoring-rubric 第七节 6. 动态门槛）
A_THRESHOLDS = {"strong": 65, "neutral": 70, "weak": 75}
B_THRESHOLD = 50
GRADE_ORDER = {"A": 3, "B": 2, "C": 1}
GRADE_RANK_TO_LETTER = {3: "A", 2: "B", 1: "C"}

TOTAL_MAX = 90          # 50 共振上限 + 40 精筛上限
TOTAL_MIN = 0


def purple_points(active: float) -> int:
    """紫柱活跃度 → 分值（15 / 8 / 3 / 0）。三档按实测净额拉开，不是均分。"""
    if active is None:
        return 0
    if active >= 68:
        return 15
    if active >= 30:
        return 8
    if active > 0:
        return 3
    return 0


def merge_fund(fund: str, dark):
    """把「调用方给的资金档」与「暗盘方向」合成最终资金档，并说明改没改。

    设计原则：**暗盘只能把资金档往下压，只有一种情况能往上抬**——
    明盘单边（single_in）+ 暗盘流入 → 双流入。这条是本次要修的 bug 里唯一有益的抬升，
    而且它要求暗盘是真流入。

    反过来，明盘流入碰上暗盘分歧/流出 → 一律降到 divergent。
    这就是之前缺的那一步：暗盘流出原来只能当备注，现在进权重。

    fund="unknown"（明盘没取到）时**不做任何合并**：明盘方向未知，
    拿暗盘去猜明盘等于替它编一个方向，正是 11-29 修过的错。
    """
    if dark is None:
        return fund, "未传暗盘方向，按调用方给的档位"
    if dark not in DARK_DIRS:
        raise ValueError(f"dark 只接受 {list(DARK_DIRS)} 或 None，收到 {dark!r}")
    if fund == "unknown":
        return fund, f"明盘不可得，暗盘={dark} 不参与合并（不拿暗盘猜明盘方向）"

    if dark == "流入":
        if fund == "single_in":
            return "double_in", "暗盘流入 + 明盘流入 → 双流入"
        if fund == "double_out":
            return "divergent", "明盘流出但暗盘流入 → 方向相反，降至分歧"
        return fund, f"暗盘流入，档位不变（{fund}）"

    if dark in ("流出", "分歧"):
        if fund in ("double_in", "single_in"):
            return "divergent", f"明盘流入但暗盘{dark} → 方向相反，降至分歧（{FUND_POINTS['divergent']:+d}）"
        return fund, f"暗盘{dark}，与本档{fund}同向或更差，档位不变"

    # 中性 / 无大宗：暗盘没有方向信息
    return fund, f"暗盘{dark}（无方向信息），档位不变（{fund}）"


def _check_anchor(key: str, value) -> int:
    spec = REFINE_ANCHORS[key]
    if value is None:
        raise ValueError(f"精筛项 {key}（{spec['label']}）必须显式给分，不允许缺省")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"精筛项 {key} 必须是整数，收到 {value!r}")
    if value not in spec["anchors"]:
        raise ValueError(
            f"精筛项 {key}（{spec['label']}）只允许取 {spec['anchors']}，收到 {value}；"
            f"不插值——插值会让同一份证据得到不同分"
        )
    return value


def refine_points(board=0, hardtech=0, leader=0, lhb=0, winrate=0) -> int:
    """二次精筛五项相加，0~40。每项只接受文档定义的锚点值。"""
    vals = {
        "board": _check_anchor("board", board),
        "hardtech": _check_anchor("hardtech", hardtech),
        "leader": _check_anchor("leader", leader),
        "lhb": _check_anchor("lhb", lhb),
        "winrate": _check_anchor("winrate", winrate),
    }
    total = sum(vals.values())
    assert 0 <= total <= REFINE_MAX, f"精筛分越界：{total}"
    return total


def _check_pct(name: str, value):
    """涨幅/乖离率这类百分数入参：**传百分数**（30.5 = +30.5%），不是小数。

    单位在文档、docstring、自检用例里各写一遍，就怕有人传 0.305——
    那会被当成 +0.305%，静默不触发，比报错更坏。所以范围校验只挡明显错的，
    真正靠 reason 里回显原值兜底：报告里看到「5 日涨幅 +0.3%」就知道传错了单位。
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数值（百分数，如 30.5 表示 +30.5%）或 None，收到 {value!r}")
    v = float(value)
    if not (-100.0 <= v <= 1000.0):
        raise ValueError(f"{name} = {v} 超出合理区间 [-100, 1000]（单位是百分数，不是小数）")
    return v


def detect_risk_hits(high_position=False, high_volume=False, surge_5d=None, bias_20=None):
    """第四节第 3 条：返回命中的追高强特征 [(键, 说明)]，空列表表示未命中。

    数值项在这里就地按阈值判定，命中说明里带上**原值**，报告能看出「差多少」。
    """
    hits = []
    flags = {"high_position": high_position, "high_volume": high_volume}
    for key, label in RISK_FEATURES:
        if flags[key]:
            hits.append((key, label))
    s = _check_pct("surge_5d", surge_5d)
    if s is not None and s > SURGE_5D_PCT:
        hits.append(("surge_5d", f"短期暴涨（5 日涨幅 {s:+.1f}% > {SURGE_5D_PCT:.0f}%）"))
    b = _check_pct("bias_20", bias_20)
    if b is not None and b > BIAS_20_PCT:
        hits.append(("bias_20", f"乖离过大（20 日乖离率 {b:+.1f}% > {BIAS_20_PCT:.0f}%）"))
    return hits


def score(
    *,
    gs: str,
    purple: float,
    fund: str,
    board: int = 0,
    hardtech: int = 0,
    leader: int = 0,
    lhb: int = 0,
    winrate: int = 0,
    purple_chg5=None,
    continuous_outflow: bool = False,
    high_position: bool = False,
    high_volume: bool = False,
    surge_5d=None,
    bias_20=None,
    pure_theme: bool = False,
    no_fundamentals: bool = False,
    bad_news: bool = False,
    market: str = "neutral",
    a_threshold: int = None,
    emotion_phase: str = None,
    dark: str = None,
) -> dict:
    """给一只标的打分。参数全部是读数，函数内不含任何判断性猜测。

    必填：gs（"G"/""/"S"）、purple（紫柱活跃度数值）、fund
         （"double_in"/"single_in"/"divergent"/"double_out"/"unknown"）
    精筛：board/hardtech/leader/lhb/winrate，只能取各自锚点值
    负面：continuous_outflow / bad_news / high_position / high_volume
    追高数值：surge_5d / bias_20 —— **传百分数**（30.5 = +30.5%，不是 0.305），
         由本函数按 30% / 15% 阈值判定，不要在外面先比完再塞布尔。
         bias_20 是「收盘价相对 MA20 的偏离百分比」，**不是**第四节技术评分里
         「相对 MA5 的乖离 20 分」，两者只是名字像，不是同一个指标。
    题材：pure_theme + no_fundamentals（配合高位放量触发第 4 条）
    环境：market（"strong"/"neutral"/"weak"）→ A 档门槛 65/70/75，
         或直接给 a_threshold 覆盖
    情绪：emotion_phase（"冰点"/"启动"/"主升"/"高潮"/"退潮"/"修复"）——第六个参数，
         按第七节六阶段表把**单票可判定**的候选池规则落下来（降档/清空 A），
         并按阶段给出 pool_cap（池级只数上限，由调用方排序截断）。
         传 None 表示不做情绪缩放，此时结果与纯总分定档一致。
         阶段名本身由 `_market_phase.py` 按 ge2/fb/h/promo/seal 判出，本函数不判阶段。
    暗盘：dark（"流入"/"分歧"/"中性"/"流出"/"无大宗"）——暗盘方向读数。
         传入后按 merge_fund() 与 fund 合并：**只能往下压**，唯一能往上抬的是
         single_in + 流入 → double_in。传 None 表示没有暗盘信息，不做合并。

    返回 dict：共振分、精筛分、扣分、总分（clamp 0~90）、档位、
             基础档位、降级规则与原因、情绪规则与 pool_cap、
             资金档（合并前/后 + 合并说明）、暗盘标记、追高惩罚标记。
    """

    # ---------------- 入参校验 ----------------
    if gs not in GS_POINTS:
        raise ValueError(f"gs 只接受 'G' / '' / 'S'，收到 {gs!r}")
    if fund not in FUND_POINTS:
        raise ValueError(
            f"fund 只接受 {'/'.join(repr(k) for k in FUND_POINTS)}，收到 {fund!r}")
    if a_threshold is None:
        if market not in A_THRESHOLDS:
            raise ValueError(f"market 只接受 {list(A_THRESHOLDS)}，收到 {market!r}")
        a_threshold = A_THRESHOLDS[market]
    else:
        if not isinstance(a_threshold, int) or isinstance(a_threshold, bool):
            raise ValueError(f"a_threshold 必须是整数，收到 {a_threshold!r}")
    if emotion_phase is not None and emotion_phase not in EMOTION_PHASES:
        raise ValueError(
            f"emotion_phase 只接受 {list(EMOTION_PHASES)} 或 None，收到 {emotion_phase!r}"
        )

    # ---------------- 1. 共振基础分（0~50，可为负） ----------------
    fund_org = fund
    fund, fund_note = merge_fund(fund, dark)
    gs_pts = GS_POINTS[gs]
    pur_pts = purple_points(purple)
    fund_pts = FUND_POINTS[fund]
    resonance = gs_pts + pur_pts + fund_pts

    # ---------------- 2. 二次精筛分（0~40） ----------------
    refine = refine_points(board, hardtech, leader, lhb, winrate)

    # ---------------- 3. 追高强特征 + 负面扣分 ----------------
    # 追高特征在这里一次算清（第四节 3 与情绪层 E3 都要用）。
    hits = detect_risk_hits(high_position, high_volume, surge_5d, bias_20)
    # 减分表的「高位放量」是合取：两个条件都满足才扣 10 分。
    high_volume_combo = bool(high_position and high_volume)
    pen_items = []
    penalty = 0
    for key, hit in (("continuous_outflow", continuous_outflow),
                     ("high_volume", high_volume_combo),
                     ("bad_news", bad_news)):
        if hit:
            penalty += PENALTY[key]
            pen_items.append(PENALTY_LABEL[key])

    raw_total = resonance + refine - penalty
    total = max(TOTAL_MIN, min(TOTAL_MAX, raw_total))

    # ---------------- 4. 按总分定档（不含降级） ----------------
    if total >= a_threshold:
        base_grade = "A"
    elif total >= B_THRESHOLD:
        base_grade = "B"
    else:
        base_grade = "C"

    # ---------------- 5. 情绪周期层（市场级，先于个股级规则） ----------------
    # 作用方式是把 A 档的**天花板**压下来，而不是取代 R0~R4：
    # 退潮期里一只持续资金流出的票仍然必须进 C，不能被「情绪只降到 B」兜住。
    reasons = []
    rule = None            # 个股级规则（R0~R4）
    target = None          # 个股级降级目标
    b_low = False          # 是否压到「B 档末位」
    env_phase = None       # 环境级：当日情绪阶段（原样回显，与个股无关）
    env_rule = None        # 环境级：该阶段对应的单票规则（E1/E2/E3/None）
    pool_cap = None
    emotion_note = None
    no_new_entry = False
    cur_grade = base_grade

    # 资金档被暗盘改过就必须留痕，否则报告里会看到「明明暗盘净卖却写着单边流入」。
    if fund != fund_org:
        reasons.append(f"资金档 {fund_org} → {fund}（{fund_note}，{fund_pts:+d} 分）")

    if emotion_phase is not None:
        spec = EMOTION_PHASES[emotion_phase]
        env_phase = emotion_phase          # 环境级读数：当日阶段本身，与个股无关
        env_rule = spec["rule"]
        pool_cap = spec["cap"]
        emotion_note = spec["note"]
        no_new_entry = bool(spec.get("no_entry", False))
        # 这里**不再**置 chase_penalty。上一版把它写成 `env_rule == "E3"`，
        # 等于「今天是高潮」的第二份拷贝：60 只全是 True，报告里那一列挑不出任何票。
        # 追高惩罚改为个股级，在第 7 段之后按「四项任一越线 / 基础 A 被 E3 压档」算。
        if spec["ceiling"] == "B" and cur_grade == "A":
            cur_grade = "B"
            tail = f"；同时命中追高特征：{'、'.join(lbl for _, lbl in hits)}" if hits else ""
            reasons.append(
                f"情绪周期={emotion_phase}（{env_rule}）：A 档天花板压到 B → "
                f"{'降一档' if env_rule == 'E3' else 'A 档清空'}"
                f"{'，标追高惩罚' if env_rule == 'E3' else ''}{tail}"
            )
        elif spec["ceiling"] == "B":
            reasons.append(
                f"情绪周期={emotion_phase}（{env_rule}）：本已在 {cur_grade} 档，A 档天花板规则不改变档位"
            )

    # ---------------- 6. 个股级强制降级：第四节，命中即止，只降一次 ----------------
    # 第三节 C 档定义里的硬条件：持续资金流出（不是第四节降级规则，但同效）
    if continuous_outflow:
        rule, target = "R0", "C"
        reasons.append("持续资金流出 → C 档（第三节 C 档硬条件，非第四节降级规则）")

    # 第四节 1：S + 紫柱走弱
    if target is None and gs == "S" and purple_chg5 is not None and purple_chg5 < 0:
        rule, target = "R1", "C"
        reasons.append(
            f"S 信号 + 紫柱走弱（活跃度5日变化 {purple_chg5:+.0f} < 0）→ 直接 C 档｜"
            f"全部检验中唯一 |t|≥2 的组合（占16.1%=433/2694，5日超额 −0.68%，t=−2.04）"
        )

    # 第四节 2：S 单独
    if target is None and gs == "S":
        rule, target = "R2", "C"
        reasons.append("存在 S 信号 → 直接 C 档（5日净 −0.64%，t=−1.87；见第四节限定说明）")

    # 第四节 3 / 4：追高特征族。
    # 文档里 3 在前 4 在后，但 4 的条件（纯题材+无基本面+高位放量）严格包含 3 的触发条件，
    # 若严格先判 3，「命中即止」会让第 4 条永远不可达（死规则）。故合并为一个判定点，
    # 由更具体的第 4 条优先——这不是改顺序，是让第 4 条不失效。
    #
    # 宽严差异（2026-11-29 修正）：第 3 条看「高位 / 放量 / 暴涨 / 乖离**任一**」，
    # 第 4 条看「高位放量」这个**合取组合**。此前本脚本两条都按 high_volume 单布尔实现，
    # 结果只有「量比>2」才算命中，缩量新高与 5 日暴涨三成的票全部漏判——比文档偏宽。
    # 现在四个读数各自独立传入，由 detect_risk_hits 按文档口径组合。
    hit_labels = [lbl for _, lbl in hits]

    if target is None and hit_labels:
        if pure_theme and no_fundamentals and high_volume_combo:
            rule = "R4"
            if cur_grade == "A":
                target = "C"
                reasons.append("纯题材 + 无基本面 + 高位放量 → 压到 C 档（接力风险高）")
            elif cur_grade == "B":
                # 只有确实能从上一档压下来时，才说「压到 B 档末位」
                b_low = True
                reasons.append("纯题材 + 无基本面 + 高位放量 → 压到 B 档末位（接力风险高）")
            else:
                # 本来就是 C：档位由取最小值兜住，话说成「压到 B 档末位」就是假话
                reasons.append("纯题材 + 无基本面 + 高位放量 → 已在 C 档，维持（情绪博弈、接力风险高）")
        elif cur_grade == "A":
            rule = "R3"
            target = "B"
            reasons.append(f"命中追高强特征：{'、'.join(hit_labels)} → A 档降 B 档，标 ⚠️情绪风险")
        else:
            # 第 3 条写的是「A 降 B」。票本来就在 B/C 档时没有可降的档位，
            # 不能记成 R3——那会让「降级规则」这一列全是噪声，分不清谁真被降了。
            # 但风险事实要留痕，写进 reasons，报告里照样标 ⚠️情绪风险。
            reasons.append(f"命中追高强特征：{'、'.join(hit_labels)} → 本已在 {cur_grade} 档，不触发降级，标注 ⚠️情绪风险")

    # ---------------- 7. 落地档位（只能降不能升，取最低者） ----------------
    grade = cur_grade if target is None else \
        GRADE_RANK_TO_LETTER[min(GRADE_ORDER[cur_grade], GRADE_ORDER[target])]
    downgraded = grade != base_grade
    binding_rule = rule or (env_rule if grade != base_grade else None)

    # ---------------- 8. 个股级追高惩罚（chase_penalty） ----------------
    # 口径（只取这一种，不与环境级混用）：
    #   A. 这只票自身命中第四节第 3 条的追高强特征——高位 / 放量 / 5 日涨幅 >30% /
    #      20 日乖离 >15% 四项**任一**越线（detect_risk_hits 的结果，OR 口径）；
    #   B. 或者它**基础档位本来是 A**、被情绪层 E3 压下来（环境级规则落到这只票身上）。
    # 两支取并集。为什么并而不是只留 A：E3 压 A 的那只票本质是被当作追高标的处理，
    # 如果只认 A 支，报告里「A→B」的票反而没有惩罚标记，标记就与它要说明的事脱钩。
    # 反之，环境是高潮但这只票四项都没越线、基础档位也不是 A（B/C 票）→ 不置真：
    # 「今天全场高潮」不是这只票的追高证据。
    # 环境级信息另有 env_phase / env_rule 两个字段如实回显，不塞进这个布尔里。
    chase_by_stock = bool(hit_labels)
    chase_by_env = (base_grade == "A" and env_rule == "E3")
    chase_penalty = chase_by_stock or chase_by_env
    if chase_by_stock and chase_by_env:
        chase_basis = "个股追高（%s）+ 基础A被E3压档" % "、".join(hit_labels)
    elif chase_by_stock:
        chase_basis = "个股追高（%s）" % "、".join(hit_labels)
    elif chase_by_env:
        chase_basis = "基础A被E3压档"
    else:
        chase_basis = ""

    if gs == "S" and not any("S 信号" in r for r in reasons):
        # S 一定在 C：即便降级规则没触发（例如同时命中持续流出，R0 先拿走），也要留痕
        reasons.append("存在 S 信号 → 不高于 C 档")

    return {
        "gs": gs,
        "purple": purple,
        "fund": fund,
        "fund_org": fund_org,
        "fund_pts": fund_pts,
        "fund_note": fund_note,
        "fund_divergent": fund == "divergent",
        "dark": dark,
        "resonance": resonance,
        "resonance_detail": {"gs": gs_pts, "purple": pur_pts, "fund": fund_pts},
        "refine": refine,
        "refine_detail": {"board": board, "hardtech": hardtech,
                          "leader": leader, "lhb": lhb, "winrate": winrate},
        "penalty": -penalty,
        "penalty_detail": pen_items,
        "raw_total": raw_total,
        "clamped": raw_total != total,
        "total": total,
        "a_threshold": a_threshold,
        "base_grade": base_grade,
        "grade": grade,
        "downgraded": downgraded,
        "downgrade_rule": binding_rule,
        "b_low": b_low,
        "risk_flags": hit_labels,
        "bias_20": bias_20,
        "high_volume_combo": high_volume_combo,
        "emotion_phase": emotion_phase,
        "emotion_rule": env_rule,
        "emotion_note": emotion_note,
        # 环境级两字段（当日阶段 / 该阶段的单票规则）与个股级追高标记分开存：
        # 前者说「今天什么行情」，后者说「这只票该不该按追高处理」，别互相顶替。
        "env_phase": env_phase,
        "env_rule": env_rule,
        "chase_penalty": chase_penalty,
        "chase_basis": chase_basis,
        "chase_hits": hit_labels,
        "pool_cap": pool_cap,
        "no_new_entry": no_new_entry,
        "reasons": reasons,
    }


def format_result(r: dict) -> str:
    """一行式摘要，便于贴进报告或对比两次运行。"""
    d = r["resonance_detail"]
    fund_txt = f"{r['fund']} {d['fund']:+d}"
    if r["fund"] != r["fund_org"]:
        fund_txt = f"{r['fund_org']}→{r['fund']} {d['fund']:+d}"
    comp = f"共振 {r['resonance']}（GS {d['gs']:+d} / 紫柱 {d['purple']:+d} / 资金 {fund_txt}）"
    comp += f" + 精筛 {r['refine']}"
    if r["penalty"]:
        comp += f" − 扣分 {abs(r['penalty'])}"
    tail = f" = {r['total']} 分 → {r['grade']} 档"
    if r["clamped"]:
        tail += f"（原始 {r['raw_total']}，已夹到 0~90）"
    if r["downgraded"]:
        tail += f"｜降级 {r['base_grade']}→{r['grade']}（{r['downgrade_rule']}）"
    if r["b_low"]:
        tail += "｜B 档末位"
    if r["fund_divergent"]:
        tail += f"｜⚠️暗盘分歧（暗盘={r['dark']}）"
    if r["emotion_phase"]:
        cap = r["pool_cap"]
        tail += f"｜情绪={r['emotion_phase']}" + (f"／池上限 {cap}" if cap is not None else "")
    if r["chase_penalty"]:
        tail += f"｜追高惩罚=是（{r['chase_basis']}）"
    return comp + tail


# --------------------------------------------------------------- 自检用例 --
# 覆盖：A / B / C / R2(S 强制) / R1(S+紫柱走弱) / R3(追高强特征任一命中) /
#       R4(纯题材高位放量，A/B/C 三个起点) / 资金不可得 /
#       情绪周期六阶段各一条 / 追高数值入参两条（只超涨幅、只超乖离）
# 以及 SKILL.md 的算例（43 + 32 = 75 → A）
#
# R3 特意拆成三条：高位+放量、仅高位不放量、仅 5 日暴涨。
# 后两条是 V1.4.0（按 high_volume 单布尔判）会漏掉的形态，留着防止改回去。

# 情绪用例统一用这只：50 共振 + 26 精筛 = 76 分，弱市门槛 75 → 天然 A 档。
# 换成别的分数就测不出「情绪把 A 压下来」这件事了。
_EMO_BASE = dict(gs="G", purple=72, fund="double_in",
                 board=10, hardtech=5, leader=6, lhb=5, winrate=0)

SELFTEST_CASES = [
    {
        "name": "用例1 A档",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       board=10, hardtech=5, leader=10, lhb=5, winrate=2),
        "expect_total": 82, "expect_grade": "A", "expect_rule": None,
    },
    {
        "name": "用例2 B档",
        "kwargs": dict(gs="G", purple=45, fund="single_in",
                       board=0, hardtech=3, leader=10, lhb=5, winrate=0),
        "expect_total": 53, "expect_grade": "B", "expect_rule": None,
    },
    {
        "name": "用例3 C档",
        "kwargs": dict(gs="", purple=12, fund="double_out",
                       board=0, hardtech=0, leader=0, lhb=0, winrate=0),
        "expect_total": 0, "expect_grade": "C", "expect_rule": None,
    },
    {
        "name": "用例4 S强制降级(R2)",
        "kwargs": dict(gs="S", purple=72, fund="double_in",
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 45, "expect_grade": "C", "expect_rule": "R2",
    },
    {
        "name": "用例5 S+紫柱走弱(R1)",
        "kwargs": dict(gs="S", purple=60, fund="single_in", purple_chg5=-4,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 30, "expect_grade": "C", "expect_rule": "R1",
    },
    {
        "name": "用例6 高位+放量(R3)",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       high_position=True, high_volume=True,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 80, "expect_grade": "B", "expect_rule": "R3", "expect_chase": True,
    },
    {
        # 2026-11-29 修掉的漏判：缩量新高，只高位不放量。
        "name": "用例6b 仅高位不放量(R3)",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       high_position=True, high_volume=False,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 90, "expect_grade": "B", "expect_rule": "R3", "expect_chase": True,
    },
    {
        # 2026-11-29 第二条：只超 5 日涨幅（30.5% > 30%），量比与位置都不算。
        "name": "用例6c 仅超5日涨幅(R3)",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       surge_5d=30.5,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 90, "expect_grade": "B", "expect_rule": "R3", "expect_chase": True,
        "expect_reason_contains": "5 日涨幅 +30.5% > 30%",
    },
    {
        # 2026-11-29 第三条：只超 20 日乖离（15.8% > 15%），其余三项都不算。
        "name": "用例6e 仅超20日乖离(R3)",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       bias_20=15.8,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 90, "expect_grade": "B", "expect_rule": "R3", "expect_chase": True,
        "expect_reason_contains": "20 日乖离率 +15.8% > 15%",
    },
    {
        # 差一点点不该触发：29.9% 与 14.9% 都在阈值内，必须仍是 A。
        "name": "用例6f 追高未越阈值仍A",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       surge_5d=29.9, bias_20=14.9,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 90, "expect_grade": "A", "expect_rule": None,
    },
    {
        # 第 3 条是「A 降 B」。本来就在 B 档的票不该被记成 R3——
        # 否则「降级规则」这一列全是噪声，分不清谁真被降了。风险仍要在 reasons 留痕。
        "name": "用例6d B档命中不记R3",
        "kwargs": dict(gs="G", purple=45, fund="single_in",
                       high_position=True,
                       board=0, hardtech=3, leader=10, lhb=5, winrate=0),
        "expect_total": 53, "expect_grade": "B", "expect_rule": None, "expect_chase": True,
        "expect_reason_contains": "本已在 B 档",
    },
    {
        # 个股级 vs 环境级的分界（2026-11-29 收紧 chase_penalty 的语义）：
        # 当日高潮、但这只票四项都没越线、基础档位也不是 A（B 票）→ **不标**追高惩罚。
        # 旧版这里必然是 True（chase_penalty = env_rule=="E3"），60 只全真就是这么来的。
        "name": "用例12 高潮但B票无追高",
        "kwargs": dict(gs="G", purple=45, fund="single_in",
                       board=0, hardtech=3, leader=10, lhb=5, winrate=0,
                       market="weak", emotion_phase="高潮"),
        "expect_total": 53, "expect_grade": "B", "expect_rule": None,
        "expect_chase": False,
    },
    {
        # 另一支：基础档位是 A、被 E3 压下来 → 置真（哪怕四项都没越线）。
        "name": "用例13 基础A被E3压档",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       board=10, hardtech=5, leader=6, lhb=5, winrate=0,
                       market="weak", emotion_phase="高潮"),
        "expect_total": 76, "expect_grade": "B", "expect_rule": "E3",
        "expect_chase": True,
        "expect_reason_contains": "压到 B",
    },
    {
        "name": "算例 SKILL.md 43+32=75",
        "kwargs": dict(gs="G", purple=40, fund="double_in",
                       board=10, hardtech=5, leader=10, lhb=5, winrate=2),
        "expect_total": 75, "expect_grade": "A", "expect_rule": None,
    },
    {
        "name": "用例7 纯题材高位放量(R4)",
        "kwargs": dict(gs="G", purple=72, fund="double_in",
                       high_position=True, high_volume=True,
                       pure_theme=True, no_fundamentals=True,
                       board=10, hardtech=5, leader=10, lhb=10, winrate=5),
        "expect_total": 80, "expect_grade": "C", "expect_rule": "R4", "expect_chase": True,
    },
    {
        # 基础档位本来就是 C 的纯题材高位放量票：不能再声称「压到 B 档末位」，
        # b_low 必须是 False，原因改写「已在 C 档，维持」。
        "name": "用例7b R4基础C不称末位",
        "kwargs": dict(gs="", purple=5, fund="single_in",
                       high_position=True, high_volume=True,
                       pure_theme=True, no_fundamentals=True,
                       board=0, hardtech=0, leader=0, lhb=0, winrate=0),
        "expect_total": 5, "expect_grade": "C", "expect_rule": "R4", "expect_chase": True,
        "expect_b_low": False,
        "expect_reason_contains": "已在 C 档，维持",
    },
    {
        "name": "用例8 资金不可得(unknown)",
        "kwargs": dict(gs="G", purple=40, fund="unknown",
                       board=10, hardtech=5, leader=10, lhb=5, winrate=2),
        "expect_total": 55, "expect_grade": "B", "expect_rule": None,
    },
    {
        # 2026-11-29 资金四档：明盘流入 + 暗盘流出 → 分歧 −5，不许再算单边 +12。
        # 15 + 8 − 5 + 32 = 50，刚好压住 B 档门槛。
        "name": "用例9 暗盘流出→分歧",
        "kwargs": dict(gs="G", purple=40, fund="single_in", dark="流出",
                       board=10, hardtech=5, leader=10, lhb=5, winrate=2),
        "expect_total": 50, "expect_grade": "B", "expect_rule": None,
        "expect_fund": "divergent",
        "expect_reason_contains": "暗盘流出",
    },
    {
        # 唯一能往上抬的方向：单边 + 暗盘流入 → 双流入。15 + 8 + 20 + 32 = 75。
        "name": "用例10 暗盘流入→双流入",
        "kwargs": dict(gs="G", purple=40, fund="single_in", dark="流入",
                       board=10, hardtech=5, leader=10, lhb=5, winrate=2),
        "expect_total": 75, "expect_grade": "A", "expect_rule": None,
        "expect_fund": "double_in",
    },
    {
        # 明盘不可得时，暗盘流入也不能替它编一个明盘方向（否则又是白送分）。
        "name": "用例11 unknown不因暗盘升级",
        "kwargs": dict(gs="G", purple=40, fund="unknown", dark="流入",
                       board=10, hardtech=5, leader=10, lhb=5, winrate=2),
        "expect_total": 55, "expect_grade": "B", "expect_rule": None,
        "expect_fund": "unknown",
    },
]

# 情绪周期六阶段：同一只 76 分 A 档票，只换 emotion_phase，看档位与 pool_cap 怎么动。
# market 固定 weak（门槛 75），基准档位 A —— 否则测不出「情绪把 A 压下来」。
EMOTION_CASES = [
    {"phase": "冰点", "expect_grade": "B", "expect_rule": "E2", "expect_cap": 1,    "expect_chase": False},
    {"phase": "启动", "expect_grade": "A", "expect_rule": None, "expect_cap": 3,    "expect_chase": False},
    {"phase": "主升", "expect_grade": "A", "expect_rule": None, "expect_cap": 5,    "expect_chase": False},
    {"phase": "高潮", "expect_grade": "B", "expect_rule": "E3", "expect_cap": None, "expect_chase": True},
    {"phase": "退潮", "expect_grade": "B", "expect_rule": "E1", "expect_cap": 0,    "expect_chase": False},
    {"phase": "修复", "expect_grade": "A", "expect_rule": None, "expect_cap": None, "expect_chase": False},
]


def _selftest() -> int:
    ok = True
    print(f"{'用例':26s} {'共振':>4s} {'精筛':>4s} {'扣分':>4s} {'总分':>4s} "
          f"{'档位':>4s} {'规则':>4s}  判定")
    print("-" * 100)
    for c in SELFTEST_CASES:
        # 连跑两次，验证确定性
        r1 = score(**c["kwargs"])
        r2 = score(**c["kwargs"])
        same = r1 == r2
        pass_case = (
            same
            and r1["total"] == c["expect_total"]
            and r1["grade"] == c["expect_grade"]
            and r1["downgrade_rule"] == c["expect_rule"]
        )
        kw = c.get("expect_reason_contains")
        if kw and not any(kw in r for r in r1["reasons"]):
            pass_case = False
        if "expect_b_low" in c and r1["b_low"] != c["expect_b_low"]:
            pass_case = False
        if "expect_fund" in c and r1["fund"] != c["expect_fund"]:
            pass_case = False
        # chase_penalty 现在是个股级标记（见 score() 第 8 段）：逐条声明期望值，缺省 False。
        # 老的那条「不传情绪阶段就该为假」以**缺省值**的形式保留——凡是没写 expect_chase
        # 的用例（不传 emotion_phase、四项都没越线）都必须算出 False，写错一样会挂。
        if r1["chase_penalty"] != c.get("expect_chase", False):
            pass_case = False
        ok = ok and pass_case
        mark = "PASS" if pass_case else "FAIL"
        detail = []
        if not same:
            detail.append("两次运行不一致")
        if r1["total"] != c["expect_total"]:
            detail.append(f"总分 {r1['total']}≠{c['expect_total']}")
        if r1["grade"] != c["expect_grade"]:
            detail.append(f"档位 {r1['grade']}≠{c['expect_grade']}")
        if r1["downgrade_rule"] != c["expect_rule"]:
            detail.append(f"规则 {r1['downgrade_rule']}≠{c['expect_rule']}")
        if kw and not any(kw in r for r in r1["reasons"]):
            detail.append(f"原因缺「{kw}」")
        if "expect_b_low" in c and r1["b_low"] != c["expect_b_low"]:
            detail.append(f"b_low {r1['b_low']}≠{c['expect_b_low']}")
        if "expect_fund" in c and r1["fund"] != c["expect_fund"]:
            detail.append(f"资金档 {r1['fund']}≠{c['expect_fund']}")
        if r1["chase_penalty"] != c.get("expect_chase", False):
            detail.append(f"追高惩罚 {r1['chase_penalty']}≠{c.get('expect_chase', False)}"
                          f"（{r1['chase_basis'] or '无依据'}）")
        print(f"{c['name']:26s} {r1['resonance']:>4d} {r1['refine']:>4d} "
              f"{r1['penalty']:>4d} {r1['total']:>4d} {r1['grade']:>4s} "
              f"{str(r1['downgrade_rule'] or '-'):>4s}  {mark} "
              f"{'｜' + '，'.join(detail) if detail else ''}")

    # ---------------- 情绪周期六阶段 ----------------
    print("-" * 100)
    print("情绪周期六阶段（同一只 76 分 A 档票，market=weak 门槛 75，只换 emotion_phase）")
    print(f"{'阶段':6s} {'基准':>4s} {'实际':>4s} {'规则':>4s} {'pool_cap':>8s} "
          f"{'只出不进':>8s} {'追高惩罚':>6s}  判定")
    print("-" * 100)
    for ec in EMOTION_CASES:
        r = score(**{**_EMO_BASE, "market": "weak", "emotion_phase": ec["phase"]})
        cap = "None" if r["pool_cap"] is None else str(r["pool_cap"])
        ecap = "None" if ec["expect_cap"] is None else str(ec["expect_cap"])
        pass_e = (
            r["base_grade"] == "A"
            and r["grade"] == ec["expect_grade"]
            and r["downgrade_rule"] == ec["expect_rule"]
            and (r["pool_cap"] == ec["expect_cap"])
            and (r["chase_penalty"] == ec["expect_chase"])
        )
        ok = ok and pass_e
        exp = "%s/%s/cap=%s/追高=%s" % (ec["expect_grade"], ec["expect_rule"], ecap,
                                       ec["expect_chase"])
        print(f"{ec['phase']:6s} {r['base_grade']:>4s} {r['grade']:>4s} "
              f"{str(r['downgrade_rule'] or '-'):>4s} {cap:>8s} "
              f"{str(r['no_new_entry']):>8s} {str(r['chase_penalty']):>6s}  "
              f"{'PASS' if pass_e else 'FAIL'} "
              f"{'' if pass_e else '｜期望 ' + exp}")

    # 情绪与个股级规则不互相遮蔽：退潮期的一只持续流出票，仍必须进 C（不是 B）
    print("\n情绪层与个股级规则叠加（退潮 + 持续流出，不能因为是 B 天花板就漏掉 C）：")
    r = score(**{**_EMO_BASE, "market": "weak", "emotion_phase": "退潮",
                 "continuous_outflow": True})
    print(f"  档位 {r['grade']}（应为 C）规则 {r['downgrade_rule']} → "
          f"{'PASS' if r['grade'] == 'C' else 'FAIL'}")
    ok = ok and r["grade"] == "C"

    print("-" * 100)
    # 逐条打印详细构成，便于人工核对
    for c in SELFTEST_CASES:
        r = score(**c["kwargs"])
        print(f"\n[{c['name']}] {format_result(r)}")
        print(f"    字段：base_grade={r['base_grade']} grade={r['grade']} "
              f"rule={r['downgrade_rule']} b_low={r['b_low']} "
              f"risk_flags={r['risk_flags']}")
        for reason in r["reasons"]:
            print(f"    规则/原因：{reason}")

    for ec in EMOTION_CASES:
        r = score(**{**_EMO_BASE, "market": "weak", "emotion_phase": ec["phase"]})
        print(f"\n[情绪·{ec['phase']}] {format_result(r)}")
        for reason in r["reasons"]:
            print(f"    规则/原因：{reason}")

    # 非法输入必须被拒（防止「差不多给 7 分」）
    print("\n入参校验（应全部抛出 ValueError）：")
    bad_inputs = [
        ("精筛给 7 分（非锚点）", dict(gs="G", purple=40, fund="double_in", board=7)),
        ("gs 给 'g'", dict(gs="g", purple=40, fund="double_in")),
        ("fund 给 'net_in'", dict(gs="G", purple=40, fund="net_in")),
        ("emotion 给 '牛市'", dict(gs="G", purple=40, fund="double_in", emotion_phase="牛市")),
        ("surge_5d 传布尔", dict(gs="G", purple=40, fund="double_in", surge_5d=True)),
        ("surge_5d 超范围", dict(gs="G", purple=40, fund="double_in", surge_5d=1e6)),
        ("dark 给 '净买'", dict(gs="G", purple=40, fund="double_in", dark="净买")),
        ("bias_20 超范围", dict(gs="G", purple=40, fund="double_in", bias_20=-500)),
    ]
    for label, kwargs in bad_inputs:
        try:
            score(**kwargs)
            print(f"  {label:22s} 未拦截 → FAIL")
            ok = False
        except ValueError as exc:
            print(f"  {label:22s} 已拦截 PASS（{str(exc)[:44]}…）")

    # 结构性事实：S 信号的分数天花板。若它本就够不到 B 档，R2 只起「留痕+权重变更后的保险」作用，
    # 不代表它此刻在数值上改变了档位。这个数必须随权重变化重算，不能当永久结论。
    s_ceiling = GS_POINTS["S"] + max(purple_points(p) for p in (0, 1, 30, 68)) \
        + max(FUND_POINTS.values()) + REFINE_MAX
    print(f"\nS 信号分数天花板 = {GS_POINTS['S']} (GS) + 15 (紫柱满分) + 20 (资金满分) + {REFINE_MAX} (精筛满分)"
          f" = {s_ceiling} 分，B 档门槛 {B_THRESHOLD} 分。")
    if s_ceiling < B_THRESHOLD:
        print(f"  → 当前权重下 S 不可能靠总分进 B，R2「S 强制 C」在数值上是冗余的，"
              f"实际作用是记录更强理由 + 权重改动后的保险。")
    else:
        print(f"  → S 靠总分可达 {s_ceiling} 分，R2 的强制降档是必要的，不能删。")

    print("\n" + ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print(__doc__)
