# -*- coding: utf-8 -*-
"""
fetch_phase.py — 情绪阶段七项读数的取数端（东财涨停池 / 炸板池 → judge() 入参）
==================================================================================
为什么要有这个文件：`_market_phase.judge()` 判得再严，它吃的也是**人抄进来的五个数**。
上一版 `pass3_block.py` 里是 `PHASE_READINGS = dict(ge2=29, fb=388, ...)` 一个常量字典，
报告里写着「读数来自东财涨停池与炸板池，11-27 与 11-26 各拉一次」，可那段拉取代码
根本不存在——今天能复现，换个交易日就得手改五个数。链条断在「人工抄数」这一步。

本文件把这一步补上：给一个交易日，自己拉、自己算、直接吐 judge() 的入参。

---------------------------------------------------------------- 三个分母 --
这是最容易取错、一旦取错阶段就判反的地方，逐个写明：

  promo（晋级率） = 今日二板及以上家数 ÷ **昨日涨停家总数**
      ✗ 不是 ÷ 昨日首板数。首板是「昨天刚涨停的」，二板是「昨天涨停今天接着涨停的」，
        分母必须是昨天**全部**涨停家数，否则晋级率会被系统性放大。
        实测 11-27：29 ÷ 65 = 0.446；若错用昨日首板 51，会算成 0.569。

  seal（封板率） = 涨停家数 ÷（**涨停家数 + 炸板家数**）
      ✗ 不是 ÷ 全市场家数（约 5400 家），也不是 ÷ 上涨家数。
        封板率衡量的是「尝试封板的票里封住了几成」，分母只能是想封板的那批。

  fb（首板数）  = 连板数 == 1 的家数；ge2 = 连板数 ≥ 2 的家数。
      两者之和必须等于涨停家数（每只涨停票的连板数 ≥1），本文件会校验，
      对不上直接报错——这说明池子拉漏了或者字段变了。

--------------------------------------------------------------- 不许兜底 --
拉不到 / 字段缺 / 分母为 0 / 校验不过 → 抛 `PhaseDataError`（带 missing 字段名），
**不回退常量、不拿上一天的数顶上**。`pass3_block.py` 捕获后直接停止重打分，
和 `_market_phase.judge()` 那条「拿不到阶段就 not phase 就停」的规矩是同一条。

----------------------------------------------------------------- 用法 --
    python fetch_phase.py --date 20261127          # 打七个字段 + 三个原始计数
    python fetch_phase.py --date 20261127 --json   # 同一份结果，JSON
    python fetch_phase.py --selftest               # 纯函数自检（不联网）

代码里：
    from fetch_phase import fetch_phase_readings
    r = fetch_phase_readings("20261127")
    phase = _market_phase.judge(**{k: r[k] for k in _market_phase.REQUIRED_FIELDS})
"""
from __future__ import annotations

import json
import ssl
import sys
import urllib.request
from datetime import datetime, timedelta

UT = "7eea3edcaed734bea9cbfc24409ed989"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

# judge() 要的七项，顺序即打印顺序
FIELDS = ("ge2", "fb", "h", "promo", "seal", "prev_ge2", "prev_h")
# 三个原始计数：报告/终端里必须能看到，才能反查 promo 与 seal 的分母对不对
RAW_FIELDS = ("limit_up", "broken", "prev_limit_up")


class PhaseDataError(Exception):
    """读数取不到或自相矛盾。missing 列出缺的字段，便于上层直接打印。"""

    def __init__(self, msg, missing=None, detail=None):
        super().__init__(msg)
        self.missing = list(missing or [])
        self.detail = detail or {}


def _http_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://quote.eastmoney.com/"})
    try:
        raw = urllib.request.urlopen(req, timeout=30, context=CTX).read()
    except Exception as exc:                      # 网络层：不吞、不重试出假数据
        raise PhaseDataError(f"请求失败：{url.split('?')[0]} → {exc}") from exc
    try:
        return json.loads(raw)
    except Exception as exc:
        raise PhaseDataError(f"返回不是合法 JSON：{url.split('?')[0]}") from exc


