#!/usr/bin/env python3
"""
SEC EDGAR Form 4 Open-Market Purchase (Code P) Ingestion Pipeline.

Discovers recent Form 4 / 4/A open-market purchases via:
  1. OpenInsider screener (xp=1) across a rolling 30-day lookback window
  2. Same-day SEC EDGAR EFTS full-text index search (efts.sec.gov)

Fetches raw SEC Form 4 XML directly from www.sec.gov/Archives/edgar/data/...
using a compliant SEC User-Agent and thread-safe rate limiter (<= 7.5 req/s),
keeps strictly Transaction Code 'P' open-market purchases, excludes Rule 10b5-1
plan transactions (via XML aff10b5One flag and footnote text inspection),
deduplicates Form 4/A amendments, aggregates multi-tranche same-day fills into
VWAP-averaged entries, and caches parsed XML results incrementally in
data/form4_xml_cache.json.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("fetch_form4")

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
CACHE_PATH = DATA_DIR / "form4_xml_cache.json"
OUTPUT_PATH = DATA_DIR / "raw_form4.json"

SEC_USER_AGENT = os.environ.get(
    "SEC_USER_AGENT", "InsiderBuyingTerminal jlk610@gmail.com"
)
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "30"))
MAX_SEC_WORKERS = int(os.environ.get("MAX_SEC_WORKERS", "6"))
MAX_FILINGS = int(os.environ.get("MAX_FILINGS", "600"))

PLAN_10B5_RE = re.compile(
    r"(10b5[\s\-\u2010\u2011\u2012\u2013\u2014]?1|rule\s+10b5|automatic\s+trading\s+plan|pre[\-\s]?arranged\s+trading\s+plan)",
    re.IGNORECASE,
)


class RateLimiter:
    """Thread-safe token-spacing rate limiter for SEC EDGAR (<= 7.5 req/s)."""

    def __init__(self, rate_per_sec: float = 7.5) -> None:
        self.min_interval = 1.0 / rate_per_sec
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                sleep_for = self._next_allowed - now
                self._next_allowed += self.min_interval
            else:
                sleep_for = 0.0
                self._next_allowed = now + self.min_interval
        if sleep_for > 0:
            time.sleep(sleep_for)


sec_limiter = RateLimiter(rate_per_sec=7.5)


def make_sec_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": SEC_USER_AGENT,
            "Accept-Encoding": "gzip, deflate",
        }
    )
    return s


def strip_xsl_from_sec_url(url: str) -> str:
    """Convert an XSL-rendered SEC Form 4 URL to the raw XML URL."""
    url = url.strip()
    if url.startswith("http://"):
        url = "https://" + url[len("http://") :]
    # Remove intermediate xslF345X03/ or xslF345X05/ path segment
    url = re.sub(r"/xsl[^/]+/", "/", url)
    return url


def extract_accession_from_url(url: str) -> str | None:
    """Extract normalized accession number (0000000000-00-000000) from SEC URL."""
    m = re.search(r"/data/\d+/(\d{18})/", url)
    if not m:
        return None
    raw = m.group(1)
    return f"{raw[:10]}-{raw[10:12]}-{raw[12:]}"


def discover_openinsider(lookback_days: int = 30, max_pages: int = 3) -> list[dict[str, Any]]:
    """Discover Form 4 open-market purchase URLs via OpenInsider screener (xp=1)."""
    discovered: list[dict[str, Any]] = []
    seen_acc: set[str] = set()
    session = requests.Session()
    session.headers.update({"User-Agent": BROWSER_USER_AGENT})

    for page in range(1, max_pages + 1):
        url = (
            "http://openinsider.com/screener?"
            f"s=&o=&pl=&ph=&ll=&lh=&fd={lookback_days}&fdr=&td=0&tdr="
            "&fdlyl=&fdlyh=&daysago=&xp=1&vl=&vh=&ocl=&och="
            "&sic1=-1&sicl=100&sich=9999&grp=0&nfl=&nfh=&nil=&nih="
            f"&nol=&noh=&v2l=&v2h=&oc2l=&oc2h=&sortcol=0&cnt=500&page={page}"
        )
        try:
            resp = session.get(url, timeout=20)
            resp.raise_for_status()
        except Exception as exc:
            log.warning("OpenInsider page %d fetch failed: %s", page, exc)
            break

        soup = BeautifulSoup(resp.text, "lxml")
        table = soup.select_one("table.tinytable")
        if not table:
            break

        rows = table.select("tbody tr")
        if not rows:
            break

        page_added = 0
        for tr in rows:
            tds = tr.select("td")
            if len(tds) < 13:
                continue
            filing_link = tds[1].select_one("a[href]")
            if not filing_link:
                continue
            href = filing_link.get("href", "")
            if "sec.gov/Archives/edgar/data/" not in href:
                continue

            xml_url = strip_xsl_from_sec_url(href)
            acc = extract_accession_from_url(xml_url)
            if not acc or acc in seen_acc:
                continue
            seen_acc.add(acc)

            filing_dt_str = tds[1].get_text(" ", strip=True)
            ticker_hint = tds[3].get_text(" ", strip=True).upper()
            discovered.append(
                {
                    "accession": acc,
                    "xml_url": xml_url,
                    "filing_datetime_hint": filing_dt_str,
                    "ticker_hint": ticker_hint,
                    "source": "openinsider",
                }
            )
            page_added += 1

        log.info("OpenInsider page %d: discovered %d unique Form 4 filings", page, page_added)
        if len(rows) < 500 or len(discovered) >= MAX_FILINGS:
            break
        time.sleep(0.4)

    return discovered


def discover_sec_efts_today() -> list[dict[str, Any]]:
    """Discover same-day Form 4 / 4/A filings from SEC EDGAR EFTS index."""
    discovered: list[dict[str, Any]] = []
    today = datetime.now(timezone.utc).date()
    start_dt = (today - timedelta(days=1)).isoformat()
    end_dt = today.isoformat()

    session = make_sec_session()
    url = (
        "https://efts.sec.gov/LATEST/search-index"
        f"?forms=4,4/A&dateRange=custom&startdt={start_dt}&enddt={end_dt}&from=0&size=100"
    )
    try:
        sec_limiter.wait()
        resp = session.get(url, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        log.warning("SEC EFTS same-day discovery failed: %s", exc)
        return discovered

    hits = payload.get("hits", {}).get("hits", [])
    for hit in hits:
        hit_id = hit.get("_id", "")
        src = hit.get("_source", {})
        if ":" not in hit_id:
            continue
        acc, filename = hit_id.split(":", 1)
        if not filename.lower().endswith(".xml"):
            continue
        ciks = src.get("ciks") or []
        if not ciks:
            continue
        cik_num = str(int(ciks[0]))
        acc_nodash = acc.replace("-", "")
        xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_nodash}/{filename}"
        discovered.append(
            {
                "accession": acc,
                "xml_url": xml_url,
                "filing_datetime_hint": src.get("file_date", end_dt),
                "ticker_hint": "",
                "source": "sec_efts",
            }
        )

    log.info("SEC EFTS (%s..%s): discovered %d recent Form 4 XML candidates", start_dt, end_dt, len(discovered))
    return discovered


def _text(el: ET.Element | None, path: str, default: str = "") -> str:
    if el is None:
        return default
    node = el.find(path)
    if node is None or node.text is None:
        return default
    return node.text.strip()


def _float(val: str) -> float | None:
    if not val:
        return None
    try:
        return float(val.replace(",", "").replace("$", "").strip())
    except ValueError:
        return None


def _bool_flag(val: str) -> bool:
    return val.strip().lower() in {"1", "true", "yes", "y"}


def parse_form4_xml(
    xml_bytes: bytes,
    accession: str,
    xml_url: str,
    filing_datetime_hint: str = "",
) -> dict[str, Any]:
    """
    Parse raw SEC Form 4 / 4/A XML and extract strictly open-market Code 'P'
    non-10b5-1 purchases.
    """
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        return {"accession": accession, "error": f"xml_parse_error: {exc}", "transactions": []}

    doc_type = _text(root, "documentType", "4").upper()
    is_amendment = "/A" in doc_type
    period_of_report = _text(root, "periodOfReport")
    aff_10b5_one = _bool_flag(_text(root, "aff10b5One"))

    # Footnotes map
    footnotes: dict[str, str] = {}
    for fn in root.findall("./footnotes/footnote"):
        fn_id = fn.attrib.get("id", "").strip()
        fn_text = "".join(fn.itertext()).strip()
        if fn_id:
            footnotes[fn_id] = fn_text

    # Issuer metadata
    issuer_cik = _text(root, "./issuer/issuerCik").zfill(10)
    issuer_name = _text(root, "./issuer/issuerName")
    ticker = _text(root, "./issuer/issuerTradingSymbol").upper()
    # Clean occasional multiple/noisy symbols like "NONE" or "N/A"
    ticker = re.sub(r"[^A-Z0-9.\-]", "", ticker)
    if ticker in {"NONE", "NA", "N/A", ""}:
        ticker = ""

    # Reporting owner(s)
    owners = root.findall("./reportingOwner")
    owner_names: list[str] = []
    is_director = False
    is_officer = False
    is_ten_pct = False
    officer_titles: list[str] = []

    for ow in owners:
        name = _text(ow, "./reportingOwnerId/rptOwnerName")
        if name:
            owner_names.append(name)
        rel = ow.find("./reportingOwnerRelationship")
        if rel is not None:
            is_director = is_director or _bool_flag(_text(rel, "isDirector"))
            is_officer = is_officer or _bool_flag(_text(rel, "isOfficer"))
            is_ten_pct = is_ten_pct or _bool_flag(_text(rel, "isTenPercentOwner"))
            title = _text(rel, "officerTitle")
            if title:
                officer_titles.append(title)

    insider_name = "; ".join(owner_names) if owner_names else "Unknown Insider"
    officer_title = "; ".join(dict.fromkeys(officer_titles))
    role_parts: list[str] = []
    if officer_title:
        role_parts.append(officer_title)
    elif is_officer:
        role_parts.append("Officer")
    if is_director and "director" not in officer_title.lower():
        role_parts.append("Director")
    if is_ten_pct:
        role_parts.append("10% Owner")
    insider_role = ", ".join(role_parts) if role_parts else "Insider"

    # Filing date (prefer hint date if ISO-like, otherwise period_of_report)
    filing_date = ""
    if filing_datetime_hint:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", filing_datetime_hint.strip())
        if m:
            filing_date = m.group(1)
    if not filing_date:
        filing_date = period_of_report or datetime.now(timezone.utc).date().isoformat()

    # Check if any global/document-level 10b5-1 flag is set
    # Parse non-derivative transactions strictly matching Code 'P' and Acquired ('A')
    transactions: list[dict[str, Any]] = []
    for tx in root.findall("./nonDerivativeTable/nonDerivativeTransaction"):
        tx_code = _text(tx, "./transactionCoding/transactionCode").upper()
        if tx_code != "P":
            continue

        acq_disp = _text(tx, "./transactionAmounts/transactionAcquiredDisposedCode/value").upper()
        if acq_disp and acq_disp != "A":
            continue

        # Check 10b5-1 flag & transaction-referenced footnotes
        if aff_10b5_one:
            continue

        tx_fn_ids = {
            fn_ref.attrib.get("id", "").strip()
            for fn_ref in tx.findall(".//footnoteId")
            if fn_ref.attrib.get("id")
        }
        tx_fn_texts = " ".join(footnotes.get(fid, "") for fid in tx_fn_ids)
        if tx_fn_texts and PLAN_10B5_RE.search(tx_fn_texts):
            continue

        shares = _float(_text(tx, "./transactionAmounts/transactionShares/value"))
        price = _float(_text(tx, "./transactionAmounts/transactionPricePerShare/value"))
        if not shares or shares <= 0 or not price or price <= 0:
            continue

        tx_date = _text(tx, "./transactionDate/value") or period_of_report or filing_date
        shares_after = _float(
            _text(tx, "./postTransactionAmounts/sharesOwnedFollowingTransaction/value")
        )
        direct_indirect = _text(
            tx, "./ownershipNature/directOrIndirectOwnership/value", "D"
        ).upper()

        transactions.append(
            {
                "accession": accession,
                "document_type": doc_type,
                "is_amendment": is_amendment,
                "filing_date": filing_date,
                "filing_datetime": filing_datetime_hint or filing_date,
                "trade_date": tx_date,
                "issuer_cik": issuer_cik,
                "issuer_name": issuer_name,
                "ticker": ticker,
                "insider_name": insider_name,
                "insider_title": officer_title,
                "insider_role": insider_role,
                "is_director": is_director,
                "is_officer": is_officer,
                "is_ten_percent_owner": is_ten_pct,
                "transaction_code": "P",
                "shares": shares,
                "price": price,
                "value": round(shares * price, 2),
                "shares_after": shares_after,
                "ownership_type": direct_indirect,
                "sec_url": xml_url,
            }
        )

    return {
        "accession": accession,
        "document_type": doc_type,
        "is_amendment": is_amendment,
        "filing_date": filing_date,
        "ticker": ticker,
        "issuer_cik": issuer_cik,
        "issuer_name": issuer_name,
        "aff_10b5_one": aff_10b5_one,
        "transactions": transactions,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_and_parse_one(item: dict[str, Any], session: requests.Session) -> dict[str, Any]:
    acc = item["accession"]
    xml_url = item["xml_url"]
    hint = item.get("filing_datetime_hint", "")

    for attempt in range(3):
        sec_limiter.wait()
        try:
            resp = session.get(xml_url, timeout=15)
            if resp.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code == 404:
                return {"accession": acc, "error": "404", "transactions": []}
            resp.raise_for_status()
            parsed = parse_form4_xml(resp.content, acc, xml_url, hint)
            if not parsed.get("ticker") and item.get("ticker_hint"):
                parsed["ticker"] = item["ticker_hint"]
                for tx in parsed["transactions"]:
                    if not tx["ticker"]:
                        tx["ticker"] = item["ticker_hint"]
            return parsed
        except Exception as exc:
            if attempt == 2:
                return {"accession": acc, "error": str(exc), "transactions": []}
            time.sleep(0.7 * (attempt + 1))
    return {"accession": acc, "error": "max_retries", "transactions": []}


def deduplicate_and_aggregate(all_transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    1. Deduplicate Form 4/A amendments against original Form 4 filings for the
       same (ticker, insider_name, trade_date): if an amendment exists for a
       key, prefer the amendment's transactions over the original filing.
    2. Aggregate multi-tranche same-day fills by the same insider on the same
       ticker + trade_date + accession into a single VWAP-averaged entry, and
       compute personal stake % increase.
    """
    # Group by (ticker, insider_name_norm, trade_date) to handle 4/A amendments
    by_day_insider: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for tx in all_transactions:
        ticker = tx.get("ticker", "").strip().upper()
        if not ticker:
            continue
        key = (ticker, tx["insider_name"].strip().upper(), tx["trade_date"])
        by_day_insider.setdefault(key, []).append(tx)

    aggregated: list[dict[str, Any]] = []
    for key, txs in by_day_insider.items():
        has_amendment = any(t.get("is_amendment") for t in txs)
        if has_amendment:
            # Keep only the latest amendment accession's rows
            amend_txs = [t for t in txs if t.get("is_amendment")]
            latest_acc = max(t["accession"] for t in amend_txs)
            txs = [t for t in amend_txs if t["accession"] == latest_acc]

        total_shares = sum(t["shares"] for t in txs)
        total_value = sum(t["value"] for t in txs)
        if total_shares <= 0 or total_value <= 0:
            continue
        vwap = round(total_value / total_shares, 4)

        # Post-transaction shares: take the maximum reported post-trade shares among tranches
        post_shares_vals = [t["shares_after"] for t in txs if t.get("shares_after") is not None]
        shares_after = max(post_shares_vals) if post_shares_vals else None

        stake_pct_increase: float | None = None
        is_new_position = False
        if shares_after is not None:
            shares_before = shares_after - total_shares
            if shares_before <= 0:
                is_new_position = True
                stake_pct_increase = 100.0
            else:
                stake_pct_increase = round((total_shares / shares_before) * 100.0, 2)

        rep = max(txs, key=lambda t: t.get("filing_datetime", ""))
        aggregated.append(
            {
                "accession": rep["accession"],
                "document_type": rep["document_type"],
                "filing_date": rep["filing_date"],
                "filing_datetime": rep["filing_datetime"],
                "trade_date": rep["trade_date"],
                "issuer_cik": rep["issuer_cik"],
                "issuer_name": rep["issuer_name"],
                "ticker": rep["ticker"],
                "insider_name": rep["insider_name"],
                "insider_title": rep["insider_title"],
                "insider_role": rep["insider_role"],
                "is_director": rep["is_director"],
                "is_officer": rep["is_officer"],
                "is_ten_percent_owner": rep["is_ten_percent_owner"],
                "transaction_code": "P",
                "tranche_count": len(txs),
                "shares": round(total_shares, 2),
                "price": vwap,
                "value": round(total_value, 2),
                "shares_after": shares_after,
                "stake_pct_increase": stake_pct_increase,
                "is_new_position": is_new_position,
                "ownership_type": rep["ownership_type"],
                "sec_url": rep["sec_url"],
            }
        )

    aggregated.sort(key=lambda x: (x["filing_datetime"], x["value"]), reverse=True)
    return aggregated


