# -*- coding: utf-8 -*-
"""
_market_phase.py — 情绪周期阶段判定器（ge2 / fb / h / promo / seal → 六阶段之一）
=================================================================================
存在意义：`score.py` 只**接收** emotion_phase，从来没有**判定**它。
上一版报告里那句「今天还是情绪高潮日」是拿「1442 只涨停」目测出来的，
而 scoring-rubric 第七节明写「不能拿涨停数直接代判」——接收端有了、判定端是空的，
这条链路等于断的。本文件补上判定端。

判定依据逐字取自 scoring-rubric 第七节 1.（源头 shy3130/tick-stock-panel，
经 NiuCap `server/market_phase.py` 中转；阈值是该仓库 2020-08~2026-08 的标定值）：

变量（每日一个值）
    h      连板高度   = 当日最高连续涨停天数
    fb     首板数     = 当日首次涨停家数
    ge2    二板及以上家数
    promo  晋级率     = 今日连板数 ÷ 昨日涨停数
    seal   封板率     = 涨停数 ÷（涨停数 + 炸板数）

判定顺序（**命中即止，不许调换**）
    高潮 → 主升 → 冰点 → 退潮 → 启动 → 修复

冰点必须排在退潮之前：长期死寂（连板矮、家数少）和「从高位掉下来」在数值上可能同时成立，
但两者的仓位含义完全相反——冰点是没人玩，退潮是刚崩完。按退潮处理会给出「等反弹」，
按冰点处理是「只留一只试」。顺序写死，靠用例锁定。

接口
    judge(ge2=..., fb=..., h=..., promo=..., seal=..., prev_ge2=..., prev_h=...)
        → dict(phase, rule, missing, checks, ...)
    缺任何一项读数 → phase="" 并列出 missing（**不猜、不用默认值**）
    数值超范围     → 抛 ValueError（不夹取、不四舍五入）

    D:/Python3.11/python.exe _market_phase.py --selftest
    D:/Python3.11/python.exe _market_phase.py --readings '{"ge2":..,...}'   # 打 JSON
"""
from __future__ import annotations

import json
import sys

# 五项当日读数 + 两项前值。前值不是可选的：退潮第一条与启动两条都要跟前值比，
# 没有前值就无法判定「从高位掉下来」还是「往上起」，这时候返回阶段名就是编。
REQUIRED_FIELDS = ("ge2", "fb", "h", "promo", "seal", "prev_ge2", "prev_h")
INT_FIELDS = ("ge2", "fb", "h", "prev_ge2", "prev_h")
RATE_FIELDS = ("promo", "seal")

# 阈值（rubric 第七节 1. 表，逐字）
CLIMAX_GE2 = 50
CLIMAX_FB = 220
RALLY_H, RALLY_GE2, RALLY_PROMO = 7, 15, 0.23
RALLY_PROMO2, RALLY_GE2_2, RALLY_H2 = 0.30, 12, 5
ICE_H, ICE_GE2, ICE_FB = 4, 6, 24
EBB_PREV_GE2, EBB_PREV_H, EBB_PROMO = 12, 6, 0.15
EBB_PROMO2, EBB_SEAL2 = 0.13, 0.57
IGNITE_GE2_DELTA, IGNITE_GE2, IGNITE_PROMO = 3, 8, 0.20
IGNITE_H_DELTA, IGNITE_H, IGNITE_PROMO2 = 1, 5, 0.19

PHASES = ("冰点", "启动", "主升", "高潮", "退潮", "修复")
# 阶段 → score.py 里的规则名（单票层）与池上限，仅供调用方对照，本文件不重复实现
PHASE_TO_ENV_RULE = {"冰点": "E2", "启动": None, "主升": None,
                     "高潮": "E3", "退潮": "E1", "修复": None}


def _check_int(name, v):
    if v is None:
        return
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} 必须是数值，收到 {v!r}")
    if float(v) != int(v):
        raise ValueError(f"{name} 必须是整数（家数/天数），收到 {v!r}")
    if v < 0:
        raise ValueError(f"{name} 不能为负，收到 {v!r}")
    if v > 20000:
        raise ValueError(f"{name} = {v} 超出合理范围（A 股家数上限量级），请核对单位")