def trading_days(start, end):
    """上证指数日线 → 区间内交易日（'YYYYMMDD' 升序）。用它算「上一交易日」，不猜周末。"""
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
           "secid=1.000001&klt=101&fqt=1"
           f"&beg={start}&end={end}"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53")
    d = (_http_json(url).get("data") or {})
    ks = d.get("klines") or []
    days = [ln.split(",")[0].replace("-", "") for ln in ks]
    if not days:
        raise PhaseDataError(f"交易日历取不到（{start}~{end}），不猜上一交易日")
    return days


def _pool(kind, date):
    """拉涨停池 / 炸板池全量。kind: 'ZT' | 'ZB'。分页拉满，不信单页。"""
    rows, page = [], 0
    while True:
        url = (f"https://push2ex.eastmoney.com/getTopic{kind}Pool?ut={UT}"
               "&dpt=wz.ztzt&Pageindex=%d&pagesize=1000&sort=fbt%%3Aasc&date=%s"
               % (page, date))
        d = _http_json(url)
        data = d.get("data")
        if data is None:
            # 非交易日、或接口在这一天没有数据；两种情况都不许自己补
            raise PhaseDataError(
                f"{date} 的{'涨停' if kind == 'ZT' else '炸板'}池返回 data=null（非交易日或接口无数据）",
                missing=[f"{kind.lower()}_pool"])
        pool = data.get("pool") or []
        rows.extend(pool)
        if len(pool) < 1000:
            break
        page += 1
        if page > 20:
            raise PhaseDataError(f"{date} 的 {kind} 池分页超过 20 页，疑似接口异常")
    return rows


def derive(zt_rows, broken, prev_rows, date=None, prev_date=None):
    """纯函数：池子原始行 → 七项读数 + 三个原始计数。不联网，可离线自检。

    zt_rows    当日涨停池（每条含 lbc = 连板数）
    broken     当日炸板家数（整数）
    prev_rows  上一交易日涨停池
    """
    for name, val in (("zt_rows", zt_rows), ("prev_rows", prev_rows)):
        if not val:
            raise PhaseDataError(f"{name} 为空，无法判定（不给默认值）", missing=[name])

    lbc = [int(r.get("lbc") or 0) for r in zt_rows]
    if any(v <= 0 for v in lbc):
        # 这一条同时兜住「首板 + 二板 ≥ 涨停家数」的校验：每只涨停票连板数 ≥1，
        # 只要没有 0 或缺失，ge2 + fb 必然等于涨停家数。所以不再另设一条重复的等式校验。
        bad = [r.get("c") for r, v in zip(zt_rows, lbc) if v <= 0][:5]
        raise PhaseDataError(f"涨停池里连板数 ≤0 或缺失的记录（{bad}），字段口径可能变了",
                             missing=["lbc"])
    limit_up = len(zt_rows)
    ge2 = sum(1 for v in lbc if v >= 2)
    fb = sum(1 for v in lbc if v == 1)
    h = max(lbc)

    if broken is None:
        raise PhaseDataError("缺炸板家数（seal 的分母要用）", missing=["broken"])
    broken = int(broken)
    if broken < 0:
        raise PhaseDataError(f"炸板家数不能为负：{broken}")

    prev_lbc = [int(r.get("lbc") or 0) for r in prev_rows]
    if any(v <= 0 for v in prev_lbc):
        raise PhaseDataError("昨日涨停池连板数 ≤0，字段口径可能变了", missing=["prev_lbc"])
    prev_limit_up = len(prev_rows)
    prev_ge2 = sum(1 for v in prev_lbc if v >= 2)
    prev_h = max(prev_lbc)

    if prev_limit_up <= 0:
        raise PhaseDataError("昨日涨停家数为 0，promo 的分母为 0，不能算", missing=["prev_limit_up"])
    if limit_up + broken <= 0:
        raise PhaseDataError("涨停 + 炸板为 0，seal 的分母为 0，不能算", missing=["seal"])

    promo = round(ge2 / prev_limit_up, 4)     # 分母＝昨日涨停总家数，不是昨日首板
    seal = round(limit_up / (limit_up + broken), 4)  # 分母＝涨停 + 炸板，不是全市场

    return {
        "ge2": ge2, "fb": fb, "h": h, "promo": promo, "seal": seal,
        "prev_ge2": prev_ge2, "prev_h": prev_h,
        "raw": {"limit_up": limit_up, "broken": broken, "prev_limit_up": prev_limit_up,
                "prev_fb": sum(1 for v in prev_lbc if v == 1)},
        "date": date, "prev_date": prev_date,
    }


