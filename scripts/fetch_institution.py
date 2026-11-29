# -*- coding: utf-8 -*-
"""
fetch_institution.py — 补齐「机构持股 / 北向」数据缺口（可复跑，不手抄）
==========================================================================
基准日 TRADE_DATE = 2026-11-27（与 pass3_block.py 一致）。

## 为什么要有这个脚本
报告 V1.5.1 里写「机构持股 / 北向未取 → 抱团项封顶 6 分，缺 4 分」。
rubric 第 136 行「主力抱团度 / 龙头潜力」的满分条件是：

    +10：①机构持股占比环比上升 **且** ②行业涨幅/市值居前 20%，
         **且** ③北向或机构专用席位近 5 日净买入

②已经在 score2.csv 的 leader=6 里体现（行业内总市值前 20%）。
①和③以前没取数，规则等于空转。本脚本把两项都取回来。

## 数据源与口径（重要，别混用）
A. **机构持股占比环比** → 东财 `RPT_F10_MAIN_ORGHOLD`（季度，全市场分页）
   字段自洽、可自行复算：
     TOTAL_SHARES_RATIO      机构持股占总股本比例(%)
     CHANGE_RATIO_CHANGE     占比较上期变化(百分点)
     IS_INCREASE             +1 增持 / -1 减持
     FREE_SHARES_CHANGE      持股数变化(股)
   **主口径判定**：CHANGE_RATIO_CHANGE > 0 且两期 TOTAL_SHARES_RATIO 相减同号。
   2026 Q3 报告期 2026-09-30、公告日 2026-11-17，早于基准日 11-27，无未来函数。

B. **北向持股** → 东财 `RPT_MUTUAL_HOLDSTOCKNORTH_STA` + NeoData `connect_holdings`
   ⚠️ **只有季度末快照，没有日频**。东财表甚至只保留最新一期：
   20260930 有 3953 条，20260630 / 20260331 / 20261127 / 20261126 全部
   「返回数据为空」。NeoData `connect_holdings` 有 3 期（0930/0630/0331），
   可做季度环比交叉验证（寒武纪 3.50% → 3.17%，−0.33pct，与东财一致），
   但同样是季度数，**不能冒充「近 5 日净买入」**。
   所以 **③ 的「北向近 5 日净买入」不可得，不拿季度数冒充日频**。
   北向只在 institution_data.csv 里留当期读数，不进打分。

C. **机构专用席位近 5 日净买入** → 东财 `RPT_DATA_BLOCKTRADE`，
   窗口 2026-11-21 ~ 2026-11-27（5 个交易日，含基准日），
   机构专用席位买额 − 卖额 > 0 记为 True。
   rubric 原文是「北向 **或** 机构专用席位」，走后一支是规则允许的路径，
   不是放宽口径；北向那支不可得会显式标出。

## 交叉验证（NeoData shareholder，字段裁剪后取数）
   - 陆股通 total_pct_float_chg = -0.33 与东财北向 3.17% - 3.50% = -0.33 吻合 ✅
   - 公募基金 total_pct_float_chg = +2.43 与东财整体机构 -1.83pct **方向相反** ⚠️
     原因是统计范围不同（东财含全部 1289 家机构，NeoData 按类型拆分且口径不同）。
     **不混用**：打分用东财可复算口径，NeoData 差异写进报告，不拿来改分。

## 输出
   institution_data.csv    60 只逐票读数 + 三条件 + 新 leader 判定
   institution_meta.json   取数元数据（接口、报告期、条数、不可得项、口径说明）

## 缺数据纪律
   任一字段取不到 → 该票标 missing，leader 保持原值（不猜、不回退、不拿上期顶）。
"""
import json
import os
import ssl
import time
import urllib.parse
import urllib.request

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

TRADE_DATE = "2026-11-27"
REPORT_CUR = "2026-09-30"    # 2026 Q3
REPORT_PREV = "2026-06-30"   # 2026 Q2
BLOCK_5D_START = "2026-11-21"  # 近 5 个交易日起（11-21/24/25/26/27）
BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get?"


