/* WineRadar v3.0 Frontend Controller */

const state = {
  offset: 0,
  limit: 36,
  total: 0,
  alertType: "",
  summary: null,
  regionsData: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtKrw(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "-";
  return `${Math.round(Number(n)).toLocaleString("ko-KR")}원`;
}

function fmtShortKrw(n) {
  if (n === null || n === undefined) return "-";
  const v = Math.round(Number(n));
  if (Math.abs(v) >= 10000) {
    const man = v / 10000;
    return `${man % 1 === 0 ? man.toFixed(0) : man.toFixed(1)}만원`;
  }
  return `${v.toLocaleString("ko-KR")}원`;
}

function showToast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 3200);
}

const ADMIN_TOKEN_KEY = "wineradar_admin_token";

async function api(url, opts = {}, _retried = false) {
  const token = localStorage.getItem(ADMIN_TOKEN_KEY);
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (token) headers["X-Admin-Token"] = token;
  const res = await fetch(url, { ...opts, headers });
  if (res.status === 401 && !_retried) {
    // Server has ADMIN_TOKEN set: ask once, remember it in this browser, retry
    const entered = window.prompt("관리자 토큰을 입력하세요 (서버의 ADMIN_TOKEN)");
    if (entered) {
      localStorage.setItem(ADMIN_TOKEN_KEY, entered.trim());
      return api(url, opts, true);
    }
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      msg = body.detail || msg;
    } catch {
      /* non-JSON error */
    }
    if (res.status === 401) localStorage.removeItem(ADMIN_TOKEN_KEY);
    throw new Error(msg);
  }
  return res.json();
}

/* ---------- Mode (와인직구 / 국내와인구매) + Navigation Tabs ---------- */
const MODE_KEY = "wineradar_mode";

