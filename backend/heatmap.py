"""Live Market Heatmap data (NSE Indices & Constituent Stocks).

Primary feed uses NSE's public JSON endpoints (`/api/allIndices` and
`/api/equity-stockIndices`) with cookie priming and short in-memory caching.
If NSE blocks a cloud/datacenter IP or is temporarily unreachable, falls back
to Yahoo Finance index quotes (and the screener/quote feed for stock lists),
or synthetic demo data when `DATA_SOURCE=mock`.
"""
from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

import requests

from . import screener
from .sources import yahoo_feed as _yf

_IST = timezone(timedelta(hours=5, minutes=30))
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_NSE_BASE = "https://www.nseindia.com"
_NSE_HEATMAP_PAGE = _NSE_BASE + "/market-data/live-market-indices/heatmap"
_NSE_ALL_INDICES = _NSE_BASE + "/api/allIndices"
_NSE_STOCK_INDICES = _NSE_BASE + "/api/equity-stockIndices?index={index}"

_IDX_TTL = 15.0        # cache NSE allIndices for 15s
_STOCK_TTL = 15.0      # cache NSE stockIndices per index for 15s
_SESS_TTL = 300.0      # re-seed NSE cookies every 5 min

CATEGORIES = [
    {"id": "broad", "label": "Broad Market Indices", "nse_key": "BROAD MARKET INDICES"},
    {"id": "sectoral", "label": "Sectoral Indices", "nse_key": "SECTORAL INDICES"},
    {"id": "thematic", "label": "Thematic Indices", "nse_key": "THEMATIC INDICES"},
    {"id": "strategy", "label": "Strategy Indices", "nse_key": "STRATEGY INDICES"},
]
_NSE_KEY_TO_CAT = {c["nse_key"]: c["id"] for c in CATEGORIES}

# Fallback Yahoo Finance tickers when NSE blocks datacenter IPs.
_YAHOO_INDEX_FALLBACK: dict[str, list[tuple[str, str]]] = {
    "broad": [
        ("NIFTY 50", "^NSEI"),
        ("NIFTY NEXT 50", "^NSMIDCP"),
        ("NIFTY MIDCAP 50", "^NSEMDCP50"),
        ("NIFTY MIDCAP 100", "NIFTY_MIDCAP_100.NS"),
        ("NIFTY 100", "^CNX100"),
        ("NIFTY 200", "^CNX200"),
        ("NIFTY 500", "^CRSLDX"),
        ("INDIA VIX", "^INDIAVIX"),
    ],
    "sectoral": [
        ("NIFTY BANK", "^NSEBANK"),
        ("NIFTY IT", "^CNXIT"),
        ("NIFTY AUTO", "^CNXAUTO"),
        ("NIFTY PHARMA", "^CNXPHARMA"),
        ("NIFTY FMCG", "^CNXFMCG"),
        ("NIFTY METAL", "^CNXMETAL"),
        ("NIFTY REALTY", "^CNXREALTY"),
        ("NIFTY ENERGY", "^CNXENERGY"),
        ("NIFTY PSU BANK", "^CNXPSUBANK"),
        ("NIFTY MEDIA", "^CNXMEDIA"),
        ("NIFTY INFRA", "^CNXINFRA"),
        ("NIFTY FIN SERVICE", "NIFTY_FIN_SERVICE.NS"),
    ],
    "thematic": [
        ("NIFTY PSE", "^CNXPSE"),
        ("NIFTY MNC", "^CNXMNC"),
        ("NIFTY CONSUMPTION", "^CNXCONSUM"),
        ("NIFTY COMMODITIES", "^CNXCMDT"),
        ("NIFTY SERV SECTOR", "^CNXSERVICE"),
    ],
    "strategy": [
        ("NIFTY DIV OPPS 50", "^CNXDIVOP"),
        ("NIFTY100 ALPHA 30", "NIFTY100_ALPHA_30.NS"),
    ],
}

