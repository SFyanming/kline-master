# -*- coding: utf-8 -*-
"""
K线大师 · 实时行情版（自包含）
=================================
学员输入股票代码/名称 -> 后端拉免费公开行情 -> pandas 计算全套指标
-> 规则引擎实现「6 模块」分析报告（对齐用户原始 spec）-> matplotlib 自绘 K 线图
-> 红色报告 HTML。全程零 API Key、零费用、可扛高并发。
"""
import os
import io
import re
import json
import time
import base64
import datetime

import numpy as np
import pandas as pd
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.patches import Rectangle

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# 图表中文字体：服务器已装 fonts-noto-cjk；找不到则静默回退（仅影响图注，不影响出图）
def _setup_cjk_font():
    _cands = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
    ]
    from matplotlib import font_manager as fm
    for _p in _cands:
        if not os.path.exists(_p):
            continue
        try:
            fm.fontManager.addfont(_p)
            plt.rcParams["font.family"] = fm.FontProperties(fname=_p).get_name()
            plt.rcParams["axes.unicode_minus"] = False
            return True
        except Exception:
            continue
    return False


CJK_FONT_OK = _setup_cjk_font()

CACHE_DIR = os.path.join(BASE_DIR, ".cache")
os.makedirs(CACHE_DIR, exist_ok=True)
STOCK_LIST_CACHE = os.path.join(CACHE_DIR, "stock_list.json")

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn",
}


# 0. 名称检索（腾讯 smartbox 优先 / 新浪 suggest3 兜底）
#    东财 push2 在云服务器被拦截，故名称解析走这两个源，并做 1 小时内存缓存抗并发。
NAME_RESOLVE_CACHE = {}
NAME_CACHE_TTL = 3600


def _unescape_u(s: str) -> str:
    """解码 \\uXXXX 转义（腾讯 smartbox 返回的是 JS 字面量）"""
    try:
        return json.loads('"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"')
    except Exception:
        return s


def _search_tencent(q: str):
    """腾讯 smartbox：v_hint="sz~002594~比亚迪~byd~GP-A^hk~01211~..."，仅取 A 股"""
    r = requests.get(
        "https://smartbox.gtimg.cn/s3/",
        params={"q": q, "t": "all"},
        headers={"User-Agent": UA["User-Agent"]},
        timeout=10,
    )
    m = re.search(r'v_hint="([^"]*)"', r.content.decode("utf-8", "ignore"))
    if not m or not m.group(1) or m.group(1) == "N":
        return []
    out = []
    for item in m.group(1).split("^"):
        f = item.split("~")
        if len(f) < 5:
            continue
        mkt, code, typ = f[0], f[1], f[4]
        if mkt not in ("sh", "sz", "bj") or not re.match(r"^\d{6}$", code):
            continue
        if typ not in ("GP-A", "GP-B"):     # 排除港股/美股/基金/指数
            continue
        out.append({"symbol": mkt + code, "code": code, "name": _unescape_u(f[2])})
    return out


def _search_sina(q: str):
    """新浪 suggest3：var sug="比亚迪,11,002594,sz002594,...;..."（GBK），类型 11/12 = A 股"""
    r = requests.get(
        "https://suggest3.sinajs.cn/suggest/",
        params={"type": "11,12", "key": q, "name": "sug"},
        headers=UA,
        timeout=10,
    )
    m = re.search(r'"(.*)"', r.content.decode("gbk", "ignore"), re.S)
    if not m:
        return []
    out = []
    for item in m.group(1).split(";"):
        f = item.split(",")
        if len(f) < 4 or f[1] not in ("11", "12"):
            continue
        sym = f[3].strip().lower()
        if re.match(r"^(sh|sz|bj)\d{6}$", sym):
            out.append({"symbol": sym, "code": f[2].strip(), "name": f[0].strip()})
    return out


# 1. 代码解析：支持 6 位代码 / sh600519 / 中文名称
def resolve_symbol(q: str):
    q = (q or "").strip()
    if not q:
        raise ValueError("请输入股票代码或名称")
    if re.match(r"^(sh|sz|bj)\d{6}$", q.lower()):
        return q.lower()
    if re.match(r"^\d{6}$", q):
        code = q
        if code.startswith(("60", "68", "90")):
            return "sh" + code
        if code.startswith(("00", "30", "20")):
            return "sz" + code
        if code.startswith(("4", "8")):
            return "bj" + code
        return "sh" + code
    # —— 中文名称 / 拼音模糊检索 ——
    # 说明：东财 push2 在云服务器被防火墙拦截（TCP 不通），所以名称检索
    # 不再依赖 load_stock_list()，改为「腾讯 smartbox」优先 +「新浪 suggest3」兜底。
    key = q.lower()
    cached = NAME_RESOLVE_CACHE.get(key)
    if cached and time.time() - cached[0] < NAME_CACHE_TTL:
        return cached[1]

    cands = []
    for fn in (_search_tencent, _search_sina):
        try:
            cands = fn(q)
        except Exception:
            cands = []
        if cands:
            break
    if not cands:
        lst = load_stock_list()          # push2 若恢复可用，仍作最后兜底
        if lst:
            cands = [{"symbol": it["symbol"], "code": it["code"], "name": it["name"]}
                     for it in lst if q in it["name"]]

    if not cands:
        raise ValueError("未找到股票：%s（请确认名称，或改用 6 位代码）" % q)

    exact = [c for c in cands if c["name"] == q]
    pick = (exact or cands)[0]           # 完全同名优先，否则取相关度最高的第一个
    NAME_RESOLVE_CACHE[key] = (time.time(), pick["symbol"])
    return pick["symbol"]


def load_stock_list():
    """全量 A 股代码表（东财免费接口），本地缓存 24h。"""
    if os.path.exists(STOCK_LIST_CACHE):
        if time.time() - os.path.getmtime(STOCK_LIST_CACHE) < 86400:
            try:
                return json.load(open(STOCK_LIST_CACHE, encoding="utf-8"))
            except Exception:
                pass
    try:
        url = "https://push2.eastmoney.com/api/qt/clist/get"
        params = {
            "pn": "1", "pz": "6000",
            "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
            "fields": "f12,f14,f100",
        }
        r = requests.get(url, params=params, headers=UA, timeout=8)
        data = r.json().get("data", {}).get("diff", [])
        lst = []
        for d in data:
            code = str(d.get("f12", ""))
            name = str(d.get("f14", ""))
            ind = str(d.get("f100") or "")
            if not code or not name:
                continue
            mkt = ("sh" if code.startswith(("60", "68", "90"))
                   else "sz" if code.startswith(("00", "30"))
                   else "bj")
            lst.append({"symbol": mkt + code, "code": code, "name": name, "industry": ind})
        json.dump(lst, open(STOCK_LIST_CACHE, "w", encoding="utf-8"), ensure_ascii=False)
        return lst
    except Exception:
        return []


# 2. 行情拉取（新浪免费接口，无需 Key）
def _kline_tencent(symbol: str, datalen: int):
    """腾讯日K兜底（新浪封服务器 IP 时自动切换）。
    腾讯行序：[日期, 开, 收, 高, 低, 量(手)]；新浪为 [日期,开,高,低,收,量(股)]，量要 ×100 对齐口径。"""
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    params = {"param": "%s,day,,,%d,qfq" % (symbol, max(datalen, 320))}
    r = requests.get(url, params=params, headers=UA, timeout=15)
    js = r.json()
    d = (js.get("data") or {}).get(symbol) or {}
    arr = d.get("qfqday") or d.get("day") or []
    if not arr:
        raise ValueError("腾讯 K 线无数据")
    rows = [(x[0], x[1], x[3], x[4], x[2], x[5]) for x in arr[-datalen:]]
    df = pd.DataFrame(rows, columns=["day", "open", "high", "low", "close", "volume"])
    df["date"] = pd.to_datetime(df["day"])
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)
    df["volume"] = df["volume"] * 100  # 手 → 股
    df = df.sort_values("date").reset_index(drop=True)
    return df


def fetch_kline(symbol: str, datalen: int = 200):
    try:
        url = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
        params = {"symbol": symbol, "scale": "240", "ma": "no", "datalen": str(datalen)}
        r = requests.get(url, params=params, headers=UA, timeout=15)
        arr = r.json()
        if not arr:
            raise ValueError("未获取到 K 线数据，请检查代码是否正确")
        df = pd.DataFrame(arr)
        df["date"] = pd.to_datetime(df["day"])
        for c in ["open", "high", "low", "close", "volume"]:
            df[c] = df[c].astype(float)
        df = df.sort_values("date").reset_index(drop=True)
        return df
    except Exception:
        # 新浪被拒（IP 封禁/限流/超时）→ 腾讯 fqkline 兜底
        return _kline_tencent(symbol, datalen)


def fetch_quote(symbol: str):
    try:
        url = "https://hq.sinajs.cn/list=" + symbol
        r = requests.get(url, headers=UA, timeout=10)
        text = r.content.decode("gbk", errors="ignore")
        m = re.search(r'"%s":"(.*?)"' % symbol, text)
        if not m:
            return None
        p = m.group(1).split(",")
        if len(p) < 6:
            return None
        name = p[0]
        open_p = float(p[1]); prev_close = float(p[2]); price = float(p[3])
        high = float(p[4]); low = float(p[5])
        pct = (price - prev_close) / prev_close * 100 if prev_close else 0.0
        return {"name": name, "price": price, "prev_close": prev_close,
                "open": open_p, "high": high, "low": low, "pct": pct}
    except Exception:
        return None


# 2.5 基本面：市值/实时价（腾讯 gtimg）+ 主营业务/行业（东财 F10）
FUND_CACHE = os.path.join(CACHE_DIR, "fund_%s.json")


def fetch_market_cap(symbol: str):
    """腾讯 gtimg 行情：名称/实时价/总市值/流通市值/市盈率。"""
    try:
        url = "https://qt.gtimg.cn/q=" + symbol
        # 注意：不要写成 requests.Request(url, ...) —— 其首参是 method，会把 url 当成 method、
        # url 变 None，prepare() 抛 "Invalid URL 'None'"，被 except 静默吞掉 → 实时价/市值全空。
        r = requests.get(url, headers={"User-Agent": UA["User-Agent"],
                                       "Referer": "https://gu.qq.com/"}, timeout=12)
        s = r.content.decode("gbk", "ignore")
        parts = s.split("=")[1].strip().strip('"').split("~")
        name = parts[1] if len(parts) > 1 else symbol.upper()
        price = float(parts[3]) if len(parts) > 3 else None
        prev = float(parts[4]) if len(parts) > 4 else None
        total_mv = float(parts[45]) if len(parts) > 45 else None   # 总市值（亿）
        float_mv = float(parts[44]) if len(parts) > 44 else None   # 流通市值（亿）
        pe = float(parts[39]) if len(parts) > 39 else None         # 市盈率(TTM)；注意不是 46（那是市净率）
        pct = (price - prev) / prev * 100 if (price and prev) else 0.0
        return {"name": name, "price": price, "prev_close": prev, "pct": pct,
                "total_mv": total_mv, "float_mv": float_mv, "pe": pe}
    except Exception:
        return {}


def fetch_f10(symbol: str):
    """东财 F10 基本信息：主营业务 / 申万行业 / 证监会行业。"""
    code = symbol[2:] + (".SH" if symbol.startswith("sh")
                         else ".SZ" if symbol.startswith("sz") else ".BJ")
    try:
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params = {"reportName": "RPT_F10_BASIC_ORGINFO",
                  "columns": "SECURITY_NAME_ABBR,MAIN_BUSINESS,BOARD_NAME_LEVEL,INDUSTRYCSRC1,ORG_NAME",
                  "filter": '(SECUCODE="%s")' % code}
        r = requests.get(url, params=params, headers=UA, timeout=12)
        d = r.json().get("result", {}).get("data") or []
        if d:
            row = d[0]
            return {"main_biz": str(row.get("MAIN_BUSINESS") or ""),
                    "sw_industry": str(row.get("BOARD_NAME_LEVEL") or ""),
                    "csrc_industry": str(row.get("INDUSTRYCSRC1") or ""),
                    "org_name": str(row.get("ORG_NAME") or "")}
    except Exception:
        pass
    return {}


