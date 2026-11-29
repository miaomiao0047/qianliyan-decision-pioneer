# -*- coding: utf-8 -*-
"""
_refine.py — 精筛数据接入（板块持续性 / 硬科技加权 / 暗盘代理 / 追高四项）
================================================================================
pipeline.py 原来只喂共振三项，精筛 40 分与追高规则全空着，导致总分上限 42、永远出不了 B/A。
本模块把能低成本拿到的几项接上，全部走公开接口、不依赖任何付费连接器。

接入项与口径（严格照 references/scoring-rubric.md 第一节、第四节）：

1. 板块持续性 board（0 / +6 / +10）
   +10  连续 ≥5 日进板块涨幅前 10%，且当日板块上涨家数占比 ≥60%
   +6   连续 3~4 日进前 20%
   0    其它（含 1 日游、从未进前 30%）
   数据：东财行业板块清单（496 个）+ 每个板块 8 根日 K，按日横截面排百分位。

2. 硬科技加权 hardtech（0 / +3 / +5）
   +5   核心硬科技（半导体/集成电路/算力/光模块/机器人/AI/信创…）
   +3   二线硬科技（计算机设备/软件/通信服务/电池/光伏/军工电子…）
   0    其它
   数据：个股行业名（东财 f127）+ 名称关键词。**这是关键词判定，不是官方分类**，报告须标注。

3. 暗盘代理 dark（流入 / 分歧 / 中性 / 流出 / 无大宗）
   数据：东财大宗交易（RPT_DATA_BLOCKTRADE）。
   规则：折价成交额占比 ≥0.50 → 流出（先看折价占不占主导）；
        否则机构专用席位净买 >0 → 流入、<0 → 流出、≈0 → 中性；无记录 → 无大宗。
   口径说明：这是**代理**，同花顺暗盘是自研口径，两者不等同。

4. 追高四项（high_position / high_volume / surge_5d / bias_20）
   由日 K 直接算：近一年 80% 分位、当日量 > 2×20 日均量、5 日涨幅、MA20 乖离。

用法：
    import _refine
    df = _refine.attach(df, log=print)        # 给 stage2 表补列
"""
from __future__ import annotations

import json
import os
import ssl
import tempfile
import time
import urllib.request

import pandas as pd

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE
_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

SECTOR_LIST = ("https://push2.eastmoney.com/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1"
               "&fltt=2&invt=2&fid=f3&fs=m:90+t:2&fields=f12,f14,f3,f104,f105")
SECTOR_KLINE = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=90.{bk}"
                "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
                "&klt=101&fqt=1&end=20500101&lmt=8")
STOCK_IND = ("https://push2.eastmoney.com/api/qt/stock/get?secid={secid}"
             "&fields=f57,f58,f127")
BLOCK_TRADE = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
               "sortColumns=TRADE_DATE&sortTypes=-1&pageSize=30&pageNumber=1"
               "&reportName=RPT_DATA_BLOCKTRADE&columns=ALL"
               "&filter=(SECURITY_CODE%3D%22{code}%22)")
LHB_DETAIL = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
              "sortColumns=TRADE_DATE&sortTypes=-1&pageSize=100&pageNumber=1"
              "&reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL"
              "&filter=(SECURITY_CODE%3D%22{code}%22)")
LHB_BUY = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
           "sortColumns=TRADE_DATE&sortTypes=-1&pageSize=100&pageNumber=1"
           "&reportName=RPT_BILLBOARD_DAILYDETAILSBUY&columns=ALL"
           "&filter=(SECURITY_CODE%3D%22{code}%22)")
LHB_SELL = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
            "sortColumns=TRADE_DATE&sortTypes=-1&pageSize=100&pageNumber=1"
            "&reportName=RPT_BILLBOARD_DAILYDETAILSSELL&columns=ALL"
            "&filter=(SECURITY_CODE%3D%22{code}%22)")

