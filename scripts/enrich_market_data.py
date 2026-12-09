#!/usr/bin/env python3
"""
Market, Valuation & Company Business Profile Enrichment Pipeline.

For every unique issuer discovered in data/raw_form4.json:
  1. Quote & Technical Context (Yahoo Finance v8/finance/chart):
     - Latest closing price, daily % change
     - 52-week high & low
     - 1M (~21 trading days), 3M (~63 trading days), and YTD returns
     - 20-day average daily dollar volume (ADV20)
  2. Valuation & Catalysts (yfinance with graceful fallback):
     - Market Cap, Enterprise Value, Trailing/Forward P/E, EV/EBITDA, P/B
     - YoY Revenue Growth, FCF Yield, Net Debt
     - Short % of Float, Institutional Ownership %, Next Earnings Date
  3. Cached Business Profiles (data/company_profiles.json):
     - Business description, Sector, Industry, Website, Exchange
     - Falls back to SEC EDGAR submissions/CIK{cik}.json SIC metadata when needed
"""

from __future__ import annotations

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yfinance as yf

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("enrich_market_data")

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
RAW_FORM4_PATH = DATA_DIR / "raw_form4.json"
PROFILES_PATH = DATA_DIR / "company_profiles.json"
OUTPUT_PATH = DATA_DIR / "market_data.json"

SEC_USER_AGENT = os.environ.get(
    "SEC_USER_AGENT", "InsiderBuyingTerminal jlk610@gmail.com"
)
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MAX_WORKERS = int(os.environ.get("ENRICH_WORKERS", "8"))


def _safe_num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except (TypeError, ValueError):
        return None