def _check_rate(name, v):
    if v is None:
        return
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} 必须是数值（比率，0.23 = 23%），收到 {v!r}")
    if not (0.0 <= float(v) <= 1.0):
        raise ValueError(f"{name} = {v} 超出 [0, 1]（比率，不是百分数），请核对单位")


def judge(ge2=None, fb=None, h=None, promo=None, seal=None,
          prev_ge2=None, prev_h=None, prev_phase=None, require_confirm=False):
    """判一个交易日的情绪阶段。

    参数
        ge2/fb/h   当日家数/天数（整数）
        promo/seal 当日比率（0~1）
        prev_ge2/prev_h  前一日同项读数（退潮、启动要用）
        prev_phase 前一日判出的阶段（给了才做「连续 2 日确认」）
        require_confirm  True 时，阶段切换需连续 2 日确认（rubric 的工程细节）；
                        未给 prev_phase 却要求确认 → 抛错，而不是假装确认过

    返回
        {"phase": 阶段名或 "", "rule": 规则名或 None, "missing": [...],
         "checks": [{"name","expr","actual","pass"}...], "confirmed": bool,
         "pending_switch": bool, "note": str, "env_rule": score 用的规则名}
    """
    vals = dict(ge2=ge2, fb=fb, h=h, promo=promo, seal=seal,
                prev_ge2=prev_ge2, prev_h=prev_h)

    # ---------------- 1. 缺项：返回空阶段，绝不用默认值糊 ----------------
    missing = [k for k in REQUIRED_FIELDS if vals.get(k) is None]
    if missing:
        return {"phase": "", "rule": None, "missing": missing, "checks": [],
                "confirmed": False, "pending_switch": False, "env_rule": None,
                "note": f"缺 {len(missing)} 项读数：{'、'.join(missing)}；无法判定，返回空阶段（不猜）"}

    # ---------------- 2. 范围校验：超范围报错，不夹取 ----------------
    for k in INT_FIELDS:
        _check_int(k, vals[k])
    for k in RATE_FIELDS:
        _check_rate(k, vals[k])

    if prev_phase is not None and prev_phase not in PHASES:
        raise ValueError(f"prev_phase 只接受 {list(PHASES)} 或 None，收到 {prev_phase!r}")
    if require_confirm and prev_phase is None:
        raise ValueError("require_confirm=True 但没给 prev_phase：无法确认「连续 2 日」，不许假装确认过")

    ge2, fb, h = int(ge2), int(fb), int(h)
    promo, seal = float(promo), float(seal)
    prev_ge2, prev_h = int(prev_ge2), int(prev_h)

    checks = []

    def rec(name, expr, actual, hit):
        checks.append({"name": name, "expr": expr, "actual": actual, "pass": bool(hit)})
        return hit

    # ---------------- 3. 按固定顺序命中即止 ----------------
    phase = rule = None

    # ① 高潮
    if phase is None:
        if rec("高潮·二板家数", f"ge2 ≥ {CLIMAX_GE2}", ge2, ge2 >= CLIMAX_GE2):
            phase, rule = "高潮", "CLIMAX_GE2"
        elif rec("高潮·首板数", f"fb ≥ {CLIMAX_FB}", fb, fb >= CLIMAX_FB):
            phase, rule = "高潮", "CLIMAX_FIRST_BOARD"

    # ② 主升
    if phase is None:
        if rec("主升·连板高度组合",
               f"h≥{RALLY_H} 且 ge2≥{RALLY_GE2} 且 promo≥{RALLY_PROMO}",
               f"h={h}, ge2={ge2}, promo={promo:.2f}",
               h >= RALLY_H and ge2 >= RALLY_GE2 and promo >= RALLY_PROMO):
            phase, rule = "主升", "RALLY_STRONG"
        elif rec("主升·晋级率组合",
                 f"promo≥{RALLY_PROMO2} 且 ge2≥{RALLY_GE2_2} 且 h≥{RALLY_H2}",
                 f"promo={promo:.2f}, ge2={ge2}, h={h}",
                 promo >= RALLY_PROMO2 and ge2 >= RALLY_GE2_2 and h >= RALLY_H2):
            phase, rule = "主升", "RALLY_PROMO"

    # ③ 冰点（必须早于退潮）
    if phase is None:
        if rec("冰点·全面死寂",
               f"h≤{ICE_H} 且 ge2≤{ICE_GE2} 且 fb≤{ICE_FB}",
               f"h={h}, ge2={ge2}, fb={fb}",
               h <= ICE_H and ge2 <= ICE_GE2 and fb <= ICE_FB):
            phase, rule = "冰点", "ICE_QUIET"

    # ④ 退潮
    if phase is None:
        high_prev = prev_ge2 >= EBB_PREV_GE2 or prev_h >= EBB_PREV_H
        if rec("退潮·高位回落",
               f"(前值 ge2≥{EBB_PREV_GE2} 或 前值 h≥{EBB_PREV_H}) 且 promo≤{EBB_PROMO} 且 ge2<前值",
               f"prev_ge2={prev_ge2}, prev_h={prev_h}, promo={promo:.2f}, ge2={ge2}",
               high_prev and promo <= EBB_PROMO and ge2 < prev_ge2):
            phase, rule = "退潮", "EBB_HIGH_FADE"
        elif rec("退潮·弱化组合",
                 f"promo≤{EBB_PROMO2} 且 seal≤{EBB_SEAL2}",
                 f"promo={promo:.2f}, seal={seal:.2f}",
                 promo <= EBB_PROMO2 and seal <= EBB_SEAL2):
            phase, rule = "退潮", "EBB_WEAK"

    # ⑤ 启动
    if phase is None:
        if rec("启动·二板抬升",
               f"ge2−前值≥{IGNITE_GE2_DELTA} 且 ge2≥{IGNITE_GE2} 且 promo≥{IGNITE_PROMO}",
               f"Δge2={ge2 - prev_ge2}, ge2={ge2}, promo={promo:.2f}",
               ge2 - prev_ge2 >= IGNITE_GE2_DELTA and ge2 >= IGNITE_GE2 and promo >= IGNITE_PROMO):
            phase, rule = "启动", "IGNITE_GE2"
        elif rec("启动·高度抬升",
                 f"h−前值≥{IGNITE_H_DELTA} 且 h≥{IGNITE_H} 且 promo≥{IGNITE_PROMO2}",
                 f"Δh={h - prev_h}, h={h}, promo={promo:.2f}",
                 h - prev_h >= IGNITE_H_DELTA and h >= IGNITE_H and promo >= IGNITE_PROMO2):
            phase, rule = "启动", "IGNITE_HEIGHT"

    # ⑥ 修复（以上都不满足）
    if phase is None:
        phase, rule = "修复", "FIX_NONE"
        checks.append({"name": "修复·兜底", "expr": "以上六条均不成立",
                       "actual": "—", "pass": True})

    # ---------------- 4. 连续 2 日确认（给了前一日阶段才做） ----------------
    effective, confirmed, pending = phase, False, False
    note = f"命中 {rule}"
    if prev_phase is None:
        note += "；未给前一日阶段，跳过「连续 2 日确认」"
        if require_confirm:
            raise ValueError("require_confirm=True 但没给 prev_phase")
    else:
        if phase == prev_phase:
            effective, confirmed = phase, True
            note += f"；与昨日（{prev_phase}）一致，确认切换/延续"
        else:
            effective, pending = prev_phase, True
            note += (f"；候选 {phase} 与昨日 {prev_phase} 不同，按「连续 2 日确认」"
                     f"本日不切换，实际取昨日阶段 {prev_phase}")

    return {"phase": effective, "rule": rule, "candidate": phase, "missing": [],
            "checks": checks, "confirmed": confirmed, "pending_switch": pending,
            "env_rule": PHASE_TO_ENV_RULE.get(effective), "note": note,
            "readings": {"ge2": ge2, "fb": fb, "h": h, "promo": promo, "seal": seal,
                         "prev_ge2": prev_ge2, "prev_h": prev_h}}