# Map major NSE index names to local screener universes if NSE constituent API is blocked.
_LOCAL_CONSTITUENTS: dict[str, list[str]] = {
    "NIFTY 50": screener.NIFTY50,
    "NIFTY BANK": screener.BANKNIFTY,
    "NIFTY 100": screener.NIFTY100,
    "NIFTY NEXT 50": [s for s in screener.NIFTY100 if s not in set(screener.NIFTY50)],
    "NIFTY IT": ["TCS", "INFY", "HCLTECH", "WIPRO", "TECHM", "LTIM", "PERSISTENT", "COFORGE", "MPHASIS", "LTTS"],
    "NIFTY AUTO": ["MARUTI", "M&M", "TATAMOTORS", "BAJAJ-AUTO", "EICHERMOT", "HEROMOTOCO", "TVSMOTOR", "ASHOKLEY", "BHARATFORG", "MOTHERSON", "BALKRISIND", "MRF"],
    "NIFTY PHARMA": ["SUNPHARMA", "CIPLA", "DRREDDY", "DIVISLAB", "TORNTPHARM", "LUPIN", "AUROPHARMA", "BIOCON", "ALKEM", "GLENMARK", "LAURUSLABS", "ZYDUSLIFE"],
    "NIFTY FMCG": ["HINDUNILVR", "ITC", "NESTLEIND", "BRITANNIA", "TATACONSUM", "GODREJCP", "DABUR", "MARICO", "COLPAL", "VBL", "UBL"],
    "NIFTY METAL": ["TATASTEEL", "JSWSTEEL", "HINDALCO", "VEDL", "COALINDIA", "NMDC", "SAIL", "JINDALSTEL", "HINDZINC", "NATIONALUM"],
    "NIFTY ENERGY": ["RELIANCE", "ONGC", "NTPC", "POWERGRID", "COALINDIA", "BPCL", "IOC", "GAIL", "TATAPOWER", "ADANIGREEN"],
    "NIFTY PSU BANK": ["SBIN", "BANKBARODA", "PNB", "CANBK", "UNIONBANK", "INDIANB", "BANKINDIA", "MAHABANK"],
    "NIFTY REALTY": ["DLF", "GODREJPROP", "OBEROIRLTY", "PRESTIGE", "PHOENIXLTD", "LODHA", "BRIGADE", "SOBHA"],
    "NIFTY FIN SERVICE": ["HDFCBANK", "ICICIBANK", "SBIN", "KOTAKBANK", "AXISBANK", "BAJFINANCE", "BAJAJFINSV", "SHRIRAMFIN", "SBILIFE", "HDFCLIFE", "CHOLAFIN", "PFC", "RECLTD"],
    "SENSEX": screener.SENSEX,
    "F&O TOP 50": screener.FO_STOCKS[:50],
}

_lock = threading.Lock()
_sess: Optional[requests.Session] = None
_sess_ts = 0.0
_idx_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_stock_cache: dict[str, dict[str, Any]] = {}


def _ist_stamp() -> str:
    return datetime.now(_IST).strftime("%d-%b-%Y %H:%M:%S IST")


def _get_session(force: bool = False) -> requests.Session:
    global _sess, _sess_ts
    now = time.time()
    if not force and _sess is not None and (now - _sess_ts) < _SESS_TTL:
        return _sess
    s = requests.Session()
    s.headers.update({
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": _NSE_HEATMAP_PAGE,
    })
    for url in (_NSE_BASE, _NSE_HEATMAP_PAGE):
        try:
            s.get(url, timeout=8)
        except requests.RequestException:
            pass
    _sess = s
    _sess_ts = now
    return s


def _fetch_nse_json(url: str) -> dict:
    last_err: Optional[Exception] = None
    for attempt in range(2):
        s = _get_session(force=attempt > 0)
        try:
            r = s.get(url, timeout=10)
            if r.status_code == 200 and r.text.strip().startswith("{"):
                return r.json()
            last_err = RuntimeError(f"HTTP {r.status_code}")
        except requests.RequestException as e:
            last_err = e
        time.sleep(0.4)
    raise RuntimeError(f"NSE request failed: {last_err}")


def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "" or v == "-":
            return default
        return float(str(v).replace(",", ""))
    except (ValueError, TypeError):
        return default


def _to_int(v: Any) -> Optional[int]:
    try:
        if v is None or v == "" or v == "-":
            return None
        return int(float(str(v).replace(",", "")))
    except (ValueError, TypeError):
        return None


def _parse_nse_all_indices(payload: dict) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {c["id"]: [] for c in CATEGORIES}
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        cat_id = _NSE_KEY_TO_CAT.get((item.get("key") or "").strip().upper())
        if not cat_id:
            continue
        name = (item.get("index") or item.get("indexSymbol") or "").strip()
        if not name:
            continue
        ltp = _to_float(item.get("last"))
        if ltp <= 0:
            continue
        prev = _to_float(item.get("previousClose"))
        chg = _to_float(item.get("variation"))
        chg_pct = _to_float(item.get("percentChange"))
        grouped[cat_id].append({
            "name": name,
            "symbol": (item.get("indexSymbol") or name).strip(),
            "ltp": round(ltp, 2),
            "chg": round(chg, 2),
            "chg_pct": round(chg_pct, 2),
            "open": round(_to_float(item.get("open")), 2),
            "high": round(_to_float(item.get("high")), 2),
            "low": round(_to_float(item.get("low")), 2),
            "prev_close": round(prev, 2),
            "advances": _to_int(item.get("advances")),
            "declines": _to_int(item.get("declines")),
            "unchanged": _to_int(item.get("unchanged")),
        })
    return grouped