def load_cache() -> dict[str, Any]:
    if CACHE_PATH.exists():
        try:
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Could not read XML cache (%s); starting fresh", exc)
    return {}


def save_cache(cache: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Prune entries older than 45 days so the cache stays compact
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=45)).isoformat()
    pruned = {
        k: v
        for k, v in cache.items()
        if (v.get("filing_date") or "9999-99-99") >= cutoff
    }
    CACHE_PATH.write_text(json.dumps(pruned, indent=2), encoding="utf-8")


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cache = load_cache()

    # 1. Discover candidates from OpenInsider + same-day SEC EFTS
    oi_items = discover_openinsider(lookback_days=LOOKBACK_DAYS, max_pages=2)
    efts_items = discover_sec_efts_today()

    candidates_by_acc: dict[str, dict[str, Any]] = {}
    for item in oi_items + efts_items:
        acc = item["accession"]
        if acc not in candidates_by_acc:
            candidates_by_acc[acc] = item

    # Trim to MAX_FILINGS prioritizing OpenInsider hits first
    ordered_candidates = list(candidates_by_acc.values())[:MAX_FILINGS]
    to_fetch = [c for c in ordered_candidates if c["accession"] not in cache]
    log.info(
        "Total unique Form 4 candidates: %d (%d cached, %d to fetch from SEC EDGAR)",
        len(ordered_candidates),
        len(ordered_candidates) - len(to_fetch),
        len(to_fetch),
    )

    if to_fetch:
        session = make_sec_session()
        fetched_count = 0
        with ThreadPoolExecutor(max_workers=MAX_SEC_WORKERS) as pool:
            futures = {pool.submit(fetch_and_parse_one, item, session): item for item in to_fetch}
            for fut in as_completed(futures):
                result = fut.result()
                acc = result["accession"]
                cache[acc] = result
                fetched_count += 1
                if fetched_count % 50 == 0 or fetched_count == len(to_fetch):
                    log.info("Fetched & parsed %d / %d SEC Form 4 XML filings", fetched_count, len(to_fetch))

        save_cache(cache)

    # Collect transactions within LOOKBACK_DAYS window
    cutoff_date = (datetime.now(timezone.utc).date() - timedelta(days=LOOKBACK_DAYS)).isoformat()
    raw_txs: list[dict[str, Any]] = []
    for entry in cache.values():
        for tx in entry.get("transactions", []):
            if (tx.get("filing_date") or "") >= cutoff_date:
                raw_txs.append(tx)

    aggregated = deduplicate_and_aggregate(raw_txs)
    unique_tickers = sorted({tx["ticker"] for tx in aggregated})
    log.info(
        "Retained %d clean Code-P non-10b5-1 aggregated transactions across %d unique tickers (last %dd)",
        len(aggregated),
        len(unique_tickers),
        LOOKBACK_DAYS,
    )

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "lookback_days": LOOKBACK_DAYS,
        "transaction_count": len(aggregated),
        "ticker_count": len(unique_tickers),
        "transactions": aggregated,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    log.info("Wrote %s", OUTPUT_PATH)


if __name__ == "__main__":
    main()
