#!/usr/bin/env python3
"""
Derived Signals, Composite Opportunity Score (0-100) & Dashboard Payload Builder.

Combines:
  - data/raw_form4.json
  - data/market_data.json
  - data/company_profiles.json

Outputs:
  - data/latest.json
  - data/history/YYYY-MM-DD.json

Composite Opportunity Score (0-100) Methodology:
  1. Cluster Buying Count (30D)   [max 25 pts]: 4+ = 25; 3 = 21; 2 = 15; 1 = 6
  2. Executive Tier Weighting     [max 20 pts]: C-Suite +14; 10%+ Owner +10 (cap 20); Officer/Director = 6
  3. Total Dollar Size            [max 15 pts]: Log-scaled aggregate buy volume $10K..$5M+
  4. Personal Stake % Increase    [max 15 pts]: >=100%/New = 15; >=50% = 12.5; >=20% = 10; >=5% = 7; <5% = 3
  5. Discount to 52-Week High     [max 15 pts]: Linear scale up to 55%+ below 52W high = 15
  6. Insider Entry Spread         [max 10 pts]: <=-5% = 10; <=0% = 8.5; <=+3% = 6.5; <=+10% = 3.5; >+10% = 1
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("build_dashboard")

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
HISTORY_DIR = DATA_DIR / "history"
RAW_FORM4_PATH = DATA_DIR / "raw_form4.json"
MARKET_DATA_PATH = DATA_DIR / "market_data.json"
PROFILES_PATH = DATA_DIR / "company_profiles.json"
LATEST_PATH = DATA_DIR / "latest.json"

ET_TZ = ZoneInfo("America/New_York")

CSUITE_RE = re.compile(
    r"\b(ceo|chief\s+executive|cfo|chief\s+financial|coo|chief\s+operating|"
    r"president|pres\.?|exec\.?\s*chair|executive\s+chair|chairman\s+of\s+the\s+board)\b",
    re.IGNORECASE,
)


def is_csuite_tx(tx: dict[str, Any]) -> bool:
    title = f"{tx.get('insider_title', '')} {tx.get('insider_role', '')}"
    return bool(CSUITE_RE.search(title))


def compute_opportunity_score(
    cluster_30d: int,
    has_csuite: bool,
    has_ten_pct: bool,
    total_buy_value: float,
    max_stake_inc: float | None,
    has_new_position: bool,
    pct_below_52w_high: float | None,
    entry_spread_pct: float | None,
) -> tuple[float, dict[str, float]]:
    """Compute 0-100 Composite Opportunity Score and 6-factor breakdown."""
    # 1. Cluster Count (30D) - max 25 pts
    if cluster_30d >= 4:
        pts_cluster = 25.0
    elif cluster_30d == 3:
        pts_cluster = 21.0
    elif cluster_30d == 2:
        pts_cluster = 15.0
    else:
        pts_cluster = 6.0

    # 2. Executive Tier - max 20 pts
    pts_exec = 0.0
    if has_csuite:
        pts_exec += 14.0
    if has_ten_pct:
        pts_exec += 10.0
    if pts_exec == 0.0:
        pts_exec = 6.0
    pts_exec = min(20.0, pts_exec)

    # 3. Total Dollar Size - max 15 pts (log-scaled from $10K to $5M+)
    if total_buy_value <= 0:
        pts_size = 0.0
    elif total_buy_value < 10_000:
        pts_size = round(3.0 * (total_buy_value / 10_000.0), 2)
    else:
        log_min = math.log10(10_000.0)
        log_max = math.log10(5_000_000.0)
        clamped = min(total_buy_value, 5_000_000.0)
        ratio = (math.log10(clamped) - log_min) / (log_max - log_min)
        pts_size = round(3.0 + 12.0 * max(0.0, min(1.0, ratio)), 2)

    # 4. Personal Stake % Increase - max 15 pts
    if has_new_position or (max_stake_inc is not None and max_stake_inc >= 100.0):
        pts_stake = 15.0
    elif max_stake_inc is not None and max_stake_inc >= 50.0:
        pts_stake = 12.5
    elif max_stake_inc is not None and max_stake_inc >= 20.0:
        pts_stake = 10.0
    elif max_stake_inc is not None and max_stake_inc >= 5.0:
        pts_stake = 7.0
    elif max_stake_inc is not None:
        pts_stake = 3.0
    else:
        pts_stake = 5.0

    # 5. Discount to 52-Week High - max 15 pts (linear up to 55%+ drawdown)
    if pct_below_52w_high is not None and pct_below_52w_high > 0:
        pts_52w = round(15.0 * min(pct_below_52w_high, 55.0) / 55.0, 2)
    else:
        pts_52w = 0.0

    # 6. Insider Entry Spread - max 10 pts
    if entry_spread_pct is None:
        pts_spread = 5.0
    elif entry_spread_pct <= -5.0:
        pts_spread = 10.0
    elif entry_spread_pct <= 0.0:
        pts_spread = 8.5
    elif entry_spread_pct <= 3.0:
        pts_spread = 6.5
    elif entry_spread_pct <= 10.0:
        pts_spread = 3.5
    else:
        pts_spread = 1.0

    total = round(
        min(100.0, pts_cluster + pts_exec + pts_size + pts_stake + pts_52w + pts_spread),
        1,
    )
    breakdown = {
        "cluster": round(pts_cluster, 1),
        "exec_tier": round(pts_exec, 1),
        "dollar_size": round(pts_size, 1),
        "stake_increase": round(pts_stake, 1),
        "discount_52w": round(pts_52w, 1),
        "entry_spread": round(pts_spread, 1),
    }
    return total, breakdown


def summarize_window(txs: list[dict[str, Any]], current_price: float | None, market_cap: float | None, adv_20d: float | None) -> dict[str, Any]:
    if not txs:
        return {
            "active": False,
            "filing_count": 0,
            "insider_count": 0,
            "total_shares": 0.0,
            "total_value": 0.0,
            "insider_vwap": None,
            "entry_spread_pct": None,
            "has_csuite": False,
            "has_ten_pct": False,
            "has_officer": False,
            "has_director": False,
            "is_cluster": False,
            "max_stake_inc": None,
            "has_new_position": False,
            "buy_pct_mcap": None,
            "buy_pct_adv": None,
            "latest_filing_date": None,
        }

    distinct_insiders = {t["insider_name"].strip().upper() for t in txs}
    total_shares = sum(t["shares"] for t in txs)
    total_value = sum(t["value"] for t in txs)
    vwap = round(total_value / total_shares, 4) if total_shares > 0 else None

    entry_spread_pct = (
        round(((current_price - vwap) / vwap) * 100.0, 2)
        if current_price is not None and vwap and vwap > 0
        else None
    )

    has_csuite = any(is_csuite_tx(t) for t in txs)
    has_ten_pct = any(bool(t.get("is_ten_percent_owner")) for t in txs)
    has_officer = any(bool(t.get("is_officer")) for t in txs)
    has_director = any(bool(t.get("is_director")) for t in txs)

    stake_incs = [t["stake_pct_increase"] for t in txs if t.get("stake_pct_increase") is not None]
    max_stake_inc = max(stake_incs) if stake_incs else None
    has_new_position = any(bool(t.get("is_new_position")) for t in txs)

    buy_pct_mcap = (
        round((total_value / market_cap) * 100.0, 4)
        if market_cap and market_cap > 0
        else None
    )
    buy_pct_adv = (
        round((total_value / adv_20d) * 100.0, 2)
        if adv_20d and adv_20d > 0
        else None
    )

    latest_filing = max(t["filing_date"] for t in txs)

    return {
        "active": True,
        "filing_count": len(txs),
        "insider_count": len(distinct_insiders),
        "total_shares": round(total_shares, 2),
        "total_value": round(total_value, 2),
        "insider_vwap": vwap,
        "entry_spread_pct": entry_spread_pct,
        "has_csuite": has_csuite,
        "has_ten_pct": has_ten_pct,
        "has_officer": has_officer,
        "has_director": has_director,
        "is_cluster": len(distinct_insiders) >= 2,
        "max_stake_inc": max_stake_inc,
        "has_new_position": has_new_position,
        "buy_pct_mcap": buy_pct_mcap,
        "buy_pct_adv": buy_pct_adv,
        "latest_filing_date": latest_filing,
    }


def main() -> None:
    if not RAW_FORM4_PATH.exists():
        raise FileNotFoundError(f"Missing {RAW_FORM4_PATH}")

    raw = json.loads(RAW_FORM4_PATH.read_text(encoding="utf-8"))
    market = (
        json.loads(MARKET_DATA_PATH.read_text(encoding="utf-8")).get("tickers", {})
        if MARKET_DATA_PATH.exists()
        else {}
    )
    profiles = (
        json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        if PROFILES_PATH.exists()
        else {}
    )

    transactions = raw.get("transactions", [])
    now_et = datetime.now(ET_TZ)
    as_of_date = now_et.date()

    # Determine latest filing date in dataset for "Today / 24H" cutoff
    all_filing_dates = sorted({t["filing_date"] for t in transactions if t.get("filing_date")})
    latest_data_date = (
        date.fromisoformat(all_filing_dates[-1]) if all_filing_dates else as_of_date
    )
    cutoff_today = (latest_data_date - timedelta(days=1)).isoformat()
    cutoff_7d = (as_of_date - timedelta(days=7)).isoformat()
    cutoff_30d = (as_of_date - timedelta(days=30)).isoformat()

    by_ticker: dict[str, list[dict[str, Any]]] = {}
    for tx in transactions:
        ticker = tx.get("ticker", "").strip().upper()
        if not ticker:
            continue
        by_ticker.setdefault(ticker, []).append(tx)

    companies: list[dict[str, Any]] = []
    for ticker, txs in by_ticker.items():
        txs_30d = [t for t in txs if t["filing_date"] >= cutoff_30d]
        if not txs_30d:
            continue
        txs_7d = [t for t in txs_30d if t["filing_date"] >= cutoff_7d]
        txs_today = [t for t in txs_30d if t["filing_date"] >= cutoff_today]

        mdata = market.get(ticker, {})
        prof = profiles.get(ticker, {})

        price = mdata.get("price")
        high_52w = mdata.get("high_52w")
        low_52w = mdata.get("low_52w")
        market_cap = mdata.get("market_cap")
        adv_20d = mdata.get("adv_20d")

        pct_below_52w_high = (
            round(((high_52w - price) / high_52w) * 100.0, 2)
            if price is not None and high_52w and high_52w > 0
            else None
        )
        pct_above_52w_low = (
            round(((price - low_52w) / low_52w) * 100.0, 2)
            if price is not None and low_52w and low_52w > 0
            else None
        )

        win_today = summarize_window(txs_today, price, market_cap, adv_20d)
        win_7d = summarize_window(txs_7d, price, market_cap, adv_20d)
        win_30d = summarize_window(txs_30d, price, market_cap, adv_20d)

        score, breakdown = compute_opportunity_score(
            cluster_30d=win_30d["insider_count"],
            has_csuite=win_30d["has_csuite"],
            has_ten_pct=win_30d["has_ten_pct"],
            total_buy_value=win_30d["total_value"],
            max_stake_inc=win_30d["max_stake_inc"],
            has_new_position=win_30d["has_new_position"],
            pct_below_52w_high=pct_below_52w_high,
            entry_spread_pct=win_30d["entry_spread_pct"],
        )

        # Sort transactions newest first for tear-sheet ledger
        ledger = sorted(
            txs_30d, key=lambda t: (t["filing_date"], t["trade_date"], t["value"]), reverse=True
        )

        company_name = (
            prof.get("company_name")
            or ledger[0].get("issuer_name")
            or ticker
        )
        cik = ledger[0].get("issuer_cik", "")

        companies.append(
            {
                "ticker": ticker,
                "cik": cik,
                "company_name": company_name,
                "sector": prof.get("sector") or "Unclassified",
                "industry": prof.get("industry") or "—",
                "description": prof.get("description") or "",
                "website": prof.get("website") or "",
                "exchange": mdata.get("exchange") or prof.get("exchange") or "",
                "opportunity_score": score,
                "score_breakdown": breakdown,
                "market": {
                    "price": price,
                    "daily_change_pct": mdata.get("daily_change_pct"),
                    "high_52w": high_52w,
                    "low_52w": low_52w,
                    "pct_below_52w_high": pct_below_52w_high,
                    "pct_above_52w_low": pct_above_52w_low,
                    "return_1m_pct": mdata.get("return_1m_pct"),
                    "return_3m_pct": mdata.get("return_3m_pct"),
                    "return_ytd_pct": mdata.get("return_ytd_pct"),
                    "adv_20d": adv_20d,
                    "market_cap": market_cap,
                    "enterprise_value": mdata.get("enterprise_value"),
                    "trailing_pe": mdata.get("trailing_pe"),
                    "forward_pe": mdata.get("forward_pe"),
                    "ev_ebitda": mdata.get("ev_ebitda"),
                    "price_to_book": mdata.get("price_to_book"),
                    "revenue_growth_yoy_pct": mdata.get("revenue_growth_yoy_pct"),
                    "fcf_yield_pct": mdata.get("fcf_yield_pct"),
                    "net_debt": mdata.get("net_debt"),
                    "short_float_pct": mdata.get("short_float_pct"),
                    "inst_own_pct": mdata.get("inst_own_pct"),
                    "earnings_date": mdata.get("earnings_date"),
                },
                "windows": {
                    "today": win_today,
                    "7d": win_7d,
                    "30d": win_30d,
                },
                "transactions": ledger,
            }
        )

    companies.sort(
        key=lambda c: (c["opportunity_score"], c["windows"]["30d"]["total_value"]),
        reverse=True,
    )

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "generated_at_et": now_et.strftime("%Y-%m-%d %H:%M ET"),
        "as_of_date": as_of_date.isoformat(),
        "latest_filing_date": latest_data_date.isoformat(),
        "company_count": len(companies),
        "transaction_count": sum(len(c["transactions"]) for c in companies),
        "companies": companies,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    LATEST_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    snapshot_path = HISTORY_DIR / f"{as_of_date.isoformat()}.json"
    snapshot_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    log.info(
        "Built dashboard payload: %d companies, %d transactions -> %s & %s",
        payload["company_count"],
        payload["transaction_count"],
        LATEST_PATH,
        snapshot_path,
    )


if __name__ == "__main__":
    main()