def http_json(url, retry=2):
    for i in range(retry + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://data.eastmoney.com/"})
            return json.loads(urllib.request.urlopen(req, timeout=30, context=CTX).read())
        except Exception:
            if i == retry:
                raise
            time.sleep(0.6)


def em_all(report_name, flt, sort_col, page_size=500, max_pages=40,
           allow_empty=False):
    """东财 datacenter 全量分页。filter 用原始字符串（调用方自己拼好）。

    allow_empty=True 时，「返回数据为空」视为 0 条而不是异常——用于
    「探测某期/某日是否存在数据」这种本来就可能没有的场景，避免把
    「没有数据」和「接口挂了」混为一谈。
    """
    rows, page = [], 1
    while page <= max_pages:
        p = {"reportName": report_name, "columns": "ALL",
             "pageSize": str(page_size), "pageNumber": str(page),
             "sortColumns": sort_col, "sortTypes": "-1", "filter": flt}
        d = http_json(BASE + urllib.parse.urlencode(p))
        if not d.get("success"):
            if allow_empty and "返回数据为空" in str(d.get("message")):
                break
            raise RuntimeError(f"{report_name} 第 {page} 页失败：{d.get('message')}")
        res = d.get("result") or {}
        data = res.get("data") or []
        rows.extend(data)
        cnt = res.get("count") or 0
        if not data or len(rows) >= cnt:
            break
        page += 1
        time.sleep(0.12)
    return rows


def load_universe(codes_file=None):
    """读标的池。

    本脚本在技能目录里是**通用取数模块**，不该写死本批次的 score2.csv：
    --codes-file 显式指定优先；否则取当前工作目录下的 score2.csv；
    再找不到就直接报错（不猜、不回退内置名单）。
    CSV 至少要 code / leader 两列，name 可选。
    """
    path = codes_file or os.path.join(os.getcwd(), "score2.csv")
    if not os.path.exists(path):
        raise SystemExit(
            f"找不到标的池 {path}。请传 --codes-file 指向含 code/leader 列的 CSV "
            "（例如 --codes-file screen_20261127/score2.csv）")
    s2 = pd.read_csv(path, dtype={"code": str})
    cols = ["code", "leader"] + (["name"] if "name" in s2.columns else [])
    u = s2[cols].copy()
    if "name" not in u.columns:
        u["name"] = ""
    return u


def fetch_org_holdings():
    """机构持仓：Q3 + Q2 两期，全市场分页后按 60 只过滤。"""
    out = {}
    for tag, rd in (("cur", REPORT_CUR), ("prev", REPORT_PREV)):
        flt = f"(REPORT_DATE='{rd}')"
        rows = em_all("RPT_F10_MAIN_ORGHOLD", flt, "REPORT_DATE")
        print(f"机构持仓 {rd}：全市场 {len(rows)} 条")
        for r in rows:
            out.setdefault(r["SECURITY_CODE"], {})[tag] = r
    return out


def fetch_north():
    """北向持股：只有季度末快照。

    实测（2026-11-29）：东财 RPT_MUTUAL_HOLDSTOCKNORTH_STA **只保留最新一期**
    （20260930，全市场 3953 条），20260630 / 20260331 / 任何日频查询都返回
    「返回数据为空」。所以东财侧只能留当期读数，季度环比不可得。
    NeoData connect_holdings 有 3 期（20260930/0630/0331），可作交叉验证，
    但同样是季度快照，不能冒充「近 5 日净买入」。
    """
    out, diag = {}, {}
    for tag, rd in (("cur", REPORT_CUR), ("prev", REPORT_PREV)):
        flt = f"(TRADE_DATE='{rd}')"
        rows = em_all("RPT_MUTUAL_HOLDSTOCKNORTH_STA", flt, "TRADE_DATE",
                      allow_empty=True)
        print(f"北向持股 {rd}：全市场 {len(rows)} 条"
              + ("（该期无数据，东财表只保留最新一期）" if not rows else ""))
        diag[rd] = len(rows)
        for r in rows:
            out.setdefault(r["SECURITY_CODE"], {})[tag] = r
    # 日频探测：基准日当天全市场有没有数据
    try:
        d = http_json(BASE + urllib.parse.urlencode({
            "reportName": "RPT_MUTUAL_HOLDSTOCKNORTH_STA", "columns": "ALL",
            "pageSize": "5", "pageNumber": "1", "sortColumns": "TRADE_DATE",
            "sortTypes": "-1", "filter": f"(TRADE_DATE='{TRADE_DATE}')"}))
        res = d.get("result") or {}
        diag["daily_probe"] = {
            "date": TRADE_DATE, "success": d.get("success"),
            "message": d.get("message"), "count": res.get("count"),
            "note": "基准日全市场无记录 → 日频北向不可得（未用于打分）"}
    except Exception as e:
        diag["daily_probe"] = {"date": TRADE_DATE, "error": str(e)}
    return out, diag


def fetch_block_5d():
    """大宗交易近 5 个交易日（含基准日），用于「机构专用席位近 5 日净买入」。"""
    flt = urllib.parse.quote(
        f"(TRADE_DATE>='{BLOCK_5D_START}')(TRADE_DATE<='{TRADE_DATE}')")
    rows, page, cnt = [], 1, 0
    while True:
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
               "reportName=RPT_DATA_BLOCKTRADE&columns=ALL"
               "&sortColumns=TRADE_DATE&sortTypes=-1"
               f"&pageSize=500&pageNumber={page}&filter={flt}")
        d = http_json(url)
        if not d.get("success"):
            raise RuntimeError(f"大宗交易第 {page} 页失败：{d.get('message')}")
        res = d.get("result") or {}
        data = res.get("data") or []
        if not data:
            break
        rows.extend(data)
        cnt = res.get("count") or 0
        if len(rows) >= cnt:
            break
        page += 1
        time.sleep(0.12)
    print(f"大宗交易 {BLOCK_5D_START}~{TRADE_DATE}：全市场 {len(rows)} 条（声明 {cnt}）")
    return rows, cnt