function setMode(mode, { openFirst = true } = {}) {
  $$(".mode-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  $$(".nav-tab").forEach((b) => b.classList.toggle("hidden", b.dataset.mode !== mode));
  $$("[data-mode-only]").forEach((el) => el.classList.toggle("hidden", el.dataset.modeOnly !== mode));
  document.body.dataset.mode = mode;
  localStorage.setItem(MODE_KEY, mode);
  if (openFirst) $(`.nav-tab[data-mode="${mode}"]`)?.click();
}

function initTabs() {
  $$(".mode-btn").forEach((btn) => btn.addEventListener("click", () => setMode(btn.dataset.mode)));
  $$(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      $$(".nav-tab").forEach((b) => b.classList.toggle("active", b === btn));
      $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${target}`));
      if (target === "sales") {
        loadSales();
      } else if (target === "alerts") {
        loadAlerts();
        loadAlertSettings();
      } else if (target === "stores") {
        loadRuns();
      } else if (target === "changes") {
        loadChanges();
      } else if (target === "vintages") {
        loadVintageHeat();
      } else if (target === "domestic") {
        $("#dom-search-q")?.focus();
      }
    });
  });
}

/* ---------- Summary & Region Dropdowns ---------- */
async function loadSummary() {
  const data = await api("/api/summary");
  state.summary = data;
  const k = data.kpis;

  $("#kpi-stock").textContent = `${k.in_stock_offers.toLocaleString()} / ${k.total_offers.toLocaleString()}`;
  $("#kpi-stock-meta").textContent = `품절 ${k.sold_out_offers.toLocaleString()}병 자동 구분`;
  $("#kpi-recommended").textContent = `${k.recommended_count.toLocaleString()}병`;
  $("#kpi-s-grade").textContent = `S등급 강력추천 ${k.s_grade_count.toLocaleString()}병`;
  $("#kpi-compared").textContent = `해외 ${k.benchmarked_count} · 국내 ${k.domestic_matched_count}`;
  $("#kpi-ratio-meta").textContent = k.avg_ws_ratio ? `해외가 대비 중앙값 ${k.avg_ws_ratio}배` : "비비노 순수 해외 중앙값 기준";
  $("#kpi-vintage").textContent = `${k.great_vintage_count.toLocaleString()}병`;

  const fx = data.fx_rates || {};
  const eur = fx.EUR ? Math.round(fx.EUR.krw_per_unit).toLocaleString() : "-";
  const usd = fx.USD ? Math.round(fx.USD.krw_per_unit).toLocaleString() : "-";
  const jpy = fx.JPY ? (fx.JPY.krw_per_unit * 100).toFixed(0) : "-";
  $("#kpi-fx-meta").textContent = `EUR ${eur} · USD ${usd} · 100JPY ${jpy}`;

  // Alert badge
  const badge = $("#nav-alert-badge");
  if (k.unread_alerts > 0) {
    badge.textContent = k.unread_alerts > 99 ? "99+" : String(k.unread_alerts);
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  // Store filter options
  const storeSel = $("#filter-store");
  const curVal = storeSel.value;
  storeSel.innerHTML = `<option value="">전체 직구몰 (${data.stores.length}개)</option>` +
    data.stores
      .map((s) => `<option value="${esc(s.code)}">${esc(s.name)} (${s.in_stock_offers}병)</option>`)
      .join("");
  storeSel.value = curVal;
  const chgSel = $("#chg-store");
  if (chgSel) {
    const cv = chgSel.value;
    chgSel.innerHTML = `<option value="">전체 직구몰</option>` + data.stores.map((s) => `<option value="${esc(s.code)}">${esc(s.name)}</option>`).join("");
    chgSel.value = cv;
  }

  renderStoresGrid(data.stores);
}

/* Country → Region → Sub-region cascading filter (canonical taxonomy from /api/regions) */
async function loadRegions() {
  const inStockOnly = $("#filter-instock").checked ? "true" : "false";
  const data = await api(`/api/regions?in_stock_only=${inStockOnly}`);
  state.regionsData = data;
  const cSel = $("#filter-country");
  const cur = cSel.value;
  cSel.innerHTML =
    `<option value="">전체 국가</option>` +
    data.countries
      .map((c) => `<option value="${esc(c.country)}">${esc(c.label)} (${c.cnt})</option>`)
      .join("") +
    (data.unknown_count ? `<option value="__unknown__">산지 미확인 (${data.unknown_count})</option>` : "");
  cSel.value = data.countries.some((c) => c.country === cur) || (cur === "__unknown__" && data.unknown_count > 0) ? cur : "";
  populateRegionOptions();
}

function selectedCountryNode() {
  const c = $("#filter-country").value;
  return (state.regionsData?.countries || []).find((x) => x.country === c) || null;
}

function populateRegionOptions() {
  const rSel = $("#filter-region");
  const cur = rSel.value;
  const cn = selectedCountryNode();
  const regions = cn ? cn.regions : [];
  rSel.innerHTML =
    `<option value="">전체 지역</option>` +
    regions.map((r) => `<option value="${esc(r.region)}">${esc(r.label)} (${r.cnt})</option>`).join("");
  rSel.disabled = !regions.length;
  rSel.value = regions.some((r) => r.region === cur) ? cur : "";
  populateSubRegionOptions();
}

function populateSubRegionOptions() {
  const sSel = $("#filter-subregion");
  const cur = sSel.value;
  const cn = selectedCountryNode();
  const rn = cn ? cn.regions.find((r) => r.region === $("#filter-region").value) : null;
  const subs = rn ? rn.sub_regions : [];
  sSel.innerHTML =
    `<option value="">전체 세부 산지</option>` +
    subs.map((s) => `<option value="${esc(s.sub_region)}">${esc(s.label)} (${s.cnt})</option>`).join("");
  sSel.disabled = !subs.length;
  sSel.value = subs.some((s) => s.sub_region === cur) ? cur : "";
}

/* ---------- Recommendations Feed ---------- */
function syncTogglePills() {
  [
    ["#filter-instock", "#pill-instock"],
    ["#filter-instant", "#pill-instant"],
    ["#filter-vintage94", "#pill-vintage94"],
    ["#filter-domestic", "#pill-domestic"],
    ["#filter-benchmarked", "#pill-benchmarked"],
    ["#filter-wishlist", "#pill-wishlist"],
  ].forEach(([chk, pill]) => {
    $(pill).classList.toggle("active", $(chk).checked);
  });
}

function buildRecsQuery() {
  const params = new URLSearchParams();
  params.set("limit", String(state.limit));
  params.set("offset", String(state.offset));
  params.set("in_stock_only", $("#filter-instock").checked ? "true" : "false");
  params.set("sort", $("#filter-sort").value);

  const q = $("#filter-q").value.trim();
  if (q) params.set("q", q);
  if ($("#filter-store").value) params.set("store", $("#filter-store").value);
  if ($("#filter-country").value) params.set("country", $("#filter-country").value);
  if ($("#filter-region").value) params.set("region", $("#filter-region").value);
  if ($("#filter-subregion").value) params.set("sub_region", $("#filter-subregion").value);
  if ($("#filter-type").value) params.set("wine_type", $("#filter-type").value);
  if ($("#filter-grade").value) params.set("grade", $("#filter-grade").value);
  if ($("#filter-max-price").value) params.set("max_price", $("#filter-max-price").value);
  if ($("#filter-instant").checked) params.set("instant_only", "true");
  if ($("#filter-vintage94").checked) params.set("min_vintage_score", "94");
  if ($("#filter-domestic").checked) params.set("has_domestic_only", "true");
  if ($("#filter-benchmarked").checked) params.set("benchmarked_only", "true");
  if ($("#filter-wishlist").checked) params.set("wishlist_only", "true");

  return params.toString();
}

function renderVintageBadge(item) {
  if (item.is_nv) {
    return `<span class="sig-badge sig-vintage-good">NV 하우스스타일</span>`;
  }
  if (!item.vintage) return "";
  if (item.vintage_score) {
    const cls =
      item.vintage_score >= 97
        ? "sig-vintage-legend"
        : item.vintage_score >= 94
        ? "sig-vintage-great"
        : "sig-vintage-good";
    return `<span class="sig-badge ${cls}" title="${esc(item.vintage_note || "")}">🍇 ${item.vintage} · ${item.vintage_score}점 ${esc(item.vintage_grade || "")}</span>`;
  }
  return `<span class="sig-badge sig-vintage-good">${item.vintage} 빈티지</span>`;
}

function bottleHtml(item, cls = "card-bottle") {
  const name = esc(item.korean_name || item.canonical_name || "");
  return `<div class="${cls}">
    ${
      item.image_url
        ? `<img src="${esc(item.image_url)}" alt="${name}" loading="lazy" onerror="this.remove()" />`
        : ""
    }
    <svg class="bottle-outline" viewBox="0 0 40 120" aria-hidden="true"><path d="M16 4h8v26c0 6 8 10 8 22v60c0 2-2 4-4 4H12c-2 0-4-2-4-4V52c0-12 8-16 8-22z" fill="none" stroke="currentColor" stroke-width="1.2" stroke-dasharray="2 2"/></svg>
  </div>`;
}

function priceCompareLine(item) {
  // One honest line: verified overseas ratio, else domestic comparison, else "looking up"
  if (item.benchmark_krw && item.ws_ratio) {
    const good = item.ws_ratio <= 1.25;
    return `<span class="cmp ${good ? "cmp-good" : ""}" title="${esc(item.vivino_price_basis || "해외 평균가")} ${fmtKrw(item.benchmark_krw)}">해외 평균가 대비 <b>${item.ws_ratio.toFixed(2)}배</b></span>`;
  }
  if (item.price_basis === "peer" && item.peer_min_krw) {
    const diff = item.peer_min_krw - item.landed_krw;
    const label = diff > 0 ? `▼ ${fmtShortKrw(diff)}` : diff < 0 ? `▲ ${fmtShortKrw(-diff)}` : "같음";
    return `<span class="cmp ${diff > 0 ? "cmp-good" : ""}" title="${esc(item.peer_store || "")} ${fmtKrw(item.peer_min_krw)}">${esc(item.peer_store || "타 직구몰")} 대비 <b>${label}</b></span>`;
  }
  if (item.domestic_street_krw && item.savings_vs_domestic_krw != null) {
    const save = item.savings_vs_domestic_krw;
    return `<span class="cmp ${save > 0 ? "cmp-good" : ""}">국내가 대비 <b>${save >= 0 ? "▼ " + fmtShortKrw(save) : "▲ " + fmtShortKrw(-save)}</b></span>`;
  }
  return `<span class="cmp cmp-wait">해외가 확인 중</span>`;
}

function renderWineCard(item) {
  const title = item.korean_name || item.canonical_name;
  const sub = item.english_name && item.english_name !== title ? item.english_name : "";
  const flags = [];
  if (!item.in_stock) flags.push(`<span class="flag flag-soldout">품절</span>`);
  if (item.discount_pct >= 5) flags.push(`<span class="flag flag-sale">-${Math.round(item.discount_pct)}%</span>`);
  if (item.is_group_buy) flags.push(`<span class="flag">공구</span>`);
  const vol = item.volume_ml && item.volume_ml !== 750 ? `${item.volume_ml}ml` : "750ml";
  const provisional = !item.price_verified;

  return `
    <article class="wine-card v4 ${item.in_stock ? "" : "sold-out"}" data-offer-id="${item.id}">
      <div class="card-media">
        ${bottleHtml(item)}
        <div class="card-flags">${flags.join("")}</div>
        <span class="card-grade grade-${esc(item.buy_grade)}" title="추천 등급">${esc(item.buy_grade)}</span>
        <button class="wish-btn ${item.is_wishlisted ? "wish-on" : ""}" data-wish="${item.id}" title="관심와인 저장" onclick="event.stopPropagation()">${item.is_wishlisted ? "♥" : "♡"}</button>
      </div>
      <div class="card-body">
        <div class="card-store">${item.is_instant_buy ? "⚡ " : ""}${esc(item.store_name)} <span>· ${esc(item.origin_label)}</span></div>
        <h3 class="card-title">${esc(title)}</h3>
        ${sub ? `<div class="card-sub">${esc(sub)}</div>` : ""}
        <div class="chip-row">
          <span class="chip chip-vintage">${item.is_nv ? "NV" : item.vintage || "빈티지 미확인"}</span>
          <span class="chip">${vol}</span>
          ${item.vintage_score ? `<span class="chip chip-vs" title="${esc(item.vintage_note || "")}">빈티지 ${item.vintage_score}점</span>` : ""}
          ${item.vivino_rating ? `<span class="chip chip-viv">★ ${Number(item.vivino_rating).toFixed(1)}</span>` : ""}
        </div>
        <div class="card-geo">${esc(item.geo_path_label || "산지 미확인")}${item.producer ? ` · ${esc(item.producer)}` : ""}</div>
        <div class="card-price-row">
          <strong class="card-price">${fmtKrw(item.landed_krw)}</strong>
          <span class="card-score ${provisional ? "provisional" : ""}" title="${item.price_basis === "peer" ? `해외가 확인 전: ${esc(item.peer_store || "다른 직구몰")} 최저가와 비교한 점수` : provisional ? "해외 평균가 확인 전 잠정 점수" : "추천 점수 (100점)"}">${Number(item.buy_score).toFixed(1)}점${item.price_basis === "peer" ? " · 몰비교" : provisional ? " · 잠정" : ""}</span>
        </div>
        <div class="card-price-sub">${esc(item.currency)} ${Number(item.list_price_fx).toLocaleString()} · ${item.pricing_mode === "ddp" ? "배송·세금 포함" : "세금 별도"}</div>
        <div class="card-cmp">${priceCompareLine(item)}</div>
      </div>
      <div class="card-buttons" onclick="event.stopPropagation()">
        <button class="btn-ghost" data-open="${item.id}">가격 비교</button>
        <a class="btn-solid" href="${esc(item.url)}" target="_blank" rel="noopener">구매하기</a>
      </div>
    </article>
  `;
}

async function loadRecommendations() {
  syncTogglePills();
  const qs = buildRecsQuery();
  const data = await api(`/api/recommendations?${qs}`);
  state.total = data.total;

  const shownStart = data.total === 0 ? 0 : state.offset + 1;
  const shownEnd = Math.min(state.offset + data.items.length, data.total);
  $("#results-count").textContent = `검색 결과 ${data.total.toLocaleString()}병 (${shownStart}–${shownEnd} 표시)`;

  const grid = $("#wine-grid");
  if (!data.items.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1">조건에 맞는 와인이 없습니다. 필터를 완화해 보세요.</div>`;
  } else {
    grid.innerHTML = data.items.map(renderWineCard).join("");
    grid.querySelectorAll(".wine-card").forEach((card) => {
      card.addEventListener("click", () => openWineModal(Number(card.dataset.offerId)));
    });
    grid.querySelectorAll("[data-wish]").forEach((btn) => {
      btn.addEventListener("click", () => toggleWishlist(Number(btn.dataset.wish), btn));
    });
    grid.querySelectorAll("[data-open]").forEach((btn) => {
      btn.addEventListener("click", () => openWineModal(Number(btn.dataset.open)));
    });
  }

  renderPagination();
}

/* ---------- Price changes (strip on the deals tab + full tab) ---------- */
const changesState = { direction: "down", days: 7, store: "" };

function changeBadge(item) {
  const down = item.change_pct < 0;
  return `<span class="chg ${down ? "chg-down" : "chg-up"}">${down ? "▼" : "▲"} ${Math.abs(item.change_pct).toFixed(1)}%</span>`;
}

function renderStripCard(item) {
  return `<article class="strip-card" data-offer-id="${item.id}">
    ${bottleHtml(item, "strip-bottle")}
    <div class="strip-flags">${item.new_low ? `<span class="flag flag-low">🏆 최저가</span>` : ""}${changeBadge(item)}</div>
    <div class="card-store">${esc(item.store_name)}</div>
    <div class="strip-title">${esc(item.korean_name || item.canonical_name)}</div>
    <div class="chip-row"><span class="chip chip-vintage">${item.is_nv ? "NV" : item.vintage || "미확인"}</span></div>
    <div class="strip-price"><s>${fmtKrw(item.prev_landed_krw)}</s><strong>${fmtKrw(item.landed_krw)}</strong></div>
  </article>`;
}

async function loadDealStrip() {
  try {
    const data = await api(`/api/price-changes?days=7&direction=down&min_pct=3&limit=12`);
    const strip = $("#deal-strip");
    if (!data.items.length) {
      strip.classList.add("hidden");
      return;
    }
    // new lows first, then the biggest cuts
    data.items.sort((a, b) => Number(b.new_low) - Number(a.new_low) || a.change_pct - b.change_pct);
    $("#deal-strip-row").innerHTML = data.items.map(renderStripCard).join("");
    $$("#deal-strip-row .strip-card").forEach((c) => c.addEventListener("click", () => openWineModal(Number(c.dataset.offerId))));
    strip.classList.remove("hidden");
  } catch (err) {
    console.warn("deal strip", err);
  }
}

async function loadBacklogNote() {
  try {
    const h = await api("/api/health");
    const b = h.enrichment_backlog || {};
    const os = h.overseas_sync;
    const el = $("#backlog-note");
    const parts = [];
    if (os && os.at) {
      const when = new Date(os.generated_at || os.at).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
      parts.push(`🌐 해외 서버에서 수집한 해외가 <b>${Number(os.matched || 0).toLocaleString()}병</b> 반영 (${when} 기준)`);
    } else {
      parts.push(`🌐 한국 IP에서는 비비노가 국내 판매가(세금 포함)만 보여줘서, 해외가는 <b>해외 서버(GitHub Actions)</b>가 주기적으로 수집한 값을 받아 씁니다. 아직 받은 해외가가 없습니다.`);
    }
    if (b.no_price + b.never > 0) {
      parts.push(`해외가 없는 와인 <b>${(b.no_price + b.never).toLocaleString()}병</b>은 <b>잠정</b> 점수로 표시합니다.`);
    }
    $("#backlog-note-text").innerHTML = parts.join(" · ");
    el.classList.remove("hidden");
  } catch (err) {
    /* ignore */
  }
}

async function syncOverseasNow() {
  const btn = $("#btn-overseas-sync");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "동기화 중…";
  try {
    const res = await api("/api/overseas/sync", { method: "POST" });
    if (res.status === "unavailable") {
      showToast("해외 서버의 해외가 파일을 받지 못했습니다. 잠시 후 다시 시도해 주세요.");
    } else {
      const matched = Number(res.matched || 0).toLocaleString();
      const priced = Number(res.priced || 0).toLocaleString();
      showToast(`해외가 동기화 완료 — 매칭 ${matched}병 · 해외가 반영 ${priced}병`);
      await Promise.all([loadBacklogNote(), loadSummary(), loadRecommendations()]);
    }
  } catch (err) {
    showToast(`해외가 동기화 실패: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

async function loadChanges() {
  const qs = new URLSearchParams({ days: changesState.days, direction: changesState.direction, limit: 120 });
  if (changesState.store) qs.set("store", changesState.store);
  const list = $("#changes-list");
  list.innerHTML = `<div class="empty-state">불러오는 중…</div>`;
  const data = await api(`/api/price-changes?${qs}`);
  if (!data.items.length) {
    list.innerHTML = `<div class="empty-state">이 기간에 바뀐 가격이 없습니다. 가격 이력은 매일 수집할 때마다 쌓이므로, 설치 직후에는 며칠 지나야 보입니다.</div>`;
    return;
  }
  list.innerHTML = `<table class="changes-table">
    <thead><tr><th>와인</th><th>직구몰</th><th class="num">이전</th><th class="num">현재</th><th class="num">변동</th><th>최근 90일 (현지 통화)</th></tr></thead>
    <tbody>${data.items
      .map(
        (i) => `<tr data-offer-id="${i.id}">
          <td><div class="ct-title">${i.new_low ? "🏆 " : ""}${esc(i.korean_name || i.canonical_name)}</div>
              <div class="ct-sub">${i.is_nv ? "NV" : i.vintage || ""} · ${esc(i.geo_path_label || "산지 미확인")}</div></td>
          <td>${esc(i.store_name)}</td>
          <td class="num muted"><div>${fmtKrw(i.prev_landed_krw)}</div><div class="ct-sub">${esc(i.currency)} ${Number(i.prev_list_price_fx).toLocaleString()} · ${esc((i.prev_date || "").slice(5))}</div></td>
          <td class="num"><strong>${fmtKrw(i.landed_krw)}</strong><div class="ct-sub">${esc(i.currency)} ${Number(i.list_price_fx).toLocaleString()}</div></td>
          <td class="num">${changeBadge(i)}<div class="ct-sub">${i.change_krw > 0 ? "+" : ""}${fmtShortKrw(i.change_krw)}</div></td>
          <td class="spark-cell ${i.change_pct < 0 ? "down" : "up"}">${WRCharts.sparkline(i.spark)}</td>
        </tr>`
      )
      .join("")}</tbody></table>`;
  $$("#changes-list tr[data-offer-id]").forEach((r) => r.addEventListener("click", () => openWineModal(Number(r.dataset.offerId))));
}

function initChangesControls() {
  const seg = (id, key) =>
    $$(`#${id} button`).forEach((b) =>
      b.addEventListener("click", () => {
        $$(`#${id} button`).forEach((x) => x.classList.toggle("on", x === b));
        changesState[key] = b.dataset.v;
        loadChanges();
      })
    );
  seg("chg-direction", "direction");
  seg("chg-days", "days");
  $("#chg-store").addEventListener("change", (e) => {
    changesState.store = e.target.value;
    loadChanges();
  });
  $("#btn-strip-all").addEventListener("click", () => $('.nav-tab[data-tab="changes"]').click());
}

let vintageChartsCache = null;
const CONF_LABEL = { high: "높음", medium: "보통", low: "낮음", single: "보통" };
const DOM_SOURCE_LABEL = { vinobot: "비노봇", dailyshot: "데일리샷", dotori: "도토리와인" };

function renderDomesticMarket(d) {
  const rows = (d.domestic_market || []).map((m) => ({
    src: DOM_SOURCE_LABEL[m.source] || m.source,
    title: m.title,
    vintage: m.vintage,
    price: m.price_krw,
    url: m.url,
  }));
  if (d.dotori_wine_id && d.domestic_price_min_krw) {
    const span = d.domestic_price_max_krw && d.domestic_price_max_krw !== d.domestic_price_min_krw
      ? ` · ${fmtKrw(d.domestic_price_min_krw)}~${fmtKrw(d.domestic_price_max_krw)}` : "";
    rows.unshift({ src: "도토리와인", title: `실구매가 ${d.domestic_price_count || 0}건${span}`, vintage: null, price: d.domestic_price_min_krw, url: d.domestic_price_url });
  }
  if (!rows.length) {
    return `<p class="small muted">자동으로 찾은 국내 판매가가 없습니다. 위의 데일리샷·비노봇·도토리와인 버튼이나 <strong>국내가 검색</strong> 탭에서 직접 찾아볼 수 있습니다.</p>`;
  }
  const lo = d.domestic_ref_min_krw, hi = d.domestic_ref_max_krw;
  const span = lo && hi && hi !== lo ? `${fmtKrw(lo)} ~ ${fmtKrw(hi)}` : fmtKrw(lo);
  const range = lo ? `<p class="small" style="margin:0 0 6px">국내가 ${hi && hi !== lo ? "범위" : ""} <strong>${span}</strong> · 비교 기준 ${fmtKrw(d.domestic_street_krw)} (${esc(d.domestic_price_source || "")})</p>` : "";
  return `${range}<table class="simple-table dom-market"><thead><tr><th>출처</th><th>상품</th><th>빈티지</th><th class="num">가격</th></tr></thead><tbody>
    ${rows
      .map(
        (r) => `<tr><td>${esc(r.src)}</td><td>${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)} ↗</a>` : esc(r.title)}</td><td>${r.vintage || "-"}</td><td class="num"><strong>${fmtKrw(r.price)}</strong></td></tr>`
      )
      .join("")}
  </tbody></table>`;
}

function domSearchTable(title, items, note) {
  if (!items.length) return `<div class="dom-col"><h4>${esc(title)}</h4><p class="small muted">결과 없음</p></div>`;
  return `<div class="dom-col"><h4>${esc(title)} <span class="muted small">${items.length}건</span></h4>
    ${note ? `<p class="small muted" style="margin:0 0 6px">${esc(note)}</p>` : ""}
    <table class="simple-table"><tbody>
    ${items
      .map(
        (it) => `<tr><td><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title || it.eng_name || "")}</a>${it.eng_name && it.title ? `<div class="muted small">${esc(it.eng_name)}</div>` : ""}${it.price_min_krw ? `<div class="muted small">${fmtKrw(it.price_min_krw)} ~ ${fmtKrw(it.price_max_krw)} · ${it.count}건</div>` : ""}</td><td class="num"><strong>${fmtKrw(it.price_krw)}</strong></td></tr>`
      )
      .join("")}
    </tbody></table></div>`;
}

function initDomesticSearch() {
  const form = $("#dom-search-form");
  if (!form) return;
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = $("#dom-search-q").value.trim();
    if (q.length < 2) return;
    const box = $("#dom-search-results");
    box.innerHTML = `<div class="empty-state">국내 판매처에서 찾는 중…</div>`;
    const enc = encodeURIComponent(q);
    $("#dom-search-links").innerHTML = [
      ["데일리샷", `https://dailyshot.co/m/search/result?q=${enc}`],
      ["비노봇", `https://vino-bot.com/?s=${enc}`],
      ["도토리와인", `https://idataground.com/search?q=${enc}`],
      ["어쏨가이드", `https://asommguide.shop/search-results?q=${enc}`],
      ["와인나라", `https://www.winenara.com/shop/product/product_lists?sh_keyword=${enc}`],
      ["네이버", `https://search.naver.com/search.naver?query=${encodeURIComponent(q + " 와인 가격")}`],
    ]
      .map(([n, u]) => `<a class="btn btn-subtle" href="${esc(u)}" target="_blank" rel="noopener">${esc(n)}에서 보기 ↗</a>`)
      .join("");
    try {
      const d = await api(`/api/domestic-search?q=${enc}`);
      box.innerHTML =
        domSearchTable("도토리와인 실구매가", d.dotori, "사용자가 마트·샵에서 산 가격의 평균") +
        domSearchTable("비노봇 매장가", d.vinobot, "매장에서 확인된 최저가 (주 1회 갱신)") +
        domSearchTable("데일리샷 판매가", d.dailyshot, "스마트오더 픽업가 (해외직구 상품 제외)");
    } catch (err) {
      box.innerHTML = `<div class="empty-state">검색 실패: ${esc(err.message)}</div>`;
    }
  });
}

