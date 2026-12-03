"""Unit tests for the live market heatmap module and FastAPI endpoints."""
from __future__ import annotations

from unittest.mock import patch

from backend import heatmap


def test_parse_nse_all_indices_groups_categories():
    payload = {
        "timestamp": "03-Dec-2026 15:40:31",
        "data": [
            {"key": "BROAD MARKET INDICES", "index": "NIFTY 50", "indexSymbol": "NIFTY 50",
             "last": "25648.50", "variation": "-20.1", "percentChange": "-0.08",
             "open": "25670", "high": "25700", "low": "25600", "previousClose": "25668.6",
             "advances": "22", "declines": "28", "unchanged": "0"},
            {"key": "SECTORAL INDICES", "index": "NIFTY BANK", "indexSymbol": "NIFTY BANK",
             "last": 53420.15, "variation": 180.5, "percentChange": 0.34},
            {"key": "THEMATIC INDICES", "index": "NIFTY PSE", "indexSymbol": "NIFTY PSE",
             "last": 10240.3, "variation": 110.2, "percentChange": 1.09},
            {"key": "STRATEGY INDICES", "index": "NIFTY ALPHA 50", "indexSymbol": "NIFTY ALPHA 50",
             "last": 54210.4, "variation": -120.0, "percentChange": -0.22},
            {"key": "BROAD MARKET INDICES", "index": "BAD ZERO", "last": 0},
        ],
    }
    grouped = heatmap._parse_nse_all_indices(payload)
    assert [x["name"] for x in grouped["broad"]] == ["NIFTY 50"]
    assert grouped["broad"][0]["chg_pct"] == -0.08
    assert grouped["broad"][0]["advances"] == 22
    assert [x["name"] for x in grouped["sectoral"]] == ["NIFTY BANK"]
    assert [x["name"] for x in grouped["thematic"]] == ["NIFTY PSE"]
    assert [x["name"] for x in grouped["strategy"]] == ["NIFTY ALPHA 50"]


def test_parse_nse_stock_indices_skips_index_header_row():
    payload = {
        "timestamp": "03-Dec-2026 15:40:31",
        "data": [
            {"priority": 1, "symbol": "NIFTY 50", "lastPrice": 25648.5, "pChange": -0.08},
            {"priority": 0, "symbol": "RELIANCE", "lastPrice": 1310.25, "change": 15.2,
             "pChange": 1.17, "open": 1295, "dayHigh": 1315, "dayLow": 1290,
             "previousClose": 1295.05, "totalTradedVolume": 8450000,
             "meta": {"companyName": "Reliance Industries Limited"}},
        ],
    }
    rows, ts = heatmap._parse_nse_stock_indices(payload)
    assert "IST" in ts
    assert len(rows) == 1
    assert rows[0]["symbol"] == "RELIANCE"
    assert rows[0]["name"] == "Reliance Industries Limited"
    assert rows[0]["chg_pct"] == 1.17


def test_get_indices_falls_back_to_yahoo_when_nse_fails():
    heatmap._idx_cache["ts"] = 0.0
    heatmap._idx_cache["data"] = None
    fake_yahoo = {
        "broad": [{"name": "NIFTY 50", "symbol": "NIFTY 50", "ltp": 25648.5, "chg_pct": -0.08}],
        "sectoral": [{"name": "NIFTY BANK", "symbol": "NIFTY BANK", "ltp": 53420.0, "chg_pct": 0.5}],
        "thematic": [],
        "strategy": [],
    }
    with patch("backend.heatmap._fetch_nse_json", side_effect=RuntimeError("blocked")), \
         patch("backend.heatmap._fetch_yahoo_indices", return_value=fake_yahoo):
        res = heatmap.get_indices("dhan", market_open=True, force=True)

    assert res["feed"] == "yahoo"
    assert res["live"] is True
    by_id = {c["id"]: c["items"] for c in res["categories"]}
    assert by_id["broad"][0]["name"] == "NIFTY 50"
    assert by_id["sectoral"][0]["name"] == "NIFTY BANK"


def test_get_stocks_reuses_cached_quotes_on_nse_failure():
    heatmap._stock_cache.clear()

    class _FakeSource:
        name = "fyers"
        called_with = []

        def fetch_batch_quotes(self, tickers):
            self.called_with.append(list(tickers))
            return {
                t: {"ticker": t, "ltp": 1020.0, "prev_close": 1000.0, "open": 1005.0,
                    "high": 1025.0, "low": 998.0, "volume": 50000}
                for t in tickers
            }

    src = _FakeSource()
    cached = {
        "HDFCBANK": {"ticker": "HDFCBANK", "ltp": 1700.0, "prev_close": 1680.0,
                     "open": 1685.0, "high": 1705.0, "low": 1675.0, "volume": 90000},
    }
    with patch("backend.heatmap._fetch_nse_json", side_effect=RuntimeError("blocked")):
        res = heatmap.get_stocks("NIFTY BANK", src, market_open=True, cached_quotes=cached, force=True)

    assert res["feed"] == "fyers"
    assert len(res["items"]) == len(heatmap._LOCAL_CONSTITUENTS["NIFTY BANK"])
    # HDFCBANK came from cache so fetch_batch_quotes shouldn't be called with it
    assert all("HDFCBANK" not in batch for batch in src.called_with)
    hdfc = next(x for x in res["items"] if x["symbol"] == "HDFCBANK")
    assert hdfc["ltp"] == 1700.0


def test_api_heatmap_endpoints_mock_mode(tmp_path, monkeypatch):
    from backend.journal import store as jstore
    prev_src = jstore.get_active_source()
    monkeypatch.setattr(jstore, "_DB_PATH", tmp_path / "hm_test.db")
    jstore.init()
    try:
        from backend import app as app_mod
        with patch.object(app_mod, "_source", type("_M", (), {"name": "mock"})()):
            d1 = app_mod.api_heatmap(force=0)
            assert d1["live"] is False
            assert len(d1["categories"]) == 4

            d2 = app_mod.api_heatmap_stocks(index="NIFTY BANK", force=0)
            assert d2["index"] == "NIFTY BANK"
            assert len(d2["items"]) > 0
    finally:
        jstore.set_active_source(prev_src)
