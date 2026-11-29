# -*- coding: utf-8 -*-
"""
pipeline.py — 决策先锋全链路：取数 → 硬过滤 → 指标复刻 → 资金判档 → 情绪阶段 → 打分分级
=====================================================================================
它在两端都能跑：WorkBuddy 技能目录，或豆包/本地任意目录。之所以能两端跑，
是因为本文件不含任何绝对路径：同级脚本按 __file__ 找，外部因子脚本按
环境变量 QLY_FACTOR_SCRIPTS 找，找不到再往上一级目录的兄弟目录找。

用法（最小）：
    python pipeline.py --out .\\out_YYYYMMDD
用法（带情绪阶段与阈值）：
    python pipeline.py --out .\\out --market weak --phase-file readings.json
用法（限流调试，只跑前 N 只）：
    python pipeline.py --out .\\out --limit 30

输出（都在 --out 目录下）：
    stage2.csv   逐票取数与指标（GS/紫柱/资金/市值/量能）
    score2.csv   逐票打分与 A/B/C 分级
    run.log      本次运行的取数源、剔除明细、分布统计

口径声明：GS 与紫柱是民间复刻（非官方内核），资金为代理口径（明盘=主力净额，
暗盘=大宗交易净额，取不到即标 unavailable）。所有输出必须带此声明。
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.request
import warnings

import pandas as pd

warnings.filterwarnings("ignore")

HERE = os.path.dirname(os.path.abspath(__file__))
DISCLAIMER = ("数据口径：GS/紫柱为民间复刻（非同花顺官方内核），资金为代理口径"
              "（明盘=主力净额，暗盘=大宗交易净额）；本输出为量化参考，不构成投资建议。")

# ---------------------------------------------------------------------------
# 找兄弟技能（factor-loader）的 scripts 目录：环境变量 > 同级目录 > 上级兄弟目录
# ---------------------------------------------------------------------------
def _locate_factor_scripts() -> str:
    cand = []
    env = os.environ.get("QLY_FACTOR_SCRIPTS")
    if env:
        cand.append(env)
    cand.append(os.path.join(HERE))                      # 万一被合并进同一目录
    cand.append(os.path.join(HERE, "..", "..", "qianliyan-factor-loader", "scripts"))
    cand.append(os.path.join(HERE, "..", "..", "..", "qianliyan-factor-loader", "scripts"))
    for c in cand:
        p = os.path.abspath(c)
        if os.path.exists(os.path.join(p, "decision_indicators.py")):
            return p
    raise SystemExit("找不到 decision_indicators.py：请设置环境变量 QLY_FACTOR_SCRIPTS 指向 "
                     "qianliyan-factor-loader\\scripts 的绝对路径")


FACTOR = _locate_factor_scripts()
sys.path.insert(0, FACTOR)
import decision_indicators as di  # noqa: E402

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE
_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

EM_CLIST = ("https://push2.eastmoney.com/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1"
            "&fltt=2&invt=2&fid=f62&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
            "&fields=f12,f14,f2,f3,f8,f10,f6,f20,f9,f23,f62,f184,f66,f72")

# 硬过滤阈值（与 screen.py 一致，可直接用命令行改）
MIN_AMOUNT = 3.0   # 亿元
MIN_MV = 50.0      # 亿元
MAX_PAGES = 70


def _get_json(url, timeout=25):
    req = urllib.request.Request(url, headers=_UA)
    return json.loads(urllib.request.urlopen(req, timeout=timeout, context=_SSL).read())


def suffix(code: str) -> str:
    return ".SH" if code.startswith(("60", "68", "9")) else ".SZ"


def limit_up_thr(code: str) -> float:
    return 19.5 if code.startswith(("30", "68")) else 9.5


# ---------------------------------------------------------------------------
# 1. 取数：东财 clist 全市场快照（分页，含主力资金四字段）
# ---------------------------------------------------------------------------
def fetch_universe(limit: int | None = None, log=print) -> pd.DataFrame:
    rows, page = [], 1
    while page <= MAX_PAGES:
        try:
            d = (_get_json(EM_CLIST.format(pn=page)) or {}).get("data") or {}
        except Exception as exc:
            log(f"  clist 第 {page} 页中断：{exc}")
            break
        diff = d.get("diff") or []
        if not diff:
            break
        rows.extend(diff)
        if limit and len(rows) >= limit:
            rows = rows[:limit]
            break
        if len(diff) < 100:
            break
        page += 1
    if not rows:
        raise SystemExit("东财 clist 一只股票都没取到，检查网络或接口变更")

    df = pd.DataFrame(rows)
    df = df.rename(columns={"f12": "code", "f14": "name", "f2": "close", "f3": "pct_chg",
                            "f8": "turnover", "f10": "vol_ratio", "f6": "amount_raw",
                            "f20": "mv_raw", "f9": "pe_ttm", "f23": "pb",
                            "f62": "main_net", "f184": "main_pct",
                            "f66": "super_net", "f72": "big_net"})
    for c in df.columns:
        df[c] = pd.to_numeric(df[c], errors="coerce") if c not in ("code", "name") else df[c]
    df["amount"] = df["amount_raw"] / 1e8          # 亿元
    df["mv"] = df["mv_raw"] / 1e8                  # 亿元
    df["code"] = df["code"].astype(str).str.zfill(6)
    df["name"] = df["name"].astype(str).str.replace(" ", "", regex=False)
    return df.set_index("code")


# ---------------------------------------------------------------------------
# 2. 硬过滤（六条，逐条记账）
# ---------------------------------------------------------------------------
def hard_filter(df: pd.DataFrame, min_amount=MIN_AMOUNT, min_mv=MIN_MV, log=print) -> pd.DataFrame:
    step = {}
    m = ~df["name"].str.contains("ST|退", case=False, na=False)
    step["剔除 ST/退市"] = int(len(df) - m.sum()); df = df[m]

    m = ~df.index.to_series().str.startswith(("4", "8"))
    step["剔除北交所"] = int(len(df) - m.sum()); df = df[m]

    m = df["amount"].notna() & (df["amount"] > 0)
    step["剔除停牌/无成交"] = int(len(df) - m.sum()); df = df[m]

    m = df["amount"] >= min_amount
    step[f"成交额<{min_amount:.0f}亿"] = int(len(df) - m.sum()); df = df[m]

    m = df["mv"] >= min_mv
    step[f"市值<{min_mv:.0f}亿"] = int(len(df) - m.sum()); df = df[m]

    thr = pd.Series([limit_up_thr(c) for c in df.index], index=df.index)
    m = ~(df["pct_chg"] >= thr)
    step["剔除当日涨停(买不进)"] = int(len(df) - m.sum()); df = df[m]

    for k, v in step.items():
        log(f"  {k:<20} {v:>5} 只")
    log(f"  过滤后候选 {len(df)} 只")
    return df


# ---------------------------------------------------------------------------
# 3. 资金判档（代理口径）：明盘=主力净额；暗盘=大宗净额（取不到即 unavailable）
# ---------------------------------------------------------------------------
def classify_fund(main_net, main_pct, dark_net=None) -> tuple[str, str]:
    """返回 (档位, 说明)。无数据一律 unknown，绝不用 0 冒充。"""
    if main_net is None or pd.isna(main_net):
        return "unknown", "主力净额缺失"
    inflow = main_net > 0
    if dark_net is None or pd.isna(dark_net):
        return ("single_in" if inflow else "single_out"), "暗盘代理不可得，按单向处理"
    if inflow and dark_net > 0:
        return "double_in", "明盘与暗盘同向流入"
    if (not inflow) and dark_net < 0:
        return "double_out", "明盘与暗盘同向流出"
    return "divergent", "明盘与暗盘方向相反"


# ---------------------------------------------------------------------------
# 4. 逐票指标（GS / 紫柱）：失败不静默，写进 err 列
# ---------------------------------------------------------------------------
def attach_indicators(df: pd.DataFrame, log=print) -> pd.DataFrame:
    """逐票算 GS/紫柱。注意：不要用 out.loc[code] 逐行赋值——混合 dtype 下
    .loc 行切片返回副本，写进去的东西会静默丢失（V1.5.0 之前的实测坑）。"""
    recs = []
    t0 = time.time()
    for i, code in enumerate(df.index, 1):
        r = {"gs": None, "active": None, "is_purple": None,
             "asof": None, "gspur_src": None, "err": None}
        try:
            st = di.latest_state(code + suffix(code))
            r["asof"] = st.get("date")
            r["active"] = st.get("active")
            r["gs"] = st.get("gs_signal")
            r["is_purple"] = st.get("is_purple")
            r["gspur_src"] = st.get("data_source")
        except Exception as exc:
            r["err"] = str(exc)[:80]
        r["code"] = code
        recs.append(r)
        if i % 50 == 0:
            log(f"  指标 {i}/{len(df)}  {time.time() - t0:.0f}s")
    ind = pd.DataFrame(recs).set_index("code")
    out = df.join(ind, how="left", rsuffix="_new")
    for c in ("gs", "active", "is_purple", "asof", "gspur_src", "err"):
        if f"{c}_new" in out.columns:
            if c in df.columns:
                out[c] = out[f"{c}_new"].fillna(out[c])
            else:
                out[c] = out[f"{c}_new"]
            out = out.drop(columns=[f"{c}_new"])
    return out


# ---------------------------------------------------------------------------
# 5. 打分：调同目录 score.py
# ---------------------------------------------------------------------------
def load_scorer():
    sys.path.insert(0, HERE)
    import score as sc  # noqa: E402
    return sc


def score_frame(df: pd.DataFrame, market="neutral", emotion_phase=None, log=print) -> pd.DataFrame:
    sc = load_scorer()
    rows = []
    for code, r in df.iterrows():
        fund, why = classify_fund(r.get("main_net"), r.get("main_pct"))
        if fund == "unknown":                    # score.py 只认四档，缺数据就不打分
            rows.append({"code": code, "name": r.get("name"), "fund": fund,
                         "error": f"跳过打分：{why}"})
            continue
        gs = r.get("gs")
        gs = gs if gs in ("G", "S") else ""      # score.py 只认 'G'/''/'S'，None 会被拒
        active = r.get("active")
        purple = int(active) if pd.notna(active) else None
        try:
            res = sc.score(gs=gs, purple=purple, fund=fund, market=market,
                           emotion_phase=emotion_phase)
        except TypeError:
            res = sc.score(gs=gs, purple=purple, fund=fund, market=market)
        except Exception as exc:
            rows.append({"code": code, "name": r.get("name"), "error": str(exc)[:80]})
            continue
        rec = {"code": code, "name": r.get("name"), "gs": gs, "active": purple,
               "fund": fund, "close": r.get("close"), "pct_chg": r.get("pct_chg"),
               "amount": r.get("amount"), "mv": r.get("mv"), "asof": r.get("asof")}
        if isinstance(res, dict):
            rec.update({k: v for k, v in res.items() if not isinstance(v, (list, dict))})
            rec["detail"] = json.dumps({k: v for k, v in res.items()
                                        if isinstance(v, (list, dict))}, ensure_ascii=False)
        else:
            rec["result"] = res
        rows.append(rec)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="决策先锋全链路")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--limit", type=int, default=None, help="只取前 N 只（调试用）")
    ap.add_argument("--min-amount", type=float, default=MIN_AMOUNT)
    ap.add_argument("--min-mv", type=float, default=MIN_MV)
    ap.add_argument("--market", default="neutral", choices=["strong", "neutral", "weak"])
    ap.add_argument("--phase-file", default=None, help="情绪阶段读数 JSON（可选）")
    ap.add_argument("--no-score", action="store_true", help="只取数+指标，不打分")
    ap.add_argument("--input", default=None, help="已存在的 stage2 风格 CSV（跳过取数）")
    a = ap.parse_args(argv)

    os.makedirs(a.out, exist_ok=True)
    lines = []

    def log(msg):
        print(msg)
        lines.append(str(msg))

    log(f"因子脚本目录：{FACTOR}")
    log(f"输出目录：{os.path.abspath(a.out)}")

    if a.input:
        df = pd.read_csv(a.input, dtype={"code": str}).set_index("code")
        log(f"读入既有数据 {len(df)} 只（跳过取数与过滤）")
    else:
        log("取全市场快照（东财 clist）…")
        df = fetch_universe(limit=a.limit, log=log)
        log(f"  拿到 {len(df)} 只")
        df = hard_filter(df, a.min_amount, a.min_mv, log=log)
        log("附件指标（GS/紫柱）…")
        df = attach_indicators(df, log=log)

    stage2 = os.path.join(a.out, "stage2.csv")
    df.to_csv(stage2, encoding="utf-8-sig", index=True)
    log(f"stage2 → {stage2}（{len(df)} 行）")

    emotion_phase = None
    if a.phase_file and os.path.exists(a.phase_file):
        with open(a.phase_file, encoding="utf-8") as f:
            r = json.load(f)
        sys.path.insert(0, HERE)
        import _market_phase as mp  # noqa: E402
        # fetch_phase 的 JSON 会多带 raw/date/prev_date 等说明字段，judge() 只吃七项读数，
        # 这里按 REQUIRED_FIELDS 白名单过滤，不要让多余键把判定卡死（2026-11-29 修复）。
        keys = getattr(mp, "REQUIRED_FIELDS",
                       ("ge2", "fb", "h", "promo", "seal", "prev_ge2", "prev_h"))
        payload = {k: r[k] for k in keys if k in r}
        lack = [k for k in keys if k not in r]
        if lack:
            log(f"  ⚠️ 阶段读数缺 {'、'.join(lack)} → 不做情绪缩放")
        verdict = mp.judge(**payload)
        emotion_phase = verdict.get("phase") or None
        log(f"情绪阶段：{emotion_phase or '空'}（环境规则 {verdict.get('env_rule')}）")
        if verdict.get("note"):
            log(f"  判定说明：{verdict['note']}")

    if not a.no_score:
        log("打分（score.py）…")
        sdf = score_frame(df, market=a.market, emotion_phase=emotion_phase, log=log)
        p = os.path.join(a.out, "score2.csv")
        sdf.to_csv(p, encoding="utf-8-sig", index=False)
        log(f"score2 → {p}（{len(sdf)} 行）")
        if "grade" in sdf.columns:
            log(f"分级分布：{sdf['grade'].value_counts(dropna=False).to_dict()}")

    lines += ["", DISCLAIMER, f"完成于 {time.strftime('%Y-%m-%d %H:%M:%S')}"]
    with open(os.path.join(a.out, "run.log"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(DISCLAIMER)


if __name__ == "__main__":
    main()