# 硬科技关键词（可维护；不是官方分类）
CORE_KEYWORDS = ("半导体", "集成电路", "芯片", "光模块", "光通信", "算力", "服务器",
                 "存储", "光刻", "封测", "机器人", "人工智能", "信创", "操作系统",
                 "通信设备", "军工电子", "电子化学品", "被动元件")
SECOND_KEYWORDS = ("计算机设备", "软件开发", "IT服务", "通信服务", "消费电子", "光学光电子",
                   "电池", "光伏设备", "电网设备", "航空装备", "专用设备", "自动化设备",
                   "元件", "电子元件")


def _get(url, timeout=25):
    req = urllib.request.Request(url, headers=_UA)
    return json.loads(urllib.request.urlopen(req, timeout=timeout, context=_CTX).read())


def _suffix(code: str) -> str:
    return "SH" if str(code).startswith(("60", "68", "9")) else "SZ"


def _secid(code: str) -> str:
    c = str(code).zfill(6)
    return ("1." if c.startswith(("60", "68", "9")) else "0.") + c


# ---------------------------------------------------------------------------
# 1. 板块横截面历史（带磁盘缓存，一天内只拉一次）
# ---------------------------------------------------------------------------
def sector_history(cache_dir=None, log=print):
    """返回 (hist DataFrame[date × 板块名], up_ratio dict[板块名]=当日上涨家数占比)。"""
    cache = os.path.join(cache_dir or tempfile.gettempdir(), "qly_sector_hist_v2.json")
    if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 3600:
        try:
            with open(cache, encoding="utf-8") as f:
                d = json.load(f)
            hist = pd.DataFrame(d["hist"])
            if not hist.empty:
                hist.index = pd.to_datetime(hist.index)
                log(f"  板块历史命中缓存（{len(hist.columns)} 个板块 / {len(hist)} 日）")
                return hist, d["up_ratio"]
        except Exception:
            pass

    log("  拉行业板块清单（东财 m:90 t:2，逐页翻到 total）…")
    diff, total, pn = [], None, 1
    while pn <= 8:
        d = _get(SECTOR_LIST.format(pn=pn))
        data = d.get("data") or {}
        total = data.get("total") or total
        page = data.get("diff") or []
        if not page:
            break
        diff.extend(page)
        if total and len(diff) >= int(total):
            break
        pn += 1
    log(f"  板块 {len(diff)} 个（接口 total={total}），逐个取 8 根日 K…")
    cols, up_ratio = {}, {}
    t0 = time.time()
    for i, r in enumerate(diff, 1):
        bk, name = r.get("f12"), r.get("f14")
        up, dn = r.get("f104"), r.get("f105")
        if not bk or not name:
            continue
        try:
            up_ratio[name] = float(up) / (float(up) + float(dn)) if (up or dn) else None
        except Exception:
            up_ratio[name] = None
        try:
            kd = _get(SECTOR_KLINE.format(bk=bk))
            kl = ((kd.get("data") or {}).get("klines") or [])
            if not kl:
                continue
            ser = {}
            for row in kl:
                f = row.split(",")
                if len(f) >= 8:
                    ser[f[0]] = float(f[7])          # f58 = 当日涨跌幅
            cols[name] = pd.Series(ser)
        except Exception:
            continue
        if i % 100 == 0:
            log(f"    板块进度 {i}/{len(diff)}  {time.time() - t0:.0f}s")
    hist = pd.DataFrame(cols)
    if not hist.empty:
        hist.index = pd.to_datetime(hist.index)
        hist = hist.sort_index()
    try:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        with open(cache, "w", encoding="utf-8") as f:
            json.dump({"hist": hist.to_json(orient="columns"),
                       "up_ratio": up_ratio}, f)
    except Exception:
        pass
    log(f"  板块历史 {len(hist)} 日 × {len(hist.columns)} 板块")
    return hist, up_ratio


