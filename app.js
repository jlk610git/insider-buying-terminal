/* Insider Buying Terminal — Interactive Client Engine */

(function () {
  "use strict";

  const state = {
    payload: null,
    window: "30d",
    search: "",
    filters: {
      min25k: false,
      cluster: false,
      csuite: false,
      belowVwap: false,
      near52wLow: false,
    },
    sortKey: "score",
    sortDir: "desc",
    expandedTickers: new Set(),
  };

  const els = {
    metaUpdated: document.getElementById("meta-updated"),
    metaCoverage: document.getElementById("meta-coverage"),
    kpiVolume: document.getElementById("kpi-volume"),
    kpiVolumeSub: document.getElementById("kpi-volume-sub"),
    kpiIssuers: document.getElementById("kpi-issuers"),
    kpiIssuersSub: document.getElementById("kpi-issuers-sub"),
    kpiClusters: document.getElementById("kpi-clusters"),
    kpiClustersSub: document.getElementById("kpi-clusters-sub"),
    kpiCsuite: document.getElementById("kpi-csuite"),
    kpiCsuiteSub: document.getElementById("kpi-csuite-sub"),
    kpiBelowVwap: document.getElementById("kpi-below-vwap"),
    kpiBelowVwapSub: document.getElementById("kpi-below-vwap-sub"),
    searchInput: document.getElementById("search-input"),
    clearSearch: document.getElementById("clear-search"),
    sortSelect: document.getElementById("sort-select"),
    resetFilters: document.getElementById("reset-filters"),
    resultsCount: document.getElementById("results-count"),
    tableBody: document.getElementById("table-body"),
  };

  function fmtCurrency(val, compact = true) {
    if (val === null || val === undefined || Number.isNaN(val)) return "—";
    const abs = Math.abs(val);
    const sign = val < 0 ? "-" : "";
    if (compact) {
      if (abs >= 1e12) return `${sign}$${(abs / 1e12).toFixed(2)}T`;
      if (abs >= 1e9) return `${sign}$${(abs / 1e9).toFixed(2)}B`;
      if (abs >= 1e6) return `${sign}$${(abs / 1e6).toFixed(2)}M`;
      if (abs >= 1e3) return `${sign}$${(abs / 1e3).toFixed(1)}K`;
    }
    return `${sign}$${abs.toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
  }

  function fmtPrice(val) {
    if (val === null || val === undefined || Number.isNaN(val)) return "—";
    return `$${Number(val).toFixed(val < 5 ? 3 : 2)}`;
  }

  function fmtPct(val, showPlus = true) {
    if (val === null || val === undefined || Number.isNaN(val)) return "—";
    const sign = showPlus && val > 0 ? "+" : "";
    return `${sign}${Number(val).toFixed(1)}%`;
  }

  function fmtMultiple(val) {
    if (val === null || val === undefined || Number.isNaN(val)) return "—";
    return `${Number(val).toFixed(1)}x`;
  }

  function fmtInt(val) {
    if (val === null || val === undefined || Number.isNaN(val)) return "—";
    return Math.round(val).toLocaleString("en-US");
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function getWin(company) {
    return company.windows[state.window] || company.windows["30d"];
  }

  function getFilteredCompanies() {
    if (!state.payload || !Array.isArray(state.payload.companies)) return [];
    const q = state.search.trim().toLowerCase();

    return state.payload.companies.filter((c) => {
      const w = getWin(c);
      if (!w || !w.active) return false;

      if (state.filters.min25k && (w.total_value || 0) < 25000) return false;
      if (state.filters.cluster && !w.is_cluster) return false;
      if (state.filters.csuite && !w.has_csuite) return false;
      if (state.filters.belowVwap && (w.entry_spread_pct === null || w.entry_spread_pct > 0)) return false;
      if (
        state.filters.near52wLow &&
        (c.market.pct_above_52w_low === null || c.market.pct_above_52w_low > 15)
      ) {
        return false;
      }

      if (q) {
        const insiderNames = (c.transactions || []).map((t) => t.insider_name).join(" ");
        const haystack = `${c.ticker} ${c.company_name} ${c.sector} ${c.industry} ${insiderNames}`.toLowerCase();
        if (!haystack.includes(q)) return false;
      }

      return true;
    });
  }

  function sortValue(c, key) {
    const w = getWin(c);
    const m = c.market || {};
    switch (key) {
      case "score": return c.opportunity_score ?? null;
      case "ticker": return c.ticker || "";
      case "insiders": return w.insider_count ?? null;
      case "totalValue": return w.total_value ?? null;
      case "vwap": return w.insider_vwap ?? null;
      case "price": return m.price ?? null;
      case "spread": return w.entry_spread_pct ?? null;
      case "from52wHigh": return m.pct_below_52w_high ?? null;
      case "rangePos":
        if (m.low_52w != null && m.high_52w != null && m.high_52w > m.low_52w && m.price != null) {
          return (m.price - m.low_52w) / (m.high_52w - m.low_52w);
        }
        return null;
      case "marketCap": return m.market_cap ?? null;
      case "latestFiling": return w.latest_filing_date || "";
      default: return c.opportunity_score ?? null;
    }
  }

  function sortCompanies(list) {
    const dir = state.sortDir === "asc" ? 1 : -1;
    return [...list].sort((a, b) => {
      const va = sortValue(a, state.sortKey);
      const vb = sortValue(b, state.sortKey);
      const aMissing = va === null || va === undefined || va === "";
      const bMissing = vb === null || vb === undefined || vb === "";
      if (aMissing && bMissing) return (b.opportunity_score || 0) - (a.opportunity_score || 0);
      if (aMissing) return 1;
      if (bMissing) return -1;
      if (typeof va === "string" || typeof vb === "string") {
        return String(va).localeCompare(String(vb)) * dir;
      }
      if (va === vb) return (b.opportunity_score || 0) - (a.opportunity_score || 0);
      return (va > vb ? 1 : -1) * dir;
    });
  }

  function updateKPIs(windowCompanies) {
    const totalVol = windowCompanies.reduce((s, c) => s + (getWin(c).total_value || 0), 0);
    const totalFilings = windowCompanies.reduce((s, c) => s + (getWin(c).filing_count || 0), 0);
    const clusters = windowCompanies.filter((c) => getWin(c).is_cluster).length;
    const csuite = windowCompanies.filter((c) => getWin(c).has_csuite).length;
    const belowVwap = windowCompanies.filter((c) => {
      const sp = getWin(c).entry_spread_pct;
      return sp !== null && sp <= 0;
    }).length;

    const winLabel =
      state.window === "today" ? "TODAY / 24H" : state.window === "7d" ? "7-DAY WINDOW" : "30-DAY WINDOW";

    els.kpiVolume.textContent = fmtCurrency(totalVol, true);
    els.kpiVolumeSub.textContent = winLabel;
    els.kpiIssuers.textContent = `${windowCompanies.length} / ${totalFilings}`;
    els.kpiIssuersSub.textContent = "UNIQUE ISSUERS / FORM 4 BUYS";
    els.kpiClusters.textContent = String(clusters);
    els.kpiClustersSub.textContent = windowCompanies.length
      ? `${((clusters / windowCompanies.length) * 100).toFixed(0)}% OF ACTIVE ISSUERS`
      : "MULTI-INSIDER CONVICTION";
    els.kpiCsuite.textContent = String(csuite);
    els.kpiCsuiteSub.textContent = "CEO / CFO / COO / PRES";
    els.kpiBelowVwap.textContent = String(belowVwap);
    els.kpiBelowVwapSub.textContent = "TRADING AT OR BELOW VWAP";
  }

  function renderScoreBadge(score) {
    const cls = score >= 70 ? "score-high" : score >= 50 ? "score-mid" : "score-low";
    return `<span class="score-badge ${cls}">${Number(score).toFixed(1)}</span>`;
  }

  function renderSignals(w) {
    const tags = [];
    if (w.is_cluster) tags.push(`<span class="sig-tag cluster">CLUSTER ${w.insider_count}X</span>`);
    if (w.has_csuite) tags.push(`<span class="sig-tag csuite">C-SUITE</span>`);
    if (w.has_ten_pct) tags.push(`<span class="sig-tag owner">10%+</span>`);
    if (!tags.length) {
      if (w.has_officer) tags.push(`<span class="sig-tag">OFFICER</span>`);
      else if (w.has_director) tags.push(`<span class="sig-tag">DIRECTOR</span>`);
      else tags.push(`<span class="sig-tag">INSIDER</span>`);
    }
    return `<div class="signal-tags">${tags.join("")}</div>`;
  }

  function renderMiniRange(m, w) {
    if (m.low_52w == null || m.high_52w == null || m.high_52w <= m.low_52w) {
      return `<span class="mono muted">—</span>`;
    }
    const span = m.high_52w - m.low_52w;
    const pricePos =
      m.price != null ? Math.max(0, Math.min(100, ((m.price - m.low_52w) / span) * 100)) : null;
    const vwapPos =
      w.insider_vwap != null ? Math.max(0, Math.min(100, ((w.insider_vwap - m.low_52w) / span) * 100)) : null;

    const tip = `52W Low: ${fmtPrice(m.low_52w)} | Last: ${fmtPrice(m.price)} | Insider VWAP: ${fmtPrice(w.insider_vwap)} | 52W High: ${fmtPrice(m.high_52w)}`;
    return `
      <div class="mini-range" title="${escapeHtml(tip)}">
        <div class="mini-range-track">
          ${pricePos !== null ? `<div class="mini-range-marker price" style="left:${pricePos}%"></div>` : ""}
          ${vwapPos !== null ? `<div class="mini-range-marker vwap" style="left:${vwapPos}%"></div>` : ""}
        </div>
        <div class="mini-range-labels">
          <span>${fmtPrice(m.low_52w)}</span>
          <span>${fmtPrice(m.high_52w)}</span>
        </div>
      </div>`;
  }

  function renderTearSheet(c) {
    const m = c.market || {};
    const w = getWin(c);
    const b = c.score_breakdown || {};

    const cikNum = c.cik ? String(parseInt(c.cik, 10)) : "";
    const secUrl = cikNum
      ? `https://www.sec.gov/edgar/browse/?CIK=${encodeURIComponent(c.cik)}`
      : `https://www.sec.gov/edgar/searchedgar/companysearch`;
    const yfUrl = `https://finance.yahoo.com/quote/${encodeURIComponent(c.ticker)}`;
    const tvUrl = `https://www.tradingview.com/symbols/${encodeURIComponent(c.ticker)}/`;

    // 52W range bar positions
    let pricePctPos = 50;
    let vwapPctPos = null;
    if (m.low_52w != null && m.high_52w != null && m.high_52w > m.low_52w) {
      const span = m.high_52w - m.low_52w;
      if (m.price != null) {
        pricePctPos = Math.max(0, Math.min(100, ((m.price - m.low_52w) / span) * 100));
      }
      if (w.insider_vwap != null) {
        vwapPctPos = Math.max(0, Math.min(100, ((w.insider_vwap - m.low_52w) / span) * 100));
      }
    }

    const factors = [
      { label: "CLUSTER COUNT (30D)", val: b.cluster || 0, max: 25 },
      { label: "EXECUTIVE TIER", val: b.exec_tier || 0, max: 20 },
      { label: "TOTAL DOLLAR SIZE", val: b.dollar_size || 0, max: 15 },
      { label: "STAKE % INCREASE", val: b.stake_increase || 0, max: 15 },
      { label: "52W HIGH DISCOUNT", val: b.discount_52w || 0, max: 15 },
      { label: "INSIDER ENTRY SPREAD", val: b.entry_spread || 0, max: 10 },
    ];

    const scoreBarsHtml = factors
      .map((f) => {
        const pct = Math.max(0, Math.min(100, (f.val / f.max) * 100));
        const highCls = pct >= 70 ? "high" : "";
        return `
          <div class="score-factor">
            <div class="score-factor-top">
              <span>${f.label}</span>
              <span>${f.val.toFixed(1)} / ${f.max}</span>
            </div>
            <div class="bar-track">
              <div class="bar-fill ${highCls}" style="width:${pct}%"></div>
            </div>
          </div>`;
      })
      .join("");

    const valItems = [
      { k: "MARKET CAP", v: fmtCurrency(m.market_cap) },
      { k: "ENTERPRISE VAL", v: fmtCurrency(m.enterprise_value) },
      { k: "TRAILING P/E", v: fmtMultiple(m.trailing_pe) },
      { k: "FORWARD P/E", v: fmtMultiple(m.forward_pe) },
      { k: "EV / EBITDA", v: fmtMultiple(m.ev_ebitda) },
      { k: "PRICE / BOOK", v: fmtMultiple(m.price_to_book) },
      { k: "REV GROWTH YOY", v: fmtPct(m.revenue_growth_yoy_pct) },
      { k: "FCF YIELD", v: fmtPct(m.fcf_yield_pct) },
      { k: "NET DEBT", v: fmtCurrency(m.net_debt) },
      { k: "SHORT % FLOAT", v: fmtPct(m.short_float_pct, false) },
      { k: "INST. OWNERSHIP", v: fmtPct(m.inst_own_pct, false) },
      { k: "EARNINGS DATE", v: m.earnings_date || "—" },
    ];

    const retClass = (v) => (v == null ? "muted" : v >= 0 ? "emerald" : "crimson");

    const ledgerRows = (c.transactions || [])
      .map((tx) => {
        const stakeStr = tx.is_new_position
          ? "NEW"
          : tx.stake_pct_increase != null
          ? `+${Number(tx.stake_pct_increase).toFixed(1)}%`
          : "—";
        return `
          <tr>
            <td>${escapeHtml(tx.filing_date)}</td>
            <td>${escapeHtml(tx.trade_date)}</td>
            <td style="color:var(--text-primary)">${escapeHtml(tx.insider_name)}</td>
            <td>${escapeHtml(tx.insider_role)}</td>
            <td class="num emerald">P</td>
            <td class="num">${fmtInt(tx.shares)}</td>
            <td class="num">${fmtPrice(tx.price)}</td>
            <td class="num amber">${fmtCurrency(tx.value, false)}</td>
            <td class="num">${fmtInt(tx.shares_after)}</td>
            <td class="num ${tx.is_new_position || (tx.stake_pct_increase || 0) >= 20 ? "emerald" : ""}">${stakeStr}</td>
            <td class="num"><a class="sec-doc-link" href="${escapeHtml(tx.sec_url)}" target="_blank" rel="noopener noreferrer">XML</a></td>
          </tr>`;
      })
      .join("");

    return `
      <div class="tearsheet">
        <div class="tearsheet-grid">
          <div class="ts-card">
            <div class="ts-card-header">
              <div class="ts-title">BUSINESS PROFILE &amp; RESEARCH LINKS</div>
              <div class="ext-links">
                <a class="ext-link" href="${secUrl}" target="_blank" rel="noopener noreferrer">SEC EDGAR</a>
                <a class="ext-link" href="${yfUrl}" target="_blank" rel="noopener noreferrer">YAHOO FINANCE</a>
                <a class="ext-link" href="${tvUrl}" target="_blank" rel="noopener noreferrer">TRADINGVIEW</a>
              </div>
            </div>
            <div class="ts-meta-line">
              ${escapeHtml(c.sector)} &middot; ${escapeHtml(c.industry)}
              ${c.exchange ? ` &middot; ${escapeHtml(c.exchange)}` : ""}
              ${c.cik ? ` &middot; CIK ${escapeHtml(c.cik)}` : ""}
            </div>
            <p class="ts-desc">${escapeHtml(c.description || "Business description unavailable.")}</p>

            <div class="ts-card-header" style="margin-top:6px;">
              <div class="ts-title">COMPOSITE OPPORTUNITY SCORE BREAKDOWN (${Number(c.opportunity_score).toFixed(1)} / 100)</div>
            </div>
            <div class="score-bars">${scoreBarsHtml}</div>
          </div>

          <div class="ts-card">
            <div class="ts-card-header">
              <div class="ts-title">TECHNICAL CONTEXT &amp; 52-WEEK RANGE</div>
              <div class="mono muted" style="font-size:10px;">
                20D ADV: ${fmtCurrency(m.adv_20d)} &middot; BUY % MCAP: ${w.buy_pct_mcap != null ? w.buy_pct_mcap.toFixed(3) + "%" : "—"}
              </div>
            </div>

            <div class="range-section">
              <div class="range-labels">
                <span>52W LOW: ${fmtPrice(m.low_52w)}</span>
                <span class="amber">INSIDER VWAP: ${fmtPrice(w.insider_vwap)}</span>
                <span>52W HIGH: ${fmtPrice(m.high_52w)}</span>
              </div>
              <div class="range-track" title="White: Last Price | Amber: Insider VWAP">
                <div class="range-marker price" style="left:${pricePctPos}%"></div>
                ${vwapPctPos !== null ? `<div class="range-marker vwap" style="left:${vwapPctPos}%"></div>` : ""}
              </div>
              <div class="returns-row">
                <div class="return-box"><span class="muted">1M</span><span class="${retClass(m.return_1m_pct)}">${fmtPct(m.return_1m_pct)}</span></div>
                <div class="return-box"><span class="muted">3M</span><span class="${retClass(m.return_3m_pct)}">${fmtPct(m.return_3m_pct)}</span></div>
                <div class="return-box"><span class="muted">YTD</span><span class="${retClass(m.return_ytd_pct)}">${fmtPct(m.return_ytd_pct)}</span></div>
              </div>
            </div>

            <div class="ts-card-header" style="margin-top:4px;">
              <div class="ts-title">VALUATION &amp; CATALYST METRICS</div>
            </div>
            <div class="val-grid">
              ${valItems.map((it) => `<div class="val-item"><div class="val-k">${it.k}</div><div class="val-v">${escapeHtml(it.v)}</div></div>`).join("")}
            </div>
          </div>
        </div>

        <div class="ts-card">
          <div class="ts-card-header">
            <div class="ts-title">ITEMIZED SEC FORM 4 LEDGER (30D OPEN-MARKET CODE P PURCHASES)</div>
            <div class="mono muted" style="font-size:10px;">${(c.transactions || []).length} AGGREGATED ENTRIES</div>
          </div>
          <div class="table-scroll">
            <table class="ledger-table">
              <thead>
                <tr>
                  <th>FILED</th>
                  <th>TRADE DATE</th>
                  <th>INSIDER</th>
                  <th>TITLE / ROLE</th>
                  <th class="num">CODE</th>
                  <th class="num">SHARES</th>
                  <th class="num">VWAP</th>
                  <th class="num">VALUE</th>
                  <th class="num">POST SHARES</th>
                  <th class="num">STAKE CHG</th>
                  <th class="num">FILING</th>
                </tr>
              </thead>
              <tbody>${ledgerRows}</tbody>
            </table>
          </div>
        </div>
      </div>`;
  }

  function renderTable() {
    if (!state.payload) return;

    const filtered = getFilteredCompanies();
    const sorted = sortCompanies(filtered);

    updateKPIs(filtered);

    const anyFilter =
      Boolean(state.search.trim()) || Object.values(state.filters).some(Boolean);
    els.resetFilters.classList.toggle("hidden", !anyFilter);
    els.resultsCount.textContent = `SHOWING ${sorted.length} ISSUER${sorted.length === 1 ? "" : "S"}`;

    // Update header sort indicators & sort dropdown
    document.querySelectorAll(".terminal-table thead th.sortable").forEach((th) => {
      th.classList.remove("sort-asc", "sort-desc");
      if (th.dataset.sort === state.sortKey) {
        th.classList.add(state.sortDir === "asc" ? "sort-asc" : "sort-desc");
      }
    });
    if (els.sortSelect) {
      const targetVal = `${state.sortKey}:${state.sortDir}`;
      const hasOpt = Array.from(els.sortSelect.options).some((o) => o.value === targetVal);
      if (hasOpt) els.sortSelect.value = targetVal;
    }

    if (!sorted.length) {
      els.tableBody.innerHTML = `<tr><td colspan="12" class="state-cell">NO ISSUERS MATCH CURRENT LOOKBACK WINDOW AND FILTER CRITERIA.</td></tr>`;
      return;
    }

    const rowsHtml = [];
    for (const c of sorted) {
      const w = getWin(c);
      const m = c.market || {};
      const isExpanded = state.expandedTickers.has(c.ticker);

      const spreadCls =
        w.entry_spread_pct == null ? "muted" : w.entry_spread_pct <= 0 ? "emerald" : w.entry_spread_pct > 10 ? "crimson" : "";
      const dayCls =
        m.daily_change_pct == null ? "muted" : m.daily_change_pct >= 0 ? "emerald" : "crimson";
      const dd52Cls =
        m.pct_below_52w_high != null && m.pct_below_52w_high >= 30 ? "amber" : "";

      rowsHtml.push(`
        <tr class="data-row ${isExpanded ? "expanded" : ""}" data-ticker="${escapeHtml(c.ticker)}">
          <td class="num">${renderScoreBadge(c.opportunity_score)}</td>
          <td>
            <div class="issuer-cell">
              <div class="issuer-top">
                <span class="ticker-sym">${escapeHtml(c.ticker)}</span>
                <span class="company-name" title="${escapeHtml(c.company_name)}">${escapeHtml(c.company_name)}</span>
              </div>
              <div class="sector-sub">${escapeHtml(c.sector)}${c.industry && c.industry !== "—" ? " &middot; " + escapeHtml(c.industry) : ""}</div>
            </div>
          </td>
          <td>${renderSignals(w)}</td>
          <td class="num mono">
            <strong>${w.insider_count}</strong>
            <span class="sub-num">${w.filing_count} buy${w.filing_count === 1 ? "" : "s"}</span>
          </td>
          <td class="num mono amber"><strong>${fmtCurrency(w.total_value, true)}</strong></td>
          <td class="num mono">${fmtPrice(w.insider_vwap)}</td>
          <td class="num mono">
            ${fmtPrice(m.price)}
            <span class="sub-num ${dayCls}">${fmtPct(m.daily_change_pct)}</span>
          </td>
          <td class="num mono ${spreadCls}"><strong>${fmtPct(w.entry_spread_pct)}</strong></td>
          <td class="num mono ${dd52Cls}">${m.pct_below_52w_high != null ? "-" + Number(m.pct_below_52w_high).toFixed(1) + "%" : "—"}</td>
          <td>${renderMiniRange(m, w)}</td>
          <td class="num mono">${fmtCurrency(m.market_cap, true)}</td>
          <td class="num mono muted">${escapeHtml(w.latest_filing_date || "—")}</td>
        </tr>
      `);

      if (isExpanded) {
        rowsHtml.push(`
          <tr class="tearsheet-row">
            <td colspan="12">${renderTearSheet(c)}</td>
          </tr>
        `);
      }
    }

    els.tableBody.innerHTML = rowsHtml.join("");
  }

  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => {
          b.classList.remove("active");
          b.setAttribute("aria-selected", "false");
        });
        btn.classList.add("active");
        btn.setAttribute("aria-selected", "true");
        state.window = btn.dataset.window;
        renderTable();
      });
    });

    els.searchInput.addEventListener("input", (e) => {
      state.search = e.target.value;
      els.clearSearch.classList.toggle("hidden", !state.search);
      renderTable();
    });

    els.clearSearch.addEventListener("click", () => {
      state.search = "";
      els.searchInput.value = "";
      els.clearSearch.classList.add("hidden");
      renderTable();
    });

    document.querySelectorAll(".pill-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.filter;
        state.filters[key] = !state.filters[key];
        btn.classList.toggle("active", state.filters[key]);
        renderTable();
      });
    });

    els.resetFilters.addEventListener("click", () => {
      state.search = "";
      els.searchInput.value = "";
      els.clearSearch.classList.add("hidden");
      Object.keys(state.filters).forEach((k) => {
        state.filters[k] = false;
      });
      document.querySelectorAll(".pill-btn").forEach((b) => b.classList.remove("active"));
      renderTable();
    });

    if (els.sortSelect) {
      els.sortSelect.addEventListener("change", (e) => {
        const [key, dir] = e.target.value.split(":");
        if (key && dir) {
          state.sortKey = key;
          state.sortDir = dir;
          renderTable();
        }
      });
    }

    document.querySelectorAll(".terminal-table thead th.sortable").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.sort;
        if (state.sortKey === key) {
          state.sortDir = state.sortDir === "desc" ? "asc" : "desc";
        } else {
          state.sortKey = key;
          state.sortDir = key === "ticker" || key === "spread" ? "asc" : "desc";
        }
        renderTable();
      });
    });

    els.tableBody.addEventListener("click", (e) => {
      if (e.target.closest("a")) return;
      const row = e.target.closest("tr.data-row");
      if (!row) return;
      const ticker = row.dataset.ticker;
      if (state.expandedTickers.has(ticker)) {
        state.expandedTickers.delete(ticker);
      } else {
        state.expandedTickers.add(ticker);
      }
      renderTable();
    });
  }

  async function init() {
    bindEvents();
    try {
      const resp = await fetch("data/latest.json", { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.payload = await resp.json();
      els.metaUpdated.textContent = `UPDATED: ${state.payload.generated_at_et || state.payload.as_of_date || "—"}`;
      els.metaCoverage.textContent = `ISSUERS: ${state.payload.company_count || 0} (${state.payload.transaction_count || 0} BUYS)`;
      renderTable();
    } catch (err) {
      els.tableBody.innerHTML = `<tr><td colspan="12" class="state-cell crimson">FAILED TO LOAD data/latest.json (${escapeHtml(err.message)}). RUN scripts/run_pipeline.py TO GENERATE DATA.</td></tr>`;
    }
  }

  init();
})();