def _fetch_yahoo_one_index(item: tuple[str, str, str]) -> tuple[str, Optional[dict]]:
    cat_id, label, ysym = item
    res = _yf._chart_json(ysym, "1d", "5d")
    if not res:
        return cat_id, None
    meta = res.get("meta") or {}
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    bars = [
        (o, h, l, c)
        for o, h, l, c in zip(opens, highs, lows, closes)
        if None not in (o, h, l, c)
    ]
    if not bars:
        return cat_id, None
    last = bars[-1]
    prev = float(bars[-2][3]) if len(bars) >= 2 else float(meta.get("chartPreviousClose") or last[0] or 0)
    ltp = float(meta.get("regularMarketPrice") or last[3] or 0)
    if ltp <= 0 or prev <= 0:
        return cat_id, None
    chg = ltp - prev
    chg_pct = (chg / prev) * 100
    return cat_id, {
        "name": label,
        "symbol": label,
        "ltp": round(ltp, 2),
        "chg": round(chg, 2),
        "chg_pct": round(chg_pct, 2),
        "open": round(float(last[0]), 2),
        "high": round(float(meta.get("regularMarketDayHigh") or last[1]), 2),
        "low": round(float(meta.get("regularMarketDayLow") or last[2]), 2),
        "prev_close": round(prev, 2),
        "advances": None,
        "declines": None,
        "unchanged": None,
    }


def _fetch_yahoo_indices() -> dict[str, list[dict]]:
    tasks = [
        (cat_id, label, ysym)
        for cat_id, pairs in _YAHOO_INDEX_FALLBACK.items()
        for label, ysym in pairs
    ]
    grouped: dict[str, list[dict]] = {c["id"]: [] for c in CATEGORIES}
    with ThreadPoolExecutor(max_workers=10) as pool:
        for cat_id, row in pool.map(_fetch_yahoo_one_index, tasks):
            if row:
                grouped[cat_id].append(row)
    return grouped