# ---------------------------------------------------------------------------
# 2. 板块持续性打分
# ---------------------------------------------------------------------------
def _rank_flags(hist: pd.DataFrame, days=5):
    """返回 (top10 set per day, top20, top30) 三个 dict[date]=set(板块名)"""
    sub = hist.tail(days)
    n = max(len(sub.columns), 1)
    t10, t20, t30 = {}, {}, {}
    for dt, row in sub.iterrows():
        valid = row.dropna().sort_values(ascending=False)
        m = len(valid)
        if not m:
            continue
        t10[dt] = set(valid.index[:max(1, int(round(m * 0.10)))])
        t20[dt] = set(valid.index[:max(1, int(round(m * 0.20)))])
        t30[dt] = set(valid.index[:max(1, int(round(m * 0.30)))])
    return t10, t20, t30


def _consecutive(sets_by_day, sector, days):
    n = 0
    for dt in sorted(sets_by_day, reverse=True):
        if sector in sets_by_day[dt]:
            n += 1
        else:
            break
    return n


def _norm_name(s):
    """个股 f127 常带「Ⅱ/Ⅲ」后缀（证券Ⅱ、航天装备Ⅱ），板块清单里往往没有，去掉再比。"""
    s = str(s or "").strip()
    for suf in ("Ⅱ", "Ⅲ", "Ⅰ", "II", "III", "I"):
        if s.endswith(suf):
            s = s[: -len(suf)].strip()
    return s


def _resolve_sector(sector, cols):
    """把个股行业名映射到板块清单里的列名；映射不上返回 None。"""
    if not sector:
        return None
    if sector in cols:
        return sector
    n = _norm_name(sector)
    for c in cols:
        if _norm_name(c) == n:
            return c
    cands = [c for c in cols if n and (_norm_name(c).startswith(n) or n.startswith(_norm_name(c)))]
    if cands:
        return sorted(cands, key=len)[0]
    return None


def sector_points(sector: str, hist: pd.DataFrame, up_ratio: dict, days=5, flags=None):
    """返回 (分数, 说明)。分数 ∈ {0, 6, 10}
    flags 可传入预计算的 (t10, t20, t30)，全市场扫描时避免每只票重算 496 列排名。"""
    if hist.empty or not sector:
        return 0, "行业未取到，板块项判 0"
    col = _resolve_sector(sector, list(hist.columns))
    if col is None:
        return 0, f"板块「{sector}」映射不到行业板块清单，判 0"
    t10, t20, t30 = flags if flags else _rank_flags(hist, days)
    n10 = _consecutive(t10, col, days)
    n20 = _consecutive(t20, col, days)
    n30 = _consecutive(t30, col, days)
    ur = up_ratio.get(col)
    if n10 >= 5 and (ur is not None and ur >= 0.60):
        return 10, f"{col}：连续 {n10} 日进前10%，板块上涨占比 {ur:.0%} ≥60%"
    if n20 >= 3:
        return 6, f"{col}：连续 {n20} 日进前20%（前10%连续 {n10} 日）"
    if n30 == 0:
        return 0, f"{col}：近 5 日从未进板块前30%（1 日游或持续弱势）"
    return 0, f"{col}：近 5 日仅 {n30} 日进前30%、{n20} 日进前20%，未达 3 日门槛"


# ---------------------------------------------------------------------------
# 3. 硬科技加权
# ---------------------------------------------------------------------------
def hardtech_points(industry: str, name: str = ""):
    txt = f"{industry or ''} {name or ''}"
    for k in CORE_KEYWORDS:
        if k in txt:
            return 5, f"核心硬科技（命中「{k}」）"
    for k in SECOND_KEYWORDS:
        if k in txt:
            return 3, f"二线硬科技（命中「{k}」）"
    return 0, "非硬科技"