def fetch_phase_readings(date, lookback=20):
    """给一个交易日 'YYYYMMDD'，返回 judge() 的七项入参 + 三个原始计数。

    返回 dict：
        ge2/fb/h/promo/seal/prev_ge2/prev_h   ← 直接 ** 展开给 judge()
        raw = {limit_up, broken, prev_limit_up, prev_fb}   ← 反查用
        date / prev_date

    prev_ge2 与 prev_h 取自**上一交易日**的涨停池，不是「昨天减一天」的日历日。
    任何一项取不到 → PhaseDataError，绝不回退常量。
    """
    try:
        d0 = datetime.strptime(str(date), "%Y%m%d")
    except Exception:
        raise PhaseDataError(f"日期格式必须是 YYYYMMDD，收到 {date!r}")

    start = (d0 - timedelta(days=lookback)).strftime("%Y%m%d")
    end = (d0 + timedelta(days=3)).strftime("%Y%m%d")
    cal = trading_days(start, end)
    if date not in cal:
        raise PhaseDataError(f"{date} 不在交易日历里（非交易日或日历区间无数据）",
                             missing=["date"])
    i = cal.index(date)
    if i == 0:
        raise PhaseDataError(f"{date} 之前没有交易日，无法取前值（prev_ge2 / prev_h）",
                             missing=["prev_ge2", "prev_h"])
    prev_date = cal[i - 1]

    zt = _pool("ZT", date)
    zb = _pool("ZB", date)
    zt_prev = _pool("ZT", prev_date)
    return derive(zt, len(zb), zt_prev, date=date, prev_date=prev_date)


# ------------------------------------------------------------------ 打印 --
def format_readings(r):
    raw = r["raw"]
    lines = [
        f"交易日 {r['date']}（上一交易日 {r['prev_date']}）",
        "",
        "  ge2  = %-6d 二板及以上家数" % r["ge2"],
        "  fb   = %-6d 首板数" % r["fb"],
        "  h    = %-6d 最高连板高度" % r["h"],
        "  promo= %-6.4f 晋级率 = ge2 %d ÷ 昨日涨停 %d" % (r["promo"], r["ge2"], raw["prev_limit_up"]),
        "  seal = %-6.4f 封板率 = 涨停 %d ÷（涨停 %d + 炸板 %d）"
        % (r["seal"], raw["limit_up"], raw["limit_up"], raw["broken"]),
        "  prev_ge2 = %-4d 昨日二板及以上" % r["prev_ge2"],
        "  prev_h   = %-4d 昨日最高连板" % r["prev_h"],
        "",
        "  原始计数（反查用）：涨停 %d 家 / 炸板 %d 家 / 昨日涨停 %d 家（其中昨日首板 %d 家）"
        % (raw["limit_up"], raw["broken"], raw["prev_limit_up"], raw["prev_fb"]),
        "",
        "  两个分母：promo 用「昨日涨停 %d」不是「昨日首板 %d」；seal 用「涨停+炸板 %d」不是全市场。"
        % (raw["prev_limit_up"], raw["prev_fb"], raw["limit_up"] + raw["broken"]),
    ]
    return "\n".join(lines)