def demo_indices() -> dict:
    """Synthetic indices heatmap for Demo (`mock`) mode."""
    rng = random.Random(int(time.time() // 20))
    samples = {
        "broad": [
            ("NIFTY 50", 25648.50), ("NIFTY NEXT 50", 73410.85), ("NIFTY MIDCAP 50", 17959.90),
            ("NIFTY MIDCAP 100", 62048.80), ("NIFTY MIDCAP 150", 22725.30), ("NIFTY SMLCAP 50", 10060.45),
            ("NIFTY SMLCAP 100", 19758.00), ("NIFTY SMLCAP 250", 18051.10), ("NIFTY MIDSML 400", 21034.25),
            ("NIFTY 100", 26546.60), ("NIFTY 200", 14537.10), ("NIFTY500 MULTICAP", 16892.15),
            ("NIFTY LARGEMIDCAP 250", 17001.20), ("NIFTY MID SELECT", 14411.05), ("NIFTY TOTAL MKT", 13551.90),
            ("NIFTY MICROCAP 250", 25110.65), ("NIFTY 500", 24049.25), ("NIFTY FPI 150", 1616.85),
            ("NIFTY500 LMS EQL", 18700.75), ("NIFTY MIDSMALLCAP 400", 20553.10), ("NIFTY SMALLCAP 500", 20438.50),
        ],
        "sectoral": [
            ("NIFTY BANK", 53420.15), ("NIFTY IT", 43810.40), ("NIFTY AUTO", 24980.60),
            ("NIFTY PHARMA", 22750.30), ("NIFTY FMCG", 58410.75), ("NIFTY METAL", 9640.20),
            ("NIFTY REALTY", 1045.80), ("NIFTY ENERGY", 39820.10), ("NIFTY PSU BANK", 6980.45),
            ("NIFTY PRIVATE BANK", 26140.90), ("NIFTY MEDIA", 1985.30), ("NIFTY INFRA", 8920.55),
            ("NIFTY FIN SERVICE", 24890.15), ("NIFTY HEALTHCARE", 14320.40), ("NIFTY CONSUMER DUR", 41250.80),
            ("NIFTY OIL & GAS", 11840.25),
        ],
        "thematic": [
            ("NIFTY PSE", 10240.30), ("NIFTY CPSE", 6420.15), ("NIFTY MNC", 29850.60),
            ("NIFTY CONSUMPTION", 11940.25), ("NIFTY COMMODITIES", 9120.40), ("NIFTY SERV SECTOR", 32140.80),
            ("NIFTY INDIA DEFENCE", 7840.90), ("NIFTY INDIA DIGITAL", 9430.50), ("NIFTY EV & NEW AGE", 3120.40),
            ("NIFTY HOUSING", 7480.10), ("NIFTY MOBILITY", 9860.35), ("NIFTY RURAL", 21450.70),
        ],
        "strategy": [
            ("NIFTY ALPHA 50", 54210.40), ("NIFTY HIGH BETA 50", 4120.80), ("NIFTY LOW VOL 50", 24890.30),
            ("NIFTY QUALITY 30", 5980.25), ("NIFTY VALUE 20", 14210.60), ("NIFTY DIV OPPS 50", 6140.90),
            ("NIFTY200 MOMENTUM 30", 33980.45), ("NIFTY100 EQL WGT", 31420.15),
        ],
    }
    grouped: dict[str, list[dict]] = {}
    for cat_id, pairs in samples.items():
        items = []
        for name, base in pairs:
            pct = round(rng.uniform(-4.2, 4.4), 2)
            ltp = round(base * (1 + pct / 100), 2)
            items.append({
                "name": name,
                "symbol": name,
                "ltp": ltp,
                "chg": round(ltp - base, 2),
                "chg_pct": pct,
                "open": round(base * (1 + rng.uniform(-0.5, 0.5) / 100), 2),
                "high": round(ltp * 1.006, 2),
                "low": round(ltp * 0.994, 2),
                "prev_close": base,
                "advances": rng.randint(5, 35),
                "declines": rng.randint(5, 35),
                "unchanged": rng.randint(0, 3),
            })
        grouped[cat_id] = items
    return {
        "categories": [{"id": c["id"], "label": c["label"], "items": grouped.get(c["id"], [])} for c in CATEGORIES],
        "timestamp": _ist_stamp() + " (DEMO)",
        "feed": "mock",
        "live": False,
    }


def get_indices(source_name: str, market_open: bool, force: bool = False) -> dict:
    """Return Broad / Sectoral / Thematic / Strategy indices for the heatmap."""
    if source_name == "mock":
        return demo_indices()

    now = time.time()
    with _lock:
        cached = _idx_cache.get("data")
        fresh = cached and ((now - _idx_cache["ts"]) < _IDX_TTL or not market_open)
        if fresh and not force:
            return cached

    grouped: Optional[dict[str, list[dict]]] = None
    feed = "nse"
    timestamp = _ist_stamp()

    try:
        payload = _fetch_nse_json(_NSE_ALL_INDICES)
        parsed = _parse_nse_all_indices(payload)
        if any(parsed.values()):
            grouped = parsed
            timestamp = (payload.get("timestamp") or _ist_stamp()).strip()
            if "IST" not in timestamp and timestamp:
                timestamp += " IST"
    except Exception:  # noqa: BLE001 - fall back to Yahoo index quotes
        grouped = None

    if not grouped:
        feed = "yahoo"
        grouped = _fetch_yahoo_indices()

    if not any(grouped.values()):
        with _lock:
            if _idx_cache.get("data"):
                return _idx_cache["data"]

    result = {
        "categories": [
            {"id": c["id"], "label": c["label"], "items": grouped.get(c["id"], [])}
            for c in CATEGORIES
        ],
        "timestamp": timestamp,
        "feed": feed,
        "live": True,
    }
    if any(grouped.values()):
        with _lock:
            _idx_cache["ts"] = time.time()
            _idx_cache["data"] = result
    return result


def _parse_nse_stock_indices(payload: dict) -> tuple[list[dict], str]:
    rows: list[dict] = []
    ts = (payload.get("timestamp") or _ist_stamp()).strip()
    if ts and "IST" not in ts:
        ts += " IST"
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        # First row of equity-stockIndices is usually the index itself (priority == 1)
        if item.get("priority") == 1:
            continue
        sym = (item.get("symbol") or "").strip().upper()
        if not sym or sym.startswith("NIFTY "):
            continue
        ltp = _to_float(item.get("lastPrice"))
        if ltp <= 0:
            continue
        rows.append({
            "symbol": sym,
            "name": (item.get("meta") or {}).get("companyName") or sym,
            "ltp": round(ltp, 2),
            "chg": round(_to_float(item.get("change")), 2),
            "chg_pct": round(_to_float(item.get("pChange")), 2),
            "open": round(_to_float(item.get("open")), 2),
            "high": round(_to_float(item.get("dayHigh")), 2),
            "low": round(_to_float(item.get("dayLow")), 2),
            "prev_close": round(_to_float(item.get("previousClose")), 2),
            "volume": _to_int(item.get("totalTradedVolume")) or 0,
        })
    return rows, ts


def _quotes_to_rows(tickers: list[str], qmap: dict[str, dict]) -> list[dict]:
    rows: list[dict] = []
    for t in tickers:
        q = qmap.get(t)
        if not q:
            continue
        ltp = float(q.get("ltp") or 0)
        prev = float(q.get("prev_close") or 0)
        if ltp <= 0 or prev <= 0:
            continue
        chg = ltp - prev
        rows.append({
            "symbol": t,
            "name": t,
            "ltp": round(ltp, 2),
            "chg": round(chg, 2),
            "chg_pct": round((chg / prev) * 100, 2),
            "open": round(float(q.get("open") or 0), 2),
            "high": round(float(q.get("high") or 0), 2),
            "low": round(float(q.get("low") or 0), 2),
            "prev_close": round(prev, 2),
            "volume": int(float(q.get("volume") or 0)),
        })
    return rows


def _stock_rows_from_quotes(tickers: list[str], source: Any,
                            cached_quotes: Optional[dict[str, dict]] = None) -> list[dict]:
    qmap: dict[str, dict] = {}
    missing: list[str] = []
    for t in tickers:
        if cached_quotes and t in cached_quotes:
            qmap[t] = cached_quotes[t]
        else:
            missing.append(t)
    batch_fn = getattr(source, "fetch_batch_quotes", None)
    if callable(batch_fn) and missing:
        for i in range(0, len(missing), 50):
            try:
                part = batch_fn(missing[i:i + 50]) or {}
                qmap.update(part)
            except Exception:  # noqa: BLE001
                pass
    return _quotes_to_rows(tickers, qmap)


def demo_stocks(index_name: str) -> dict:
    syms = _LOCAL_CONSTITUENTS.get(index_name.upper()) or screener.NIFTY50
    rng = random.Random(int(time.time() // 20) + sum(ord(c) for c in index_name))
    items = []
    for sym in syms:
        base = round(rng.uniform(250, 4500), 2)
        pct = round(rng.uniform(-4.8, 4.8), 2)
        ltp = round(base * (1 + pct / 100), 2)
        items.append({
            "symbol": sym,
            "name": sym,
            "ltp": ltp,
            "chg": round(ltp - base, 2),
            "chg_pct": pct,
            "open": round(base, 2),
            "high": round(ltp * 1.01, 2),
            "low": round(ltp * 0.99, 2),
            "prev_close": base,
            "volume": rng.randint(200000, 12000000),
        })
    return {
        "index": index_name,
        "items": items,
        "timestamp": _ist_stamp() + " (DEMO)",
        "feed": "mock",
        "live": False,
    }


def get_stocks(index_name: str, source: Any, market_open: bool,
               cached_quotes: Optional[dict[str, dict]] = None,
               force: bool = False) -> dict:
    """Return constituent stocks for an NSE index (or local index universe)."""
    idx = (index_name or "NIFTY 50").strip()
    key = idx.upper()

    if getattr(source, "name", "") == "mock":
        return demo_stocks(idx)

    now = time.time()
    with _lock:
        entry = _stock_cache.get(key)
        fresh = entry and ((now - entry["ts"]) < _STOCK_TTL or not market_open)
        if fresh and not force:
            return entry["data"]

    items: list[dict] = []
    ts = _ist_stamp()
    feed = "nse"

    # Try NSE constituent endpoint first (works for every NSE Broad/Sectoral/Thematic/Strategy index).
    try:
        payload = _fetch_nse_json(_NSE_STOCK_INDICES.format(index=quote(idx)))
        items, ts = _parse_nse_stock_indices(payload)
    except Exception:  # noqa: BLE001
        items = []

    # Fallback: use known constituent list + active source/Yahoo quotes (or scanner cache).
    if not items:
        feed = getattr(source, "name", "yahoo")
        tickers = _LOCAL_CONSTITUENTS.get(key)
        if tickers:
            items = _stock_rows_from_quotes(tickers, source, cached_quotes=cached_quotes)

    if not items:
        with _lock:
            if entry:
                return entry["data"]

    res = {
        "index": idx,
        "items": items,
        "timestamp": ts,
        "feed": feed,
        "live": True,
    }
    if items:
        with _lock:
            _stock_cache[key] = {"ts": time.time(), "data": res}
    return res