# ---------------------------------------------------------------------------
# 4. 暗盘代理（大宗交易）
# ---------------------------------------------------------------------------
def dark_signal(code: str, lookback_days=10):
    """返回 (dark, 说明)。dark ∈ 流入/分歧/中性/流出/无大宗"""
    try:
        d = _get(BLOCK_TRADE.format(code=str(code).zfill(6)))
        rows = ((d.get("result") or {}).get("data") or [])
    except Exception as exc:
        return "无大宗", f"大宗接口失败（{type(exc).__name__}），按无大宗处理"
    if not rows:
        return "无大宗", "近 30 条内无大宗记录"
    rows = pd.DataFrame(rows)
    rows["TRADE_DATE"] = pd.to_datetime(rows["TRADE_DATE"])
    last = rows["TRADE_DATE"].max()
    rows = rows[rows["TRADE_DATE"] >= last - pd.Timedelta(days=lookback_days)]
    if rows.empty:
        return "无大宗", f"近 {lookback_days} 日无大宗记录（最后一条 {last.date()}）"
    amt = pd.to_numeric(rows["DEAL_AMT"], errors="coerce").fillna(0.0)
    total = float(amt.sum())
    if total <= 0:
        return "无大宗", "大宗记录成交额缺失"
    prem = pd.to_numeric(rows["PREMIUM_RATIO"], errors="coerce").fillna(0.0)
    disc_amt = float(amt[prem < -0.5].sum())          # 折价 >0.5% 视为折价成交
    inst_buy = float(amt[rows["BUYER_NAME"].astype(str).str.contains("机构专用", na=False)].sum())
    inst_sell = float(amt[rows["SELLER_NAME"].astype(str).str.contains("机构专用", na=False)].sum())
    inst_net = inst_buy - inst_sell
    disc_share = disc_amt / total
    note = (f"大宗 {len(rows)} 笔/{total/1e4:.0f}万，折价占比 {disc_share:.0%}，"
            f"机构净买 {inst_net/1e4:+.0f}万")
    if disc_share >= 0.50:
        return "流出", note + " → 折价占主导，判流出"
    if inst_net > 0:
        return "流入", note + " → 机构净买，判流入"
    if inst_net < 0:
        return "流出", note + " → 机构净卖，判流出"
    return "中性", note + " → 机构买卖相抵"


# ---------------------------------------------------------------------------
# 5. 追高四项（由日 K 直接算）
# ---------------------------------------------------------------------------
def price_flags(code: str, factor_scripts: str | None = None):
    """返回 dict(high_position, high_volume, surge_5d, bias_20, close)。取不到返回空 dict。"""
    try:
        import sys
        if factor_scripts and factor_scripts not in sys.path:
            sys.path.insert(0, factor_scripts)
        import decision_indicators as di  # noqa: F401
        df = di._load_ohlcv(code + "." + _suffix(code),
                            (pd.Timestamp.today() - pd.Timedelta(days=420)).strftime("%Y-%m-%d"),
                            pd.Timestamp.today().strftime("%Y-%m-%d"), adjust="qfq")
        if df is None or df.empty or len(df) < 30:
            return {}
        c = df["close"]
        v = df["volume"]
        close = float(c.iloc[-1])
        ma20 = float(c.tail(20).mean())
        bias20 = (close / ma20 - 1) * 100 if ma20 else None
        last250 = c.tail(250)
        hp = bool(close >= last250.quantile(0.80)) if len(last250) >= 120 else None
        surge5 = (close / float(c.iloc[-6]) - 1) * 100 if len(c) >= 6 else None
        vol_avg20 = float(v.tail(20).mean())
        hv = bool(float(v.iloc[-1]) > 2 * vol_avg20) if vol_avg20 else None
        return dict(high_position=hp, high_volume=hv, surge_5d=surge5,
                    bias_20=bias20, close=close)
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# 5b. 抱团度 / 龙头潜力（只判 +6，不判 +10）
# ---------------------------------------------------------------------------
def leader_points(sector: str, hist: pd.DataFrame, days=5, cum=None, rank=None):
    """+6 口径：行业涨幅居前 20%。**+10 不判**——它要求「机构持股占比环比上升」
    与「行业涨幅/市值居前20%」两项同时成立，前者需要基金持仓季报，本链路拿不到，
    按「不知道就别说」直接不给这一档，不拿市值去顶替。"""
    if hist.empty or not sector:
        return 0, "行业未取到，抱团项判 0"
    col = _resolve_sector(sector, list(hist.columns))
    if col is None:
        return 0, f"板块「{sector}」映射不到行业板块清单，抱团项判 0"
    if cum is None:
        sub = hist.tail(days)
        cum = (1 + sub.fillna(0) / 100).prod() - 1
    if rank is None:
        rank = cum.sort_values(ascending=False)
    pos = list(rank.index).index(col) + 1
    pct = pos / max(len(rank), 1)
    if pct <= 0.20:
        return 6, f"{col} 近{days}日累计 {cum[col]:+.1%}，居全行业前 {pct:.0%}（{pos}/{len(rank)}）"
    return 0, f"{col} 近{days}日累计 {cum[col]:+.1%}，排 {pos}/{len(rank)}，未进前20%"