/* ---------- Vintage chart tab: region lines (어쏨가이드 style) + full heat table ---------- */
const VV_COLORS = ["#6b2a35", "#2f80ed", "#d64545", "#1f2a8a", "#2e7d4f"];
const vvState = { country: "프랑스", selected: ["bordeaux_left_red", "bordeaux_right_red", "burgundy_red"], focus: 2020 };

function vvGrade(s) {
  return s >= 97 ? "레전드" : s >= 94 ? "그레이트" : s >= 90 ? "우수" : s >= 86 ? "양호" : "보통";
}

function renderVintageViz() {
  const charts = vintageChartsCache || [];
  const countries = [...new Set(charts.map((c) => c.country))];
  $("#vv-country").innerHTML = countries
    .map((c) => `<button class="vv-cty ${c === vvState.country ? "on" : ""}" data-cty="${esc(c)}">${esc(c)}</button>`)
    .join("");
  $$("#vv-country [data-cty]").forEach((b) =>
    b.addEventListener("click", () => {
      vvState.country = b.dataset.cty;
      // jump to that country's regions, keep at most 5 lines
      vvState.selected = charts.filter((c) => c.country === vvState.country).slice(0, 5).map((c) => c.key);
      renderVintageViz();
    })
  );

  const colorOf = (key) => VV_COLORS[vvState.selected.indexOf(key) % VV_COLORS.length];
  const regions = charts.filter((c) => c.country === vvState.country || vvState.selected.includes(c.key));
  $("#vv-regions").innerHTML = regions
    .map((c) => {
      const on = vvState.selected.includes(c.key);
      return `<label class="vv-reg ${on ? "on" : ""}">
        <input type="checkbox" data-reg="${esc(c.key)}" ${on ? "checked" : ""} />
        <span class="vv-reg-name">${esc(c.label)}</span>
        <span class="vv-reg-line" style="background:${on ? colorOf(c.key) : "transparent"}"></span>
      </label>`;
    })
    .join("");
  $$("#vv-regions [data-reg]").forEach((cb) =>
    cb.addEventListener("change", () => {
      const k = cb.dataset.reg;
      if (cb.checked) {
        if (vvState.selected.length >= 5) {
          showToast("한 번에 5개 산지까지 비교할 수 있습니다.");
          cb.checked = false;
          return;
        }
        vvState.selected.push(k);
      } else {
        vvState.selected = vvState.selected.filter((x) => x !== k);
      }
      renderVintageViz();
    })
  );

  const sel = vvState.selected.map((k) => charts.find((c) => c.key === k)).filter(Boolean);
  WRCharts.vintageLines($("#vv-chart"), sel, {
    colors: VV_COLORS,
    focus: vvState.focus,
    onFocus: (yv) => {
      vvState.focus = yv;
      renderVintageViz();
    },
  });

  const rows = sel
    .map((c, i) => {
      const p = c.points.find((pp) => pp.vintage === vvState.focus);
      return p
        ? `<span class="vv-sum-item"><i style="background:${VV_COLORS[i % VV_COLORS.length]}"></i>${esc(c.label)} <b>${p.score}점</b> <em>${vvGrade(p.score)}</em></span>`
        : "";
    })
    .filter(Boolean);
  $("#vv-summary").innerHTML = rows.length
    ? `<strong>${vvState.focus} 빈티지</strong>${rows.join("")}`
    : `<strong>${vvState.focus} 빈티지</strong><span class="muted">선택한 산지의 점수가 없습니다.</span>`;
}