def ema(values, alpha=1.0 / 3.0):
    """EMA(alpha=1/3) 平滑（rubric 第七节工程细节：所有变量先平滑再判，否则阶段会抖）。"""
    out, prev = [], None
    for v in values:
        prev = float(v) if prev is None else alpha * float(v) + (1 - alpha) * prev
        out.append(prev)
    return out


def judge_series(history, alpha=1.0 / 3.0, smooth=True):
    """对一串日读数（按时间正序）逐日判定，自动做 EMA 平滑 + 连续 2 日确认。

    history: [{"ge2","fb","h","promo","seal"}...]，第 i 天的前值取第 i-1 天的读数。
    返回 [judge() 的 dict ...]，长度与输入一致；第一天没有前值 → phase="" 并标 missing。
    """
    keys = ("ge2", "fb", "h", "promo", "seal")
    cols = {k: [d.get(k) for d in history] for k in keys}
    if smooth:
        for k in keys:
            if all(v is not None for v in cols[k]):
                cols[k] = ema(cols[k], alpha)
    out, prev_phase = [], None
    for i in range(len(history)):
        cur = {k: cols[k][i] for k in keys}
        if i == 0:
            r = judge(**cur, prev_ge2=None, prev_h=None, prev_phase=None)
        else:
            prev = {k: cols[k][i - 1] for k in keys}
            r = judge(**cur, prev_ge2=prev["ge2"], prev_h=prev["h"],
                      prev_phase=prev_phase)
        prev_phase = r["phase"] or None
        out.append(r)
    return out