def fetch_fundamentals(symbol: str):
    """合并基本面，缓存 300s 共享给所有学员。"""
    cache = FUND_CACHE % symbol
    if os.path.exists(cache):
        if time.time() - os.path.getmtime(cache) < 300:
            try:
                return json.load(open(cache, encoding="utf-8"))
            except Exception:
                pass
    mv = fetch_market_cap(symbol)
    f10 = fetch_f10(symbol)
    out = {
        "name": mv.get("name") or symbol.upper(),
        "price": mv.get("price"),
        "pct": mv.get("pct", 0.0),
        "total_mv": mv.get("total_mv"),
        "float_mv": mv.get("float_mv"),
        "pe": mv.get("pe"),
        "main_biz": f10.get("main_biz", ""),
        "industry": f10.get("sw_industry") or f10.get("csrc_industry") or "",
        "org_name": f10.get("org_name", ""),
    }
    try:
        json.dump(out, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    return out


# 2.6 题材实时热度（东方财富板块榜，免费、实时、全局缓存）
CONCEPT_CACHE = os.path.join(CACHE_DIR, "concept_heat.json")
INDUSTRY_CACHE = os.path.join(CACHE_DIR, "industry_heat.json")


def fetch_board_list(kind: str):
    """新浪板块行情榜（东财 push2 在云服务器被防火墙拦截，故改用新浪）。
    kind="concept" → 概念板块；kind="industry" → 行业板块。
    返回 [{name, chg, amount, leader, leader_pct}]，已按涨跌幅降序。
    字段：代码,名称,家数,均价,涨跌额,涨跌幅%,成交量,成交额,领涨股代码,领涨股涨幅,...,领涨股名
    """
    url = ("http://vip.stock.finance.sina.com.cn/q/view/newFLJK.php?param=class"
           if kind == "concept" else
           "http://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php")
    r = requests.get(url, headers=UA, timeout=12)
    txt = r.content.decode("gbk", "ignore")
    body = txt[txt.find("{"):txt.rfind("}") + 1]
    data = json.loads(body)
    out = []
    for _, v in data.items():
        f = v.split(",")
        if len(f) < 13:
            continue
        try:
            chg = float(f[5])
            amount = float(f[7]) / 1e8          # 元 → 亿元
            leader_pct = float(f[9])
        except Exception:
            continue
        out.append({"name": f[1], "chg": round(chg, 2), "amount": amount,
                    "leader": f[12], "leader_pct": leader_pct})
    out.sort(key=lambda x: x["chg"], reverse=True)
    return out


def get_board_heat(kind: str, cache_path: str):
    if os.path.exists(cache_path):
        if time.time() - os.path.getmtime(cache_path) < 300:
            try:
                return json.load(open(cache_path, encoding="utf-8"))
            except Exception:
                pass
    try:
        rows = fetch_board_list(kind)
        out = []
        for b in rows:
            # 热度评分 = 涨跌幅为主 + 成交额温和加权（新浪无主力净流入字段，以成交额近似资金关注度）
            amount_part = min(max(b["amount"], 0), 800) / 800.0 * 2.0
            out.append({"name": b["name"], "chg": b["chg"],
                        "amount": round(b["amount"], 1),
                        "leader": ("%s %+.2f%%" % (b["leader"], b["leader_pct"])
                                   if b["leader"] else ""),
                        "score": round(b["chg"] + amount_part, 2)})
        out.sort(key=lambda x: x["score"], reverse=True)
        res = {"list": out, "by_name": {x["name"]: x for x in out},
               "updated": datetime.datetime.now().strftime("%H:%M")}
        json.dump(res, open(cache_path, "w", encoding="utf-8"), ensure_ascii=False)
        return res
    except Exception:
        if os.path.exists(cache_path):
            try:
                return json.load(open(cache_path, encoding="utf-8"))
            except Exception:
                pass
        return {"list": [], "by_name": {}, "updated": ""}


def _norm_board(s: str):
    for x in ["Ⅱ", "Ⅰ", "行业", "概念", "板块", "申万", " ", "-", "（", "）", "(", ")"]:
        s = s.replace(x, "")
    return s


def _match_board(board_res: dict, industry: str):
    if not industry or not board_res.get("list"):
        return None
    ind = _norm_board(industry)
    for b in board_res["list"]:
        bn = _norm_board(b["name"])
        if ind and bn and (ind in bn or bn in ind):
            return b
    # 申万行业名（如"汽车-乘用车-电动乘用车"）与新浪板块名（如"汽车制造"）很难整串相等，
    # 故按层级拆词，用最长的词去双向匹配，命中即视为同赛道。
    toks = [t for t in re.split(r"[-—/、（）()\s]+", industry)
            if len(t) >= 2 and t not in ("其他", "综合", "行业", "概念")]
    toks.sort(key=len, reverse=True)
    for t in toks:
        tn = _norm_board(t)
        for b in board_res["list"]:
            bn = _norm_board(b["name"])
            if tn and bn and (tn in bn or bn in tn):
                return b
    return None


# 3. 指标计算（MA / MACD / BOLL / RSI6-12-24 / KDJ）
def calc_indicators(df: pd.DataFrame):
    close = df["close"]; vol = df["volume"]; high = df["high"]; low = df["low"]
    df["MA5"] = close.rolling(5).mean()
    df["MA10"] = close.rolling(10).mean()
    df["MA20"] = close.rolling(20).mean()
    df["MA60"] = close.rolling(60).mean()
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    df["DIF"] = dif; df["DEA"] = dea; df["MACD"] = (dif - dea) * 2
    mid = close.rolling(20).mean(); std = close.rolling(20).std()
    df["BOLL_MID"] = mid; df["BOLL_UP"] = mid + 2 * std; df["BOLL_LOW"] = mid - 2 * std
    for n in (6, 12, 24):
        delta = close.diff()
        up = delta.clip(lower=0); dn = -delta.clip(upper=0)
        rs = up.rolling(n).mean() / (dn.rolling(n).mean() + 1e-9)
        df["RSI%d" % n] = 100 - 100 / (1 + rs)
    ln9 = low.rolling(9).min(); hn9 = high.rolling(9).max()
    rsv = ((close - ln9) / (hn9 - ln9) * 100).where(hn9 > ln9, 50)
    df["K"] = rsv.ewm(alpha=1 / 3, adjust=False).mean()
    df["D"] = df["K"].ewm(alpha=1 / 3, adjust=False).mean()
    df["J"] = 3 * df["K"] - 2 * df["D"]
    return df


# 3.5 形态识别辅助
def find_pivots(df, left=5, right=5):
    highs = df["high"].values; lows = df["low"].values
    n = len(df); piv = []
    for i in range(left, n - right):
        if highs[i] == max(highs[i - left:i + right + 1]) and highs[i] > highs[i - 1] and highs[i] > highs[i + 1]:
            piv.append((i, highs[i], "high"))
        if lows[i] == min(lows[i - left:i + right + 1]) and lows[i] < lows[i - 1] and lows[i] < lows[i + 1]:
            piv.append((i, lows[i], "low"))
    return piv


def detect_patterns(df: pd.DataFrame):
    """检测经典组合形态（W底/M头/头肩/矩形/三角形），返回 [(名称, 描述, 支撑, 压力)]。"""
    sub = df.tail(120).reset_index(drop=True)
    piv = find_pivots(sub, left=5, right=5)
    lows = [p for p in piv if p[2] == "low"]
    highs = [p for p in piv if p[2] == "high"]
    res = []

    # 双底 W底
    for a in range(len(lows)):
        for b in range(a + 1, len(lows)):
            i1, p1, _ = lows[a]; i2, p2, _ = lows[b]
            if abs(p1 - p2) / p1 < 0.06 and (i2 - i1) > 10:
                neck = float(sub["high"].iloc[i1:i2 + 1].max())
                res.append(("W底（双底）",
                            "左底 %.2f（约 %d 日前）、右底 %.2f（约 %d 日前），颈线 %.2f"
                            % (p1, len(sub) - i1, p2, len(sub) - i2, neck),
                            min(p1, p2), neck))
                break
        if res:
            break
    # 双顶 M头
    if not res:
        for a in range(len(highs)):
            for b in range(a + 1, len(highs)):
                i1, p1, _ = highs[a]; i2, p2, _ = highs[b]
                if abs(p1 - p2) / p1 < 0.06 and (i2 - i1) > 10:
                    neck = float(sub["low"].iloc[i1:i2 + 1].min())
                    res.append(("M头（双顶）",
                                "左顶 %.2f（约 %d 日前）、右顶 %.2f（约 %d 日前），颈线 %.2f"
                                % (p1, len(sub) - i1, p2, len(sub) - i2, neck),
                                neck, max(p1, p2)))
                    break
            if res:
                break
    # 头肩底/顶
    if not res and len(lows) >= 3:
        ls = sorted(lows, key=lambda x: x[0])
        if ls[1][1] < ls[0][1] and ls[1][1] < ls[2][1]:
            res.append(("头肩底", "左肩 %.2f、头部 %.2f、右肩 %.2f，头部最低"
                        % (ls[0][1], ls[1][1], ls[2][1]), ls[1][1],
                        float(sub["high"].iloc[ls[0][0]:ls[2][0] + 1].max())))
    if not res and len(highs) >= 3:
        hs = sorted(highs, key=lambda x: x[0])
        if hs[1][1] > hs[0][1] and hs[1][1] > hs[2][1]:
            res.append(("头肩顶", "左肩 %.2f、头部 %.2f、右肩 %.2f，头部最高"
                        % (hs[0][1], hs[1][1], hs[2][1]),
                        float(sub["low"].iloc[hs[0][0]:hs[2][0] + 1].min()), hs[1][1]))
    # 矩形整理
    rec = sub.tail(40)
    if not res and (rec["high"].max() - rec["low"].min()) < rec["close"].mean() * 0.12:
        res.append(("矩形整理", "近 40 日窄幅箱体 %s ~ %s"
                    % (rec["low"].min(), rec["high"].max()),
                    rec["low"].min(), rec["high"].max()))
    # 三角形（收敛）
    if not res and len(highs) >= 2 and len(lows) >= 2:
        hseg = highs[-3:] if len(highs) >= 3 else highs
        lseg = lows[-3:] if len(lows) >= 3 else lows
        h_slope = (hseg[-1][1] - hseg[0][1])
        l_slope = (lseg[-1][1] - lseg[0][1])
        if h_slope < 0 and l_slope > 0:
            res.append(("对称三角形", "高点下移、低点抬升，收敛待方向",
                        sub["low"].tail(40).min(), sub["high"].tail(40).max()))
        elif abs(h_slope) < sub["close"].mean() * 0.01 and l_slope > 0:
            res.append(("上升三角形", "顶部走平、低点抬升，突破看多",
                        sub["low"].tail(40).min(), sub["high"].tail(40).max()))
        elif h_slope < 0 and abs(l_slope) < sub["close"].mean() * 0.01:
            res.append(("下降三角形", "底部走平、高点下移，破位看空",
                        sub["low"].tail(40).min(), sub["high"].tail(40).max()))
    return res


def detect_key_candles(df: pd.DataFrame, last_n: int = 30):
    """检测关键单根 K 线，返回 [(日期, 形态名, 描述)]。"""
    sub = df.tail(last_n).reset_index(drop=True)
    out = []
    for i, row in sub.iterrows():
        o, c, h, l = row["open"], row["close"], row["high"], row["low"]
        body = abs(c - o)
        up_sh = h - max(o, c)
        dn_sh = min(o, c) - l
        rng = (h - l) / o * 100 if o else 0
        body_pct = body / o * 100 if o else 0
        chg = (c - o) / o * 100 if o else 0
        d = row["date"].strftime("%Y-%m-%d")
        name = None; desc = None
        if chg > 5:
            name, desc = "大阳线", "开盘 %.2f、收盘 %.2f、涨幅 %.2f%%" % (o, c, chg)
        elif chg < -5:
            name, desc = "大阴线", "开盘 %.2f、收盘 %.2f、跌幅 %.2f%%" % (o, c, -chg)
        elif body_pct < 1.0 and rng > 1.5:
            name, desc = "十字星", "实体极小（%.2f%%），多空僵持" % body_pct
        elif c > o and dn_sh >= 2 * body and up_sh < body:
            near_high = c >= sub["close"].max() * 0.97
            name = "吊颈线" if near_high else "锤子线"
            desc = "下影 %.2f 约为实体 %d 倍，低位反转信号" % (dn_sh, int(dn_sh / body) if body else 0)
        elif o > c and up_sh >= 2 * body and dn_sh < body:
            name, desc = "射击之星", "上影 %.2f 约为实体 %d 倍，高位见顶信号" % (up_sh, int(up_sh / body) if body else 0)
        elif o > c and dn_sh >= 2 * body and up_sh < body:
            name, desc = "倒锤子线", "上影长、实体小，低位试探信号"
        if name:
            out.append((d, name, desc))
    return out[-4:] if out else []


# 4. 规则引擎：形态 + 趋势 + 指标 + 结论
def analyze(df: pd.DataFrame, meta: dict, f: dict):
    df = calc_indicators(df)
    last = df.iloc[-1]; prev = df.iloc[-2]
    close = df["close"]; price = float(last["close"])

    def g(col):
        v = last[col]
        return float(v) if pd.notna(v) else None
    ma5, ma10, ma20, ma60 = g("MA5"), g("MA10"), g("MA20"), g("MA60")
    ma5p, ma10p = float(prev["MA5"]) if pd.notna(prev["MA5"]) else None, float(prev["MA10"]) if pd.notna(prev["MA10"]) else None

    bull = (ma5 and ma10 and ma20 and ma60 and ma5 > ma10 > ma20 > ma60 and price > ma5)
    bear = (ma5 and ma10 and ma20 and ma60 and ma5 < ma10 < ma20 < ma60 and price < ma5)
    above_ma60 = ma60 and price > ma60

    # 均线方向 + 交叉
    def ma_dir(v, vp):
        if v is None or vp is None:
            return "—"
        return "向上" if v > vp else ("向下" if v < vp else "走平")
    ma_cross = ""
    if ma5 and ma10 and ma5p and ma10p:
        if ma5 > ma10 and ma5p <= ma10p:
            ma_cross = "MA5 上穿 MA10 形成金叉"
        elif ma5 < ma10 and ma5p >= ma10p:
            ma_cross = "MA5 下穿 MA10 形成死叉"
        elif ma5 > ma10 > ma20:
            ma_cross = "均线多头排列"
        elif ma5 < ma10 < ma20:
            ma_cross = "均线空头排列"
        else:
            ma_cross = "短均线纠缠"

    open_p = float(last["open"]); high = float(last["high"]); low = float(last["low"])
    day_chg = (price - open_p) / open_p * 100 if open_p else 0
    big_yang = day_chg > 5
    big_yin = day_chg < -5
    up_shadow = (high - max(open_p, price)) / open_p * 100
    dn_shadow = (min(open_p, price) - low) / open_p * 100
    long_up_shadow = up_shadow > 3 and up_shadow > abs(day_chg)
    long_dn_shadow = dn_shadow > 3 and dn_shadow > abs(day_chg)
    prev_close = float(prev["close"])
    limit_up = (price - prev_close) / prev_close > 0.095
    limit_dn = (price - prev_close) / prev_close < -0.095

    vol5 = float(df["volume"].tail(5).mean())
    vol20 = float(df["volume"].tail(20).mean())
    vol_ratio = vol5 / vol20 if vol20 else 1.0
    vol_shrink = vol_ratio < 0.7
    vol_state = ("放量（量比 %.1f）" % vol_ratio if vol_ratio > 1.3
                 else "缩量（量比 %.1f）" % vol_ratio if vol_shrink
                 else "平量（量比 %.1f）" % vol_ratio)
    if vol_ratio > 1.3 and day_chg > 0:
        vol_rel = "价涨量增，量价配合良好"
    elif vol_ratio > 1.3 and day_chg <= 0:
        vol_rel = "高位放量滞涨，需防派发"
    elif vol_shrink and day_chg < 0:
        vol_rel = "缩量下跌，抛压减轻"
    else:
        vol_rel = "量价关系平稳"

    # MACD
    dif = float(last["DIF"]); dea = float(last["DEA"]); macd = float(last["MACD"])
    macd_red = macd > 0
    macd_cross_up = (float(df["DIF"].iloc[-2]) < float(df["DEA"].iloc[-2]) and dif > dea)
    macd_cross_dn = (float(df["DIF"].iloc[-2]) > float(df["DEA"].iloc[-2]) and dif < dea)
    recent_h = df["high"].tail(20)
    price_new_high = float(df["high"].iloc[-1]) >= float(recent_h.max())
    dif_new_high = float(df["DIF"].iloc[-1]) >= float(df["DIF"].tail(20).max())
    top_div = price_new_high and not dif_new_high
    bot_div = (float(df["low"].iloc[-1]) <= float(df["low"].tail(20).min())
               and float(df["DIF"].iloc[-1]) > float(df["DIF"].tail(20).min()))
    if macd_cross_up:
        macd_state = "金叉，红柱放大，动能转强"
    elif macd_cross_dn:
        macd_state = "死叉，绿柱放大，动能转弱"
    elif macd_red:
        macd_state = "零轴上方红柱，多头占优"
    else:
        macd_state = "零轴下方绿柱，空头占优"
    if top_div:
        macd_state += "；顶背离预警"
    elif bot_div:
        macd_state += "；底背离预警"

    # RSI
    rsi6 = float(last["RSI6"]) if pd.notna(last["RSI6"]) else 50
    rsi12 = float(last["RSI12"]) if pd.notna(last["RSI12"]) else 50
    rsi24 = float(last["RSI24"]) if pd.notna(last["RSI24"]) else 50
    rsi_max = max(rsi6, rsi12, rsi24)
    if rsi_max > 80:
        rsi_state = "整体超买"
    elif rsi_max < 20:
        rsi_state = "整体超卖"
    elif rsi6 > 70:
        rsi_state = "短期偏强（RSI6 超买区）"
    elif rsi6 < 30:
        rsi_state = "短期偏弱（RSI6 超卖区）"
    else:
        rsi_state = "中性区间"

    # KDJ
    k = float(last["K"]); d = float(last["D"]); j = float(last["J"])
    kdj_cross_up = (float(df["K"].iloc[-2]) < float(df["D"].iloc[-2]) and k > d)
    kdj_cross_dn = (float(df["K"].iloc[-2]) > float(df["D"].iloc[-2]) and k < d)
    if kdj_cross_up:
        kdj_state = "K 上穿 D 金叉"
    elif kdj_cross_dn:
        kdj_state = "K 下穿 D 死叉"
    elif j > 100:
        kdj_state = "J 值超买（>100）"
    elif j < 0:
        kdj_state = "J 值超卖（<0）"
    else:
        kdj_state = "无明显交叉"

    # 趋势判断
    hh = df["high"].tail(20).max(); ll = df["low"].tail(20).min()
    if bull:
        trend = "上升"
    elif bear:
        trend = "下降"
    elif price >= ll * 1.02 and price <= hh * 0.98:
        trend = "震荡"
    else:
        trend = "震荡"

    # 支撑 / 压力
    sup_candidates = [float(df["low"].tail(30).min())]
    pres_candidates = [float(df["high"].tail(30).max())]
    if pd.notna(last["BOLL_LOW"]):
        sup_candidates.append(float(last["BOLL_LOW"]))
    if pd.notna(last["BOLL_UP"]):
        pres_candidates.append(float(last["BOLL_UP"]))
    if ma60:
        sup_candidates.append(ma60); pres_candidates.append(ma60)
    support = min(sup_candidates); pressure = max(pres_candidates)
    sup_reason = "近 30 日低点 %.2f" % float(df["low"].tail(30).min())
    if pd.notna(last["BOLL_LOW"]):
        sup_reason += "、布林下轨 %.2f" % float(last["BOLL_LOW"])
    if ma60:
        sup_reason += "、60 日线 %.2f" % ma60
    pres_reason = "近 30 日高点 %.2f" % float(df["high"].tail(30).max())
    if pd.notna(last["BOLL_UP"]):
        pres_reason += "、布林上轨 %.2f" % float(last["BOLL_UP"])

    # 阴阳比例
    r20 = df.tail(20)
    yang = int((r20["close"] > r20["open"]).sum())
    yin = int((r20["close"] < r20["open"]).sum())
    cross = 20 - yang - yin

    # 形态
    key_candles = detect_key_candles(df)
    patterns = detect_patterns(df)

    # 动能评分
    score = 0.0
    if bull: score += 2
    if above_ma60: score += 1
    if big_yang: score += 1
    if macd_red: score += 1
    if macd_cross_up: score += 1
    if vol_ratio > 1.3: score += 1
    if kdj_cross_up: score += 0.5
    if rsi_max < 80: score += 0.5
    if bear: score -= 2
    if big_yin: score -= 1
    if macd_cross_dn: score -= 1
    if kdj_cross_dn: score -= 0.5
    if rsi_max > 85: score -= 1
    if long_up_shadow and day_chg <= 0: score -= 1
    if top_div: score -= 1.5
    if bot_div: score += 1

    if score >= 4:
        verdict = "看多"
    elif score <= -2:
        verdict = "看空"
    else:
        verdict = "观望"

    # 核心理由
    reasons = []
    if bull:
        reasons.append("均线多头排列（MA5>MA10>MA20>MA60），中期趋势向上")
    elif bear:
        reasons.append("均线空头排列，趋势向下，反弹视为减仓机会")
    else:
        reasons.append("短均线纠缠，当前以震荡为主，方向待选")
    if patterns:
        reasons.append("%s结构形成，%s" % (patterns[0][0], patterns[0][1]))
    elif big_yang:
        reasons.append("当日放量大阳线，主力痕迹明显")
    if macd_cross_up or macd_red:
        reasons.append("MACD %s" % macd_state)
    if kdj_cross_up:
        reasons.append("KDJ %s，短线动能转强" % kdj_state)
    if rsi_max > 80:
        reasons.append("RSI 进入超买区，追高性价比降低")
    if f.get("industry"):
        reasons.append("所属赛道「%s」为当前分析背景" % f["industry"])
    while len(reasons) < 3:
        reasons.append("量价关系：%s" % vol_rel)
        break

    # 后续走势
    if trend == "上升":
        short_term = "1-3 日大概率沿 5 日线震荡上行，回踩 %.2f 不破则强势延续" % support
        mid_term = "1-2 周关注能否站稳 %.2f 压力位，量能持续则打开空间" % pressure
    elif trend == "下降":
        short_term = "1-3 日反弹乏力，反抽 %.2f 压力宜减仓" % pressure
        mid_term = "1-2 周若跌破 %.2f 支撑则下行空间打开" % support
    else:
        short_term = "1-3 日维持 %.2f–%.2f 箱体震荡" % (support, pressure)
        mid_term = "1-2 周等待放量突破上沿 %.2f 或跌破下沿 %.2f 选择方向" % (pressure, support)

    buy_point = support * 1.01
    sell_point = pressure * 0.99

    return {
        "price": price, "open": open_p, "high": high, "low": low,
        "day_chg": day_chg, "pct": meta.get("pct", day_chg),
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "ma_dir5": ma_dir(ma5, ma5p), "ma_dir10": ma_dir(ma10, ma10p),
        "ma_dir20": ma_dir(ma20, float(prev["MA20"]) if pd.notna(prev["MA20"]) else None),
        "ma_dir60": ma_dir(ma60, float(prev["MA60"]) if pd.notna(prev["MA60"]) else None),
        "ma_cross": ma_cross,
        "bull": bull, "bear": bear, "above_ma60": above_ma60,
        "big_yang": big_yang, "big_yin": big_yin,
        "long_up_shadow": long_up_shadow, "long_dn_shadow": long_dn_shadow,
        "limit_up": limit_up, "limit_dn": limit_dn,
        "vol_ratio": vol_ratio, "vol_shrink": vol_shrink,
        "vol_state": vol_state, "vol_rel": vol_rel,
        "dif": dif, "dea": dea, "macd": macd, "macd_state": macd_state,
        "top_div": top_div, "bot_div": bot_div,
        "rsi6": rsi6, "rsi12": rsi12, "rsi24": rsi24, "rsi_state": rsi_state,
        "k": k, "d": d, "j": j, "kdj_state": kdj_state,
        "trend": trend, "support": support, "pressure": pressure,
        "sup_reason": sup_reason, "pres_reason": pres_reason,
        "yang": yang, "yin": yin, "cross": cross,
        "key_candles": key_candles, "patterns": patterns,
        "score": score, "verdict": verdict, "reasons": reasons,
        "short_term": short_term, "mid_term": mid_term,
        "buy_point": buy_point, "sell_point": sell_point,
        "boll_up": float(last["BOLL_UP"]) if pd.notna(last["BOLL_UP"]) else None,
        "boll_low": float(last["BOLL_LOW"]) if pd.notna(last["BOLL_LOW"]) else None,
        "chg20": (price / float(close.iloc[-20]) - 1) * 100 if len(close) >= 20 else 0,
        "chg60": (price / float(close.iloc[-60]) - 1) * 100 if len(close) >= 60 else 0,
        "yang_cnt": int(((df["close"] - df["open"]) / df["open"] > 0.07).tail(60).sum()),
    }


# 5. K 线图绘制（中国配色：涨红跌绿）
def plot_kline(df: pd.DataFrame):
    df = df.tail(90).reset_index(drop=True)
    # 手机端优先：窄画布 + 大字号，避免缩放到手机上字太小
    fig = plt.figure(figsize=(7.2, 7.0), facecolor="#ffffff")
    ax1 = fig.add_axes([0.11, 0.41, 0.86, 0.49])
    ax2 = fig.add_axes([0.11, 0.09, 0.86, 0.22])

    dates = mdates.date2num(df["date"])
    for i, row in df.iterrows():
        o, c, h, l = row["open"], row["close"], row["high"], row["low"]
        color = "#e23b3b" if c >= o else "#1ba784"
        ax1.plot([dates[i], dates[i]], [l, h], color=color, linewidth=0.9)
        ax1.add_patch(Rectangle((dates[i] - 0.3, min(o, c)), 0.6,
                                 abs(c - o) + 1e-6, color=color))
    for col, c in [("MA5", "#f5a623"), ("MA20", "#4a90e2"), ("MA60", "#9b59b6")]:
        if col in df and df[col].notna().any():
            ax1.plot(dates, df[col], linewidth=1.3, color=c, label=col)
    ax1.legend(loc="upper left", fontsize=10, frameon=False, ncol=3)
    ax1.set_title("近 90 个交易日 K 线（红涨绿跌）" if CJK_FONT_OK
                  else "Last 90 Trading Days",
                  fontsize=12, fontweight="bold", color="#1b2230", pad=8)
    ax1.set_ylabel("价格(元)" if CJK_FONT_OK else "Price", fontsize=11)
    ax1.tick_params(labelsize=10)
    ax1.grid(True, alpha=0.25)
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
    ax1.set_xticks([])

    for i, row in df.iterrows():
        o, c = row["open"], row["close"]
        color = "#e23b3b" if c >= o else "#1ba784"
        ax2.bar(dates[i], row["volume"] / 1e4, width=0.6, color=color, alpha=0.85)
    ax2.set_ylabel("成交量(万股)" if CJK_FONT_OK else "Vol(1e4)", fontsize=11)
    ax2.tick_params(labelsize=10)
    ax2.grid(True, alpha=0.25)
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))

    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=115, facecolor="#ffffff")
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("utf-8")