async function loadVintageHeat() {
  if (!vintageChartsCache) vintageChartsCache = (await api("/api/vintage-charts")).charts;
  renderVintageViz();
}

function initVintageControls() {
  $("#vv-table-toggle").addEventListener("click", () => {
    const box = $("#vintage-heat");
    box.innerHTML = WRCharts.vintageHeatTable(vintageChartsCache || [], { from: 1995, to: 2024, highlight: vvState.focus });
    const open = box.classList.toggle("hidden") === false;
    $("#vv-table-toggle").textContent = open ? "표 닫기 ‹" : "표 전체보기 ›";
    if (open) box.scrollIntoView({ behavior: "smooth", block: "start" });
  });
}

/* ---------- Modal charts ---------- */
function renderModalCharts(d) {
  // price history: one series per store listing of this wine
  const hist = (d.wine_price_history || []).map((s) => ({
    name: s.store_name,
    points: s.points.map((p) => ({ date: p.date, value: p.landed_krw })),
  }));
  const box = $("#modal-price-chart");
  if (box) WRCharts.lineChart(box, hist, { valueLabel: "실구매가" });

  const vc = d.vintage_compare || {};
  const onSale = {};
  (vc.vintages || []).forEach((v) => {
    if (v.vintage && v.in_stock) onSale[v.vintage] = `${fmtShortKrw(v.landed_krw)} · ${v.store_name}`;
  });
  const vbox = $("#modal-vintage-chart");
  if (vbox) WRCharts.vintageBars(vbox, vc.chart, { current: d.vintage, onSale });
}

