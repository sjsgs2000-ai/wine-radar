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

/* ---------- Navigation Tabs ---------- */
function initTabs() {
  $$(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      $$(".nav-tab").forEach((b) => b.classList.toggle("active", b === btn));
      $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${target}`));
      if (target === "alerts") {
        loadAlerts();
        loadAlertSettings();
      } else if (target === "stores") {
        loadRuns();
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
  $("#kpi-ratio-meta").textContent = k.avg_ws_ratio ? `평균 해외가 대비 ${k.avg_ws_ratio}배` : "비비노 마켓 보정 해외가 기준";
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

  renderStoresGrid(data.stores);
}

/* Country → Region → Sub-region cascading filter (canonical taxonomy from /api/regions) */
async function loadRegions() {
  const data = await api("/api/regions");
  state.regionsData = data;
  const cSel = $("#filter-country");
  const cur = cSel.value;
  cSel.innerHTML =
    `<option value="">전체 국가</option>` +
    data.countries
      .map((c) => `<option value="${esc(c.country)}">${esc(c.label)} (${c.cnt})</option>`)
      .join("") +
    (data.unknown_count ? `<option value="__unknown__">산지 미확인 (${data.unknown_count})</option>` : "");
  cSel.value = data.countries.some((c) => c.country === cur) || cur === "__unknown__" ? cur : "";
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

function renderWineCard(item) {
  const domRef = item.domestic_street_krw;
  const domSave = item.savings_vs_domestic_krw;
  const domMin = item.domestic_price_min_krw;
  const domCnt = item.domestic_price_count;
  const domHtml = domRef
    ? `<div class="pc-col">
         <span class="pc-label">${esc(item.domestic_price_source || "도토리 국내 실구매가")}</span>
         <span class="pc-val">${fmtShortKrw(domRef)}${domMin && domMin < domRef ? ` <small style="font-weight:500;color:var(--text-muted)">(최저 ${fmtShortKrw(domMin)})</small>` : ""}</span>
         <span class="pc-sub ${domSave > 0 ? "pc-save" : "pc-warn"}">
           ${domSave > 0 ? `▼ 국내대비 ${fmtShortKrw(domSave)} 절약` : domSave < 0 ? `▲ 국내가 ${fmtShortKrw(Math.abs(domSave))} 더 저렴` : "국내가 동일"}
         </span>
       </div>`
    : `<div class="pc-col">
         <span class="pc-label">국내가 비교</span>
         <span class="pc-val" style="color:var(--text-muted);font-size:12.5px">비교 데이터 없음</span>
         <span class="pc-sub">상세에서 어쏨·도토리 가격 입력</span>
       </div>`;

  const ovHtml = item.benchmark_krw
    ? `<div class="pc-col">
         <span class="pc-label">${esc(item.vivino_price_basis || "비비노 전빈티지 중앙값")}</span>
         <span class="pc-val">${fmtShortKrw(item.benchmark_krw)}</span>
         <span class="pc-sub ${item.ws_ratio <= 1.25 ? "pc-save" : ""}">
           ${item.vivino_price_usd ? `$${Math.round(item.vivino_price_usd)} · ` : ""}${item.ws_ratio ? item.ws_ratio.toFixed(2) + "배" : ""}
         </span>
       </div>`
    : `<div class="pc-col">
         <span class="pc-label">비비노 해외평균가</span>
         <span class="pc-val" style="color:var(--text-muted);font-size:12.5px">매칭 대기</span>
         <span class="pc-sub">상세에서 즉시조회</span>
       </div>`;

  const aromas = (item.aroma_tags || []).slice(0, 3);
  const regionLabel = item.geo_path_label || "산지 미확인";

  return `
    <article class="wine-card ${item.in_stock ? "" : "sold-out"}" data-offer-id="${item.id}">
      <div class="card-main">
        <div class="bottle-thumb">
          ${
            item.image_url
              ? `<img src="${esc(item.image_url)}" alt="${esc(item.canonical_name)}" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.style.display='block';" /><span class="bottle-fallback" style="display:none">🍷</span>`
              : `<span class="bottle-fallback">🍷</span>`
          }
          <span class="card-grade-pin grade-${esc(item.buy_grade)}">${esc(item.buy_grade)}</span>
        </div>

        <div class="card-info">
          <div class="card-meta-top">
            <span class="store-tag ${item.is_instant_buy ? "instant" : ""}">
              ${item.is_instant_buy ? "⚡ " : ""}${esc(item.store_name)} · ${esc(item.origin_label)}
            </span>
            <span class="score-pill">${Number(item.buy_score).toFixed(1)}점</span>
          </div>

          <h3 class="wine-title-kr">${esc(item.korean_name || item.canonical_name)}</h3>
          ${item.english_name && item.english_name !== (item.korean_name || item.canonical_name) ? `<div class="wine-title-en">${esc(item.english_name)}</div>` : ""}

          <div class="region-line">
            <span>📍 ${esc(regionLabel)}</span>
            ${item.producer ? `<span>· ${esc(item.producer)}</span>` : ""}
          </div>
          ${item.grapes ? `<div class="grape-line">품종: ${esc(item.grapes)}</div>` : ""}
        </div>
      </div>

      <div class="signal-strip">
        ${!item.in_stock ? `<span class="sig-badge sig-soldout">품절</span>` : ""}
        ${renderVintageBadge(item)}
        ${item.vivino_rating ? `<span class="sig-badge sig-vivino">★ ${Number(item.vivino_rating).toFixed(1)}${item.vivino_ratings_count ? ` (${item.vivino_ratings_count.toLocaleString()})` : ""}</span>` : ""}
        ${item.discount_pct >= 5 ? `<span class="sig-badge sig-sale">-${Math.round(item.discount_pct)}% 세일</span>` : ""}
        ${item.rp_score ? `<span class="sig-badge sig-vintage-good">RP ${item.rp_score}</span>` : ""}
        ${item.js_score ? `<span class="sig-badge sig-vintage-good">JS ${item.js_score}</span>` : ""}
      </div>

      <div class="price-compare-box">
        <div class="pc-col">
          <span class="pc-label">직구 실구매가 (배송·세금포함)</span>
          <span class="pc-val main-krw">${fmtKrw(item.landed_krw)}</span>
          <span class="pc-sub">${esc(item.currency)} ${Number(item.list_price_fx).toLocaleString()} · ${item.pricing_mode === "ddp" ? "DDP" : "세금별도"}</span>
        </div>
        ${domHtml}
        ${ovHtml}
      </div>

      <div class="card-footer-strip">
        <div class="mini-aromas">
          ${aromas.map((a) => `<span class="aroma-chip">${esc(a)}</span>`).join("")}
        </div>
        <div class="card-actions" onclick="event.stopPropagation()">
          <button class="icon-btn ${item.is_wishlisted ? "wish-on" : ""}" data-wish="${item.id}" title="관심와인 저장">
            ${item.is_wishlisted ? "★" : "☆"}
          </button>
          <a class="icon-btn" href="${esc(item.url)}" target="_blank" rel="noopener">구매처 ↗</a>
        </div>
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
  }

  renderPagination();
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
    btnEl.textContent = "☆";
    showToast("관심와인에서 해제했습니다.");
  } else {
    await api(`/api/wishlist/${offerId}`, { method: "POST", body: JSON.stringify({}) });
    btnEl.classList.add("wish-on");
    btnEl.textContent = "★";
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
                  : d.domestic_price_min_krw
                  ? `국내 최저 ${fmtKrw(d.domestic_price_min_krw)} ~ 최고 ${fmtKrw(d.domestic_price_max_krw || d.domestic_street_krw)}`
                  : "아래에서 도토리·어쏨 실구매가 제보"
              }
            </span>
          </div>
          <div class="pc-col">
            <span class="pc-label">${esc(d.vivino_price_basis || "비비노 전빈티지 중앙값")}</span>
            <span class="pc-val">${d.benchmark_krw ? fmtKrw(d.benchmark_krw) : "미매칭"}</span>
            <span class="pc-sub">${d.vivino_price_usd ? `$${d.vivino_price_usd} · ` : ""}${d.ws_ratio ? d.ws_ratio.toFixed(2) + "배" : ""}</span>
          </div>
        </div>

        <div class="ext-links-row">
          <a class="btn btn-primary" href="${esc(d.url)}" target="_blank" rel="noopener">직구 사이트 이동 ↗</a>
          <button class="btn btn-outline" id="btn-modal-enrich">🔄 비비노·도토리 실시간 조회</button>
          <a class="btn btn-subtle" href="${esc(d.vivino_search_url)}" target="_blank" rel="noopener">비비노 ↗</a>
          <a class="btn btn-subtle" href="${esc(d.winesearcher_url)}" target="_blank" rel="noopener">와인서처(해외) ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.dotori_url || "#")}" target="_blank" rel="noopener">도토리와인 ↗</a>
          <a class="btn btn-subtle" href="${esc(domLinks.asommguide_url || "https://asommguide.shop/")}" target="_blank" rel="noopener">어쏨가이드에서 검색 ↗</a>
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
      <h4>🇰🇷 국내 실구매가 비교 · 직접 입력 (어쏨가이드·마트/샵)</h4>
      <p class="small muted" style="margin:0 0 8px">국내가는 비교용입니다. 입력값이 있으면 입력값(최근 10건 중앙값)을, 없으면 도토리와인 평균을 씁니다. 와인21 가격은 쓰지 않습니다.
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
    "#filter-instock",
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

  $("#btn-reset-filters").addEventListener("click", () => {
    $("#filter-q").value = "";
    $("#filter-store").value = "";
    $("#filter-country").value = "";
    $("#filter-region").value = "";
    $("#filter-subregion").value = "";
    populateRegionOptions();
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
    loadRecommendations();
  });

  $("#modal-close").addEventListener("click", () => $("#wine-modal").classList.add("hidden"));
  $("#wine-modal").addEventListener("click", (e) => {
    if (e.target === $("#wine-modal")) $("#wine-modal").classList.add("hidden");
  });

  $("#btn-collect-now").addEventListener("click", async () => {
    const res = await api("/api/collect", { method: "POST", body: JSON.stringify({}) });
    showToast(res.message || "백그라운드 수집을 시작했습니다.");
  });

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

async function bootstrap() {
  initTabs();
  initEvents();
  await Promise.all([loadSummary(), loadRegions()]);
  await loadRecommendations();
}

bootstrap().catch((err) => {
  console.error(err);
  showToast(`초기화 오류: ${err.message}`);
});
