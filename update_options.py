"""
期权数据抓取模块 - IV/PCR/到期倒计时/波动率微笑/期限结构/IV历史累积
数据源:
  上交所(510050/510300/510500/588000): akshare option_sse_codes_sina + option_sse_greeks_sina(自带IV)
  中金所(000852 中证1000期权): option_cffex_zz1000_spot_sina(T型报价, IV用BS反推)
  大商所(I0 铁矿石期权): option_commodity_contract_table_sina(T型报价, IV用Black-76反推)
输出:
  kline_data/options/{code}_snapshot.json   当前快照(每轮覆盖)
  kline_data/options/iv_history/{code}.json IV/PCR历史(每日一条, 当日覆盖式更新)
用法: python3 update_options.py   (建议在 update_data_pages.py 之后跑, K线文件最新)
"""
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta

import akshare as ak
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "kline_data")
OPT_DIR = os.path.join(DATA_DIR, "options")
HIST_DIR = os.path.join(OPT_DIR, "iv_history")
os.makedirs(HIST_DIR, exist_ok=True)

BJ_TZ = __import__("datetime").timezone(timedelta(hours=8))
RISK_FREE = 0.015  # 无风险利率(IV反推用)

# 有期权的标的: code -> 数据源
OPTION_TARGETS = {
    "510050": {"ex": "sse", "sse_sym": "50ETF"},
    "510300": {"ex": "sse", "sse_sym": "300ETF"},
    "510500": {"ex": "sse", "sse_sym": "500ETF"},
    "588000": {"ex": "sse", "sse_sym": "科创50"},
    "159915": {"ex": "szse"},
    "000852": {"ex": "cffex"},
    "I0": {"ex": "dce"},
}


def bj_now():
    return datetime.now(BJ_TZ)