function renderPagination() {
  const totalPages = Math.max(1, Math.ceil(state.total / state.limit));
  const curPage = Math.floor(state.offset / state.limit) + 1;
  const wrap = $("#pagination");
  if (totalPages <= 1) {
    wrap.innerHTML = "";
    return;
  }
  wrap.innerHTML = `
    <button class="btn btn-outline" id="pg-prev" ${curPage <= 1 ? "disabled" : ""}>← 이전</button>
    <span class="muted small">${curPage} / ${totalPages} 페이지</span>
    <button class="btn btn-outline" id="pg-next" ${curPage >= totalPages ? "disabled" : ""}>다음 →</button>
  `;
  $("#pg-prev")?.addEventListener("click", () => {
    state.offset = Math.max(0, state.offset - state.limit);
    loadRecommendations();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  $("#pg-next")?.addEventListener("click", () => {
    state.offset += state.limit;
    loadRecommendations();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
}

async function toggleWishlist(offerId, btnEl) {
  const isOn = btnEl.classList.contains("wish-on");
  if (isOn) {
    await api(`/api/wishlist/${offerId}`, { method: "DELETE" });
    btnEl.classList.remove("wish-on");
    btnEl.textContent = btnEl.classList.contains("wish-btn") ? "♡" : "☆";
    showToast("관심와인에서 해제했습니다.");
  } else {
    await api(`/api/wishlist/${offerId}`, { method: "POST", body: JSON.stringify({}) });
    btnEl.classList.add("wish-on");
    btnEl.textContent = btnEl.classList.contains("wish-btn") ? "♥" : "★";
    showToast("관심와인에 저장했습니다. (가격 인하·목표가 알림 대상)");
  }
}

/* ---------- Rich Wine Detail Modal ---------- */
function renderStyleDots(label, val) {
  const n = Number(val || 0);
  const dots = [1, 2, 3, 4, 5]
    .map((i) => `<span class="style-dot ${i <= n ? "on" : ""}"></span>`)
    .join("");
  return `
    <div class="style-bar-row">
      <span>${label}</span>
      <div class="style-dots" title="${n}/5">${dots}</div>
    </div>
  `;
}

async function openWineModal(offerId) {
  const modal = $("#wine-modal");
  const body = $("#modal-body");
  modal.classList.remove("hidden");
  body.innerHTML = `<div class="empty-state">상세 정보 불러오는 중…</div>`;

  const d = await api(`/api/offers/${offerId}`);
  const sb = d.score_breakdown || {};
  const domRef = d.domestic_street_krw;
  const domLinks = d.domestic_links || {};

  body.innerHTML = `
    <div class="modal-hero">
      <div class="modal-bottle">
        ${d.image_url ? `<img src="${esc(d.image_url)}" alt="${esc(d.canonical_name)}" />` : `<span style="font-size:42px">🍷</span>`}
      </div>
      <div style="flex:1;min-width:0">
        <div class="signal-strip" style="margin-bottom:6px">
          <span class="store-tag ${d.is_instant_buy ? "instant" : ""}">${esc(d.store_name)} · ${esc(d.origin_label)}</span>
          <span class="score-pill">${esc(d.buy_grade)}등급 · ${Number(d.buy_score).toFixed(1)}점</span>
          ${renderVintageBadge(d)}
          ${d.vivino_rating ? `<span class="sig-badge sig-vivino">비비노 ★${Number(d.vivino_rating).toFixed(1)} (${(d.vivino_ratings_count || 0).toLocaleString()}명)</span>` : ""}
        </div>
        <h2 style="margin:0 0 4px;font-size:20px">${esc(d.korean_name || d.canonical_name)}</h2>
        ${d.english_name ? `<div class="muted small" style="margin-bottom:10px">${esc(d.english_name)}</div>` : ""}

        <div class="price-compare-box">
          <div class="pc-col">
            <span class="pc-label">직구 실구매가 (배송·세금포함)</span>
            <span class="pc-val main-krw">${fmtKrw(d.landed_krw)}</span>
            <span class="pc-sub">${esc(d.currency)} ${Number(d.list_price_fx).toLocaleString()} · 세금 ${fmtKrw(d.tax_krw)} · 배송 ${fmtKrw(d.shipping_krw)}</span>
          </div>
          <div class="pc-col">
            <span class="pc-label">${esc(d.domestic_price_source || "도토리·어쏨 국내 실구매가")}</span>
            <span class="pc-val">${d.domestic_street_krw ? fmtKrw(d.domestic_street_krw) : "미등록"}</span>
            <span class="pc-sub ${d.savings_vs_domestic_krw > 0 ? "pc-save" : ""}">
              ${
                d.savings_vs_domestic_krw > 0
                  ? `국내 평균 대비 ${fmtKrw(d.savings_vs_domestic_krw)} 절약`
                  : d.domestic_ref_min_krw
                  ? (d.domestic_ref_max_krw && d.domestic_ref_max_krw !== d.domestic_ref_min_krw
                    ? `국내 ${fmtKrw(d.domestic_ref_min_krw)} ~ ${fmtKrw(d.domestic_ref_max_krw)}`
                    : `국내 판매가 ${fmtKrw(d.domestic_ref_min_krw)}`)
                  : "아래에서 국내가 검색·제보"
              }
            </span>
          </div>
          <div class="pc-col">
            <span class="pc-label">${esc(d.vivino_price_basis || "비비노 전빈티지 중앙값")}</span>
            <span class="pc-val">${d.benchmark_krw ? fmtKrw(d.benchmark_krw) : "미매칭"}</span>
            <span class="pc-sub">${d.vivino_price_usd ? `$${d.vivino_price_usd} · ` : ""}${d.ws_ratio ? d.ws_ratio.toFixed(2) + "배" : ""}${d.price_confidence ? ` · 신뢰도 ${CONF_LABEL[d.price_confidence] || d.price_confidence}` : ""}</span>
          </div>
        </div>

        <div class="ext-links-row">
          <a class="btn btn-primary" href="${esc(d.url)}" target="_blank" rel="noopener">직구 사이트 이동 ↗</a>
          <button class="btn btn-outline" id="btn-modal-enrich">🔄 비비노·도토리 실시간 조회</button>
          <a class="btn btn-subtle" href="${esc(d.vivino_search_url)}" target="_blank" rel="noopener">비비노 ↗</a>
          <a class="btn btn-subtle" href="${esc(d.winesearcher_url)}" target="_blank" rel="noopener">와인서처(해외) ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.dotori_url || "#")}" target="_blank" rel="noopener">도토리와인 ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.asommguide_url || "https://asommguide.shop/")}" target="_blank" rel="noopener">어쏨가이드 ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.dailyshot_url || "https://dailyshot.co/")}" target="_blank" rel="noopener">데일리샷 ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.vinobot_url || "https://vino-bot.com/")}" target="_blank" rel="noopener">비노봇 ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.naver_url || "https://search.naver.com/")}" target="_blank" rel="noopener">네이버 ↗</a>
        </div>
      </div>
    </div>

    <!-- 4-Pillar Score Breakdown -->
    <div class="modal-section">
      <h4>투명 추천점수 분석 (100점 만점)</h4>
      <div class="score-bars-4">
        <div class="sb-box"><span>가격 매력도 (50)</span><strong>${sb.price_score ?? "-"}</strong></div>
        <div class="sb-box"><span>비비노 평가 (25)</span><strong>${sb.vivino_score ?? "-"}</strong></div>
        <div class="sb-box"><span>빈티지 차트 (15)</span><strong>${sb.vintage_chart_score ?? "-"}</strong></div>
        <div class="sb-box"><span>세일·평론가·최저 (10)</span><strong>${sb.critic_deal_score ?? "-"}</strong></div>
      </div>
      <p class="small muted" style="margin:8px 0 0">${esc(d.recommendation_reason || "")}</p>
      ${d.price_verified ? "" : d.price_basis === "peer" ? `<p class="small provisional-note">직구몰 비교 점수: 해외 평균가가 아직 없어 같은 와인을 파는 ${esc(d.peer_store || "다른 직구몰")}의 ${d.peer_vintage ? `${d.peer_vintage} 빈티지 ` : ""}최저가(${fmtKrw(d.peer_min_krw)})와 비교해 가격 점수를 매겼습니다 (최대 36점${d.peer_vintage ? ", 다른 빈티지라 60%만 반영" : ""}). 해외가가 확인되면 그 기준으로 바뀝니다.</p>` : `<p class="small provisional-note">잠정 점수: 아직 해외 평균가가 없어 가격 점수를 중립(국내가가 있으면 그 기준으로 일부만)으로 매겼습니다. 위의 "비비노·도토리 실시간 조회"를 누르거나 잠시 뒤 자동 조회가 끝나면 확정됩니다.</p>`}
    </div>

    <!-- Price history -->
    <div class="modal-section">
      <h4>실구매가 추이 (직구몰별, 배송·세금 포함)</h4>
      <div id="modal-price-chart" class="chart-box"></div>
      ${
        (d.wine_price_history || []).some((s) => s.points.length)
          ? `<details class="chart-table"><summary>표로 보기</summary>
              <table class="simple-table"><thead><tr><th>날짜</th><th>직구몰</th><th>현지가</th><th>실구매가</th></tr></thead><tbody>
              ${(d.wine_price_history || [])
                .flatMap((s) => s.points.map((p) => ({ ...p, store: s.store_name, cur: s.currency })))
                .sort((a, b) => (a.date < b.date ? 1 : -1))
                .slice(0, 60)
                .map((p) => `<tr><td>${esc(p.date)}</td><td>${esc(p.store)}</td><td>${esc(p.cur)} ${Number(p.list_price_fx).toLocaleString()}</td><td>${fmtKrw(p.landed_krw)}</td></tr>`)
                .join("")}
              </tbody></table></details>`
          : ""
      }
    </div>

    <!-- Vintage comparison -->
    <div class="modal-section">
      <h4>빈티지 비교 ${d.vintage_compare?.chart ? `· ${esc(d.vintage_compare.chart.label)}` : ""}</h4>
      <p class="small muted" style="margin:0 0 6px">막대는 산지 빈티지 점수(진할수록 좋은 해), 테두리 막대가 이 와인의 빈티지, 아래 점(●)은 지금 판매 중인 다른 빈티지입니다.</p>
      <div id="modal-vintage-chart" class="chart-box"></div>
      ${
        (d.vintage_compare?.vintages || []).length > 1
          ? `<table class="simple-table vintage-table"><thead><tr><th>빈티지</th><th>차트</th><th>비비노</th><th>최저 실구매가</th><th>직구몰</th><th></th></tr></thead><tbody>
              ${d.vintage_compare.vintages
                .map(
                  (v) => `<tr class="${v.vintage === d.vintage ? "is-current" : ""}">
                    <td><strong>${v.is_nv ? "NV" : v.vintage || "-"}</strong>${v.vintage === d.vintage ? " (이 와인)" : ""}</td>
                    <td>${v.vintage_score ? `${v.vintage_score}점 ${esc(v.vintage_grade || "")}` : "-"}</td>
                    <td>${v.vivino_rating ? `★ ${Number(v.vivino_rating).toFixed(1)}` : "-"}</td>
                    <td><strong>${fmtKrw(v.landed_krw)}</strong>${v.in_stock ? "" : " <span class=\"muted\">(품절)</span>"}</td>
                    <td>${esc(v.store_name)}${v.offers_count > 1 ? ` 외 ${v.offers_count - 1}곳` : ""}</td>
                    <td>${v.offer_id !== d.id ? `<button class="btn-link" data-open-offer="${v.offer_id}">보기</button>` : ""}</td>
                  </tr>`
                )
                .join("")}
            </tbody></table>`
          : `<p class="small muted">추적 중인 직구몰에 다른 빈티지는 없습니다.</p>`
      }
    </div>

    <!-- Rich Wine Profile (Asommguide / Dotori Style) -->
    <div class="modal-section">
      <h4>와인 상세 프로필 · 빈티지 차트 · 테이스팅 노트</h4>
      <div class="meta-kv-grid" style="margin-bottom:12px">
        <div class="meta-kv"><span>생산자 (Producer)</span><strong>${esc(d.producer || "정보 없음")}</strong></div>
        <div class="meta-kv"><span>국가 › 지역 › 세부 산지</span><strong>${esc(d.geo_path_label || "산지 미확인")}</strong></div>
        <div class="meta-kv"><span>주요 품종 (Grapes)</span><strong>${esc(d.grapes || "정보 없음")}</strong></div>
        <div class="meta-kv"><span>빈티지 차트 · 음용적기</span><strong>${d.vintage_score ? `${d.vintage} (${d.vintage_score}점 ${d.vintage_grade}) · ${d.drink_window || ""}` : esc(d.vintage_note || "정보 없음")}</strong></div>
      </div>

      <div class="style-bars-grid" style="margin-bottom:12px">
        ${renderStyleDots("당도 (Sweetness)", d.style_sweetness)}
        ${renderStyleDots("산도 (Acidity)", d.style_acidity)}
        ${renderStyleDots("바디 (Body)", d.style_body)}
        ${renderStyleDots("타닌 (Tannin)", d.style_tannin)}
      </div>

      ${(d.aroma_tags || []).length ? `<div class="mini-aromas" style="margin-bottom:8px">${d.aroma_tags.map((a) => `<span class="aroma-chip">🌿 ${esc(a)}</span>`).join("")}</div>` : ""}
      ${d.tasting_notes ? `<p class="small" style="margin:4px 0"><strong>테이스팅 노트:</strong> ${esc(d.tasting_notes)}</p>` : ""}
      ${d.food_pairing ? `<p class="small muted" style="margin:4px 0"><strong>추천 음식:</strong> ${esc(d.food_pairing)}</p>` : ""}
    </div>

    <!-- Domestic Price Sightings (Dotori / Asommguide Style) -->
    <div class="modal-section">
      <h4>🇰🇷 국내 판매가 비교 · 직접 입력</h4>
      ${renderDomesticMarket(d)}
      <p class="small muted" style="margin:0 0 8px">국내가는 비교용입니다. 직접 입력한 값이 있으면 그 값(최근 10건 중앙값)을, 없으면 도토리와인·비노봇·데일리샷 가격의 중앙값을 씁니다. 와인21 가격은 쓰지 않습니다.
        <a href="${esc(domLinks.asommguide_url || "https://asommguide.shop/")}" target="_blank" rel="noopener">어쏨가이드에서 이 와인 검색 ↗</a></p>
      <form id="domestic-report-form" class="form-row" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
        <select id="dom-channel" style="flex:1 1 150px">
          <option value="어쏨가이드">어쏨가이드</option>
          <option value="코스트코">코스트코</option>
          <option value="와인앤모어">와인앤모어</option>
          <option value="바틀벙커/이마트">바틀벙커·이마트</option>
          <option value="동네 와인샵">동네 와인샵</option>
          <option value="편의점(GS25/CU)">편의점 (GS25/CU)</option>
        </select>
        <input type="number" id="dom-price" placeholder="국내 구입가 (원, 예: 185000)" style="flex:1 1 180px;padding:8px;border:1px solid var(--border-strong);border-radius:8px" required />
        <input type="text" id="dom-note" placeholder="메모 (선택, 예: 행사할인가)" style="flex:1 1 160px;padding:8px;border:1px solid var(--border-strong);border-radius:8px" />
        <button type="submit" class="btn btn-primary">국내가 등록</button>
      </form>
      ${
        (d.domestic_reports || []).length
          ? `<table class="simple-table"><thead><tr><th>구매처</th><th>실구매가</th><th>일자</th><th>메모</th></tr></thead><tbody>` +
            d.domestic_reports
              .map((r) => `<tr><td>${esc(r.channel_name)}</td><td><strong>${fmtKrw(r.price_krw)}</strong></td><td>${esc(r.purchased_at || "")}</td><td>${esc(r.note || "")}</td></tr>`)
              .join("") +
            `</tbody></table>`
          : `<div class="muted small">등록된 국내 마트/샵 실구매 제보가 없습니다. 어쏨가이드나 도토리와인에서 확인한 가격을 입력하면 직구 절약액이 즉시 계산됩니다.</div>`
      }
    </div>

    ${
      (d.other_stores || []).length
        ? `<div class="modal-section">
            <h4>다른 직구몰 가격 비교</h4>
            <table class="simple-table">
              <thead><tr><th>직구몰</th><th>실구매가</th><th>등급</th><th>재고</th><th></th></tr></thead>
              <tbody>
                ${d.other_stores
                  .map(
                    (p) => `<tr>
                      <td>${esc(p.store_name)}</td>
                      <td><strong>${fmtKrw(p.landed_krw)}</strong></td>
                      <td>${esc(p.buy_grade)} (${Number(p.buy_score).toFixed(1)})</td>
                      <td>${p.in_stock ? "재고있음" : "품절"}</td>
                      <td><a href="${esc(p.url)}" target="_blank" rel="noopener">보기 ↗</a></td>
                    </tr>`
                  )
                  .join("")}
              </tbody>
            </table>
          </div>`
        : ""
    }
  `;

  renderModalCharts(d);
  $$("[data-open-offer]").forEach((b) => b.addEventListener("click", () => openWineModal(Number(b.dataset.openOffer))));

  $("#btn-modal-enrich")?.addEventListener("click", async () => {
    const btn = $("#btn-modal-enrich");
    btn.disabled = true;
    btn.textContent = "조회 중…";
    try {
      await api(`/api/wines/${d.wine_id}/enrich`, { method: "POST" });
      showToast("비비노 해외가 · 도토리 국내가 · 테이스팅 노트를 업데이트했습니다!");
      await openWineModal(offerId);
      loadRecommendations();
      loadSummary();
    } catch (err) {
      showToast(`조회 실패: ${err.message}`);
      btn.disabled = false;
      btn.textContent = "🔄 비비노·도토리 실시간 조회";
    }
  });

  $("#domestic-report-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const price = Number($("#dom-price").value);
    if (!price || price < 5000) return;
    await api(`/api/wines/${d.wine_id}/domestic-price`, {
      method: "POST",
      body: JSON.stringify({
        channel_name: $("#dom-channel").value,
        price_krw: price,
        note: $("#dom-note").value || null,
      }),
    });
    showToast("국내 구입가가 반영되어 직구 절약액과 추천점수가 재계산되었습니다!");
    await openWineModal(offerId);
    loadRecommendations();
    loadSummary();
  });
}

/* ---------- Alerts Tab ---------- */
async function loadAlerts() {
  const qs = state.alertType ? `?alert_type=${encodeURIComponent(state.alertType)}` : "";
  const data = await api(`/api/alerts${qs}`);

  const badge = $("#nav-alert-badge");
  if (data.unread_count > 0) {
    badge.textContent = data.unread_count > 99 ? "99+" : String(data.unread_count);
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  const list = $("#alerts-list");
  if (!data.items.length) {
    list.innerHTML = `<div class="empty-state">조건에 해당하는 알림이 없습니다. 상단 '⚡ 공구 빠른스캔' 또는 매일 자동 수집 시 신규 공구 오픈과 가격 인하 알림이 기록됩니다.</div>`;
    return;
  }

  list.innerHTML = data.items
    .map(
      (a) => `
      <div class="alert-item ${a.is_read ? "" : "unread"} type-${esc(a.alert_type)}">
        <div>
          <div class="alert-title">${esc(a.title)}</div>
          <div class="alert-msg">${esc(a.message)}</div>
          <div class="alert-time">${new Date(a.created_at).toLocaleString("ko-KR")}</div>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0">
          ${a.offer_id ? `<button class="btn btn-outline" data-alert-offer="${a.offer_id}" data-alert-id="${a.id}">상세보기</button>` : ""}
          ${a.offer_url ? `<a class="btn btn-primary" href="${esc(a.offer_url)}" target="_blank" rel="noopener">바로가기 ↗</a>` : ""}
        </div>
      </div>`
    )
    .join("");

  list.querySelectorAll("[data-alert-offer]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/alerts/${btn.dataset.alertId}/read`, { method: "POST" });
      openWineModal(Number(btn.dataset.alertOffer));
      loadAlerts();
    });
  });
}

async function loadAlertSettings() {
  const s = await api("/api/alerts/settings");
  $("#as-enabled").checked = !!s.enabled;
  $("#as-instant").checked = !!s.notify_instant_drop;
  $("#as-drop").checked = !!s.notify_price_drop;
  $("#as-restock").checked = !!s.notify_restock;
  $("#as-target").checked = !!s.notify_target_hit;
  $("#as-min-pct").value = s.min_drop_pct ?? 3.0;
  $("#as-min-krw").value = s.min_drop_krw ?? 10000;
  $("#as-tg-token").value = s.telegram_bot_token || "";
  $("#as-tg-chat").value = s.telegram_chat_id || "";
  $("#as-discord").value = s.discord_webhook_url || "";
}

/* ---------- Stores & Runs ---------- */
function renderStoresGrid(stores) {
  $("#stores-grid").innerHTML = stores
    .map(
      (s) => `
      <div class="store-card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
          <strong>${esc(s.name)}</strong>
          <span class="store-tag ${s.is_instant_store ? "instant" : ""}">${s.is_instant_store ? "⚡ 공구/즉시" : esc(s.origin_label)}</span>
        </div>
        <div class="small muted">${esc(s.currency)} · ${s.pricing_mode === "ddp" ? "DDP 포함" : "세금별도"} · ${esc(s.platform)}</div>
        <div style="margin:8px 0;font-size:13px">
          재고 <strong>${s.in_stock_offers}</strong> / 전체 ${s.total_offers}병
          ${s.avg_score ? ` · 평균 ${s.avg_score}점` : ""}
        </div>
        <a class="btn-link" href="${esc(s.base_url)}" target="_blank" rel="noopener">${esc(s.base_url)} ↗</a>
      </div>`
    )
    .join("");
}

async function loadRuns() {
  const runs = await api("/api/runs");
  const wrap = $("#runs-table-wrap");
  if (!runs.length) {
    wrap.innerHTML = `<div class="muted small">수집 이력이 없습니다.</div>`;
    return;
  }
  wrap.innerHTML = `
    <table class="simple-table">
      <thead><tr><th>ID</th><th>유형</th><th>상태</th><th>수집 상품</th><th>시세 매칭</th><th>시작 시각</th></tr></thead>
      <tbody>
        ${runs
          .map(
            (r) => `<tr>
              <td>#${r.id}</td>
              <td>${esc(r.trigger_type)}</td>
              <td>${esc(r.status)}</td>
              <td>${r.items_collected}</td>
              <td>${r.items_enriched}</td>
              <td>${new Date(r.started_at).toLocaleString("ko-KR")}</td>
            </tr>`
          )
          .join("")}
      </tbody>
    </table>
  `;
}

/* ---------- Event Wiring ---------- */
function initEvents() {
  let searchTimer;
  $("#filter-q").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.offset = 0;
      loadRecommendations();
    }, 260);
  });

  $("#filter-country").addEventListener("change", () => {
    $("#filter-region").value = "";
    $("#filter-subregion").value = "";
    populateRegionOptions();
  });
  $("#filter-region").addEventListener("change", () => {
    $("#filter-subregion").value = "";
    populateSubRegionOptions();
  });

  [
    "#filter-store",
    "#filter-country",
    "#filter-region",
    "#filter-subregion",
    "#filter-type",
    "#filter-sort",
    "#filter-grade",
    "#filter-max-price",
    "#filter-instant",
    "#filter-vintage94",
    "#filter-domestic",
    "#filter-benchmarked",
    "#filter-wishlist",
  ].forEach((sel) => {
    $(sel).addEventListener("change", () => {
      state.offset = 0;
      loadRecommendations();
    });
  });

  $("#filter-instock").addEventListener("change", async () => {
    state.offset = 0;
    await loadRegions();
    await loadRecommendations();
  });

  $("#btn-reset-filters").addEventListener("click", async () => {
    $("#filter-q").value = "";
    $("#filter-store").value = "";
    $("#filter-country").value = "";
    $("#filter-region").value = "";
    $("#filter-subregion").value = "";
    $("#filter-type").value = "";
    $("#filter-grade").value = "";
    $("#filter-max-price").value = "";
    $("#filter-sort").value = "buy_score";
    $("#filter-instock").checked = true;
    $("#filter-instant").checked = false;
    $("#filter-vintage94").checked = false;
    $("#filter-domestic").checked = false;
    $("#filter-benchmarked").checked = false;
    $("#filter-wishlist").checked = false;
    state.offset = 0;
    await loadRegions();
    await loadRecommendations();
  });

  $("#modal-close").addEventListener("click", () => $("#wine-modal").classList.add("hidden"));
  $("#wine-modal").addEventListener("click", (e) => {
    if (e.target === $("#wine-modal")) $("#wine-modal").classList.add("hidden");
  });

  $("#btn-collect-now").addEventListener("click", async () => {
    // max_items_per_store: 0 = 스토어당 제한 없이 전체 수집
    const res = await api("/api/collect", { method: "POST", body: JSON.stringify({ max_items_per_store: 0 }) });
    showToast(res.message || "백그라운드 전체 수집을 시작했습니다.");
  });

  $("#btn-overseas-sync").addEventListener("click", syncOverseasNow);

  const runInstantWatch = async () => {
    const res = await api("/api/watch/instant", { method: "POST" });
    showToast(res.message || "공구 사이트 빠른 스캔을 시작했습니다.");
  };
  $("#btn-instant-watch").addEventListener("click", runInstantWatch);
  $("#btn-alerts-scan").addEventListener("click", runInstantWatch);

  $("#btn-alerts-read-all").addEventListener("click", async () => {
    await api("/api/alerts/read-all", { method: "POST" });
    loadAlerts();
    loadSummary();
    showToast("모든 알림을 읽음 처리했습니다.");
  });

  $$(".alert-filter-pills .pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".alert-filter-pills .pill-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.alertType = btn.dataset.alertType || "";
      loadAlerts();
    });
  });

  $("#alert-settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    await api("/api/alerts/settings", {
      method: "PUT",
      body: JSON.stringify({
        enabled: $("#as-enabled").checked,
        notify_instant_drop: $("#as-instant").checked,
        notify_price_drop: $("#as-drop").checked,
        notify_restock: $("#as-restock").checked,
        notify_target_hit: $("#as-target").checked,
        min_drop_pct: Number($("#as-min-pct").value),
        min_drop_krw: Number($("#as-min-krw").value),
        telegram_bot_token: $("#as-tg-token").value.trim(),
        telegram_chat_id: $("#as-tg-chat").value.trim(),
        discord_webhook_url: $("#as-discord").value.trim(),
      }),
    });
    $("#alert-settings-status").textContent = "✓ 알림 설정이 저장되었습니다.";
    showToast("알림 설정을 저장했습니다.");
  });

  $("#btn-test-alert").addEventListener("click", async () => {
    const res = await api("/api/alerts/test", { method: "POST" });
    const r = res.result || {};
    showToast(`테스트 결과 — 텔레그램: ${r.telegram}, 디스코드: ${r.discord}`);
  });

  $("#tax-calc-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const res = await api("/api/tax/calculate", {
      method: "POST",
      body: JSON.stringify({
        price_fx: Number($("#calc-price").value),
        currency: $("#calc-currency").value,
        bottles: Number($("#calc-bottles").value),
        volume_ml_per_bottle: Number($("#calc-vol").value),
        intl_shipping_fx: Number($("#calc-ship").value),
        pricing_mode: $("#calc-mode").value,
        fta_eligible: $("#calc-fta").checked,
        winesearcher_usd: $("#calc-ws").value ? Number($("#calc-ws").value) : null,
      }),
    });
    $("#calc-result-body").innerHTML = `
      <div style="font-size:26px;font-weight:800;color:var(--burgundy);margin-bottom:4px">${fmtKrw(res.total_landed_krw)}</div>
      <div class="muted small" style="margin-bottom:12px">병당 실구매가 ${fmtKrw(res.per_bottle_landed_krw)} · 실효 세율 ${res.effective_tax_rate_pct}%</div>
      <table class="simple-table">
        <tr><th>상품 원화</th><td>${fmtKrw(res.product_krw)}</td></tr>
        <tr><th>국제+국내 배송비</th><td>${fmtKrw(res.intl_shipping_krw + res.domestic_shipping_krw)}</td></tr>
        <tr><th>관세</th><td>${fmtKrw(res.customs_duty_krw)} ${res.is_small_duty_exempt ? "(소액면세 0%)" : res.fta_applied ? "(FTA 0%)" : ""}</td></tr>
        <tr><th>주세 (30%)</th><td>${fmtKrw(res.liquor_tax_krw)}</td></tr>
        <tr><th>교육세 (주세의 10%)</th><td>${fmtKrw(res.education_tax_krw)}</td></tr>
        <tr><th>부가가치세 (10%)</th><td>${fmtKrw(res.vat_krw)}</td></tr>
        <tr><th>해외결제 카드수수료</th><td>${fmtKrw(res.card_fee_krw)}</td></tr>
      </table>
      <p class="small muted" style="margin-top:10px">${esc(res.explanation)}</p>
      ${
        res.evaluation
          ? `<div class="modal-section" style="margin-top:10px"><strong>추천 판정: ${res.evaluation.buy_grade}등급 (${res.evaluation.buy_score}점)</strong><div class="small muted">${esc(res.evaluation.reason)}</div></div>`
          : ""
      }
    `;
  });
}

