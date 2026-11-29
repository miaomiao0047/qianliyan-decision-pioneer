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
def _one_indicator(code):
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
    return r


def attach_indicators(df: pd.DataFrame, log=print, workers=8) -> pd.DataFrame:
    """逐票算 GS/紫柱。注意：不要用 out.loc[code] 逐行赋值——混合 dtype 下
    .loc 行切片返回副本，写进去的东西会静默丢失（V1.5.0 之前的实测坑）。
    全市场扫描时逐票一次日K请求太慢，这里用线程池并发；指标计算是纯 CPU，
    网络在 di 内部，模块内无共享可变缓存，可安全并发。"""
    recs = []
    t0 = time.time()
    from concurrent.futures import ThreadPoolExecutor, as_completed
    codes = list(df.index)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(_one_indicator, c): c for c in codes}
        done = 0
        for f in as_completed(futs):
            code = futs[f]
            try:
                recs.append(f.result())
            except Exception as exc:
                recs.append({"code": code, "err": f"线程失败 {type(exc).__name__}"})
            done += 1
            if done % 100 == 0:
                log(f"  指标 {done}/{len(codes)}  {time.time() - t0:.0f}s")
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


def _num(v):
    """把 DataFrame 里的可能 NaN/None 收成 None 或 float，避免把 nan 塞进 score()."""
    try:
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
    except Exception:
        pass
    try:
        return float(v)
    except Exception:
        return None


def _kwargs_from_row(r) -> dict:
    """只有真取到的精筛项才往 score() 里塞；取不到就保持默认 0，不猜。"""
    kw = {}
    b = _num(r.get("board")); h = _num(r.get("hardtech"))
    ld = _num(r.get("leader")); lhb = _num(r.get("lhb")); wr = _num(r.get("winrate"))
    if b is not None and int(b) in (0, 6, 10):
        kw["board"] = int(b)
    if h is not None and int(h) in (0, 3, 5):
        kw["hardtech"] = int(h)
    if ld is not None and int(ld) in (0, 6, 10):
        kw["leader"] = int(ld)
    if lhb is not None and int(lhb) in (0, 5, 10):
        kw["lhb"] = int(lhb)
    if wr is not None and int(wr) in (0, 2, 5):
        kw["winrate"] = int(wr)
    dark = r.get("dark")
    if isinstance(dark, str) and dark in ("流入", "分歧", "中性", "流出", "无大宗"):
        kw["dark"] = dark
    hp, hv = r.get("high_position"), r.get("high_volume")
    if isinstance(hp, (bool,)) or (hp is not None and pd.notna(hp)):
        kw["high_position"] = bool(hp)
    if isinstance(hv, (bool,)) or (hv is not None and pd.notna(hv)):
        kw["high_volume"] = bool(hv)
    s5, b20 = _num(r.get("surge_5d")), _num(r.get("bias_20"))
    if s5 is not None:
        kw["surge_5d"] = s5
    if b20 is not None:
        kw["bias_20"] = b20
    return kw


def score_frame(df: pd.DataFrame, market="neutral", emotion_phase=None, log=print) -> pd.DataFrame:
    sc = load_scorer()
    rows = []
    for code, r in df.iterrows():
        fund_raw, why = classify_fund(r.get("main_net"), r.get("main_pct"))
        if fund_raw == "unknown":                # 明盘真取不到：不打分，不拿 0 冒充
            rows.append({"code": code, "name": r.get("name"), "fund": fund_raw,
                         "error": f"跳过打分：{why}"})
            continue
        # scoring-rubric 只定义了四档（双流入/单边流入/分歧/双流出），没有「单边流出」。
        # 明盘流出且暗盘不可得时，不自行编一个档位和分值，按 unknown（0 分）计入，
        # 并在 fund_raw 列留痕，报告里单独说明。
        fund = "unknown" if fund_raw == "single_out" else fund_raw
        why = (f"{why}；文档未定义单边流出档，按 unknown 计 0 分（不自行给分）"
               if fund_raw == "single_out" else why)
        gs = r.get("gs")
        gs = gs if gs in ("G", "S") else ""      # score.py 只认 'G'/''/'S'，None 会被拒
        active = r.get("active")
        purple = int(active) if pd.notna(active) else None
        refine_kw = _kwargs_from_row(r)
        try:
            res = sc.score(gs=gs, purple=purple, fund=fund, market=market,
                           emotion_phase=emotion_phase, **refine_kw)
        except TypeError:
            res = sc.score(gs=gs, purple=purple, fund=fund, market=market)
        except Exception as exc:
            rows.append({"code": code, "name": r.get("name"), "error": str(exc)[:80]})
            continue
        rec = {"code": code, "name": r.get("name"), "gs": gs, "active": purple,
               "fund": fund, "fund_raw": fund_raw, "fund_why": why, "close": r.get("close"), "pct_chg": r.get("pct_chg"),
               "amount": r.get("amount"), "mv": r.get("mv"), "asof": r.get("asof"),
               "industry": r.get("industry"), "board": refine_kw.get("board"),
               "hardtech": refine_kw.get("hardtech"), "dark": refine_kw.get("dark"),
               "board_note": r.get("board_note"), "hardtech_note": r.get("hardtech_note"),
               "leader": refine_kw.get("leader"), "leader_note": r.get("leader_note"),
               "lhb": refine_kw.get("lhb"), "lhb_note": r.get("lhb_note"),
               "winrate": refine_kw.get("winrate"), "winrate_note": r.get("winrate_note"),
               "dark_note": r.get("dark_note"),
               "surge_5d": refine_kw.get("surge_5d"), "bias_20": refine_kw.get("bias_20")}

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
    ap.add_argument("--limit", type=int, default=None, help="只取快照前 N 只（调试用；不传=全市场翻页）")
    ap.add_argument("--cap", type=int, default=None, help="硬过滤后只保留主力净额前 N 只（提速用）")
    ap.add_argument("--workers", type=int, default=8, help="并发线程数（取数用，默认 8）")
    ap.add_argument("--min-amount", type=float, default=MIN_AMOUNT)
    ap.add_argument("--min-mv", type=float, default=MIN_MV)
    ap.add_argument("--market", default="neutral", choices=["strong", "neutral", "weak"])
    ap.add_argument("--phase-file", default=None, help="情绪阶段读数 JSON（可选）")
    ap.add_argument("--no-score", action="store_true", help="只取数+指标，不打分")
    ap.add_argument("--input", default=None, help="已存在的 stage2 风格 CSV（跳过取数）")
    ap.add_argument("--no-refine", action="store_true", help="跳过精筛（板块/硬科技/暗盘/追高）")
    ap.add_argument("--no-price", action="store_true", help="精筛时不取日K算追高四项（更快）")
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
        if a.cap and len(df) > a.cap:
            df = df.sort_values("main_net", ascending=False).head(a.cap)
            log(f"  --cap {a.cap}：按主力净额取前 {len(df)} 只")
        log("附件指标（GS/紫柱）…")
        df = attach_indicators(df, log=log, workers=a.workers)

    # 精筛：板块持续性 / 硬科技 / 暗盘代理 / 追高四项（2026-11-29 新增）
    # 任何一项失败只降级为 0 分并在 run.log 里留痕，不阻断整条链路。
    if not a.no_refine:
        try:
            import _refine  # noqa: E402
            df = _refine.attach(df, cache_dir=a.out, log=log, with_price=not a.no_price,
                                workers=a.workers)
        except Exception as exc:
            log(f"  ⚠️ 精筛模块失败（{type(exc).__name__}: {str(exc)[:80]}），精筛项按 0 分继续")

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