# ---------------------------------------------------------------------------
# 5c. 龙虎榜（0 / 5 / 10）
# ---------------------------------------------------------------------------
def _lhb_rows(url, code):
    try:
        d = _get(url.format(code=str(code).zfill(6)))
        return ((d.get("result") or {}).get("data") or [])
    except Exception:
        return []


def lhb_points(code: str, trade_date=None, rows=None):
    """+10 机构专用席位净买入 / 游资多席位同向；+5 上榜净买但仅游资单席位；0 未上榜或净卖。"""
    if rows is None:
        rows = _lhb_rows(LHB_DETAIL, code)
    if not rows:
        return 0, "龙虎榜接口无返回，按未上榜处理"
    df = pd.DataFrame(rows)
    df["TRADE_DATE"] = pd.to_datetime(df["TRADE_DATE"])
    day = None
    if trade_date is not None:
        try:
            td = pd.to_datetime(trade_date).normalize()
            sub = df[df["TRADE_DATE"].dt.normalize() == td]
            if sub.empty:
                return 0, f"当日未上龙虎榜（最近一次 {df['TRADE_DATE'].max().date()}）"
            day = td
            row = sub.iloc[0]
        except Exception:
            row = df.iloc[0]
    else:
        row = df.iloc[0]
    net = float(row.get("BILLBOARD_NET_AMT") or 0)
    if net <= 0:
        return 0, f"上榜但龙虎榜净额 {net/1e4:+.0f}万（净卖出）"
    day = day or row["TRADE_DATE"].normalize()
    buys = [r for r in _lhb_rows(LHB_BUY, code)
            if pd.to_datetime(r.get("TRADE_DATE")).normalize() == day]
    sells = [r for r in _lhb_rows(LHB_SELL, code)
             if pd.to_datetime(r.get("TRADE_DATE")).normalize() == day]

    def _f(v):
        try:
            return float(v or 0)
        except Exception:
            return 0.0

    inst_buy = sum(_f(r.get("BUY")) for r in buys if "机构专用" in str(r.get("OPERATEDEPT_NAME")))
    inst_sell = sum(_f(r.get("SELL")) for r in sells if "机构专用" in str(r.get("OPERATEDEPT_NAME")))
    seats = {r.get("OPERATEDEPT_NAME") for r in buys
             if "机构专用" not in str(r.get("OPERATEDEPT_NAME")) and _f(r.get("BUY")) > 0}
    if inst_buy > 0 and inst_buy >= inst_sell:
        return 10, f"机构专用席位净买 {inst_buy/1e4:+.0f}万（卖 {inst_sell/1e4:.0f}万）"
    if len(seats) >= 2:
        return 10, f"游资 {len(seats)} 个席位同向买入"
    if len(seats) == 1:
        return 5, "游资单席位净买（无机构专用）"
    return 0, f"上榜净买 {net/1e4:+.0f}万，但席位结构不足以判定接力（买 {len(seats)} 席）"