/* ---------- 국내와인구매: 이달의 할인 (도토리와인 마트·편의점 행사) ---------- */
const salesState = { month: "", mart: "", sort: "score", maxPrice: "", q: "", data: null, loaded: false };

function fmtDate(s) {
  if (!s) return "";
  const [, m, d] = s.split("-");
  return `${Number(m)}/${Number(d)}`;
}

function daysLeft(to) {
  if (!to) return null;
  const end = new Date(`${to}T23:59:59+09:00`);
  return Math.ceil((end - Date.now()) / 86400000);
}

function salesFlags(it) {
  const f = [];
  if (it.discount_pct >= 5) f.push(`<span class="flag flag-sale">-${Math.round(it.discount_pct)}%</span>`);
  if (it.market_min_krw && it.sale_price_krw <= it.market_min_krw) f.push(`<span class="flag flag-low">🏆 최저가</span>`);
  const left = daysLeft(it.to_date);
  if (left !== null && left >= 0 && left <= 3) f.push(`<span class="flag flag-soldout">D-${left}</span>`);
  return f.join("");
}

function salesBottle() {
  return `<div class="card-bottle"><svg class="bottle-outline" viewBox="0 0 40 120" aria-hidden="true"><path d="M16 4h8v26c0 6 8 10 8 22v60c0 2-2 4-4 4H12c-2 0-4-2-4-4V52c0-12 8-16 8-22z" fill="none" stroke="currentColor" stroke-width="1.2" stroke-dasharray="2 2"/></svg></div>`;
}