def decide(leader_old, org, block_recs, north):
    """按 rubric 第 136 行三档判定 leader（0/6/10）。

    返回 (new_leader, dict-of-evidence)。任一必需读数缺失 → 保持原值 + missing 标记。
    """
    ev = {"cond_a": None, "cond_b": bool(leader_old >= 6), "cond_c": None,
          "org_ratio_cur": None, "org_ratio_prev": None, "org_chg_pp": None,
          "org_is_increase": None, "north_ratio_chg_pp": None,
          "inst_net_buy_5d_wan": None, "block_cnt_5d": len(block_recs),
          "missing": [], "note": ""}

    # ① 机构持股占比环比上升（季度口径，可复算）
    cur, prev = (org or {}).get("cur"), (org or {}).get("prev")
    if cur and prev:
        rc, rp = cur.get("TOTAL_SHARES_RATIO"), prev.get("TOTAL_SHARES_RATIO")
        chg_field = cur.get("CHANGE_RATIO_CHANGE")
        if rc is not None and rp is not None and chg_field is not None:
            d_calc = float(rc) - float(rp)
            d_field = float(chg_field)
            # 字段与自算必须同号，否则说明口径漂移，判为不可得
            if (d_calc > 0) == (d_field > 0) and abs(d_calc - d_field) < 0.05:
                ev["org_ratio_cur"] = round(float(rc), 4)
                ev["org_ratio_prev"] = round(float(rp), 4)
                ev["org_chg_pp"] = round(d_calc, 4)
                ev["org_is_increase"] = int(cur.get("IS_INCREASE") or 0)
                ev["cond_a"] = bool(d_calc > 0)
            else:
                ev["missing"].append("org_chg_inconsistent")
        else:
            ev["missing"].append("org_ratio_missing")
    else:
        ev["missing"].append("org_period_missing")

    # ② 行业市值前 20%：直接沿用 score2 的 leader=6 判定（本脚本不重算行业排名）
    # ③ 机构专用席位近 5 日净买入（北向日频不可得，走 rubric 的「或」另一支）
    if block_recs:
        buy = sum(r.get("DEAL_AMT") or 0 for r in block_recs
                  if "机构专用" in (r.get("BUYER_NAME") or ""))
        sell = sum(r.get("DEAL_AMT") or 0 for r in block_recs
                   if "机构专用" in (r.get("SELLER_NAME") or ""))
        ev["inst_net_buy_5d_wan"] = round((buy - sell) / 1e4, 1)
        ev["cond_c"] = bool(buy - sell > 0)
    else:
        # 5 日内无大宗成交 ≠ 数据缺失，是「没有发生」，条件为假
        ev["inst_net_buy_5d_wan"] = 0.0
        ev["cond_c"] = False

    # 北向季度读数（只留档，不参与 5 日条件）
    nc, np_ = (north or {}).get("cur"), (north or {}).get("prev")
    if nc and np_ and nc.get("HOLD_SHARES_RATIO") is not None and np_.get("HOLD_SHARES_RATIO") is not None:
        ev["north_ratio_chg_pp"] = round(
            float(nc["HOLD_SHARES_RATIO"]) - float(np_["HOLD_SHARES_RATIO"]), 4)

    if ev["cond_a"] is None:
        ev["note"] = "机构持仓环比不可得 → leader 保持原值（不猜）"
        return int(leader_old), ev

    a, b, c = ev["cond_a"], ev["cond_b"], ev["cond_c"]
    if a and b and c:
        ev["note"] = "①机构环比上升 + ②行业居前 + ③机构专用5日净买 → 满分 10"
        return 10, ev
    if a or b:
        ev["note"] = ("①或②成立（%s）→ 中间档 6" %
                      ("、".join(x for x, ok in (("①", a), ("②", b)) if ok)))
        return 6, ev
    ev["note"] = "①②均不成立 → 0"
    return 0, ev