def format_result(r) -> str:
    if not r["phase"]:
        return f"阶段=空（{r['note']}）"
    s = f"阶段={r['phase']}（{r['rule']}，score 用 {r['env_rule'] or '不降档'}）｜{r['note']}"
    if r.get("pending_switch"):
        s += f"｜候选 {r['candidate']} 待次日确认"
    return s


# ------------------------------------------------------------------ 自检 --
# 六阶段各一条 + 「冰点与退潮同时成立必须判冰点」+ 「少传一项必须返回空并指出缺项」
# + 数值超范围必须报错 + 连续 2 日确认。
CASES = [
    # 高潮：ge2 直接过 50
    dict(name="高潮·二板≥50", kw=dict(ge2=62, fb=180, h=8, promo=0.31, seal=0.72,
                                    prev_ge2=40, prev_h=7),
         phase="高潮", rule="CLIMAX_GE2"),
    # 高潮：首板数过 220（ge2 没过）
    dict(name="高潮·首板≥220", kw=dict(ge2=38, fb=245, h=5, promo=0.22, seal=0.66,
                                    prev_ge2=30, prev_h=5),
         phase="高潮", rule="CLIMAX_FIRST_BOARD"),
    # 主升：高度组合
    dict(name="主升·高度组合", kw=dict(ge2=18, fb=90, h=7, promo=0.25, seal=0.70,
                                   prev_ge2=15, prev_h=6),
         phase="主升", rule="RALLY_STRONG"),
    # 主升：晋级率组合
    dict(name="主升·晋级率组合", kw=dict(ge2=13, fb=80, h=5, promo=0.32, seal=0.68,
                                    prev_ge2=11, prev_h=4),
         phase="主升", rule="RALLY_PROMO"),
    # 冰点：全面死寂
    dict(name="冰点·死寂", kw=dict(ge2=5, fb=20, h=3, promo=0.12, seal=0.55,
                                prev_ge2=6, prev_h=4),
         phase="冰点", rule="ICE_QUIET"),
    # 退潮：从高位掉下来
    dict(name="退潮·高位回落", kw=dict(ge2=9, fb=60, h=5, promo=0.14, seal=0.63,
                                   prev_ge2=20, prev_h=6),
         phase="退潮", rule="EBB_HIGH_FADE"),
    # 退潮：弱化组合（前值不高，走第二条）
    dict(name="退潮·弱化组合", kw=dict(ge2=11, fb=70, h=5, promo=0.12, seal=0.52,
                                   prev_ge2=10, prev_h=4),
         phase="退潮", rule="EBB_WEAK"),
    # 启动：二板抬升
    dict(name="启动·二板抬升", kw=dict(ge2=12, fb=70, h=4, promo=0.22, seal=0.68,
                                    prev_ge2=8, prev_h=3),
         phase="启动", rule="IGNITE_GE2"),
    # 启动：高度抬升
    dict(name="启动·高度抬升", kw=dict(ge2=7, fb=60, h=5, promo=0.20, seal=0.70,
                                    prev_ge2=6, prev_h=3),
         phase="启动", rule="IGNITE_HEIGHT"),
    # 修复：都不满足
    dict(name="修复·兜底", kw=dict(ge2=9, fb=60, h=5, promo=0.18, seal=0.64,
                                prev_ge2=8, prev_h=5),
         phase="修复", rule="FIX_NONE"),
    # ★ 冰点与退潮同时成立：h=3/ge2=5/fb=20 满足冰点；promo=0.10、ge2(5)<前值(15)、
    #   前值 ge2=15≥12 满足退潮。顺序必须是冰点赢——两个都成立时优先「没人玩」。
    dict(name="★冰点优先于退潮", kw=dict(ge2=5, fb=20, h=3, promo=0.10, seal=0.50,
                                     prev_ge2=15, prev_h=7),
         phase="冰点", rule="ICE_QUIET"),
]