function renderSalesStripCard(it) {
  return `<a class="strip-card sales-strip-card" href="${esc(it.dotori_url)}" target="_blank" rel="noopener">
    <div class="strip-flags">${salesFlags(it)}</div>
    <div class="sales-strip-grade grade-${esc(it.deal_grade)}">${esc(it.deal_grade)}</div>
    <div class="card-store">${esc(it.mart_name)}</div>
    <div class="strip-title">${esc(it.wine_name)}</div>
    <div class="chip-row">${it.country ? `<span class="chip chip-vintage">${esc(it.country)}</span>` : ""}${it.vivino_rating ? `<span class="chip chip-viv">★ ${Number(it.vivino_rating).toFixed(1)}</span>` : ""}</div>
    <div class="strip-price">${it.normal_price_krw && it.normal_price_krw > it.sale_price_krw ? `<s>${fmtKrw(it.normal_price_krw)}</s>` : ""}<strong>${fmtKrw(it.sale_price_krw)}</strong></div>
  </a>`;
}

function renderSalesCard(it) {
  const range =
    it.market_min_krw && it.market_max_krw
      ? `${fmtShortKrw(it.market_min_krw)} ~ ${fmtShortKrw(it.market_max_krw)}`
      : "";
  const vsMkt =
    it.vs_market_pct != null
      ? `<span class="cmp ${it.vs_market_pct > 0 ? "cmp-good" : ""}">평소 구매가(${fmtShortKrw(it.market_avg_krw)}) 대비 <b>${it.vs_market_pct > 0 ? "▼" : "▲"} ${Math.abs(it.vs_market_pct).toFixed(0)}%</b></span>`
      : `<span class="cmp cmp-wait">평소 구매가 정보 없음</span>`;
  const direct = it.direct_import_krw
    ? `<button class="sales-direct ${it.direct_import_krw < it.sale_price_krw ? "cheaper" : ""}" data-open="${it.direct_import_offer_id}">✈️ 직구 최저 ${fmtKrw(it.direct_import_krw)} ›</button>`
    : "";
  const period = it.from_date || it.to_date ? `${fmtDate(it.from_date)} ~ ${fmtDate(it.to_date)}` : "기간 미상";
  return `
    <article class="wine-card v4 sales-card ${it.is_active ? "" : "sold-out"}">
      <div class="card-media">
        ${salesBottle()}
        <div class="card-flags">${salesFlags(it)}</div>
        <span class="card-grade grade-${esc(it.deal_grade)}" title="국내 구매 추천 등급">${esc(it.deal_grade)}</span>
      </div>
      <div class="card-body">
        <div class="card-store">${esc(it.mart_name)} <span>· 행사 ${esc(period)}</span></div>
        <h3 class="card-title">${esc(it.wine_name)}</h3>
        ${it.wine_name_eng ? `<div class="card-sub">${esc(it.wine_name_eng)}</div>` : ""}
        <div class="chip-row">
          ${it.country ? `<span class="chip chip-vintage">${esc(it.country)}</span>` : ""}
          ${it.grape ? `<span class="chip">${esc(it.grape)}</span>` : ""}
          ${it.vivino_rating ? `<span class="chip chip-viv">★ ${Number(it.vivino_rating).toFixed(1)}</span>` : ""}
        </div>
        <div class="card-geo">${esc([it.region, it.winery].filter(Boolean).join(" · ") || "산지 미확인")}</div>
        <div class="card-price-row">
          <strong class="card-price">${fmtKrw(it.sale_price_krw)}</strong>
          <span class="card-score" title="국내 구매 추천 점수 (100점)">${Number(it.deal_score).toFixed(1)}점</span>
        </div>
        <div class="card-price-sub">${it.normal_price_krw ? `정상가 <s>${fmtKrw(it.normal_price_krw)}</s>` : ""}${range ? ` · 실구매 ${range}` : ""}</div>
        <div class="card-cmp">${vsMkt}</div>
        ${it.reasons?.length ? `<div class="sales-reasons">${it.reasons.map((r) => `<span>${esc(r)}</span>`).join("")}</div>` : ""}
        ${direct}
      </div>
      <div class="card-buttons single">
        <a class="btn-solid" href="${esc(it.dotori_url)}" target="_blank" rel="noopener">도토리와인에서 보기</a>
      </div>
    </article>`;
}