# ---------------------------------------------------------------------------
# 5d. 历史回测胜率（0 / 2 / 5）
# ---------------------------------------------------------------------------
def winrate_points(code: str, need=2.0, min_sample=5, rows=None):
    """口径：历次上榜后 5 日涨幅 ≥2% 记为胜。样本 <5 次按规则不给分（防小样本虚高）。"""
    if rows is None:
        rows = _lhb_rows(LHB_DETAIL, code)
    if not rows:
        return 0, "无上榜历史，胜率样本 0"
    s = pd.to_numeric(pd.Series([r.get("D5_CLOSE_ADJCHRATE") for r in rows]),
                      errors="coerce").dropna()
    if len(s) < min_sample:
        return 0, f"样本仅 {len(s)} 次（<{min_sample}），按规则不给分"
    rate = float((s >= need).mean())
    if rate > 0.60:
        return 5, f"历史胜率 {rate:.0%}（样本 {len(s)}）"
    if rate >= 0.50:
        return 2, f"历史胜率 {rate:.0%}（样本 {len(s)}）"
    return 0, f"历史胜率 {rate:.0%}（样本 {len(s)}），<50%"


# ---------------------------------------------------------------------------
# 6. 一次性给整张表补列
# ---------------------------------------------------------------------------
REFINE_COLS = ("industry", "board", "board_note", "hardtech", "hardtech_note",
               "leader", "leader_note", "lhb", "lhb_note", "winrate", "winrate_note",
               "dark", "dark_note", "high_position", "high_volume", "surge_5d", "bias_20")


def _one_stock(code, name, ctx):
    """单只票的精筛记录。ctx 里是全市场共用的预计算结果，避免每只票重算排名。"""
    hist, up_ratio, t10, t20, t30, cum, rank, trade_date, with_price, factor = (
        ctx["hist"], ctx["up_ratio"], ctx["t10"], ctx["t20"], ctx["t30"],
        ctx["cum"], ctx["rank"], ctx["trade_date"], ctx["with_price"], ctx["factor"])
    flags = (t10, t20, t30)
    rec = {"code": code, "industry": None, "board": 0, "board_note": "",
           "hardtech": 0, "hardtech_note": "", "leader": 0, "leader_note": "",
           "lhb": 0, "lhb_note": "", "winrate": 0, "winrate_note": "",
           "dark": None, "dark_note": "",
           "high_position": None, "high_volume": None, "surge_5d": None, "bias_20": None}
    ind = ""
    try:
        sd = _get(STOCK_IND.format(secid=_secid(code)))
        ind = (sd.get("data") or {}).get("f127") or ""
        rec["industry"] = ind
    except Exception:
        pass
    try:
        rec["board"], rec["board_note"] = sector_points(ind, hist, up_ratio, flags=flags)
    except Exception as exc:
        rec["board_note"] = f"板块失败 {type(exc).__name__}"
    try:
        rec["leader"], rec["leader_note"] = leader_points(ind, hist, cum=cum, rank=rank)
    except Exception as exc:
        rec["leader_note"] = f"抱团失败 {type(exc).__name__}"
    rec["hardtech"], rec["hardtech_note"] = hardtech_points(ind, name)

    lhb_rows = _lhb_rows(LHB_DETAIL, code)      # 龙虎与胜率共用这一次请求
    try:
        rec["lhb"], rec["lhb_note"] = lhb_points(code, trade_date, rows=lhb_rows)
    except Exception as exc:
        rec["lhb_note"] = f"龙虎榜失败 {type(exc).__name__}"
    try:
        rec["winrate"], rec["winrate_note"] = winrate_points(code, rows=lhb_rows)
    except Exception as exc:
        rec["winrate_note"] = f"胜率失败 {type(exc).__name__}"

    try:
        rec["dark"], rec["dark_note"] = dark_signal(code)
    except Exception as exc:
        rec["dark"], rec["dark_note"] = "无大宗", f"失败 {type(exc).__name__}"

    if with_price:
        try:
            pf = price_flags(code, factor_scripts=factor)
            pf.pop("close", None)            # 与主表 close 列撞名会让 join 抛 ValueError
            rec.update(pf)
        except Exception:
            pass
    return rec