def _selftest() -> int:
    ok = True
    print(f"{'用例':22s} {'阶段':6s} {'规则':20s} {'环境规则':8s} 判定")
    print("-" * 92)
    for c in CASES:
        r = judge(**c["kw"])
        good = r["phase"] == c["phase"] and r["rule"] == c["rule"]
        ok = ok and good
        exp = "%s/%s" % (c["phase"], c["rule"])
        tail = "" if good else "｜期望 " + exp
        print(f"{c['name']:22s} {r['phase'] or '空':6s} {(r['rule'] or '-'):20s} "
              f"{str(r['env_rule'] or '-'):8s} {'PASS' if good else 'FAIL'}{tail}")

    # ★ 缺项：少传一个读数必须返回空阶段并指出缺哪项，不许猜
    print("-" * 92)
    print("缺项用例（必须返回空阶段 + 列出缺失字段）：")
    full = dict(ge2=62, fb=180, h=8, promo=0.31, seal=0.72, prev_ge2=40, prev_h=7)
    for drop in REQUIRED_FIELDS:
        kw = {k: v for k, v in full.items() if k != drop}
        r = judge(**kw)
        good = (r["phase"] == "" and drop in r["missing"])
        ok = ok and good
        print(f"  少传 {drop:9s} → phase={r['phase'] or '空':4s} "
              f"missing={r['missing']} {'PASS' if good else 'FAIL'}")
    # 全缺
    r = judge()
    good = r["phase"] == "" and len(r["missing"]) == len(REQUIRED_FIELDS)
    ok = ok and good
    print(f"  全缺       → phase={r['phase'] or '空':4s} missing {len(r['missing'])} 项 "
          f"{'PASS' if good else 'FAIL'}")

    # ★ 超范围必须报错
    print("-" * 92)
    print("超范围用例（必须抛 ValueError）：")
    bad = [("promo 传 23（百分数当比率）", dict(**{**full, "promo": 23})),
           ("seal 传 -0.1", dict(**{**full, "seal": -0.1})),
           ("h 传 3.5", dict(**{**full, "h": 3.5})),
           ("ge2 传布尔", dict(**{**full, "ge2": True})),
           ("prev_phase 传 '牛市'", dict(**{**full, "prev_phase": "牛市"})),
           ("要求确认却没给 prev_phase", dict(**full, require_confirm=True))]
    for label, kw in bad:
        try:
            judge(**kw)
            print(f"  {label:26s} 未拦截 FAIL")
            ok = False
        except ValueError as exc:
            print(f"  {label:26s} 已拦截 PASS（{str(exc)[:52]}…）")

    # ★ 连续 2 日确认：候选与昨日不同 → 不切换
    print("-" * 92)
    r = judge(**{k: v for k, v in full.items()}, prev_phase="主升")
    good = r["candidate"] == "高潮" and r["phase"] == "主升" and r["pending_switch"]
    ok = ok and good
    print(f"连续 2 日确认：候选={r['candidate']} 昨日=主升 → 实际取 {r['phase']}"
          f"（待确认={r['pending_switch']}）{'PASS' if good else 'FAIL'}")

    print("\n" + ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    if "--readings" in sys.argv:
        i = sys.argv.index("--readings")
        payload = json.loads(sys.argv[i + 1])
        print(json.dumps(judge(**payload), ensure_ascii=False, indent=2))
        raise SystemExit(0)
    print(__doc__)