# 6. 报告生成（6 模块 + ⑦ 题材附录）
CSS = """
* { box-sizing: border-box; margin: 0; padding: 0 }
body { font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
  background: #f2f4f8; color: #1b2230; padding: 12px; font-size: 15px;
  line-height: 1.6; -webkit-text-size-adjust: 100% }
.hero { background: linear-gradient(135deg, #c8102e 0%, #940f24 100%); border-radius: 14px;
  padding: 18px; color: #fff; box-shadow: 0 6px 18px rgba(200,16,46,.22) }
.hero h1 { font-size: 21px; font-weight: 800; letter-spacing: 1px }
.hero .sub { font-size: 13.5px; color: rgba(255,255,255,.9); margin-top: 5px }
.hero .price { font-size: 32px; font-weight: 800; margin-top: 10px; line-height: 1.15;
  color: #ffd75e; text-shadow: 0 2px 6px rgba(0,0,0,.25) }
.pct { display: inline-block; font-size: 15px; font-weight: 800; border-radius: 20px;
  padding: 3px 11px; margin-left: 8px; vertical-align: middle; background: #fff }
.badge { display: inline-block; background: rgba(255,255,255,.2); border: 1px solid rgba(255,255,255,.3);
  border-radius: 20px; padding: 3px 12px; font-size: 12.5px; margin-top: 10px; color: #fff }
.sec { background: #fff; border: 1px solid #e5e9f0; border-radius: 12px;
  padding: 14px; margin-top: 12px; box-shadow: 0 1px 3px rgba(16,24,40,.05) }
.sec h2 { font-size: 15.5px; font-weight: 800; color: #a80f26;
  border-left: 4px solid #c8102e; padding-left: 9px; margin-bottom: 10px; line-height: 1.4 }
.sec h3 { font-size: 13.5px; font-weight: 700; color: #56627a; margin: 12px 0 6px }
.sec h4 { font-size: 13px; font-weight: 700; color: #56627a; margin: 10px 0 4px }
.k { color: #26303f; font-size: 14.5px; line-height: 1.85 }
.num { color: #9c6500; font-weight: 800 }
.up { color: #d81e2c; font-weight: 700 } .dn { color: #0a8f52; font-weight: 700 }
table { width: 100%; border-collapse: collapse; font-size: 14px; margin-top: 4px }
td { padding: 8px 6px 8px 0; border-bottom: 1px solid #eef1f6; vertical-align: top;
  line-height: 1.75 }
tr:last-child td { border-bottom: none }
td:first-child { color: #6b7686; width: 35%; white-space: nowrap; padding-right: 8px }
.foot { text-align: center; font-size: 11.5px; color: #8b95a1; margin-top: 18px;
  line-height: 1.8; padding: 0 6px }
img { display: block; width: 100%; border-radius: 10px; margin-top: 8px;
  background: #fff; border: 1px solid #e5e9f0 }
.warn { background: #fff5f6; border: 1px solid #f6ccd3; border-left: 4px solid #c8102e;
  border-radius: 8px; padding: 10px 12px; font-size: 13px; color: #8c1622;
  margin-top: 10px; line-height: 1.7 }
.tag { display: inline-block; background: #fdf1f3; border: 1px solid #f6d5da;
  border-radius: 6px; padding: 2px 9px; font-size: 12.5px; margin: 3px 5px 3px 0;
  color: #a80f26; font-weight: 600 }
/* ---- 技术面质地总评（报告开篇，先看这里） ---- */
.qc { border: 1.5px solid #f0d9b0;
  background: linear-gradient(180deg, #fffdf6 0%, #ffffff 62%) }
.qc h2 { color: #8a5a00 }
.qc-top { display: flex; align-items: center; gap: 12px }
.qc-score { flex: 0 0 92px; text-align: center; border-radius: 14px;
  background: #fbf7ec; border: 1px solid #efe3c8; padding: 9px 4px }
.qc-num { font-size: 31px; font-weight: 800; line-height: 1.05 }
.qc-unit { font-size: 10.5px; color: #8b7a58; margin-top: 2px }
.qc-verdict { flex: 1; min-width: 0 }
.qc-grade { font-size: 17.5px; font-weight: 800; line-height: 1.3 }
.qc-desc { font-size: 12.5px; color: #4a5566; line-height: 1.65; margin-top: 5px }
.qc-dims { margin-top: 12px; padding-top: 10px; border-top: 1px dashed #ecebe4 }
.qc-dim { display: flex; align-items: center; gap: 8px; margin: 7px 0; font-size: 12.5px }
.qc-dim .lb { flex: 0 0 60px; color: #5b6675; font-weight: 600 }
.qc-bar { flex: 1; height: 9px; background: #eef1f6; border-radius: 6px; overflow: hidden }
.qc-bar i { display: block; height: 100%; border-radius: 6px }
.qc-dim .vv { flex: 0 0 84px; text-align: right; font-weight: 700 }
.qc-lines { margin-top: 12px }
.qc-tags { margin-top: 10px; line-height: 1.6 }
.qc-tag { display: inline-block; font-size: 12px; padding: 4px 9px; border-radius: 8px;
  margin: 3px 4px 0 0 }
.qc-tag.good { background: #fdeef0; color: #a80f26; border: 1px solid #f6d5da }
.qc-tag.bad { background: #eaf7f0; color: #0a6b3f; border: 1px solid #cfeadd }
/* ---- 均线深度篇可视化 ---- */
.dh { border-top: 1px dashed #e6ebf2; padding-top: 14px; margin-top: 18px }
.tl { margin: 10px 0 2px }
.tl-bar { display: flex; height: 14px; border-radius: 7px; overflow: hidden }
.tl-bar i { height: 100% }
.tl-lab { display: flex; margin-top: 6px }
.tl-lab span { font-size: 11px; color: #8b95a1; line-height: 1.5;
  padding-right: 8px; white-space: nowrap }
.tl-lab b { display: block; color: #26303f; font-size: 11.5px }
.vbar { height: 7px; background: #eef1f6; border-radius: 4px; overflow: hidden;
  margin-top: 4px; max-width: 120px }
.vbar i { display: block; height: 100%; border-radius: 4px }
.gauge { position: relative; height: 12px; background: #eef1f6; border-radius: 6px;
  margin: 10px 0 2px }
.gauge i { display: block; height: 100%; border-radius: 6px;
  background: linear-gradient(90deg,#e8a1a9,#d81e2c) }
.gauge em { position: absolute; top: -3px; width: 2px; height: 18px;
  background: #56627a; border-radius: 1px }
.gauge-cap { display: flex; justify-content: space-between; font-size: 11px;
  color: #8b95a1; margin-top: 4px }
.pb { display: flex; height: 26px; border-radius: 13px; overflow: hidden; margin: 8px 0 2px }
.pb-bull { background: linear-gradient(90deg,#e35d68,#c8102e); color: #fff;
  display: flex; align-items: center; justify-content: center; font-size: 12px;
  font-weight: 700; white-space: nowrap }
.pb-bear { background: linear-gradient(90deg,#12a065,#0a8f52); color: #fff;
  display: flex; align-items: center; justify-content: center; font-size: 12px;
  font-weight: 700; white-space: nowrap }
.pb-cap { display: flex; justify-content: space-between; font-size: 11.5px;
  color: #8b95a1; margin-top: 4px }
.li { display: flex; gap: 8px; align-items: flex-start; padding: 7px 2px;
  border-bottom: 1px dashed #edf0f5; font-size: 13.5px; line-height: 1.65;
  color: #26303f }
.li:last-child { border-bottom: none }
.li p { margin: 0 }
.li i { flex: 0 0 18px; height: 18px; border-radius: 50%; color: #fff;
  font-style: normal; font-size: 11px; font-weight: 700; display: flex;
  align-items: center; justify-content: center; margin-top: 3px }
.li.bull i { background: #d81e2c } .li.bear i { background: #0a8f52 }
.verdict { border-radius: 10px; padding: 10px 12px; font-size: 13.5px;
  line-height: 1.7; margin-top: 10px }
.pgrid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 6px }
.pcard { background: #f8fafc; border: 1px solid #e8edf3; border-radius: 10px;
  padding: 9px 10px; font-size: 12.5px; line-height: 1.65; color: #3a4656 }
.pcard h5 { font-size: 12.5px; font-weight: 800; color: #26303f; margin-bottom: 4px }
.ruler { position: relative; height: 10px; border-radius: 5px; margin: 14px 2px 6px;
  background: linear-gradient(90deg,#0a8f52,#e9c46a,#d81e2c) }
.ruler em { position: absolute; top: -6px; width: 3px; height: 22px;
  background: #26303f; border-radius: 2px }
.ruler-cap { display: flex; justify-content: space-between; font-size: 11px;
  color: #8b95a1 }
.chip { display: inline-block; font-size: 11px; font-weight: 700; border-radius: 5px;
  padding: 1px 7px; margin-right: 2px; white-space: nowrap }
.chip.up { background: #fdeef0; color: #a80f26 }
.chip.dn { background: #eaf7f0; color: #0a6b3f }
.chip.gold { background: #fbf3e2; color: #8a5a00 }
.chip.star { background: #a80f26; color: #fff }
/* ---- 报告页脚：风险提示 + 返回首页按钮 ---- */
.risk { background: #faf9f7; border: 1px solid #eee5df; border-left: 4px solid #c8a06a;
  border-radius: 10px; padding: 10px 14px; font-size: 12.5px; color: #7a6a55;
  line-height: 1.75 }
.backwrap { text-align: center; margin: 18px 0 6px }
.backbtn { display: inline-block; background: linear-gradient(135deg,#c8102e,#a80f26);
  color: #fff; text-decoration: none; font-size: 14.5px; font-weight: 700;
  border-radius: 24px; padding: 11px 34px; box-shadow: 0 2px 8px rgba(168,15,38,.28) }
.backbtn:active { transform: scale(.98) }
.top3 { background: #fffdf4 }
.rankhi { background: linear-gradient(135deg,#fdf6ec,#fffdf6); border: 1px solid #f0d9b0;
  border-radius: 10px; padding: 9px 12px; font-size: 13px; color: #8a5a00;
  font-weight: 600; margin-top: 8px; line-height: 1.6 }
"""