def fetch_yahoo_chart(ticker: str, session: requests.Session) -> dict[str, Any]:
    """Fetch 1Y daily OHLCV via Yahoo Finance v8/finance/chart."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1y&interval=1d"
    try:
        resp = session.get(url, timeout=12)
        if resp.status_code != 200:
            return {}
        data = resp.json()
        results = data.get("chart", {}).get("result")
        if not results:
            return {}
        res = results[0]
        meta = res.get("meta", {})
        timestamps = res.get("timestamp") or []
        quote = (res.get("indicators", {}).get("quote") or [{}])[0]
        closes_raw = quote.get("close") or []
        highs_raw = quote.get("high") or []
        lows_raw = quote.get("low") or []
        vols_raw = quote.get("volume") or []

        valid_points = [
            (ts, c, h, l, v)
            for ts, c, h, l, v in zip(timestamps, closes_raw, highs_raw, lows_raw, vols_raw)
            if c is not None and c > 0
        ]
        if not valid_points:
            return {}

        last_price = _safe_num(meta.get("regularMarketPrice")) or float(valid_points[-1][1])
        prev_close = _safe_num(meta.get("chartPreviousClose"))
        if len(valid_points) >= 2:
            prev_day_close = float(valid_points[-2][1])
            daily_change_pct = round(((last_price - prev_day_close) / prev_day_close) * 100.0, 2)
        elif prev_close and prev_close > 0:
            daily_change_pct = round(((last_price - prev_close) / prev_close) * 100.0, 2)
        else:
            daily_change_pct = None

        valid_highs = [float(p[2]) for p in valid_points if p[2] is not None and p[2] > 0]
        valid_lows = [float(p[3]) for p in valid_points if p[3] is not None and p[3] > 0]
        high_52w = _safe_num(meta.get("fiftyTwoWeekHigh")) or (max(valid_highs) if valid_highs else last_price)
        low_52w = _safe_num(meta.get("fiftyTwoWeekLow")) or (min(valid_lows) if valid_lows else last_price)

        def calc_return(lookback_bars: int) -> float | None:
            if len(valid_points) <= lookback_bars:
                return None
            base = float(valid_points[-1 - lookback_bars][1])
            if base <= 0:
                return None
            return round(((last_price - base) / base) * 100.0, 2)

        ret_1m = calc_return(21)
        ret_3m = calc_return(63)

        # YTD return: first trading day of current year
        current_year = datetime.now(timezone.utc).year
        ytd_base = None
        for ts, c, _, _, _ in valid_points:
            if datetime.fromtimestamp(ts, tz=timezone.utc).year == current_year:
                ytd_base = float(c)
                break
        ret_ytd = (
            round(((last_price - ytd_base) / ytd_base) * 100.0, 2)
            if ytd_base and ytd_base > 0
            else None
        )

        # 20-day average daily dollar volume
        last_20 = valid_points[-20:]
        dollar_vols = [
            float(c) * float(v)
            for _, c, _, _, v in last_20
            if v is not None and v > 0
        ]
        adv_20d = round(sum(dollar_vols) / len(dollar_vols), 2) if dollar_vols else None

        return {
            "price": round(last_price, 4),
            "daily_change_pct": daily_change_pct,
            "high_52w": round(high_52w, 4) if high_52w else None,
            "low_52w": round(low_52w, 4) if low_52w else None,
            "return_1m_pct": ret_1m,
            "return_3m_pct": ret_3m,
            "return_ytd_pct": ret_ytd,
            "adv_20d": adv_20d,
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName") or "",
            "currency": meta.get("currency") or "USD",
        }
    except Exception:
        return {}


def fetch_yfinance_fundamentals(ticker: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch valuation metrics and profile metadata via yfinance."""
    fundamentals: dict[str, Any] = {}
    profile: dict[str, Any] = {}
    try:
        tk = yf.Ticker(ticker)
        info = tk.info or {}
        if not info or info.get("regularMarketPrice") is None and info.get("marketCap") is None and info.get("longBusinessSummary") is None:
            return fundamentals, profile

        market_cap = _safe_num(info.get("marketCap"))
        enterprise_value = _safe_num(info.get("enterpriseValue"))
        trailing_pe = _safe_num(info.get("trailingPE"))
        forward_pe = _safe_num(info.get("forwardPE"))
        ev_ebitda = _safe_num(info.get("enterpriseToEbitda"))
        price_to_book = _safe_num(info.get("priceToBook"))

        rev_growth_raw = _safe_num(info.get("revenueGrowth"))
        rev_growth_pct = round(rev_growth_raw * 100.0, 2) if rev_growth_raw is not None else None

        fcf = _safe_num(info.get("freeCashflow"))
        fcf_yield_pct = (
            round((fcf / market_cap) * 100.0, 2)
            if fcf is not None and market_cap and market_cap > 0
            else None
        )

        total_debt = _safe_num(info.get("totalDebt"))
        total_cash = _safe_num(info.get("totalCash"))
        net_debt = (
            round(total_debt - total_cash, 2)
            if total_debt is not None and total_cash is not None
            else None
        )

        short_float_raw = _safe_num(info.get("shortPercentOfFloat"))
        short_float_pct = (
            round(short_float_raw * 100.0, 2) if short_float_raw is not None else None
        )

        inst_own_raw = _safe_num(info.get("heldPercentInstitutions"))
        inst_own_pct = (
            round(inst_own_raw * 100.0, 2) if inst_own_raw is not None else None
        )

        earnings_date = None
        earnings_ts = info.get("earningsTimestamp") or info.get("earningsTimestampStart")
        if earnings_ts:
            try:
                earnings_date = datetime.fromtimestamp(int(earnings_ts), tz=timezone.utc).date().isoformat()
            except Exception:
                earnings_date = None

        fundamentals = {
            "market_cap": market_cap,
            "enterprise_value": enterprise_value,
            "trailing_pe": round(trailing_pe, 2) if trailing_pe is not None else None,
            "forward_pe": round(forward_pe, 2) if forward_pe is not None else None,
            "ev_ebitda": round(ev_ebitda, 2) if ev_ebitda is not None else None,
            "price_to_book": round(price_to_book, 2) if price_to_book is not None else None,
            "revenue_growth_yoy_pct": rev_growth_pct,
            "fcf_yield_pct": fcf_yield_pct,
            "net_debt": net_debt,
            "short_float_pct": short_float_pct,
            "inst_own_pct": inst_own_pct,
            "earnings_date": earnings_date,
            "_info_price": _safe_num(info.get("currentPrice") or info.get("regularMarketPrice")),
            "_info_prev_close": _safe_num(info.get("previousClose") or info.get("regularMarketPreviousClose")),
            "_info_high_52w": _safe_num(info.get("fiftyTwoWeekHigh")),
            "_info_low_52w": _safe_num(info.get("fiftyTwoWeekLow")),
            "_info_avg_vol": _safe_num(info.get("averageVolume10days") or info.get("averageVolume")),
            "_info_exchange": info.get("exchange") or "",
        }

        if info.get("longBusinessSummary") or info.get("sector") or info.get("industry"):
            profile = {
                "company_name": info.get("longName") or info.get("shortName") or "",
                "sector": info.get("sector") or "",
                "industry": info.get("industry") or "",
                "description": info.get("longBusinessSummary") or "",
                "website": info.get("website") or "",
                "employees": info.get("fullTimeEmployees"),
                "country": info.get("country") or "",
                "source": "yfinance",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
    except Exception:
        pass
    return fundamentals, profile


def fetch_batch_technicals(tickers: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-download 1Y daily OHLCV via yfinance to compute technical context reliably."""
    out: dict[str, dict[str, Any]] = {}
    if not tickers:
        return out
    try:
        df = yf.download(
            tickers=tickers,
            period="1y",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
        )
    except Exception as exc:
        log.warning("Batch yf.download failed (%s)", exc)
        return out

    current_year = datetime.now(timezone.utc).year
    single = len(tickers) == 1
    for t in tickers:
        try:
            sub = df if single else df[t]
            sub = sub.dropna(subset=["Close"])
            if sub.empty:
                continue
            closes = sub["Close"].tolist()
            highs = sub["High"].dropna().tolist()
            lows = sub["Low"].dropna().tolist()
            vols = sub["Volume"].tolist()
            dates = sub.index.tolist()

            last_price = float(closes[-1])
            daily_change_pct = (
                round(((last_price - float(closes[-2])) / float(closes[-2])) * 100.0, 2)
                if len(closes) >= 2 and float(closes[-2]) > 0
                else None
            )
            high_52w = float(max(highs)) if highs else last_price
            low_52w = float(min(lows)) if lows else last_price

            def calc_ret(bars: int) -> float | None:
                if len(closes) <= bars:
                    return None
                base = float(closes[-1 - bars])
                return round(((last_price - base) / base) * 100.0, 2) if base > 0 else None

            ret_1m = calc_ret(21)
            ret_3m = calc_ret(63)

            ytd_base = None
            for dt_idx, c in zip(dates, closes):
                if getattr(dt_idx, "year", None) == current_year:
                    ytd_base = float(c)
                    break
            ret_ytd = (
                round(((last_price - ytd_base) / ytd_base) * 100.0, 2)
                if ytd_base and ytd_base > 0
                else None
            )

            dvols = [
                float(c) * float(v)
                for c, v in zip(closes[-20:], vols[-20:])
                if v is not None and v == v and float(v) > 0
            ]
            adv_20d = round(sum(dvols) / len(dvols), 2) if dvols else None

            out[t] = {
                "price": round(last_price, 4),
                "daily_change_pct": daily_change_pct,
                "high_52w": round(high_52w, 4),
                "low_52w": round(low_52w, 4),
                "return_1m_pct": ret_1m,
                "return_3m_pct": ret_3m,
                "return_ytd_pct": ret_ytd,
                "adv_20d": adv_20d,
            }
        except Exception:
            continue
    return out


def fetch_sec_submission_profile(cik: str) -> dict[str, Any]:
    """Fallback profile metadata from SEC EDGAR submissions JSON."""
    if not cik:
        return {}
    cik_padded = cik.zfill(10)
    url = f"https://data.sec.gov/submissions/CIK{cik_padded}.json"
    try:
        resp = requests.get(
            url, headers={"User-Agent": SEC_USER_AGENT}, timeout=12
        )
        if resp.status_code != 200:
            return {}
        data = resp.json()
        sic_desc = data.get("sicDescription") or ""
        name = data.get("name") or ""
        exchanges = [e for e in (data.get("exchanges") or []) if e]
        state = data.get("stateOfIncorporation") or ""
        desc = (
            f"{name} operates in the {sic_desc} industry (SEC SIC {data.get('sic', 'N/A')})."
            if sic_desc
            else f"{name} is a publicly traded SEC reporting issuer (CIK {cik_padded})."
        )
        return {
            "company_name": name,
            "sector": sic_desc,
            "industry": sic_desc,
            "description": desc,
            "website": data.get("website") or "",
            "exchange": exchanges[0] if exchanges else "",
            "country": state,
            "source": "sec_edgar",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        return {}


def enrich_ticker(
    ticker: str,
    cik: str,
    issuer_name: str,
    existing_profile: dict[str, Any] | None,
    batch_tech: dict[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    chart = dict(batch_tech) if batch_tech else {}
    if not chart.get("price"):
        session = requests.Session()
        session.headers.update({"User-Agent": BROWSER_USER_AGENT})
        chart = fetch_yahoo_chart(ticker, session)

    fundamentals, yf_profile = fetch_yfinance_fundamentals(ticker)

    info_price = fundamentals.pop("_info_price", None)
    info_prev = fundamentals.pop("_info_prev_close", None)
    info_h52 = fundamentals.pop("_info_high_52w", None)
    info_l52 = fundamentals.pop("_info_low_52w", None)
    info_avg_vol = fundamentals.pop("_info_avg_vol", None)
    info_exch = fundamentals.pop("_info_exchange", "")

    price = chart.get("price") or (round(info_price, 4) if info_price else None)
    daily_chg = chart.get("daily_change_pct")
    if daily_chg is None and price and info_prev and info_prev > 0:
        daily_chg = round(((price - info_prev) / info_prev) * 100.0, 2)
    high_52w = chart.get("high_52w") or (round(info_h52, 4) if info_h52 else None)
    low_52w = chart.get("low_52w") or (round(info_l52, 4) if info_l52 else None)
    adv_20d = chart.get("adv_20d") or (
        round(price * info_avg_vol, 2) if price and info_avg_vol else None
    )

    merged: dict[str, Any] = {
        "ticker": ticker,
        "price": price,
        "daily_change_pct": daily_chg,
        "high_52w": high_52w,
        "low_52w": low_52w,
        "return_1m_pct": chart.get("return_1m_pct"),
        "return_3m_pct": chart.get("return_3m_pct"),
        "return_ytd_pct": chart.get("return_ytd_pct"),
        "adv_20d": adv_20d,
        "exchange": chart.get("exchange") or info_exch,
        **fundamentals,
    }

    new_profile: dict[str, Any] | None = None
    has_rich_cached = bool(
        existing_profile
        and existing_profile.get("description")
        and existing_profile.get("source") == "yfinance"
    )
    if not has_rich_cached:
        if yf_profile.get("description"):
            new_profile = yf_profile
        elif not existing_profile or not existing_profile.get("description"):
            sec_prof = fetch_sec_submission_profile(cik)
            if sec_prof:
                new_profile = sec_prof
            else:
                new_profile = {
                    "company_name": issuer_name,
                    "sector": "",
                    "industry": "",
                    "description": f"{issuer_name} ({ticker}) is a publicly traded SEC Form 4 reporting issuer.",
                    "website": "",
                    "source": "fallback",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }

    return ticker, merged, new_profile


def load_profiles() -> dict[str, Any]:
    if PROFILES_PATH.exists():
        try:
            return json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Could not load company_profiles.json (%s); starting fresh", exc)
    return {}


def main() -> None:
    if not RAW_FORM4_PATH.exists():
        raise FileNotFoundError(f"Missing {RAW_FORM4_PATH}. Run fetch_form4.py first.")

    raw = json.loads(RAW_FORM4_PATH.read_text(encoding="utf-8"))
    transactions = raw.get("transactions", [])

    ticker_meta: dict[str, dict[str, str]] = {}
    for tx in transactions:
        t = tx.get("ticker", "").strip().upper()
        if t and t not in ticker_meta:
            ticker_meta[t] = {
                "cik": tx.get("issuer_cik", ""),
                "issuer_name": tx.get("issuer_name", t),
            }

    profiles = load_profiles()
    tickers = sorted(ticker_meta.keys())
    log.info("Batch-fetching 1Y technicals via yfinance for %d unique tickers...", len(tickers))
    batch_tech_map = fetch_batch_technicals(tickers)
    log.info("Batch technicals populated for %d / %d tickers", len(batch_tech_map), len(tickers))

    log.info("Enriching fundamentals & profiles for %d unique tickers...", len(tickers))
    market_data: dict[str, Any] = {}
    completed = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(
                enrich_ticker,
                t,
                ticker_meta[t]["cik"],
                ticker_meta[t]["issuer_name"],
                profiles.get(t),
                batch_tech_map.get(t, {}),
            ): t
            for t in tickers
        }
        for fut in as_completed(futures):
            t, mdata, new_prof = fut.result()
            market_data[t] = mdata
            if new_prof:
                profiles[t] = new_prof
            completed += 1
            if completed % 25 == 0 or completed == len(tickers):
                log.info("Enriched %d / %d tickers", completed, len(tickers))

    PROFILES_PATH.write_text(json.dumps(profiles, indent=2, sort_keys=True), encoding="utf-8")
    OUTPUT_PATH.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "ticker_count": len(market_data),
                "tickers": market_data,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    log.info("Saved %s and updated %s", OUTPUT_PATH, PROFILES_PATH)


if __name__ == "__main__":
    main()