def to_float(v):
    """清洗 '1,234.5' / '18.50%' / '-' 等格式为 float, 失败返回 None"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace("%", "")
    if s in ("", "-", "--", "nan", "None"):
        return None
    try:
        f = float(s)
        return f if f == f else None  # 过滤 NaN
    except ValueError:
        return None


# ============ BS/Black-76 定价与 IV 反推 ============
def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(S, K, T, r, sigma, is_call, fut=False):
    if T <= 0:
        return (max(S - K, 0.0) if is_call else max(K - S, 0.0))
    d1 = (math.log(S / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if fut:      # Black-76: 以标的期货价 F 为基准, 贴现到现值
        if is_call:
            return math.exp(-r * T) * (S * norm_cdf(d1) - K * norm_cdf(d2))
        return math.exp(-r * T) * (K * norm_cdf(-d2) - S * norm_cdf(-d1))
    if is_call:
        return S * norm_cdf(d1) - math.exp(-r * T) * K * norm_cdf(d2)
    return math.exp(-r * T) * K * norm_cdf(-d2) - S * norm_cdf(-d1)


def implied_vol(price, S, K, T, r, is_call, fut=False):
    """二分法反推隐含波动率(%), 无解返回 None"""
    if price is None or price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    lo, hi = 0.005, 3.0
    # 最低波动率下价格仍高于市价 → 无解(负时间价值)
    if bs_price(S, K, T, r, lo, is_call, fut) > price:
        return None
    if bs_price(S, K, T, r, hi, is_call, fut) < price:
        return None
    for _ in range(50):
        mid = (lo + hi) / 2
        if bs_price(S, K, T, r, mid, is_call, fut) > price:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-5:
            break
    return round((lo + hi) / 2 * 100, 2)


# ============ 到期日规则 ============
def third_friday(y, m):
    """中金所: 到期月份第三个星期五(遇假日顺延, 此处近似)"""
    import calendar
    fridays = [d for d in range(1, calendar.monthrange(y, m)[1] + 1)
               if datetime(y, m, d).weekday() == 4]
    return datetime(y, m, fridays[2]).date()


def nth_workday(y, m, n):
    """某月第 n 个工作日(不剔除法定节假日, 与交易所日历误差 1~2 天)"""
    import calendar
    cnt = 0
    for d in range(1, calendar.monthrange(y, m)[1] + 1):
        if datetime(y, m, d).weekday() < 5:
            cnt += 1
            if cnt == n:
                return datetime(y, m, d).date()
    return None


def dce_expiry(y, m):
    """大商所商品期权最后交易日: 交割月前一个月的第 n 个交易日

    2024-11 大商所公告将最后交易日由"第5个交易日"延后至"第12个交易日",
    自 2501 合约起施行(实测 i2501→2024-12-17、i2505→2025-04-17、i2509→2025-08-18
    均与 12 个交易日吻合)。m 为标的期货的交割月份。
    """
    n = 12 if y * 100 + m >= 2501 else 5
    ey, em = (y - 1, 12) if m == 1 else (y, m - 1)
    return nth_workday(ey, em, n)


# ============ 标的现价与 HV ============
def load_closes(code, n=280):
    path = os.path.join(DATA_DIR, f"{code}_daily.json")
    try:
        with open(path, encoding="utf-8") as f:
            arr = json.load(f)
        return [r["close"] for r in arr if r.get("close")]
    except Exception:
        return []


def calc_hv(closes):
    """20日年化历史波动率(%) 及其在近250日的分位数(0-100)"""
    import statistics
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i - 1] > 0]
    if len(rets) < 21:
        return None, None
    win = 20
    hvs = [statistics.pstdev(rets[i - win:i]) * math.sqrt(252) * 100
           for i in range(win, len(rets) + 1)]
    hv20 = hvs[-1]
    sample = hvs[-250:]
    pct = round(sum(1 for x in sample if x <= hv20) / len(sample) * 100, 0)
    return round(hv20, 2), int(pct)


def underlying_spot(code):
    """标的现价: 优先K线最后一根(同轮已含实时当日bar), 失败返回 None"""
    closes = load_closes(code)
    return closes[-1] if closes else None


# ============ 上交所: 逐合约 greeks(自带IV) ============
def next_months(n=6):
    """当月起 n 个 YYYYMM"""
    today = bj_now().date()
    out = []
    y, m = today.year, today.month
    for _ in range(n):
        out.append(f"{y}{m:02d}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def sse_expiry_fallback(month):
    """上交所ETF期权到期日规则: 合约月第4个周三(遇节假日顺延)。
    仅在 expire_day 接口失败时兜底, 用于保证每个有效月份都有到期日。"""
    y, m = int(month[:4]), int(month[4:])
    first = datetime(y, m, 1).date()
    offset = (2 - first.weekday()) % 7      # 当月第一个周三
    return first + timedelta(days=offset + 21)


def fetch_sse_option(code, sse_sym):
    calls_all, puts_all, expiries = {}, {}, []
    today = bj_now().date()
    for m in next_months(6):
        exp_date = None
        try:
            ed = ak.option_sse_expire_day_sina(trade_date=m, symbol=sse_sym)
            if ed is not None and len(ed) > 0 and ed[0]:
                exp_date = str(ed[0])[:10]
        except Exception:
            exp_date = None
        try:
            exp = datetime.strptime(exp_date, "%Y-%m-%d").date()
        except Exception:
            exp = sse_expiry_fallback(m)
            exp_date = exp.isoformat()
        if exp < today:
            # 已到期月份(行情源偶尔仍返回旧合约), 直接跳过, 避免 near_month 指向无到期日的月份
            continue
        try:
            c = ak.option_sse_codes_sina(symbol="看涨期权", trade_date=m, underlying=code)
            p = ak.option_sse_codes_sina(symbol="看跌期权", trade_date=m, underlying=code)
        except Exception:
            continue
        if c is None or p is None or (c.empty and p.empty):
            continue
        for _, r in c.iterrows():
            calls_all[str(r["期权代码"])] = m
        for _, r in p.iterrows():
            puts_all[str(r["期权代码"])] = m
        expiries.append({"month": m, "expiry": exp_date, "days_left": (exp - today).days})
    if not calls_all:
        raise RuntimeError("no sse contracts")

    # 逐合约 greeks(含IV/成交量和行权价)
    greeks = {}
    for oc in {**calls_all, **puts_all}:
        try:
            g = ak.option_sse_greeks_sina(symbol=oc)
            if g is None or g.empty:
                continue
            d = dict(zip(g.iloc[:, 0], g.iloc[:, 1]))
            iv = to_float(d.get("隐含波动率"))
            if iv is not None and iv < 3:  # 新浪返回小数形式(0.19=19%), 转百分比
                iv = round(iv * 100, 2)
            greeks[oc] = {
                "month": calls_all.get(oc) or puts_all.get(oc),
                "k": to_float(d.get("行权价")),
                "iv": iv,
                "vol": to_float(d.get("成交量")) or 0,
                "price": to_float(d.get("最新价")),
                "delta": to_float(d.get("Delta")),
            }
        except Exception:
            continue

    return build_snapshot(code, expiries, calls_all, puts_all, greeks, iv_source="sina_greeks")


# ============ 深交所: 合约主表 + 新浪实时报价, IV 用 BS 反推 ============
def fetch_szse_quotes(codes):
    """批量拉取深交所期权实时报价(新浪, sz+8位合约编码), 返回 {code: {price, vol}}"""
    out = {}
    for i in range(0, len(codes), 60):
        chunk = codes[i:i + 60]
        r = None
        for attempt in range(3):
            try:
                r = requests.get("https://hq.sinajs.cn/list=" + ",".join("sz" + c for c in chunk),
                                 headers={"Referer": "https://finance.sina.com.cn"}, timeout=15)
                r.encoding = "gbk"
                break
            except Exception:
                r = None
                time.sleep(1.0 * (attempt + 1))
        if r is None:
            continue
        for line in r.text.splitlines():
            m = re.search(r'hq_str_sz(\d{8})="([^"]*)"', line)
            if not m:
                continue
            f = m.group(2).split(",")
            if len(f) < 9:
                continue
            price = to_float(f[3])
            out[m.group(1)] = {"price": price if price and price > 0 else None,
                               "vol": to_float(f[8]) or 0}
    return out


def fetch_szse_option(code):
    """深交所ETF期权(创业板ETF 159915): 合约主表取 option_current_day_szse,
    实时价/成交量用新浪报价, IV 用 BS 反推(ETF期权为欧式)。"""
    df = None
    for attempt in range(3):
        try:
            df = ak.option_current_day_szse()
            if df is not None and not df.empty:
                break
        except Exception:
            df = None
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    if df is None or df.empty:
        raise RuntimeError("no szse contracts")
    sub = df[df["合约代码"].astype(str).str.startswith(code)]
    if sub.empty:
        raise RuntimeError("no szse contracts")
    S = underlying_spot(code)
    if not S:
        raise RuntimeError("no underlying spot")
    today = bj_now().date()
    rows = []
    for _, r in sub.iterrows():
        try:
            exp = datetime.strptime(str(r["到期日"])[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        days = (exp - today).days
        if days < 0:
            continue
        rows.append({
            "code": str(r["合约编码"]), "k": to_float(r["行权价"]),
            "is_call": str(r["合约类型"]).strip() == "认购",
            "exp": exp, "days": days,
            "oi": to_float(r["合约总持仓"]) or 0,
        })
    if not rows:
        raise RuntimeError("no szse contracts")
    quotes = fetch_szse_quotes([x["code"] for x in rows])
    months_out, chains = [], {}
    for x in rows:
        if not x["k"]:
            continue
        q = quotes.get(x["code"]) or {}
        price = q.get("price")
        T = max(x["days"], 0) / 365.0
        iv = implied_vol(price, S, x["k"], T, RISK_FREE, x["is_call"])
        ym = x["exp"].strftime("%Y%m")
        ch = chains.setdefault(ym, {"expiry": x["exp"].isoformat(), "days_left": x["days"],
                                    "calls": [], "puts": []})
        item = {"k": x["k"], "price": price, "iv": iv, "vol": q.get("vol", 0),
                "oi": x["oi"], "code": x["code"]}
        (ch["calls"] if x["is_call"] else ch["puts"]).append(item)
        if ym not in months_out:
            months_out.append(ym)
    if not months_out:
        raise RuntimeError("no szse chains")
    return assemble_from_chains(code, months_out, chains, iv_source="bs")


# ============ 中金所/大商所: T型报价 + BS反推IV ============
def parse_tquote(df, is_call, iv_fn):
    """把 T 型报价 DataFrame 解析为 [{k, price, oi, iv}] 列表(剔除无效行)
    注: CFFEX/DCE T型报价无成交量列, 只有持仓量(oi); PCR 只能用持仓量口径"""
    cpre = "看涨合约" if is_call else "看跌合约"
    if f"{cpre}-标识" in df.columns:
        idcol = f"{cpre}-标识"
    elif f"{cpre}-看涨期权合约" in df.columns:
        idcol = f"{cpre}-看涨期权合约"
    else:
        idcol = f"{cpre}-看跌期权合约"
    rows = []
    for _, r in df.iterrows():
        k = to_float(r["行权价"])
        bid, ask = to_float(r[f"{cpre}-买价"]), to_float(r[f"{cpre}-卖价"])
        last = to_float(r[f"{cpre}-最新价"])
        oi = to_float(r[f"{cpre}-持仓量"])
        price = (bid + ask) / 2 if bid and ask and bid > 0 and ask > 0 else last
        if k is None:
            continue
        rows.append({"k": k, "price": price, "oi": oi or 0,
                     "iv": iv_fn(price, k, is_call), "code": str(r.get(idcol, ""))})
    return rows


def fetch_cffex_option(code):
    symbols = sorted(ak.option_cffex_zz1000_list_sina().get("中证1000指数", []))
    if not symbols:
        raise RuntimeError("no cffex months")
    S = underlying_spot(code)
    if not S:
        raise RuntimeError("no underlying spot")
    months_out, chains = [], {}
    for sym in symbols:
        ym = sym.replace("mo", "")
        exp = third_friday(2000 + int(ym[:2]), int(ym[2:]))
        T = max((exp - bj_now().date()).days, 0) / 365.0
        try:
            df = ak.option_cffex_zz1000_spot_sina(symbol=sym)
        except Exception:
            continue
        if df is None or df.empty:
            continue
        iv_fn = lambda price, k, c: implied_vol(price, S, k, T, RISK_FREE, c)
        calls = parse_tquote(df, True, iv_fn)
        puts = parse_tquote(df, False, iv_fn)
        chains[ym] = {"expiry": exp.isoformat(), "days_left": (exp - bj_now().date()).days,
                      "calls": calls, "puts": puts}
        months_out.append(ym)
    return assemble_from_chains(code, months_out, chains, iv_source="bs")


def fetch_dce_option(code):
    contracts = []
    try:
        df = ak.option_commodity_contract_sina(symbol="铁矿石期权")
        contracts = sorted(df["合约"].astype(str).tolist())
    except Exception:
        raise RuntimeError("no dce contracts")
    S = underlying_spot(code)
    if not S:
        raise RuntimeError("no underlying spot")
    months_out, chains = [], {}
    for c in contracts:
        ym = c.replace("i", "")
        # 大商所: 到期日 = 交割月前第一月的第 n 个交易日(2501 起 n=12, 之前 n=5)
        y, m = 2000 + int(ym[:2]), int(ym[2:])
        exp = dce_expiry(y, m)
        if not exp:
            continue
        T = max((exp - bj_now().date()).days, 0) / 365.0
        try:
            df = ak.option_commodity_contract_table_sina(symbol="铁矿石期权", contract=c)
        except Exception:
            continue
        if df is None or df.empty:
            continue
        iv_fn = lambda price, k, cs: implied_vol(price, S, k, T, RISK_FREE, cs, fut=True)
        calls = parse_tquote(df, True, iv_fn)
        puts = parse_tquote(df, False, iv_fn)
        chains[ym] = {"expiry": exp.isoformat(), "days_left": (exp - bj_now().date()).days,
                      "calls": calls, "puts": puts}
        months_out.append(ym)
    return assemble_from_chains(code, months_out, chains, iv_source="bs")


# ============ 汇总: ATM/PCR/微笑/期限结构 ============
def chain_metrics(calls, puts, S):
    """单月链: ATM IV、PCR、微笑"""
    if not calls or not puts:
        return None
    vol_c = sum(c.get("vol", 0) or 0 for c in calls)
    vol_p = sum(p.get("vol", 0) or 0 for p in puts)
    oi_c = sum(c["oi"] for c in calls)
    oi_p = sum(p["oi"] for p in puts)
    pcr_vol = round(vol_p / vol_c, 3) if vol_c else None
    pcr_oi = round(oi_p / oi_c, 3) if oi_c else None
    # ATM: 行权价最接近现价
    atm_k = min((c["k"] for c in calls), key=lambda k: abs(k - S), default=None)
    atm_c = next((c for c in calls if c["k"] == atm_k), None)
    atm_p = next((p for p in puts if p["k"] == atm_k), None)
    ivs = [x["iv"] for x in (atm_c, atm_p) if x and x["iv"]]
    atm_iv = round(sum(ivs) / len(ivs), 2) if ivs else None
    # 微笑: 按行权价升序, put_iv 与 strikes 严格对齐(无值填 null)
    ks = [c["k"] for c in calls if c["iv"] is not None]
    civs = [c["iv"] for c in calls if c["iv"] is not None]
    pmap = {p["k"]: p["iv"] for p in puts if p["iv"] is not None}
    pivs = [pmap.get(k) for k in ks]
    smile = {"strikes": ks, "call_iv": civs, "put_iv": pivs}
    # ATM附近 ±4 档链条
    ks_all = sorted({c["k"] for c in calls})
    try:
        idx = ks_all.index(atm_k)
    except ValueError:
        idx = len(ks_all) // 2
    near = ks_all[max(0, idx - 4): idx + 5]
    atm_chain = []
    for k in near:
        cc = next((c for c in calls if c["k"] == k), {})
        pp = next((p for p in puts if p["k"] == k), {})
        atm_chain.append({
            "k": k,
            "call": {f: cc.get(f) for f in ("code", "price", "iv", "delta", "vol", "oi")},
            "put": {f: pp.get(f) for f in ("code", "price", "iv", "vol", "oi")},
        })
    return {"atm_k": atm_k, "atm_iv": atm_iv, "pcr_vol": pcr_vol, "pcr_oi": pcr_oi,
            "smile": smile, "atm_chain": atm_chain}


# 固定期限ATM IV: 选到期天数落在 [15,45] 且最接近30天的月份, 避免末日轮IV失真
# 注: 与 backfill_iv.py 的口径必须一致, 否则历史分位与实时值不可比
IV_TENOR_MIN, IV_TENOR_MAX, IV_TENOR_TARGET = 15, 45, 30


def pick_atm_iv(term_structure):
    """从期限结构中挑"约30天"的 ATM IV; 无合适月份时回退最近月。
    返回 (atm_iv, month, days_left)"""
    cands = [t for t in term_structure
             if t.get("atm_iv") and t.get("days_left") is not None
             and IV_TENOR_MIN <= t["days_left"] <= IV_TENOR_MAX]
    if cands:
        t = min(cands, key=lambda x: abs(x["days_left"] - IV_TENOR_TARGET))
        return t["atm_iv"], t.get("month"), t["days_left"]
    t = next((x for x in term_structure if x.get("atm_iv")), None)
    if t:
        return t["atm_iv"], t.get("month"), t.get("days_left")
    return None, None, None


def assemble_from_chains(code, months, chains, iv_source):
    # 只保留到期日可解析且未到期的月份, 防止 expiries/near_month 出现 None 导致前端显示 "null天"
    months = [ym for ym in months
              if chains.get(ym) and chains[ym].get("expiry")
              and chains[ym].get("days_left") is not None
              and chains[ym]["days_left"] >= 0]
    spot = underlying_spot(code)
    term, expiries = [], []
    for ym in months:
        ch = chains[ym]
        expiries.append({"month": ym, "expiry": ch["expiry"], "days_left": ch["days_left"]})
    term_structure, smile_near, atm_chain_near = [], [], []
    for ym in months[:4]:
        ch = chains[ym]
        m = chain_metrics(ch["calls"], ch["puts"], spot)
        if not m:
            continue
        term_structure.append({"month": ym, "expiry": ch["expiry"],
                               "days_left": ch["days_left"], "atm_iv": m["atm_iv"],
                               "pcr_vol": m["pcr_vol"], "pcr_oi": m["pcr_oi"]})
    # 微笑与ATM链只取最近月
    near_metrics, smile_near = None, []
    for ym in months:
        ch = chains[ym]
        m = chain_metrics(ch["calls"], ch["puts"], spot)
        if not m:
            continue
        smile_near = [{"month": ym, "expiry": ch["expiry"], **m["smile"]}]
        atm_chain_near = m["atm_chain"]
        near_metrics = m
        break
    atm_chain_near = near_metrics["atm_chain"] if near_metrics else []
    pcr_vol = next((t["pcr_vol"] for t in term_structure if t["pcr_vol"]), None)
    pcr_oi = next((t["pcr_oi"] for t in term_structure if t["pcr_oi"]), None)
    atm_iv, atm_iv_month, atm_iv_days = pick_atm_iv(term_structure)
    closes = load_closes(code)
    hv20, hv_pct = calc_hv(closes)
    snap = {
        "code": code,
        "updated_at": bj_now().strftime("%Y-%m-%d %H:%M:%S"),
        "spot": spot,
        "iv_source": iv_source,
        "atm_iv": atm_iv,
        "atm_iv_month": atm_iv_month, "atm_iv_days": atm_iv_days,
        "hv20": hv20, "hv20_pct": hv_pct,
        "iv_hv_ratio": round(atm_iv / hv20, 3) if atm_iv and hv20 else None,
        "pcr_vol": pcr_vol, "pcr_oi": pcr_oi,
        "expiries": expiries,
        "near_month": {"month": smile_near[0]["month"], "expiry": smile_near[0]["expiry"],
                       "atm_k": near_metrics["atm_k"], "chain": atm_chain_near} if smile_near and near_metrics else None,
        "smile": smile_near,
        "term_structure": term_structure,
    }
    return snap


def build_snapshot(code, expiries, calls_all, puts_all, greeks, iv_source):
    """SSE: 用 greeks dict 组装(与 assemble_from_chains 同构)"""
    spot = underlying_spot(code)
    months = sorted({g["month"] for g in greeks.values() if g["month"]})
    expiry_map = {e["month"]: e for e in expiries}
    chains = {}
    for ym in months:
        calls = [{**greeks[oc], "oi": 0, "code": oc} for oc, m in calls_all.items() if m == ym and oc in greeks]
        puts = [{**greeks[oc], "oi": 0, "code": oc} for oc, m in puts_all.items() if m == ym and oc in greeks]
        if not calls or not puts:
            continue
        e = expiry_map.get(ym, {})
        chains[ym] = {"expiry": e.get("expiry"), "days_left": e.get("days_left"),
                      "calls": calls, "puts": puts}
    # SSE 的 chain_metrics 需要 price 字段(已有)
    snap = assemble_from_chains(code, months, chains, iv_source)
    return snap


# ============ IV 长期分位 ============
IV_PCT_MIN_SAMPLE = 20   # 样本不足20个交易日时分位不参与提示(避免噪声)


def iv_percentile(code, atm_iv, today):
    """当前 ATM IV 在本标的 IV 历史(逐日累积)中的分位(0-100)。
    返回 (分位 或 None, 样本天数)。样本 < IV_PCT_MIN_SAMPLE 时分位返回 None。
    注: 历史来自 iv_history 逐日累积, 上线时间尚短, 故同时回传样本天数供前端标注。
    """
    if atm_iv is None:
        return None, 0
    path = os.path.join(HIST_DIR, f"{code}.json")
    vals = []
    try:
        with open(path, encoding="utf-8") as f:
            for r in json.load(f):
                v = r.get("atm_iv")
                if v is not None and r.get("date") != today:
                    vals.append(v)
    except Exception:
        vals = []
    if not vals:
        return None, 0
    pct = round(sum(1 for x in vals if x <= atm_iv) / len(vals) * 100, 0)
    return (int(pct) if len(vals) >= IV_PCT_MIN_SAMPLE else None), len(vals)


# ============ IV 历史累积 ============
def append_history(code, snap):
    path = os.path.join(HIST_DIR, f"{code}.json")
    hist = []
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                hist = json.load(f)
        except Exception:
            hist = []
    today = bj_now().strftime("%Y-%m-%d")
    if snap.get("atm_iv") is None:
        return  # 无有效IV不写历史
    entry = {"date": today, "atm_iv": snap["atm_iv"],
             "pcr_vol": snap.get("pcr_vol"), "iv_hv_ratio": snap.get("iv_hv_ratio"),
             "hv20": snap.get("hv20"), "iv_pct": snap.get("iv_pct"),
             "iv_pct_n": snap.get("iv_pct_n")}
    if hist and hist[-1].get("date") == today:
        hist[-1] = entry  # 盘中多轮: 当日覆盖为最新
    else:
        hist.append(entry)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False)


# ============ 主流程 ============
def run_one(code, cfg):
    if cfg["ex"] == "sse":
        snap = fetch_sse_option(code, cfg["sse_sym"])
    elif cfg["ex"] == "szse":
        snap = fetch_szse_option(code)
    elif cfg["ex"] == "cffex":
        snap = fetch_cffex_option(code)
    else:
        snap = fetch_dce_option(code)
    # IV 长期分位: 与历史累积样本比较(样本不足时置 None, 由前端标注样本天数)
    today = bj_now().strftime("%Y-%m-%d")
    snap["iv_pct"], snap["iv_pct_n"] = iv_percentile(code, snap.get("atm_iv"), today)
    path = os.path.join(OPT_DIR, f"{code}_snapshot.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    append_history(code, snap)
    size_kb = round(os.path.getsize(path) / 1024, 1)
    pcr = snap.get("pcr_vol") if snap.get("pcr_vol") else snap.get("pcr_oi")
    pcr_label = "PCR量" if snap.get("pcr_vol") else "PCR仓"
    pct_txt = f" 分位={snap['iv_pct']}%(n={snap['iv_pct_n']})" if snap.get("iv_pct") is not None \
        else f" 分位=样本不足(n={snap['iv_pct_n']})"
    print(f"  [{code}] IV={snap.get('atm_iv')} HV={snap.get('hv20')} {pcr_label}={pcr} "
          f"IV/HV={snap.get('iv_hv_ratio')}{pct_txt} "
          f"距到期={snap['expiries'][0]['days_left'] if snap.get('expiries') else '-'}天 ({size_kb}KB)")


def main():
    from concurrent.futures import ThreadPoolExecutor, as_completed
    failed = []
    # 6 个标的并发抓取: 串行时上交所 4 个 ETF 期权会吃掉全部超时预算,
    # 导致排在后面的科创50/中证1000/铁矿石永远轮不到(2026-12-02 现象)。
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(run_one, code, cfg): code for code, cfg in OPTION_TARGETS.items()}
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                fut.result()
            except Exception as e:
                failed.append(code)
                print(f"  [{code}] 失败: {str(e)[:80]}")
    if failed:
        print(f"[期权] 失败标的: {failed}")
    # 期权快照更新后重算复盘报告, 让 IV/HV 等提示反映本轮最新数据
    try:
        from update_data_pages import generate_review
        generate_review()
    except Exception as e:
        print(f"[期权] 复盘报告生成失败: {str(e)[:80]}")
    # 至少成功一半才算通过(护栏)
    if len(failed) >= len(OPTION_TARGETS):
        print("[期权] 全部失败, 退出码1")
        sys.exit(1)


if __name__ == "__main__":
    main()