def sec(title, inner):
    return '<div class="sec"><h2>%s</h2>%s</div>' % (title, inner)


def build_quality(a, meta, f):
    """报告开篇「技术面质地总评」：把散落在 6 个模块里的信号先汇总成一句话结论。

    四个维度各自 0-100 打分（趋势结构 35% / 动能强弱 25% / 量价配合 20% / 位置形态 20%），
    加权得「技术面质地分」，再映射成学员看得懂的等级与操作定调。
    颜色遵循 A 股惯例：强=红 #d81e2c、中性=金 #9c6500、弱=绿 #0a8f52。
    """
    def cl(x):
        return max(0.0, min(100.0, float(x)))

    price = float(a.get("price") or 0)
    lo20 = float(meta.get("_low20") or a.get("low") or price)
    hi20 = float(meta.get("_high20") or a.get("high") or price)
    pos = (price - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5
    pnames = " ".join(x[0] for x in (a["patterns"] or []))
    ms = a["macd_state"] or ""
    ks = a["kdj_state"] or ""
    rising = float(a["day_chg"] or 0) >= 0
    vr = float(a["vol_ratio"] or 1)

    # ---------- 维度 1：趋势结构 ----------
    t = 50.0
    t += 25 if a["bull"] else (-25 if a["bear"] else 0)
    t += 10 if a["above_ma60"] else -10
    t += 5 if a["ma_dir5"] == "向上" else (-5 if a["ma_dir5"] == "向下" else 0)
    t += 5 if a["ma_dir20"] == "向上" else (-5 if a["ma_dir20"] == "向下" else 0)
    t += max(-15.0, min(15.0, float(a["chg20"] or 0) * 0.75))
    t = cl(t)

    # ---------- 维度 2：动能强弱 ----------
    mo = 50.0
    if "金叉" in ms:
        mo += 18
    elif "死叉" in ms:
        mo -= 18
    mc = float(a["macd"] or 0)
    mo += 8 if mc > 0 else (-8 if mc < 0 else 0)
    if "金叉" in ks:
        mo += 10
    elif "死叉" in ks:
        mo -= 10
    _r = [x for x in (a["rsi6"], a["rsi12"], a["rsi24"]) if isinstance(x, (int, float))]
    rmax = max(_r) if _r else 50.0
    if rmax > 85:
        mo -= 18
    elif rmax > 72:
        mo -= 6
    elif rmax < 30:
        mo += 6
    else:
        mo += 10
    if a["top_div"]:
        mo -= 18
    if a["bot_div"]:
        mo += 15
    mo = cl(mo)

    # ---------- 维度 3：量价配合 ----------
    v = 50.0
    if vr >= 1.3:
        v += 18 if rising else -18
    elif vr <= 0.8:
        v += 6 if not rising else -6   # 缩量回调相对健康；缩量上涨动能不足
    if a["big_yang"]:
        v += 14
    if a["big_yin"]:
        v -= 14
    if a["limit_up"]:
        v += 12
    if a["limit_dn"]:
        v -= 18
    if a["long_up_shadow"] and not rising:
        v -= 10
    v = cl(v)

    # ---------- 维度 4：位置与形态 ----------
    p = 50.0
    if pos < 0.2:
        p += 4
    elif pos < 0.5:
        p += 10
    elif pos < 0.8:
        p += 4
    else:
        p -= 10
    if ("W底" in pnames) or ("头肩底" in pnames):
        p += 15
    if ("M头" in pnames) or ("头肩顶" in pnames):
        p -= 15
    if "上升三角形" in pnames:
        p += 8
    if "下降三角形" in pnames:
        p -= 8
    p = cl(p)

    # 先取整再分级：保证「显示出来的分数」与「等级判定」完全一致，学员不会看到自相矛盾的数字
    total = round(t * 0.35 + mo * 0.25 + v * 0.20 + p * 0.20)

    # ---------- 等级 / 配色 / 一句话定调 ----------
    if total >= 78:
        grade, col = "强势 · 质地优秀", "#d81e2c"
        tone = "趋势、动能、量价共振向上，技术面质地优秀，回踩不破支撑就是主要参与窗口。"
    elif total >= 66:
        grade, col = "偏强 · 质地良好", "#d81e2c"
        tone = "整体偏多但留有局部瑕疵，顺势参与为主，不宜追高，等回踩再看买点。"
    elif total >= 50:
        grade, col = "中性 · 质地一般", "#9c6500"
        tone = "多空力量接近均衡，没有明显优势也没有明显崩坏，等方向明确再动手更稳。"
    elif total >= 38:
        grade, col = "偏弱 · 质地较差", "#0a8f52"
        tone = "趋势与动能双双偏弱，反弹容易乏力，参与性价比低，控制仓位为先。"
    else:
        grade, col = "弱势 · 质地差", "#0a8f52"
        tone = "均线空头压制、量价同步走弱，技术面质地差，反抽属于减仓窗口而不是买点。"

    # ---------- 四个维度条 ----------
    def dim(label, val):
        val = round(val)   # 同上：显示与评级同源
        if val >= 66:
            c, w = "#d81e2c", "强"
        elif val >= 54:
            c, w = "#c8102e", "偏强"
        elif val >= 42:
            c, w = "#9c6500", "中性"
        else:
            c, w = "#0a8f52", "弱"
        return ("<div class='qc-dim'><span class='lb'>%s</span>"
                "<span class='qc-bar'><i style='width:%.0f%%;background:%s'></i></span>"
                "<span class='vv' style='color:%s'>%.0f · %s</span></div>"
                % (label, val, c, c, val, w))

    dims = (dim("趋势结构", t) + dim("动能强弱", mo)
            + dim("量价配合", v) + dim("位置形态", p))

    # ---------- 三句话速读 ----------
    if a["bull"]:
        s_line = "均线多头排列，中期方向向上，价格站在 60 日线之上，结构健康。"
    elif a["bear"]:
        s_line = "均线空头排列（MA5&lt;MA10&lt;MA20），方向向下，价格在 60 日线之下，属逆势格局。"
    else:
        s_line = "短均线纠缠、方向待选，当前以震荡为主，近 20 日涨幅 %+.1f%%。" % float(a["chg20"] or 0)
    if pos >= 0.8:
        s_line += "现价位于近 20 日区间上沿（%.0f%% 分位），追高风险偏大。" % (pos * 100)
    elif pos <= 0.2:
        s_line += "现价位于近 20 日区间下沿（%.0f%% 分位），先看能否有效止跌。" % (pos * 100)
    else:
        s_line += "现价位于近 20 日区间中部（%.0f%% 分位）。" % (pos * 100)

    if rmax > 85:
        m_line = ("MACD %s、KDJ %s，但 RSI 已到 %.0f 进入超买区，短线动能过热，随时可能回抽。"
                  % (ms, ks, rmax))
    elif rmax < 30:
        m_line = ("MACD %s、KDJ %s，RSI 仅 %.0f 处于超卖区，短线有反弹要求，但必须等量能配合。"
                  % (ms, ks, rmax))
    else:
        m_line = "MACD %s、KDJ %s，RSI %.0f 处于中性区间；%s。" % (ms, ks, rmax, a["vol_rel"])

    if a["bull"] and total >= 66:
        op_line = ("技术面支持参与：等回踩 <span class='num'>%.2f</span> 元支撑不破再低吸，"
                   "有效跌破则先离场观望。" % float(a["support"] or 0))
    elif a["bear"]:
        op_line = ("技术面不支持买入：反弹到 <span class='num'>%.2f</span> 元压力附近以减仓为主，"
                   "站不上 20 日线不谈反转。" % float(a["pressure"] or 0))
    else:
        op_line = ("技术面暂无明确买卖信号：等放量突破 <span class='num'>%.2f</span> 元再跟进，"
                   "或跌破 <span class='num'>%.2f</span> 元先离场。" % (float(a["pressure"] or 0), float(a["support"] or 0)))

    # ---------- 优势 / 风险 标签 ----------
    goods, bads = [], []
    if a["bull"]:
        goods.append("均线多头排列")
    if a["above_ma60"]:
        goods.append("站上 60 日线")
    if "金叉" in ms:
        goods.append("MACD 金叉")
    elif mc > 0:
        goods.append("MACD 红柱")
    if a["bot_div"]:
        goods.append("底背离止跌信号")
    if a["big_yang"]:
        goods.append("放量大阳线")
    if a["limit_up"]:
        goods.append("近期涨停")
    if _r and 45 <= rmax <= 72:
        goods.append("RSI 健康区")
    if ("W底" in pnames) or ("头肩底" in pnames):
        goods.append("底部形态")

    if a["bear"]:
        bads.append("均线空头排列")
    if not a["above_ma60"] and a.get("ma60"):
        bads.append("跌破 60 日线")
    if "死叉" in ms:
        bads.append("MACD 死叉")
    if a["top_div"]:
        bads.append("顶背离")
    if rmax > 85:
        bads.append("RSI 超买")
    if a["big_yin"]:
        bads.append("放量大阴线")
    if a["limit_dn"]:
        bads.append("近期跌停")
    if a["long_up_shadow"]:
        bads.append("上影线抛压")
    if ("M头" in pnames) or ("头肩顶" in pnames):
        bads.append("顶部形态")
    if vr <= 0.8 and rising:
        bads.append("缩量上涨")
    if pos >= 0.85:
        bads.append("贴近区间上沿")

    tags = "".join("<span class='qc-tag good'>✅ %s</span>" % x for x in goods[:4])
    tags += "".join("<span class='qc-tag bad'>⚠️ %s</span>" % x for x in bads[:4])
    if not tags:
        tags = "<span class='qc-tag'>多空信号均不明显</span>"

    inner = ("<div class='qc-top'>"
             "<div class='qc-score'><div class='qc-num' style='color:%s'>%.0f</div>"
             "<div class='qc-unit'>技术面质地分</div></div>"
             "<div class='qc-verdict'><div class='qc-grade' style='color:%s'>%s</div>"
             "<div class='qc-desc'>%s</div></div>"
             "</div>"
             "<div class='qc-dims'>%s</div>"
             "<div class='qc-lines'>"
             "<div class='k'>📈 <b>趋势：</b>%s</div>"
             "<div class='k'>⚡ <b>动能：</b>%s</div>"
             "<div class='k'>🎯 <b>操作：</b>%s</div>"
             "</div>"
             "<div class='qc-tags'>%s</div>"
             ) % (col, total, col, grade, tone, dims, s_line, m_line, op_line, tags)
    return sec("⚡ 技术面质地总评（先看这里）", inner)


# ---- 均线体系·深度篇（移植自《均线体系AI分析Skill》v3.1 详版核心五块）----
def build_ma_deep(df, a, f, concl_html=""):
    """均线体系深度分析（编号③，一张大卡）：内部五个方向——
    一、走势结构还原（先看懂它从哪来）/ 二、量价配合分析（量在说什么）/
    三、多空力量对比 / 四、操作策略·分情景（最重要的部分）/ 五、关键价位表（并入结论与操作建议）。
    任何一步异常都由调用方兜底（跳过深度篇），绝不影响 6 模块主报告。"""
    d = df.tail(120).reset_index(drop=True)
    n = len(d)
    if n < 30:
        return ""
    price = float(a["price"])
    ma5, ma20, ma60 = a.get("ma5"), a.get("ma20"), a.get("ma60")
    vol20 = float(d["volume"].tail(20).mean()) or 0.0

    def _f(x):
        return ("%.2f" % x) if isinstance(x, (int, float)) and x == x else "—"

    def dstr(i):
        try:
            return d.loc[i, "date"].strftime("%m-%d")
        except Exception:
            return ""

    # ===== 1) 走势结构还原（先看懂它从哪来）=====
    hi_pos = int(d["high"].values.argmax())
    peak = float(d["high"].iloc[hi_pos]); peak_day = dstr(hi_pos)
    after = d.iloc[hi_pos:]
    lo_rel = int(after["low"].values.argmin())
    lo_pos = hi_pos + lo_rel
    trough = float(after["low"].iloc[lo_rel]); trough_day = dstr(lo_pos)
    dd = (trough / peak - 1) * 100 if peak else 0.0
    base = d.iloc[lo_pos: max(lo_pos + 1, n - 5)]
    base_days = len(base)
    base_hi = float(base["high"].max()) if base_days else trough
    base_lo = float(base["low"].min()) if base_days else trough
    base_width = (base_hi - base_lo) / base_lo * 100 if base_lo else 0.0
    pre_vol = float(d["volume"].iloc[max(0, hi_pos - 19): hi_pos + 1].mean()) if hi_pos else 0.0
    base_vol = float(base["volume"].mean()) if base_days else 0.0
    shrink = (base_vol / pre_vol * 100) if pre_vol else 0.0
    sideways = base_days >= 10 and base_width <= 20
    recent5_mult = (float(d["volume"].tail(5).mean()) / vol20) if vol20 else 1.0
    breakout = sideways and price > base_hi and recent5_mult > 1.3
    chg5 = (price / float(d["close"].iloc[-6]) - 1) * 100 if n >= 6 else 0.0

    seg = ["① <b>%s</b> 阶段冲高至 <span class='up'>%.2f</span> 元（近 120 日高点）" % (peak_day, peak)]
    if dd <= -12:
        seg.append("② 随后回落，<b>%s</b> 最低到 <span class='dn'>%.2f</span> 元，最大回撤 <span class='dn'>%.0f%%</span>" % (trough_day, trough, dd))
    else:
        seg.append("② 高点之后回撤有限（约 %.0f%%），未出现深度回调" % dd)
    if sideways:
        t3 = "③ 之后约 <b>%d</b> 个交易日在 <span class='num'>%.2f~%.2f</span> 窄幅整理（振幅 %.0f%%）" % (base_days, base_lo, base_hi, base_width)
        if shrink and shrink < 90:
            t3 += "，期间量能缩到高量期的 %.0f%%——浮筹清洗较充分" % shrink
        seg.append(t3)
    else:
        seg.append("③ 低点之后仅 %d 个交易日、波动区间约 %.0f%%，尚未形成充分横盘的底部结构" % (base_days, base_width))
    seg.append("④ 当前：近 5 日 <b>%+.1f%%</b>，量能为 20 日均量的 <span class='num'>%.1f</span> 倍" % (chg5, recent5_mult))
    seg_html = "".join("<div class='k'>%s</div>" % s for s in seg)

    # 120 日时间线彩条：四段宽度按真实交易日天数比例，一眼看懂「从哪来」
    phases = []
    if hi_pos > 0:
        phases.append((hi_pos, "#f2a7ae", "冲高", "%s 达 %.2f" % (peak_day, peak)))
    if lo_pos > hi_pos:
        phases.append((lo_pos - hi_pos, "#8fc7a8", "回落", "%s 低至 %.2f" % (trough_day, trough)))
    base_end = max(lo_pos + 1, n - 5)
    if base_end > lo_pos:
        phases.append((base_end - lo_pos, "#e5c98a", "整理", "%d 个交易日" % (base_end - lo_pos)))
    if n > base_end:
        phases.append((n - base_end, "#c8102e", "当前", "价 %.2f" % price))
    if phases:
        tl_bar = "".join("<i style='width:%.2f%%;background:%s'></i>"
                         % (max(p[0], 0) / n * 100, p[1]) for p in phases)
        tl_lab = "".join("<span style='width:%.2f%%'><b>%s</b>%s</span>"
                         % (max(p[0], 0) / n * 100, p[2], p[3]) for p in phases)
        tl_html = ("<div class='tl'><div class='tl-bar'>%s</div>"
                   "<div class='tl-lab'>%s</div></div>" % (tl_bar, tl_lab))
    else:
        tl_html = ""

    if dd <= -25 and sideways and breakout:
        judge = "【结构判定】深跌 → 充分横盘筑底 → 放量突破＝<b>低位启动结构</b>（「龙抬头」雏形）——跌透、横够、真放量三样齐了，才有资格谈买点。"
    elif dd <= -25 and sideways:
        judge = "【结构判定】深跌＋横盘筑底已完成，但<b>尚未放量突破</b>——底像做好了，等量能表态、方向选择。"
    elif dd <= -25:
        judge = "【结构判定】深跌之后横盘时间不够——更像<b>下跌途中的反抽</b>，谨慎对待。"
    elif a.get("trend") == "上升":
        judge = "【结构判定】回撤浅、重心上移＝<b>趋势延续结构</b>，回踩均线仍是低吸思路。"
    else:
        judge = "【结构判定】震荡整理结构，方向未选，多空都在等催化剂。"
    deep1 = ("<h3>一、走势结构还原（先看懂它从哪来）</h3>" + tl_html +
             seg_html + "<div class='k' style='margin-top:6px'>%s</div>" % judge +
             "<div style='font-size:12px;color:#666;margin-top:6px'>时间线还原自近 120 个交易日真实 K 线，非预测。</div>")

    # ===== 2) 量价配合分析（逐日摆数字）=====
    shares = None
    fmv = f.get("float_mv")
    try:
        if fmv and price:
            shares = float(fmv) * 1e8 / price
    except Exception:
        shares = None
    rows = ""; turn2 = 0.0
    for i in range(max(1, n - 3), n):
        r = d.iloc[i]; rp = d.iloc[i - 1]
        chg = (float(r["close"]) / float(rp["close"]) - 1) * 100
        v = float(r["volume"]); mult = (v / vol20) if vol20 else 0.0
        tr_txt = "—"
        if shares:
            tr = v / shares * 100
            turn2 += tr
            tr_txt = "%.2f%%" % tr
        c = "up" if chg >= 0 else "dn"
        bar_w = min(100.0, mult / 3.0 * 100) if vol20 else 0
        bar_c = "#d81e2c" if chg >= 0 else "#0a8f52"
        rows += ("<tr><td>%s</td><td class='%s'>%+.2f%%</td><td>%.0f 万</td>"
                 "<td><span class='num'>%.1f</span> 倍"
                 "<div class='vbar'><i style='width:%.0f%%;background:%s'></i></div></td>"
                 "<td>%s</td></tr>"
                 % (dstr(i), c, chg, v / 1e4, mult, bar_w, bar_c, tr_txt))
    warn = ""
    if turn2 >= 15:
        warn += ("<div class='warn'>🚨 近两个交易日合计换手约 <b>%.0f%%</b>——流通盘约两成筹码换了主人。"
                 "放量上涨是真金白银，但也说明获利盘、解套盘在大量兑现，上方前期套牢区是最硬的墙。</div>" % turn2)
    if vol20:
        warn += ("<div class='k' style='margin-top:4px'>动能衰竭阈值：若成交量缩回 <span class='num'>%.0f 万</span>"
                 "（20 日均量的 0.8 倍）以下且价格滞涨，为短线动能衰竭信号。</div>" % (vol20 * 0.8 / 1e4))
        g_w = min(100.0, recent5_mult / 2.5 * 100)
        g_mark = min(98.0, 0.8 / 2.5 * 100)
        gauge = ("<div class='gauge'><i style='width:%.0f%%'></i><em style='left:%.0f%%'></em></div>"
                 "<div class='gauge-cap'><span>近 5 日均量：20 日均量的 %.1f 倍</span>"
                 "<span>▮ 竖线＝衰竭阈值 0.8 倍</span></div>"
                 % (g_w, g_mark, recent5_mult))
    else:
        gauge = ""
    deep2 = ("<h3 class='dh'>二、量价配合分析（量在说什么）</h3>" +
             "<table><tr><td>日期</td><td>涨跌</td><td>成交量</td><td>量能倍数</td><td>换手(估)</td></tr>%s</table>"
             "%s<div class='k'>%s</div>%s" % (rows, gauge, a["vol_rel"], warn))

    # ===== 3) 多空力量对比（双清单 + 胜负手）=====
    bulls = []; bears = []
    if a.get("bull"):
        bulls.append("均线多头排列（MA5&gt;MA10&gt;MA20&gt;MA60），短中长期同向向上")
    if a.get("above_ma60") and not a.get("bull"):
        bulls.append("现价站上 60 日决策线（%s 元）" % _f(ma60))
    if a.get("ma_dir60") == "向上":
        bulls.append("60 日线拐头向上，中期方向修复")
    if recent5_mult > 1.3:
        bulls.append("近 5 日量能为 20 日均量的 %.1f 倍，突破有真金白银" % recent5_mult)
    if sideways and shrink and shrink < 75:
        bulls.append("低位横盘缩量（缩至高量期 %.0f%%），浮筹清洗充分" % shrink)
    if a.get("macd_red"):
        bulls.append("MACD 零轴上方红柱，多头动能占优")
    if a.get("bot_div"):
        bulls.append("MACD 底背离，下跌动能衰竭")
    if peak > price and (peak / price - 1) * 100 > 10:
        bulls.append("距前高 %.2f 还有 %.0f%% 空间，无高位接力衰竭" % (peak, (peak / price - 1) * 100))
    if a.get("big_yang") or a.get("limit_up"):
        bulls.append("近日出现大阳线/涨停，主力进攻痕迹明显")
    if a.get("patterns"):
        bulls.append("识别到「%s」结构，技术面有支撑逻辑" % a["patterns"][0][0])
    bias5 = (price / ma5 - 1) * 100 if ma5 else 0.0
    if a.get("bear"):
        bears.append("均线空头排列（MA5&lt;MA10&lt;MA20&lt;MA60），中期趋势向下")
    if bias5 > 8:
        bears.append("短线乖离过大：现价高于 5 日线 %.1f%%，随时可能回来找均线" % bias5)
    if a.get("ma_dir60") == "向下":
        bears.append("60 日线仍向下（未拐头），中期套牢盘还在消化")
    if turn2 >= 15:
        bears.append("两日合计换手约 %.0f%%，多空分歧巨大" % turn2)
    if dd <= -15 and peak > price:
        bears.append("上方 %.2f~%.2f 为前期下跌密集成交区，解套抛压重" % (trough + (peak - trough) * 0.5, peak))
    if a.get("top_div"):
        bears.append("MACD 顶背离预警")
    if a.get("rsi6") and a["rsi6"] > 70:
        bears.append("RSI6 进入超买区（%.0f），追高性价比低" % a["rsi6"])
    if a.get("macd_red") is False:
        bears.append("MACD 零轴下方绿柱，空头动能未消")
    bulls = bulls[:5]; bears = bears[:5]
    diff = len(bulls) - len(bears)
    if diff >= 3: ratio, rtxt, rcol = "7:3", "多头明显占优", "#d81e2c"
    elif diff == 2: ratio, rtxt, rcol = "约6:4", "多头占优", "#d81e2c"
    elif diff == 1: ratio, rtxt, rcol = "约5.5:4.5", "略偏多", "#d81e2c"
    elif diff == 0: ratio, rtxt, rcol = "5:5", "多空均衡", "#9c6500"
    elif diff == -1: ratio, rtxt, rcol = "约4.5:5.5", "略偏空", "#0a8f52"
    elif diff == -2: ratio, rtxt, rcol = "约4:6", "空头占优", "#0a8f52"
    else: ratio, rtxt, rcol = "3:7", "空头明显占优", "#0a8f52"
    if breakout:
        hand = "优势集中在「突破这件事已完成」——后半场看回踩能不能守住关键支撑，守得住才有第二段。"
    elif a.get("trend") == "下降":
        hand = "优势在空头一侧——反弹是减仓机会，不是进场机会。"
    else:
        hand = "优势不明显——方向选择前，管住手比做对更重要。"
    bl = "".join("<div class='li bull'><i>%d</i><p>%s</p></div>" % (i + 1, x) for i, x in enumerate(bulls)) or "<div class='k'>（暂无明显利多）</div>"
    sl = "".join("<div class='li bear'><i>%d</i><p>%s</p></div>" % (i + 1, x) for i, x in enumerate(bears)) or "<div class='k'>（暂无明显利空）</div>"
    # 力量对比条：多空占比按清单条数映射（70/60/55/50/45/40/30）
    bull_pct = 70 if diff >= 3 else 60 if diff == 2 else 55 if diff == 1 else \
        50 if diff == 0 else 45 if diff == -1 else 40 if diff == -2 else 30
    deep3 = ("<h3 class='dh'>三、多空力量对比</h3>"
             "<div class='pb'>"
             "<div class='pb-bull' style='width:%.0f%%'>多头 %.0f%%</div>"
             "<div class='pb-bear' style='flex:1'>空头 %.0f%%</div></div>"
             "<div class='pb-cap'><span>🔴 利多 %d 条</span>"
             "<span>力量对比 <b style='color:%s'>%s</b> · %s</span>"
             "<span>利空 %d 条 🟢</span></div>"
             "<h4 style='color:#d81e2c;margin:10px 0 2px'>✅ 利多因素（多头清单）</h4>%s"
             "<h4 style='color:#0a8f52;margin:10px 0 2px'>⚠️ 利空因素（空头清单）</h4>%s"
             "<div class='verdict' style='background:#f8fafc;border:1px solid #e8edf3'>"
             "<b>结论：</b>%s。%s</div>"
             % (bull_pct, bull_pct, 100 - bull_pct, len(bulls), rcol, ratio, rtxt,
                len(bears), bl, sl, rtxt, hand))

    # ===== 4) 操作策略·分情景 =====
    cands = [(v, nm) for v, nm in ((ma20, "20日线"), (ma60, "60日线")) if v]
    if cands:
        life_v, life_nm = min(cands, key=lambda t: abs(price - t[0]))
    else:
        life_v, life_nm = a.get("support"), "近30日低点支撑"
    glue = bool(ma20 and ma60 and abs(ma20 - ma60) / ma60 * 100 <= 1.5)
    eff_stop = life_v if life_v < price else a["support"]
    band_lo = min([v for v in (ma20, ma60, a.get("support")) if v])
    band_hi = ma5 if (ma5 and ma5 > band_lo) else (ma20 or band_lo * 1.03)
    band_hi = max(band_hi, band_lo * 1.01)
    high30 = float(d["high"].tail(30).max())
    boll_up = a.get("boll_up")
    pres1_v = max([x for x in (high30, boll_up, a.get("pressure")) if x and x > price * 1.005],
                  default=None) or a.get("pressure") or price * 1.05
    if a["verdict"] == "看多" and bias5 > 8:
        strat = "不追高，等回踩——现价已高于 5 日线 %.1f%%，跑得太快。让股价回来找均线，回踩不破再进，比追高赢面大。" % bias5
    elif a["verdict"] == "看多":
        strat = "偏多对待：现价贴着 5 日线（乖离 %.1f%%）；回踩 %s（%s）不破仍可低吸，破位再论。" % (bias5, life_nm, _f(life_v))
    elif a["verdict"] == "观望":
        strat = "观望等方向：现价在 %s~%s 区间拉锯，站稳上沿或跌破下沿再动手，中间不动。" % (_f(a["support"]), _f(a["pressure"]))
    else:
        strat = "回避为主：趋势偏空，反弹到压力位 %s 附近宜减仓，不抄底。" % _f(a["pressure"])
    wait_or = "现在不进，等回踩" if (bias5 > 5 or a["verdict"] != "看多") else "可轻仓跟，但更好的是等回踩"
    p1 = ("%s。理想买点＝回踩 <span class='num'>%.2f~%.2f</span> 支撑带（%s 附近），"
          "要求：缩量、当天收稳、次日不再创新低——那里下有均线托底，盈亏比最好。"
          % (wait_or, band_lo, band_hi, life_nm))
    p2 = ("成本在生死线 <span class='num'>%s</span>（%s）下方的，继续持有，止盈参考第一压力 "
          "<span class='num'>%s</span>；成本在现价附近的，把 %s 当最后的保命线，跌破无条件先走。"
          % (_f(life_v), life_nm, _f(pres1_v), life_nm))
    p3 = ("只在盘中回踩 5 日线（约 <span class='num'>%s</span>）不破时轻仓试，止损 "
          "<span class='num'>%s</span>；错了认亏，仓位不超过平时的一半。" % (_f(ma5), _f(eff_stop)))
    p4 = ("彻底等右侧——回踩企稳再升、或横盘 3~5 天缩量不破 <span class='num'>%s</span>，"
          "再决定进不进。宁可错过第一段，不做接盘侠。" % _f(life_v))
    s_rows = (
        "<tr><td>继续上攻，突破 <span class='up'>%s</span></td>"
        "<td>持有者继续拿、止盈上移到 <span class='num'>%s</span> 下方分批兑现；空仓者越涨越不追，等下一个更高的回踩点。</td></tr>"
        "<tr><td>横盘整理（<span class='num'>%s~%s</span> 缩量震荡）</td>"
        "<td>健康走势、突破后的正常呼吸。观察 3~5 天，缩量不破 <span class='num'>%s</span> 则结构完好，企稳后分批介入。</td></tr>"
        "<tr><td>跌破 <span class='dn'>%s</span>（止损线）</td>"
        "<td>当天无条件先出来，不等反弹不找理由；之后盯这条线，什么时候稳稳站回来，再按买点条件重新评估。</td></tr>"
        % (_f(pres1_v), _f(pres1_v * 0.97), _f(min(ma5 or life_v, life_v)), _f(pres1_v),
           _f(life_v), _f(eff_stop)))
    deep4 = ("<h3 class='dh'>四、操作策略 · 分情景（最重要的部分）</h3>" +
             "<div class='verdict' style='background:#fdf6ec;border:1px solid #f0d9b0'>"
             "<b>🎯 当前总策略：</b>%s</div>"
             "<h4 style='margin:10px 0 2px'>分人群怎么做</h4>"
             "<div class='pgrid'>"
             "<div class='pcard'><h5>💼 空仓者</h5>%s</div>"
             "<div class='pcard'><h5>📌 持仓者</h5>%s</div>"
             "<div class='pcard'><h5>⚡ 激进型</h5>%s</div>"
             "<div class='pcard'><h5>🛡 稳健型</h5>%s</div></div>"
             "<h4 style='margin:10px 0 2px'>三种情景预案</h4>"
             "<table><tr><td>情景</td><td>应对</td></tr>%s</table>"
             % (strat, p1, p2, p3, p4, s_rows))

    # ===== 5) 关键价位表（天花板 → 地板）=====
    high120 = float(d["high"].max()); high120_day = dstr(hi_pos)
    high60 = float(d["high"].tail(60).max())
    pres_list = []
    for v, why in ((high120, "%s 前高，中期天花板" % high120_day),
                   (high60, "近 60 日高点，第二道墙"),
                   (pres1_v, "近 30 日高点/布林上轨，第一道墙")):
        if v and v > price * 1.005 and all(abs(v - x[0]) / x[0] * 100 > 1 for x in pres_list):
            pres_list.append((v, why))
    pres_list.sort(reverse=True)
    lv_rows = []
    if pres_list:
        lv_rows.append(("终极压力", pres_list[0][0], pres_list[0][1]))
        for lab, (v, why) in zip(["上方压力②", "上方压力①"], pres_list[1:][-2:]):
            lv_rows.append((lab, v, why))
    else:
        lv_rows.append(("上方压力", None, "现价上方已无前高压制（处高位，谨防追高）"))
    if bias5 > 8:
        cur_why = "短线乖离偏大（高于 5 日线 %.1f%%）" % bias5
    else:
        cur_why = "现价贴着 5 日线（乖离 %.1f%%）" % bias5
    lv_rows.append(("当前价", price, cur_why))
    if ma5 and ma5 < price:
        lv_rows.append(("第一支撑", ma5, "5 日线，短线生命线"))
    else:
        lv_rows.append(("第一支撑", a["support"],
                        "近 30 日低点（5 日线在现价上方，暂不构成支撑）" if ma5 else "近 30 日低点"))
    if life_v < price:
        life_why = ("20日线 %.2f 与 60日线 %.2f 双线粘合，破位＝结构走坏" % (ma20, ma60)) if glue \
            else ("%s，破位＝结构走坏" % life_nm)
        lv_rows.append(("⭐ 关键支撑（生死线）", life_v, life_why))
        lv_rows.append(("止损线", life_v, "跌破必走，不许扛"))
    else:
        life_why = ("20日线 %.2f 与 60日线 %.2f 双线粘合；" % (ma20, ma60)) if glue else ""
        lv_rows.append(("⭐ 关键线（现价已失守）", life_v,
                        life_why + "现价在其下方，收复并站稳才算修复，失守期间按弱势对待"))
        lv_rows.append(("止损线", eff_stop, "近 30 日低点，跌破＝彻底走坏"))
    lv_rows.append(("理想买点（回踩）", "%.2f~%.2f" % (band_lo, band_hi), "缩量企稳再买，不抢跑"))
    def _chip_cls(tp):
        if "生死" in tp or "关键" in tp:
            return "star"
        if "止损" in tp:
            return "up"
        if "当前" in tp:
            return "gold"
        if "压力" in tp:
            return "up"
        return "dn"

    trows = ""
    for tp, v, why in lv_rows:
        if isinstance(v, (int, float)):
            txt = "<span class='num'>%.2f</span>" % v
        else:
            txt = "<span class='num'>%s</span>" % v
        trows += ("<tr><td><span class='chip %s'>%s</span></td><td>%s</td><td>%s</td></tr>"
                  % (_chip_cls(tp), tp, txt, why))
    # 现价标尺：地板(绿) → 天花板(红)，黑色游标＝现价位置
    lv_vals = [v for _, v, _ in lv_rows if isinstance(v, (int, float))] + [price]
    hi_ref, lo_ref = max(lv_vals), min(lv_vals)
    span = (hi_ref - lo_ref) or 1.0
    pos = max(2.0, min(98.0, (price - lo_ref) / span * 100))
    ruler = ("<div class='ruler'><em style='left:%.0f%%'></em></div>"
             "<div class='ruler-cap'><span>地板 %.2f</span>"
             "<span>📍 现价 %.2f</span><span>天花板 %.2f</span></div>"
             % (pos, lo_ref, price, hi_ref))
    deep5 = ("<h3 class='dh'>五、关键价位表</h3>" + ruler +
             "<table><tr><td>类型</td><td>价位（元）</td><td>说明</td></tr>%s</table>"
             "<div style='font-size:12px;color:#666;margin-top:6px'>价位全部来自真实 K 线的均线与前高前低，非目标价预测。</div>" % trows)
    # 原「③ 结论与操作建议」整卡并入价位表之后；观点冲突时以均线体系分析为主要参考
    if concl_html:
        deep5 += ("<h4 style='margin:12px 0 4px;color:#a80f26'>结论与操作建议（参考指标引擎；"
                  "与均线体系观点冲突时，以上方均线分析为主）</h4>" + concl_html)

    return sec("③ 均线体系深度分析（先看懂它从哪来，再决定怎么做）",
               deep1 + deep2 + deep3 + deep4 + deep5)


def build_report(symbol, meta, f, a, img_b64, concept, industry_boards, df=None):
    name = f.get("name") or meta.get("name") or symbol.upper()
    industry = f.get("industry") or "未知行业"
    today = datetime.date.today().strftime("%Y-%m-%d")
    pct = a["pct"]
    # 涨红跌绿（A股惯例）；hero 为红底，涨跌幅用白底胶囊承载，保证对比度
    pct_text_color = "#d81e2c" if pct >= 0 else "#0a8f52"
    pct_arrow = "▲" if pct >= 0 else "▼"

    # ---- 开篇：技术面质地总评（放在各模块之前，让学员先拿到一句话结论）----
    summary = build_quality(a, meta, f)

    # ---- 基础信息检索（原①基础信息识别 + ②代码信息检索合并；均线系统行已按用户要求移除）----
    rng_lo = float(meta.get("_low20", a["low"]))
    rng_hi = float(meta.get("_high20", a["high"]))
    mv = f.get("total_mv")
    mv_txt = ("%.0f 亿元" % mv) if mv else "—"
    pe = f.get("pe")
    pe_txt = ("%.2f" % pe) if pe else "—"
    m12 = ("<table>"
           "<tr><td>标的与代码</td><td><span class='num'>%s</span>（%s）</td></tr>"
           "<tr><td>实时价格</td><td><span class='num'>%.2f</span> 元（%+.2f%%）</td></tr>"
           "<tr><td>周期</td><td>日K（默认；图像/数据均判定为日线）</td></tr>"
           "<tr><td>近 20 日区间</td><td><span class='num'>%.2f</span> ~ <span class='num'>%.2f</span> 元</td></tr>"
           "<tr><td>总市值</td><td>%s</td></tr>"
           "<tr><td>市盈率(TTM)</td><td>%s</td></tr>"
           "<tr><td>主营业务</td><td>%s</td></tr>"
           "<tr><td>行业分类</td><td>%s</td></tr>"
           "<tr><td>有效性</td><td><span class='up'>有效</span>（已锁定标的）</td></tr>"
           "</table>") % (name, symbol.upper(), a["price"], pct, rng_lo, rng_hi,
                          mv_txt, pe_txt, f.get("main_biz") or "（主营业务数据暂未获取）",
                          industry)

    # ---- ③ 趋势与结构 · 技术指标（原④⑤合并；原③K线形态识别已按用户要求移除，仅保留计算供总评使用）----
    m4 = ("<table>"
          "<tr><td>趋势判断</td><td><b>%s</b>（短期%s、近 20 日区间涨幅 %+.1f%%、60 日 %+.1f%%）</td></tr>"
          "<tr><td>支撑位</td><td><span class='dn'>%.2f</span> 元附近（依据：%s）</td></tr>"
          "<tr><td>压力位</td><td><span class='up'>%.2f</span> 元附近（依据：%s）</td></tr>"
          "</table>") % (a["trend"], "偏多" if a["bull"] else ("偏空" if a["bear"] else "方向待选"),
                         a["chg20"], a["chg60"], a["support"], a["sup_reason"],
                         a["pressure"], a["pres_reason"])

    # ---- ⑤ 技术指标识别 + K线图（并入③展示）----
    m5 = ("<table>"
          "<tr><td>MACD</td><td>DIF=%.3f、DEA=%.3f、柱=%.3f；%s</td></tr>"
          "<tr><td>RSI（6/12/24）</td><td>%.1f / %.1f / %.1f；%s</td></tr>"
          "<tr><td>KDJ</td><td>K=%.1f、D=%.1f、J=%.1f；%s</td></tr>"
          "<tr><td>成交量</td><td>%s；%s</td></tr>"
          "</table>"
          "<div class='k' style='margin-top:8px'>数据来源：基于工具获取的历史日 K 线与指标计算（非图像识别）。</div>"
          "<img src='data:image/png;base64,%s' alt='K线图'>"
          ) % (a["dif"], a["dea"], a["macd"], a["macd_state"],
               a["rsi6"], a["rsi12"], a["rsi24"], a["rsi_state"],
               a["k"], a["d"], a["j"], a["kdj_state"],
               a["vol_state"], a["vol_rel"], img_b64)

    # ---- 结论与操作建议（m6，并入深度篇「五、关键价位表」内）----
    reasons_html = "".join("<div class='k'>%d. %s</div>" % (i + 1, r)
                           for i, r in enumerate(a["reasons"][:4]))
    risk = ("以上内容为AI生成的公开数据整理，仅供参考，不构成任何投资建议。"
            "股市有风险，投资决策请自行判断，或咨询持牌证券投资咨询机构。")
    # 分析方向按 A股惯例着色：看多红 / 看空绿 / 观望金
    _v = a["verdict"]
    verdict_color = ("#d81e2c" if "多" in _v else
                     ("#0a8f52" if "空" in _v else "#9c6500"))
    m6 = ("<div class='verdict' style='background:#fdf5f6;border:1px solid #f0d5da'>"
          "<span style='font-size:12.5px;color:#8c1622;font-weight:700'>分析方向</span>　"
          "<b style='color:%s;font-size:17px'>%s</b>　"
          "<span style='font-size:12.5px;color:#6b7686'>动能评分 <span class='num'>%.1f</span></span></div>"
          "<h3>核心理由</h3>%s"
          "<h3>后续走势</h3>"
          "<div class='k'>· 短期（1-3 日）：%s</div>"
          "<div class='k'>· 中期（1-2 周）：%s</div>"
          "<h3>操作建议</h3>"
          "<div class='k'>· 买入点：<span class='dn'>%.2f</span> 元附近（回踩支撑不破）</div>"
          "<div class='k'>· 卖出点：<span class='up'>%.2f</span> 元附近（触压或背离）</div>"
          ) % (verdict_color, _v, a["score"], reasons_html, a["short_term"], a["mid_term"],
               a["buy_point"], a["sell_point"])

    # ---- ③ 均线体系深度分析（五个方向合为一张大卡，结论卡并入价位表；失败时兜底单独出结论卡）----
    deep_html = ""
    if df is not None:
        try:
            deep_html = build_ma_deep(df, a, f, concl_html=m6)
        except Exception:
            deep_html = sec("③ 结论与操作建议", m6)
    if not deep_html:
        deep_html = sec("③ 结论与操作建议", m6)

    # ---- ④ 题材实时热度（增值附录）----
    ind_chg = None
    ind_board = _match_board(industry_boards, industry)
    concept_board = _match_board(concept, industry)
    if ind_board:
        try:
            ind_chg = float(ind_board.get("chg", 0))
        except Exception:
            ind_chg = None
    if ind_chg is not None:
        ind_chg_txt = "%.2f%%" % ind_chg
        ind_strength = ("行业今日走强 🔥" if ind_chg >= 1.5
                        else "行业温和上行" if ind_chg > 0
                        else "行业承压 💧" if ind_chg <= -1.5 else "行业偏弱")
    else:
        ind_chg_txt = "—"; ind_strength = "实时涨跌暂不可用"
    if concept_board:
        crank = concept["list"].index(concept_board) + 1
        ctotal = len(concept["list"])
        rank_note = ("🎯 该赛道位列全市场题材实时热度第 %d / %d 名，属当前资金主线！"
                     % (crank, ctotal)) if crank <= 30 else (
            "该赛道位列全市场题材实时热度第 %d / %d 名，热度中等。" % (crank, ctotal))
        rank_html = "<div class='rankhi'>%s</div>" % rank_note
    else:
        rank_html = "<div class='k' style='margin-top:4px'>（该赛道未进入题材热度统计）</div>"
    top = concept.get("list", [])[:8]
    medals = ["🥇", "🥈", "🥉"]
    rows = ""
    for i, b in enumerate(top):
        medal = medals[i] if i < 3 else ("%d." % (i + 1))
        c = "up" if b["chg"] >= 0 else "dn"
        sign = "+" if b["chg"] >= 0 else ""
        net = "%.1f亿" % float(b.get("amount") or 0)
        tr_bg = " class='top3'" if i < 3 else ""
        rows += ("<tr%s><td>%s %s</td><td class='%s'>%s%.2f%%</td>"
                 "<td><span class='num'>%s</span></td><td>%s</td></tr>"
                 % (tr_bg, medal, b["name"], c, sign, b["chg"], net, b["leader"] or "—"))
    if not rows:
        rows = "<tr><td colspan='4'>题材实时数据暂不可用，请稍后重试</td></tr>"
    updated = concept.get("updated", "")
    m7 = ("<div class='k'>🏭 <b>个股赛道：</b>%s（实时 %s）%s</div>"
          "%s"
          "<div class='k' style='margin-top:10px'>🔥 <b>全市场概念题材实时热度榜 TOP8</b>（更新 %s）</div>"
          "<table><tr><td>题材</td><td>涨跌幅</td><td>板块成交额</td><td>领涨股</td></tr>%s</table>"
          ) % (industry, ind_chg_txt, ind_strength, rank_html, updated, rows)

    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>K线大师 · %s</title>
<style>%s</style></head><body>

<div class="hero">
  <h1>📊 K线大师</h1>
  <div class="sub">%s（%s）· %s</div>
  <div class="price">%.2f<span class="pct" style="color:%s">%s %+.2f%%</span></div>
  <span class="badge">%s · 实时行情版</span>
</div>

%s
%s
%s
%s

<div class="sec"><h2>④ 题材实时热度（增值附录）</h2>%s</div>

<div class="risk">⚠️ %s</div>

<div class="backwrap"><a class="backbtn" href="./" target="_top">🔍 返回首页 · 再查一只</a></div>

<div class="foot">K线大师（实时行情版）· 数据来源：腾讯行情 / 东方财富 F10 / 公开行情接口<br>
报告由指标规则引擎生成 · 仅供学习交流</div>

</body></html>""" % (
        name, CSS, name, symbol.upper(), industry, a["price"],
        pct_text_color, pct_arrow, pct, today, summary,
        sec("① 基础信息检索", m12),
        sec("② 趋势与结构 · 技术指标",
            m4 + "<h3>技术指标识别 + K线图</h3>" + m5),
        deep_html, m7, risk)

    return html


# 7. FastAPI
app = FastAPI(title="K线大师 Web · 实时行情版（③均线体系深度分析）")


class Req(BaseModel):
    symbol: str


@app.get("/", response_class=HTMLResponse)
async def index():
    with open(os.path.join(BASE_DIR, "index.html"), encoding="utf-8") as fp:
        return HTMLResponse(
            fp.read(),
            # 首页永不缓存：前端请求路径修复后，旧页面缓存会让学员一直看到"分析失败"
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                     "Pragma": "no-cache", "Expires": "0"},
        )


@app.get("/guide", response_class=HTMLResponse)
async def guide():
    with open(os.path.join(BASE_DIR, "guide.html"), encoding="utf-8") as fp:
        return HTMLResponse(
            fp.read(),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )


@app.post("/analyze")
async def analyze_endpoint(req: Req):
    try:
        symbol = resolve_symbol(req.symbol)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        df = fetch_kline(symbol, datalen=200)
    except Exception as e:
        raise HTTPException(status_code=502, detail="行情获取失败：%s" % e)

    f = fetch_fundamentals(symbol)
    quote = fetch_quote(symbol) or {}
    meta = {
        "name": f.get("name") or quote.get("name", symbol.upper()),
        "pct": f.get("pct", quote.get("pct", 0.0)),
        "_low20": float(df["low"].tail(20).min()),
        "_high20": float(df["high"].tail(20).max()),
    }

    concept = get_board_heat("concept", CONCEPT_CACHE)
    industry_boards = get_board_heat("industry", INDUSTRY_CACHE)

    a = analyze(df, meta, f)
    img = plot_kline(df)
    html = build_report(symbol, meta, f, a, img, concept, industry_boards, df=df)
    return HTMLResponse(html)


@app.get("/health")
async def health():
    return {"status": "ok", "mode": "realtime-quote-6module+ma-deep-v2"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