def selftest():
    """离线自检：只测 decide() 的三档判定与缺数据分支，不联网。"""
    org_up = {"cur": {"TOTAL_SHARES_RATIO": 42.0, "CHANGE_RATIO_CHANGE": 2.0,
                      "IS_INCREASE": 1},
              "prev": {"TOTAL_SHARES_RATIO": 40.0}}
    org_dn = {"cur": {"TOTAL_SHARES_RATIO": 40.0, "CHANGE_RATIO_CHANGE": -2.0,
                      "IS_INCREASE": -1},
              "prev": {"TOTAL_SHARES_RATIO": 42.0}}
    org_bad = {"cur": {"TOTAL_SHARES_RATIO": 42.0, "CHANGE_RATIO_CHANGE": -2.0},
               "prev": {"TOTAL_SHARES_RATIO": 40.0}}   # 字段与自算反号
    buy = [{"DEAL_AMT": 1e8, "BUYER_NAME": "机构专用", "SELLER_NAME": "某营业部"}]

    cases = [
        ("①且②且③全中 → 10", 6, org_up, buy, 10, []),
        ("①成立②不成立 → 6", 0, org_up, [], 6, []),
        ("②成立①不成立 → 6", 6, org_dn, [], 6, []),
        ("①②都不成立 → 0", 0, org_dn, [], 0, []),
        ("机构读数缺失 → 保持原值", 6, {}, buy, 6, ["org_period_missing"]),
        ("字段与自算反号 → 判不可得", 6, org_bad, buy, 6, ["org_chg_inconsistent"]),
        ("5日无大宗 → ③为假而非缺失", 0, org_dn, [], 0, []),
    ]
    ok = 0
    for name, old, org, blk, expect, expect_miss in cases:
        got, ev = decide(old, org, blk, {})
        good = (got == expect and all(m in ev["missing"] for m in expect_miss))
        print(f"  {name:26s} {'PASS' if good else 'FAIL'}"
              f"  leader={got} missing={ev['missing']}")
        ok += int(good)
    print(f"\n{ok}/{len(cases)} 通过")
    return ok == len(cases)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="机构持股 / 北向 / 大宗5日 取数与抱团档位判定")
    ap.add_argument("--codes-file", default=None,
                    help="标的池 CSV（含 code/leader 列，name 可选）；默认当前目录 score2.csv")
    ap.add_argument("--out", default=None,
                    help="输出目录，默认当前工作目录")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    a = ap.parse_args(argv)
    if a.selftest:
        raise SystemExit(0 if selftest() else 1)
    outdir = os.path.abspath(a.out or os.getcwd())
    os.makedirs(outdir, exist_ok=True)

    uni = load_universe(a.codes_file)
    codes = set(uni["code"])
    print(f"标的池 {len(codes)} 只，基准日 {TRADE_DATE}")
    print(f"输出目录 {outdir}\n")

    org = fetch_org_holdings()
    north, north_diag = fetch_north()
    blocks, block_cnt = fetch_block_5d()
    mine = {}
    for r in blocks:
        c = r.get("SECURITY_CODE")
        if c in codes:
            mine.setdefault(c, []).append(r)

    rows = []
    for _, u in uni.iterrows():
        code = u["code"]
        new_leader, ev = decide(int(u["leader"]), org.get(code), mine.get(code, []), north.get(code))
        rows.append({"code": code, "name": u["name"],
                     "leader_old": int(u["leader"]), "leader_new": new_leader,
                     "leader_delta": new_leader - int(u["leader"]), **ev})

    out = pd.DataFrame(rows)
    # missing 是 list，落 CSV 前转字符串
    out["missing"] = out["missing"].apply(lambda x: "|".join(x) if x else "")
    path = os.path.join(outdir, "institution_data.csv")
    out.to_csv(path, index=False, encoding="utf-8-sig")

    meta = {
        "trade_date": TRADE_DATE,
        "report_cur": REPORT_CUR, "report_prev": REPORT_PREV,
        "notice_date_q3": "2026-11-17（早于基准日，无未来函数）",
        "block_5d_window": [BLOCK_5D_START, TRADE_DATE],
        "block_all_rows": len(blocks), "block_declared_count": block_cnt,
        "north_quarterly": north_diag,
        "sources": {
            "org_ratio": "东财 RPT_F10_MAIN_ORGHOLD（季度，主口径，TOTAL_SHARES_RATIO 两期相减可复算）",
            "north_quarter": "东财 RPT_MUTUAL_HOLDSTOCKNORTH_STA（仅最新一期 20260930 快照，只留档不打分）",
            "north_quarter_prev": "20260630 期东财返回数据为空 → 东财侧季度环比不可得；NeoData connect_holdings 另存 3 期作交叉验证",
            "north_daily": "不可得：基准日全市场返回数据为空；NiuCap 亦记「北向已停止实时披露」",
            "inst_seat_5d": "东财 RPT_DATA_BLOCKTRADE 近 5 交易日，BUYER/SELLER_NAME 含机构专用",
            "cross_check": "NeoData shareholder：陆股通 -0.33 与东财吻合；公募基金 +2.43 与东财整体 -1.83pct 方向相反（口径不同，不混用）",
        },
        "rules": "rubric 第136行：+10 需 ①机构持股占比环比上升 且 ②行业市值前20% 且 ③北向或机构专用席位近5日净买入；+6 为 ①或②；0 为均无",
        "leader_counts": out["leader_new"].value_counts().to_dict(),
        "leader_delta_counts": out["leader_delta"].value_counts().to_dict(),
        "missing_count": int((out["missing"] != "").sum()),
    }
    with open(os.path.join(outdir, "institution_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print("\n---- 判定汇总 ----")
    print("leader 旧分布：", out["leader_old"].value_counts().to_dict())
    print("leader 新分布：", meta["leader_counts"])
    print("变动分布：", meta["leader_delta_counts"])
    print("缺读数：", meta["missing_count"], "只")
    print("\n升到 10 分的：")
    up = out[out["leader_new"] == 10]
    print(up[["code", "name", "leader_old", "org_chg_pp", "inst_net_buy_5d_wan", "note"]]
          .to_string(index=False) if len(up) else "  （无）")
    print("\nleader=0 → 6 的（①成立但②不成立，按 rubric「①或②」应给 6）：")
    mid = out[(out["leader_old"] == 0) & (out["leader_new"] == 6)]
    print(mid[["code", "name", "org_chg_pp", "note"]].to_string(index=False)
          if len(mid) else "  （无）")
    print("\n北向日频探测：", json.dumps(north_diag.get("daily_probe"), ensure_ascii=False))
    print("\n寒武纪明细：")
    cw = out[out["name"] == "寒武纪"]
    print(cw[["code", "name", "leader_old", "leader_new", "org_ratio_cur", "org_ratio_prev",
              "org_chg_pp", "org_is_increase", "inst_net_buy_5d_wan", "block_cnt_5d",
              "north_ratio_chg_pp", "cond_a", "cond_b", "cond_c", "missing", "note"]]
          .to_string(index=False))
    print("\n已写：", path)


if __name__ == "__main__":
    main()

# 通用用法（技能目录版）：
#   python scripts/fetch_institution.py --codes-file screen_20261127/score2.csv --out ./out
# 本批次固定参数版见工作目录 screen_20261127/fetch_institution.py（同源，默认读同目录 score2.csv）。