def attach(df: pd.DataFrame, cache_dir=None, log=print, with_price=True,
           trade_date=None, workers=8) -> pd.DataFrame:
    """给 pipeline 的 stage2 表补：industry / board / board_note / hardtech / hardtech_note /
    leader / leader_note / lhb / lhb_note / winrate / winrate_note / dark / dark_note /
    high_position / high_volume / surge_5d / bias_20。
    全市场扫描下逐票 4 次请求，用线程池并发（urllib 无共享状态，可安全并发）。"""
    hist, up_ratio = sector_history(cache_dir=cache_dir, log=log)
    stale = [c for c in REFINE_COLS if c in df.columns]
    if stale:                      # 幂等：对已带精筛列的 CSV 重跑，先清旧列再重算
        df = df.drop(columns=stale)
        log(f"  清掉旧精筛列 {len(stale)} 个，重新计算")
    if trade_date is None and "asof" in df.columns:
        try:
            trade_date = str(df["asof"].dropna().max())[:10]
        except Exception:
            trade_date = None

    # 全市场共用：板块排名只算一次
    t10, t20, t30 = _rank_flags(hist, 5)
    cum = (1 + hist.tail(5).fillna(0) / 100).prod() - 1
    rank = cum.sort_values(ascending=False)
    factor = os.path.abspath(os.path.join(os.path.dirname(__file__),
                                          "..", "..", "qianliyan-factor-loader", "scripts"))
    import sys as _sys
    if factor not in _sys.path:
        _sys.path.insert(0, factor)
    ctx = dict(hist=hist, up_ratio=up_ratio, t10=t10, t20=t20, t30=t30, cum=cum,
               rank=rank, trade_date=trade_date, with_price=with_price, factor=factor)

    names = {str(c).zfill(6): str(df.loc[c].get("name") or "") for c in df.index}
    codes = [str(c).zfill(6) for c in df.index]
    recs, t0 = [], time.time()
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(_one_stock, c, names.get(c, ""), ctx): c for c in codes}
        done = 0
        for f in as_completed(futs):
            code = futs[f]
            try:
                recs.append(f.result())
            except Exception as exc:
                recs.append({"code": code, "dark": "无大宗",
                             "dark_note": f"整体失败 {type(exc).__name__}"})
            done += 1
            if done % 100 == 0:
                log(f"  精筛进度 {done}/{len(codes)}  {time.time() - t0:.0f}s")

    ref = pd.DataFrame(recs)
    for c in ("board", "hardtech", "leader", "lhb", "winrate"):
        if c in ref.columns:
            ref[c] = pd.to_numeric(ref[c], errors="coerce").fillna(0).astype(int)
    ref = ref.set_index("code").reindex(codes)
    out = df.join(ref, how="left")
    log(f"  精筛完成：板块≥6 {int((out['board'] >= 6).sum())} 只 / 硬科技>0 {int((out['hardtech'] > 0).sum())} 只 / "
        f"抱团>0 {int((out['leader'] > 0).sum())} 只 / 龙虎>0 {int((out['lhb'] > 0).sum())} 只 / "
        f"胜率>0 {int((out['winrate'] > 0).sum())} 只 / 暗盘非无大宗 {int((out['dark'] != '无大宗').sum())} 只")
    return out