function salesFiltered() {
  const items = salesState.data?.items || [];
  const q = salesState.q.trim().toLowerCase();
  if (!q) return items;
  return items.filter((it) =>
    [it.wine_name, it.wine_name_eng, it.winery, it.grape, it.country, it.region, it.mart_name]
      .filter(Boolean)
      .some((v) => v.toLowerCase().includes(q))
  );
}

function renderSales() {
  const data = salesState.data;
  if (!data) return;
  const items = salesFiltered();
  $("#sales-count").innerHTML = items.length
    ? `<b>${items.length.toLocaleString()}개</b> 할인 와인 · 마트 ${data.marts.length}곳`
    : "";
  $("#sales-grid").innerHTML = items.length
    ? items.map(renderSalesCard).join("")
    : `<div class="empty-state">${data.total ? "검색 조건에 맞는 와인이 없습니다." : "진행 중인 할인 행사를 아직 불러오지 못했습니다. 오른쪽 위 새로고침을 눌러 보세요."}</div>`;
  $$("#sales-grid [data-open]").forEach((b) =>
    b.addEventListener("click", () => openWineModal(Number(b.dataset.open)))
  );

  const top = [...(data.items || [])].filter((x) => x.is_active).sort((a, b) => b.deal_score - a.deal_score).slice(0, 12);
  $("#sales-top-row").innerHTML = top.length ? top.map(renderSalesStripCard).join("") : `<p class="muted">추천할 행사가 아직 없습니다.</p>`;
  const monthLbl = salesState.month ? `${Number(salesState.month.slice(5))}월` : "이달의";
  $("#sales-top-title").textContent = `${monthLbl} 국내 구매 추천`;

  $("#sales-marts").innerHTML = [
    `<button class="pill-btn ${salesState.mart ? "" : "active"}" data-mart="">전체 (${data.total})</button>`,
    ...data.marts.map(
      (m) => `<button class="pill-btn ${salesState.mart === m.name ? "active" : ""}" data-mart="${esc(m.name)}">${esc(m.name)} (${m.count})</button>`
    ),
  ].join("");
  $$("#sales-marts [data-mart]").forEach((b) =>
    b.addEventListener("click", () => {
      salesState.mart = b.dataset.mart;
      loadSales(true);
    })
  );

  const sel = $("#sales-month");
  const cur = sel.value;
  sel.innerHTML = `<option value="">진행 중인 행사</option>${(data.months || [])
    .map((m) => `<option value="${m}">${m.slice(0, 4)}년 ${Number(m.slice(5))}월 행사</option>`)
    .join("")}`;
  sel.value = cur;
  $("#sales-synced").textContent = data.synced_at
    ? `도토리와인 기준 · ${new Date(data.synced_at).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })} 갱신`
    : "";
}

async function loadSales(force = false) {
  if (salesState.loaded && !force) return renderSales();
  const qs = new URLSearchParams({ sort: salesState.sort });
  if (salesState.month) qs.set("month", salesState.month);
  if (salesState.mart) qs.set("mart", salesState.mart);
  if (salesState.maxPrice) qs.set("max_price", salesState.maxPrice);
  try {
    // A fresh install has no promotions yet: fetch them once on first open
    let data = await api(`/api/domestic/sales?${qs}`);
    if (!data.synced_at && !salesState.loaded) {
      $("#sales-count").textContent = "도토리와인에서 행사 목록을 가져오는 중…";
      await api("/api/domestic/sales/refresh", { method: "POST" });
      data = await api(`/api/domestic/sales?${qs}`);
    }
    salesState.data = data;
    salesState.loaded = true;
    renderSales();
  } catch (err) {
    $("#sales-count").textContent = `불러오기 실패: ${err.message}`;
  }
}

function initSalesControls() {
  $("#sales-month").addEventListener("change", (e) => {
    salesState.month = e.target.value;
    loadSales(true);
  });
  $("#sales-sort").addEventListener("change", (e) => {
    salesState.sort = e.target.value;
    loadSales(true);
  });
  $("#sales-max-price").addEventListener("change", (e) => {
    salesState.maxPrice = e.target.value;
    loadSales(true);
  });
  let t;
  $("#sales-q").addEventListener("input", (e) => {
    clearTimeout(t);
    t = setTimeout(() => {
      salesState.q = e.target.value;
      renderSales();
    }, 200);
  });
  $("#btn-sales-refresh").addEventListener("click", async () => {
    showToast("도토리와인에서 할인 행사를 다시 가져옵니다…");
    try {
      const r = await api("/api/domestic/sales/refresh", { method: "POST" });
      showToast(`할인 행사 ${r.stored}건을 갱신했습니다.`);
      loadSales(true);
    } catch (err) {
      showToast(`갱신 실패: ${err.message}`);
    }
  });
}

async function bootstrap() {
  initTabs();
  initEvents();
  initChangesControls();
  initDomesticSearch();
  initSalesControls();
  initVintageControls();
  const savedMode = localStorage.getItem(MODE_KEY);
  if (savedMode === "domestic") setMode("domestic");
  else setMode("direct", { openFirst: false });
  await Promise.all([loadSummary(), loadRegions()]);
  await loadRecommendations();
  loadDealStrip();
  loadBacklogNote();
}

bootstrap().catch((err) => {
  console.error(err);
  showToast(`초기화 오류: ${err.message}`);
});