def _selftest():
    """离线自检：只用构造数据，钉住三个分母与两条不许兜底的路径。"""
    ok = True

    def case(name, cond, extra=""):
        nonlocal ok
        ok = ok and bool(cond)
        print(f"  {name:38s} {'PASS' if cond else 'FAIL'} {extra}")

    # 11-27 真实读数的骨架：417 涨停（29 只二板及以上 / 388 首板，最高 6 连板），
    # 炸板 42，昨日（11-26）涨停 65（其中首板 51）。构造连板序列而非逐票罗列。
    lbc_today = [6] + [2] * 28 + [1] * 388
    lbc_prev = [5] + [2] * 13 + [1] * 51
    zt = [{"c": str(i), "lbc": v} for i, v in enumerate(lbc_today)]
    prev = [{"c": str(i), "lbc": v} for i, v in enumerate(lbc_prev)]

    r = derive(zt, 42, prev, date="20261127", prev_date="20261126")
    case("ge2=29", r["ge2"] == 29, f"实际 {r['ge2']}")
    case("fb=388", r["fb"] == 388, f"实际 {r['fb']}")
    case("h=6", r["h"] == 6, f"实际 {r['h']}")
    case("promo=0.4462（分母 65 昨日涨停）", r["promo"] == 0.4462, f"实际 {r['promo']}")
    case("seal=0.9085（分母 417+42）", r["seal"] == 0.9085, f"实际 {r['seal']}")
    case("prev_ge2=14", r["prev_ge2"] == 14, f"实际 {r['prev_ge2']}")
    case("prev_h=5", r["prev_h"] == 5, f"实际 {r['prev_h']}")
    case("原始计数 417/42/65", r["raw"]["limit_up"] == 417 and r["raw"]["broken"] == 42
         and r["raw"]["prev_limit_up"] == 65,
         f"实际 {r['raw']['limit_up']}/{r['raw']['broken']}/{r['raw']['prev_limit_up']}")

    # 分母取错的对照：错用昨日首板 → 0.5686；错用全市场 → 0.0716。两者都必须不等于正确值
    wrong_promo = round(29 / 51, 4)
    wrong_seal = round(417 / 5826, 4)
    case("分母取错会算出 0.5686 ≠ 0.4462", wrong_promo != r["promo"], f"{wrong_promo}")
    case("分母取错会算出 0.0716 ≠ 0.9085", wrong_seal != r["seal"], f"{wrong_seal}")

    # 不许兜底：空池 / 缺炸板 / 连板数缺失 / 日期格式（全部离线，不联网）
    for label, fn in (
        ("当日涨停池为空 → 抛错", lambda: derive([], 42, prev)),
        ("昨日涨停池为空 → 抛错", lambda: derive(zt, 42, [])),
        ("缺炸板家数 → 抛错", lambda: derive(zt, None, prev)),
        ("有记录连板数缺失 → 抛错", lambda: derive(zt + [{"c": "x"}], 42, prev)),
        ("日期格式错 → 抛错", lambda: fetch_phase_readings("2026-11-27")),
    ):
        try:
            fn()
            case(label, False, "未拦截")
        except PhaseDataError as exc:
            case(label, True, f"（{str(exc)[:28]}…）")

    print("\n" + ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    date = None
    if "--date" in sys.argv:
        date = sys.argv[sys.argv.index("--date") + 1]
    if not date:
        print(__doc__)
        raise SystemExit(2)
    try:
        res = fetch_phase_readings(date)
    except PhaseDataError as exc:
        print(f"取数失败：{exc}", file=sys.stderr)
        if exc.missing:
            print(f"  缺项：{exc.missing}", file=sys.stderr)
        raise SystemExit(1)
    if "--json" in sys.argv:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_readings(res))
