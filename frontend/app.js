/* WineRadar Frontend SPA */

const state = {
  tab: "deals",
  filters: {
    q: "",
    store: "",
    origin: "",
    wine_type: "",
    budget: "",
    min_vivino: "",
    sort: "buy_score",
    in_stock_only: true,
    benchmarked_only: false,
    wishlist_only: false,
  },
  offset: 0,
  limit: 36,
  total: 0,
  items: [],
  summary: null,
  collecting: false,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const fmtKRW = (n) => (n == null ? "-" : `${Math.round(n).toLocaleString("ko-KR")}원`);
const fmtFX = (val, cur) => {
  if (val == null) return "";
  const sym = { EUR: "€", USD: "$", JPY: "¥", HKD: "HK$", GBP: "£", KRW: "₩" }[cur] || `${cur} `;
  const digits = cur === "JPY" || cur === "KRW" ? 0 : 2;
  return `${sym}${Number(val).toLocaleString("en-US", { maximumFractionDigits: digits })}`;
};

const GRADE_LABEL = {
  S: "강력추천",
  A: "추천",
  B: "관심",
  C: "관망",
};

const BENCHMARK_SOURCE_LABEL = {
  manual_ws: "와인서처(직접입력)",
  millesimes_fr: "프랑스 Millésimes(세전)",
  hedonism_uk: "영국 Hedonism(세전)",
  crushwine_us: "미국 Crush(보정)",
  parcelle_us: "미국 Parcelle(보정)",
  vivino_us: "비비노 US(세전보정)",
  vivino_fr: "비비노 FR(세전)",
  vivino_de: "비비노 DE(세전)",
  vivino_gb: "비비노 UK(세전)",
  vivino_global: "비비노 글로벌(보정)",
  free_consensus_2: "다중 해외시세(2곳)",
  free_consensus_3: "다중 해외시세(3곳)",
  free_consensus_4: "다중 해외시세(4곳)",
  free_consensus_5: "다중 해외시세(5곳)",
  kr_stores_consensus: "직구몰 교차추정",
};

function formatBenchmarkLabel(src) {
  if (!src) return "해외 추정세전가";
  if (BENCHMARK_SOURCE_LABEL[src]) return BENCHMARK_SOURCE_LABEL[src];
  if (src.startsWith("free_consensus_")) return `다중 해외시세(${src.split("_").pop()}곳)`;
  return src;
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function toast(msg) {
  const region = $("#toast-region");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  region.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s ease";
    setTimeout(() => el.remove(), 260);
  }, 3200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(errText || `HTTP ${resp.status}`);
  }
  return resp.json();
}

/* ---------- Navigation ---------- */
function switchTab(tabName) {
  state.tab = tabName;
  $$(".nav-tab").forEach((b) => b.classList.toggle("is-active", b.dataset.tab === tabName));
  $$(".tab-panel").forEach((p) => p.classList.toggle("is-active", p.id === `panel-${tabName}`));
  if (tabName === "stores") {
    loadStoresAndRuns();
  }
  if (tabName === "calculator") {
    runTaxCalculator();
  }
}

/* ---------- Summary & FX ---------- */
async function loadSummary() {
  const data = await api("/api/summary");
  state.summary = data;

  const k = data.kpis;
  $("#kpi-instock").textContent = `${(k.in_stock_offers || 0).toLocaleString()}병`;
  $("#kpi-recommended").textContent = `${(k.recommended_count || 0).toLocaleString()}병`;
  $("#kpi-ratio").textContent = k.avg_ws_ratio ? `${k.avg_ws_ratio.toFixed(2)}x` : "-";
  $("#kpi-wishlist").textContent = `${(k.wishlist_count || 0).toLocaleString()}병`;

  const wanted = ["EUR", "JPY", "HKD", "USD"];
  const fxItems = (data.fx_rates || []).filter((r) => wanted.includes(r.currency));
  if (fxItems.length) {
    $("#fx-strip").innerHTML = fxItems
      .map((r) => {
        const val = r.currency === "JPY" ? `${(r.krw_per_unit * 100).toFixed(0)}원/100엔` : `${Math.round(r.krw_per_unit).toLocaleString()}원`;
        return `<span><b>${r.currency}</b> ${val}</span>`;
      })
      .join("");
  }

  $("#schedule-subtitle").textContent =
    `매일 ${data.daily_schedule_kst} 자동 수집 · 기준가 매칭 ${k.benchmarked_count || 0}건`;
  $("#ws-api-status").textContent = data.pricing_engine || "100% 무료 다중 해외시세 엔진";

  renderStoresGrid(data.stores || []);
}

/* ---------- Recommendations List ---------- */
function buildQueryParams(offset = 0) {
  const p = new URLSearchParams();
  const f = state.filters;
  if (f.q) p.set("q", f.q);
  if (f.store) p.set("store", f.store);
  if (f.origin) p.set("origin", f.origin);
  if (f.wine_type) p.set("wine_type", f.wine_type);
  if (f.min_vivino) p.set("min_vivino", f.min_vivino);
  if (f.budget) {
    const [minP, maxP] = f.budget.split("-");
    if (minP) p.set("min_price", minP);
    if (maxP) p.set("max_price", maxP);
  }
  p.set("sort", f.sort);
  p.set("in_stock_only", String(f.in_stock_only));
  p.set("benchmarked_only", String(f.benchmarked_only));
  p.set("wishlist_only", String(f.wishlist_only));
  p.set("limit", String(state.limit));
  p.set("offset", String(offset));
  return p.toString();
}

async function loadRecommendations(append = false) {
  if (!append) {
    state.offset = 0;
    $("#wine-grid").innerHTML = `<div class="empty-state">와인 직구 가격 데이터를 불러오는 중입니다…</div>`;
  }
  const data = await api(`/api/recommendations?${buildQueryParams(state.offset)}`);
  state.total = data.total;
  state.items = append ? [...state.items, ...data.items] : data.items;

  $("#results-summary").textContent =
    `검색 결과 총 ${state.total.toLocaleString()}병 중 ${state.items.length.toLocaleString()}병 표시`;

  renderWineGrid(state.items);

  const hasMore = state.items.length < state.total;
  $("#pagination-bar").hidden = !hasMore;
}

function ratioClass(ratio) {
  if (ratio == null) return "ws-ratio-high";
  if (ratio <= 1.25) return "ws-ratio-great";
  if (ratio <= 1.50) return "ws-ratio-good";
  return "ws-ratio-high";
}

function renderWineGrid(items) {
  const grid = $("#wine-grid");
  if (!items.length) {
    grid.innerHTML = `
      <div class="empty-state">
        <p><strong>조건에 맞는 와인이 없습니다.</strong></p>
        <p class="muted">필터를 완화하거나 상단의 <b>최신 수집</b> 버튼을 눌러 실시간 직구 사이트 데이터를 수집해 보세요.</p>
      </div>`;
    return;
  }

  grid.innerHTML = items.map((item) => {
    const grade = item.buy_grade || "C";
    const critics = [
      item.rp_score ? `RP ${item.rp_score}` : null,
      item.js_score ? `JS ${item.js_score}` : null,
      item.ws_critic_score ? `WS ${item.ws_critic_score}` : null,
      item.we_score ? `WE ${item.we_score}` : null,
    ].filter(Boolean);

    const subtitleParts = [
      item.vintage ? `${item.vintage}빈` : (item.is_nv ? "NV" : null),
      item.region || item.country,
      item.wine_type && item.wine_type !== "Unknown" ? item.wine_type : null,
      item.volume_ml && item.volume_ml !== 750 ? `${item.volume_ml}ml` : null,
    ].filter(Boolean);

    const ratioHtml = item.ws_ratio != null
      ? `<span class="ws-ratio-badge ${ratioClass(item.ws_ratio)}">시세 대비 ${item.ws_ratio.toFixed(2)}x</span>
         <span class="benchmark-sub">${esc(formatBenchmarkLabel(item.benchmark_source))} ${fmtKRW(item.benchmark_krw)}</span>`
      : `<span class="ws-ratio-badge ws-ratio-high">기준가 미매칭</span>
         <span class="benchmark-sub">상세에서 시세 조회 가능</span>`;

    return `
      <article class="wine-card ${item.in_stock ? "" : "is-soldout"}" data-offer-id="${item.id}">
        <div class="card-top">
          <div class="store-meta">
            <span class="tag tag-origin-${esc(item.origin_region)}">${esc(item.origin_label)}</span>
            <span class="tag">${esc(item.store_name.split(" ")[0])}</span>
            ${item.discount_pct >= 5 ? `<span class="tag tag-sale">-${Math.round(item.discount_pct)}%</span>` : ""}
            ${item.is_group_buy ? `<span class="tag">공구</span>` : ""}
            ${item.is_label_damaged ? `<span class="tag tag-warn">라벨손상</span>` : ""}
            ${!item.in_stock ? `<span class="tag">품절</span>` : ""}
          </div>
          <div class="score-pill grade-${grade}" title="종합 구매 추천 점수 (${GRADE_LABEL[grade]})">
            <span class="grade-letter">${grade}</span>
            <span>${Number(item.buy_score || 0).toFixed(1)}</span>
          </div>
        </div>

        <div class="card-main">
          <div class="bottle-thumb">
            ${item.image_url
              ? `<img src="${esc(item.image_url)}" alt="${esc(item.canonical_name)}" loading="lazy" />`
              : `<span class="bottle-fallback">W</span>`}
          </div>
          <div class="wine-title-wrap">
            <h3 class="wine-title" data-action="detail" data-offer-id="${item.id}">${esc(item.canonical_name)}</h3>
            <p class="wine-subtitle">${esc(subtitleParts.join(" · ") || item.english_name || "")}</p>
            <div class="rating-line">
              ${item.vivino_rating
                ? `<span class="vivino-badge">★ ${Number(item.vivino_rating).toFixed(1)}${item.vivino_ratings_count ? ` (${Number(item.vivino_ratings_count).toLocaleString()})` : ""}</span>`
                : `<span class="critic-badge">비비노 미조회</span>`}
              ${critics.map((c) => `<span class="critic-badge">${esc(c)}</span>`).join("")}
            </div>
          </div>
        </div>

        <div class="price-block">
          <div class="landed-price">
            <span class="price-label">배송·세금 포함 실구매가</span>
            <strong class="price-krw">${fmtKRW(item.landed_krw)}</strong>
            <span class="price-fx">${fmtFX(item.list_price_fx, item.currency)} ${item.pricing_mode === "ddp" ? "(DDP)" : "(세별도)"}</span>
          </div>
          <div class="benchmark-box">
            ${ratioHtml}
          </div>
        </div>

        <p class="card-reason">${esc(item.recommendation_reason || "")}</p>

        <div class="card-actions">
          <div class="card-actions-left">
            <button type="button" class="btn btn-outline btn-sm" data-action="detail" data-offer-id="${item.id}">상세 분석</button>
            <a class="btn btn-primary btn-sm" href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">구매처 ↗</a>
            <a class="btn btn-ghost btn-sm" href="${esc(item.winesearcher_url)}" target="_blank" rel="noopener noreferrer" title="와인서처에서 시세 확인">서처 ↗</a>
          </div>
          <button
            type="button"
            class="wish-btn ${item.is_wishlisted ? "is-active" : ""}"
            data-action="wishlist"
            data-offer-id="${item.id}"
            aria-label="관심 와인 저장"
            title="관심 와인 저장"
          >${item.is_wishlisted ? "♥" : "♡"}</button>
        </div>
      </article>`;
  }).join("");
}

/* ---------- Detail Modal ---------- */
async function openOfferDetail(offerId) {
  const modal = $("#detail-modal");
  const body = $("#modal-body");
  modal.hidden = false;
  body.innerHTML = `<div class="calc-empty">상세 원가 및 평점 분석을 불러오는 중…</div>`;

  try {
    const o = await api(`/api/offers/${offerId}`);
    renderOfferModal(o);
  } catch (err) {
    body.innerHTML = `<div class="calc-empty">불러오기 실패: ${esc(err.message)}</div>`;
  }
}

function renderPriceHistorySvg(history) {
  if (!history || history.length < 2) {
    return `<p class="muted" style="font-size:0.8rem;margin:0;">매일 수집이 누적되면 일자별 실구매가 변동 그래프가 여기에 표시됩니다. (현재 ${history ? history.length : 0}일 기록)</p>`;
  }
  const w = 320, h = 92, pad = 12;
  const vals = history.map((d) => d.landed_krw);
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = Math.max(1, maxV - minV);
  const pts = history.map((d, i) => {
    const x = pad + (i / (history.length - 1)) * (w - pad * 2);
    const y = h - pad - ((d.landed_krw - minV) / span) * (h - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");

  return `
    <svg viewBox="0 0 ${w} ${h}" width="100%" height="92" aria-label="가격 변동 차트">
      <polyline fill="none" stroke="#6d1d32" stroke-width="2.2" points="${pts}" />
    </svg>
    <div style="display:flex;justify-content:space-between;font-size:0.75rem;color:#7b7066;">
      <span>${esc(history[0].snapshot_date)} · ${fmtKRW(history[0].landed_krw)}</span>
      <span>최저 ${fmtKRW(minV)} / 최고 ${fmtKRW(maxV)}</span>
      <span>${esc(history[history.length - 1].snapshot_date)}</span>
    </div>`;
}

function renderOfferModal(o) {
  const tb = o.tax_breakdown || {};
  const sb = o.score_breakdown || {};
  const sources = Array.isArray(o.benchmark_sources) ? o.benchmark_sources : [];

  const sourcesHtml = sources.length
    ? `<div class="detail-section" style="margin-bottom:16px;">
        <h3>무료 다중 해외 시세 산출 내역 (세전·지역 보정)</h3>
        <div class="breakdown-list">
          ${sources.map((s) => `
            <div class="breakdown-row">
              <span>
                <strong>${esc(s.label)}</strong>
                <small class="muted" style="margin-left:6px;">${esc(s.adjustment_note || "")}</small>
              </span>
              <span>
                <small class="muted">${fmtFX(s.raw_price_fx, s.currency)} → </small>
                <strong>${fmtKRW(s.ex_tax_krw)}</strong>
                ${s.url ? `<a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer" style="margin-left:6px;color:var(--claret);">↗</a>` : ""}
              </span>
            </div>`).join("")}
          <div class="breakdown-row is-emphasis">
            <span>최종 적용 해외 세전평균가 (${esc(formatBenchmarkLabel(o.benchmark_source))})</span>
            <span>${fmtKRW(o.benchmark_krw)}</span>
          </div>
        </div>
      </div>`
    : "";

  const peersHtml = (o.other_stores || []).length
    ? `<div class="detail-section" style="margin-bottom:16px;">
        <h3>타 직구 사이트 동일 와인 비교</h3>
        <div class="breakdown-list">
          ${o.other_stores.map((p) => `
            <div class="breakdown-row">
              <span>${esc(p.store_name)} ${p.in_stock ? "" : "(품절)"}</span>
              <span>
                <strong>${fmtKRW(p.landed_krw)}</strong>
                <a href="${esc(p.url)}" target="_blank" rel="noopener noreferrer" style="margin-left:8px;color:var(--claret);">이동 ↗</a>
              </span>
            </div>`).join("")}
        </div>
      </div>`
    : "";

  $("#modal-body").innerHTML = `
    <div class="modal-header">
      <div class="bottle-thumb">
        ${o.image_url ? `<img src="${esc(o.image_url)}" alt="${esc(o.canonical_name)}" />` : `<span class="bottle-fallback">W</span>`}
      </div>
      <div>
        <div class="store-meta" style="margin-bottom:6px;">
          <span class="tag tag-origin-${esc(o.origin_region)}">${esc(o.origin_label)}</span>
          <span class="tag">${esc(o.store_name)}</span>
          <span class="score-pill grade-${o.buy_grade}">
            <span class="grade-letter">${o.buy_grade}</span>
            <span>${Number(o.buy_score).toFixed(1)}점 (${GRADE_LABEL[o.buy_grade]})</span>
          </span>
        </div>
        <h2 id="modal-title">${esc(o.canonical_name)}</h2>
        <p class="muted" style="margin:2px 0 10px;font-size:0.84rem;">${esc(o.english_name || o.raw_title)}</p>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <a class="btn btn-primary btn-sm" href="${esc(o.url)}" target="_blank" rel="noopener noreferrer">직구 사이트에서 구매 ↗</a>
          <a class="btn btn-outline btn-sm" href="${esc(o.winesearcher_url)}" target="_blank" rel="noopener noreferrer">와인서처 확인 ↗</a>
          <a class="btn btn-outline btn-sm" href="${esc(o.vivino_search_url)}" target="_blank" rel="noopener noreferrer">비비노 보기 ↗</a>
          <button type="button" class="btn btn-outline btn-sm" id="btn-live-enrich" data-wine-id="${o.wine_id}" data-offer-id="${o.id}">해외시세·비비노 실시간 재조회</button>
        </div>
      </div>
    </div>

    <div class="modal-grid">
      <div class="detail-section">
        <h3>배송·세금 포함 실구매가 분해</h3>
        <div class="breakdown-list">
          <div class="breakdown-row"><span>판매가 (${esc(o.currency)})</span><span>${fmtFX(o.list_price_fx, o.currency)} (${fmtKRW(o.product_krw)})</span></div>
          <div class="breakdown-row"><span>배송비 (국제+국내)</span><span>${fmtKRW(o.shipping_krw)}</span></div>
          <div class="breakdown-row"><span>관세·주세·교육세·부가세</span><span>${o.pricing_mode === "ddp" ? "판매가 포함 (DDP)" : fmtKRW(o.tax_krw)}</span></div>
          <div class="breakdown-row"><span>해외카드 수수료 (1.0%)</span><span>${fmtKRW(o.card_fee_krw)}</span></div>
          <div class="breakdown-row is-emphasis"><span>최종 실구매가</span><span>${fmtKRW(o.landed_krw)}</span></div>
          ${o.benchmark_krw ? `<div class="breakdown-row"><span>${esc(formatBenchmarkLabel(o.benchmark_source))} (세전)</span><span>${fmtKRW(o.benchmark_krw)} (${o.ws_ratio ? `${o.ws_ratio.toFixed(2)}x` : "-"})</span></div>` : ""}
        </div>
        <p class="muted" style="font-size:0.77rem;margin:0;">${esc(tb.explanation || "")}</p>
      </div>

      <div class="detail-section">
        <h3>추천 점수 산출 근거 (${Number(o.buy_score).toFixed(1)} / 100)</h3>
        <div class="score-bars">
          <div class="bar-row">
            <div class="bar-label"><span>가격 매력도 (해외 세전가 대비)</span><strong>${sb.price_score ?? 0} / 50</strong></div>
            <div class="bar-track"><div class="bar-fill" style="width:${((sb.price_score || 0) / 50) * 100}%"></div></div>
          </div>
          <div class="bar-row">
            <div class="bar-label"><span>비비노 평가 (평점 + 리뷰 신뢰도)</span><strong>${sb.vivino_score ?? 0} / 30</strong></div>
            <div class="bar-track"><div class="bar-fill" style="width:${((sb.vivino_score || 0) / 30) * 100}%"></div></div>
          </div>
          <div class="bar-row">
            <div class="bar-label"><span>평론가 점수 &amp; 할인 시그널</span><strong>${sb.critic_deal_score ?? 0} / 20</strong></div>
            <div class="bar-track"><div class="bar-fill" style="width:${((sb.critic_deal_score || 0) / 20) * 100}%"></div></div>
          </div>
        </div>
        <p class="card-reason" style="margin-top:12px;">${esc(o.recommendation_reason || "")}</p>
      </div>
    </div>

    ${sourcesHtml}
    ${peersHtml}

    <div class="detail-section" style="margin-bottom:16px;">
      <h3>일일 가격 변동 추이</h3>
      <div class="chart-box">${renderPriceHistorySvg(o.price_history)}</div>
    </div>

    <div class="detail-section">
      <h3>와인서처가 / 평점 수동 보정 (즉시 점수 재계산)</h3>
      <form class="manual-form" id="manual-benchmark-form" data-wine-id="${o.wine_id}" data-offer-id="${o.id}">
        <div class="field">
          <label for="m-ws-usd">와인서처가 (USD)</label>
          <input type="number" id="m-ws-usd" step="0.5" placeholder="예: 115" value="${o.ws_price_usd || ""}" />
        </div>
        <div class="field">
          <label for="m-vivino">비비노 평점</label>
          <input type="number" id="m-vivino" step="0.1" min="1" max="5" placeholder="예: 4.4" value="${o.vivino_rating || ""}" />
        </div>
        <div class="field">
          <label for="m-rp">RP 점수</label>
          <input type="number" id="m-rp" min="70" max="100" placeholder="예: 95" value="${o.rp_score || ""}" />
        </div>
        <button type="submit" class="btn btn-primary">저장 및 재계산</button>
      </form>
    </div>
  `;

  $("#manual-benchmark-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const wid = e.currentTarget.dataset.wineId;
    const oid = e.currentTarget.dataset.offerId;
    const payload = {};
    const wsUsd = parseFloat($("#m-ws-usd").value);
    const viv = parseFloat($("#m-vivino").value);
    const rp = parseInt($("#m-rp").value, 10);
    if (!Number.isNaN(wsUsd) && wsUsd > 0) payload.ws_price_usd = wsUsd;
    if (!Number.isNaN(viv) && viv >= 1) payload.vivino_rating = viv;
    if (!Number.isNaN(rp) && rp >= 70) payload.rp_score = rp;

    if (!Object.keys(payload).length) {
      toast("입력된 값이 없습니다.");
      return;
    }
    await api(`/api/wines/${wid}/benchmark`, { method: "PATCH", body: JSON.stringify(payload) });
    toast("기준가/평점을 반영하고 추천 점수를 재계산했습니다.");
    await openOfferDetail(oid);
    await loadRecommendations(false);
    await loadSummary();
  });

  $("#btn-live-enrich").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const wid = btn.dataset.wineId;
    const oid = btn.dataset.offerId;
    btn.disabled = true;
    btn.textContent = "조회 중…";
    try {
      const res = await api(`/api/wines/${wid}/enrich`, { method: "POST" });
      toast(
        res.fair_price_krw || res.vivino_rating
          ? `조회 완료: 해외시세 ${res.quotes_count}곳 매칭 (${fmtKRW(res.fair_price_krw)}) · 비비노 ${res.vivino_rating ? `★${res.vivino_rating}` : "-"}`
          : "조회 완료 (일치하는 해외 시세를 찾지 못했습니다)"
      );
      await openOfferDetail(oid);
      await loadRecommendations(false);
    } catch (err) {
      toast(`조회 오류: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });
}

/* ---------- Tax Calculator ---------- */
async function runTaxCalculator(e) {
  if (e) e.preventDefault();
  const payload = {
    pricing_mode: $("#calc-mode").value,
    currency: $("#calc-currency").value,
    price_fx: parseFloat($("#calc-price").value) || 0,
    bottles: parseInt($("#calc-bottles").value, 10) || 1,
    volume_ml_per_bottle: parseInt($("#calc-volume").value, 10) || 750,
    intl_shipping_fx: parseFloat($("#calc-intl-ship").value) || 0,
    domestic_shipping_krw: parseInt($("#calc-dom-ship").value, 10) || 0,
    card_fee_rate: (parseFloat($("#calc-card-fee").value) || 0) / 100.0,
    fta_eligible: $("#calc-fta").checked,
  };
  const wsUsd = parseFloat($("#calc-ws-usd").value);
  const viv = parseFloat($("#calc-vivino").value);
  if (!Number.isNaN(wsUsd) && wsUsd > 0) payload.winesearcher_usd = wsUsd;
  if (!Number.isNaN(viv) && viv >= 1) payload.vivino_rating = viv;

  if (payload.price_fx <= 0) return;

  try {
    const r = await api("/api/tax/calculate", { method: "POST", body: JSON.stringify(payload) });
    const evalHtml = r.evaluation
      ? `<div class="detail-section" style="margin-top:14px;">
          <h3>와인서처가 대비 구매 추천 판정</h3>
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
            <span class="score-pill grade-${r.evaluation.buy_grade}">
              <span class="grade-letter">${r.evaluation.buy_grade}</span>
              <span>${r.evaluation.buy_score}점 (${GRADE_LABEL[r.evaluation.buy_grade]})</span>
            </span>
            <strong class="tabular">서처가(${fmtKRW(r.evaluation.benchmark_krw)}) 대비 ${r.evaluation.ws_ratio}x</strong>
          </div>
          <p class="muted" style="margin:0;font-size:0.82rem;">${esc(r.evaluation.reason)}</p>
        </div>`
      : "";

    $("#calc-result").innerHTML = `
      <div class="calc-summary-head">
        <div>
          <span class="kpi-label">병당 최종 실구매가 (${r.bottles}병 기준)</span>
          <div class="calc-total-krw">${fmtKRW(r.per_bottle_landed_krw)}</div>
        </div>
        <div style="text-align:right;">
          <span class="kpi-label">총 결제+세금 합계</span>
          <strong class="tabular" style="font-size:1.1rem;">${fmtKRW(r.total_landed_krw)}</strong>
        </div>
      </div>

      <div class="breakdown-list">
        <div class="breakdown-row"><span>상품가 (${r.currency} · 환율 ${r.fx_rate_krw.toLocaleString()}원)</span><span>${fmtKRW(r.product_krw)}</span></div>
        <div class="breakdown-row"><span>국제 배송비</span><span>${fmtKRW(r.intl_shipping_krw)}</span></div>
        <div class="breakdown-row"><span>과세가격 (CIF · 약 $${r.cif_usd.toFixed(1)})</span><span>${fmtKRW(r.cif_krw)}</span></div>
        <div class="breakdown-row"><span>관세 (${r.is_small_duty_exempt ? "소액면세" : r.fta_applied ? "FTA 0%" : "15%"})</span><span>${fmtKRW(r.customs_duty_krw)}</span></div>
        <div class="breakdown-row"><span>주세 (30%)</span><span>${fmtKRW(r.liquor_tax_krw)}</span></div>
        <div class="breakdown-row"><span>교육세 (주세의 10%)</span><span>${fmtKRW(r.education_tax_krw)}</span></div>
        <div class="breakdown-row"><span>부가가치세 (${r.is_small_duty_exempt ? "소액면세" : "10%"})</span><span>${fmtKRW(r.vat_krw)}</span></div>
        <div class="breakdown-row is-emphasis"><span>총 세액 (실효세율 ${r.effective_tax_rate_pct}%)</span><span>${fmtKRW(r.total_tax_krw)}</span></div>
        <div class="breakdown-row"><span>국내 택배비 + 카드 수수료</span><span>${fmtKRW(r.domestic_shipping_krw + r.card_fee_krw)}</span></div>
      </div>

      <div class="calc-note">${esc(r.explanation)}</div>
      ${evalHtml}
    `;
  } catch (err) {
    toast(`계산 오류: ${err.message}`);
  }
}

/* ---------- Stores & Collection Runs ---------- */
function renderStoresGrid(stores) {
  const el = $("#stores-grid");
  if (!el) return;
  el.innerHTML = stores.map((s) => `
    <article class="store-card">
      <div class="card-top">
        <div>
          <span class="tag tag-origin-${esc(s.origin_region)}" style="margin-bottom:5px;">${esc(s.origin_label)} · ${esc(s.currency)}</span>
          <h3>${esc(s.name)}</h3>
        </div>
        <a href="${esc(s.base_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-ghost btn-sm">방문 ↗</a>
      </div>
      <p class="store-card-notes">${esc(s.notes)}</p>
      <div class="store-stats">
        <div><span>수집 상품</span><strong>${s.total_offers}병</strong></div>
        <div><span>구매 가능</span><strong>${s.in_stock_offers}병</strong></div>
        <div><span>평균 점수</span><strong>${s.avg_score ?? "-"}</strong></div>
      </div>
      <button type="button" class="btn btn-outline btn-sm" data-collect-store="${esc(s.code)}">이 사이트만 즉시 수집</button>
    </article>`).join("");
}

async function loadStoresAndRuns() {
  await loadSummary();
  const runs = await api("/api/runs?limit=15");
  const tbody = $("#runs-tbody");
  if (!runs.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted">아직 수집 실행 이력이 없습니다.</td></tr>`;
    return;
  }
  tbody.innerHTML = runs.map((r) => {
    const dt = new Date(r.started_at).toLocaleString("ko-KR", { timeZone: "Asia/Seoul" });
    return `
      <tr>
        <td>${esc(dt)}</td>
        <td>${esc(r.trigger_type)}</td>
        <td><span class="tag ${r.status === "completed" ? "ws-ratio-great" : r.status === "failed" ? "tag-sale" : ""}">${esc(r.status)}</span></td>
        <td>${r.items_collected}병</td>
        <td>${r.items_enriched}병</td>
        <td>${esc((r.stores || []).join(", "))}</td>
      </tr>`;
  }).join("");
}

async function triggerCollection(storeCodes = null) {
  if (state.collecting) return;
  state.collecting = true;
  const headerBtn = $("#btn-trigger-collect");
  const fullBtn = $("#btn-run-full-collect");
  headerBtn.disabled = true;
  if (fullBtn) fullBtn.disabled = true;
  headerBtn.querySelector(".btn-label").textContent = "수집 중…";

  toast(storeCodes ? `${storeCodes.join(", ")} 실시간 수집을 시작합니다…` : "전체 와인 직구 사이트 실시간 수집을 시작합니다…");
  try {
    const res = await api("/api/collect?sync=true", {
      method: "POST",
      body: JSON.stringify({
        stores: storeCodes,
        max_items_per_store: 1000,
        enrich_limit: 80,
      }),
    });
    if (res.status === "already_running") {
      toast(res.message);
    } else {
      toast(`수집 완료! 총 ${res.items_collected}병 수집 · ${res.items_enriched}병 평점/시세 보강`);
    }
    await Promise.all([loadSummary(), loadRecommendations(false)]);
    if (state.tab === "stores") await loadStoresAndRuns();
  } catch (err) {
    toast(`수집 중 오류 발생: ${err.message}`);
  } finally {
    state.collecting = false;
    headerBtn.disabled = false;
    if (fullBtn) fullBtn.disabled = false;
    headerBtn.querySelector(".btn-label").textContent = "최신 수집";
  }
}

/* ---------- Wishlist ---------- */
async function toggleWishlist(offerId, btnEl) {
  const isActive = btnEl.classList.contains("is-active");
  if (isActive) {
    await api(`/api/wishlist/${offerId}`, { method: "DELETE" });
    btnEl.classList.remove("is-active");
    btnEl.textContent = "♡";
    toast("관심 와인에서 제거했습니다.");
  } else {
    await api(`/api/wishlist/${offerId}`, { method: "POST", body: JSON.stringify({}) });
    btnEl.classList.add("is-active");
    btnEl.textContent = "♥";
    toast("관심 와인에 저장했습니다.");
  }
  await loadSummary();
}

/* ---------- Event Wiring ---------- */
function bindEvents() {
  $$(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  $("#brand-home").addEventListener("click", (e) => {
    e.preventDefault();
    switchTab("deals");
  });

  let searchTimer = null;
  $("#filter-search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.filters.q = e.target.value.trim();
      loadRecommendations(false);
    }, 260);
  });

  for (const [sel, key] of [
    ["#filter-store", "store"],
    ["#filter-origin", "origin"],
    ["#filter-budget", "budget"],
    ["#filter-vivino", "min_vivino"],
    ["#filter-sort", "sort"],
  ]) {
    $(sel).addEventListener("change", (e) => {
      state.filters[key] = e.target.value;
      loadRecommendations(false);
    });
  }

  $("#type-chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    $$("#type-chips .chip").forEach((c) => c.classList.remove("is-active"));
    chip.classList.add("is-active");
    state.filters.wine_type = chip.dataset.type;
    loadRecommendations(false);
  });

  for (const [sel, key] of [
    ["#filter-instock", "in_stock_only"],
    ["#filter-benchmarked", "benchmarked_only"],
    ["#filter-wishlist", "wishlist_only"],
  ]) {
    $(sel).addEventListener("change", (e) => {
      state.filters[key] = e.target.checked;
      loadRecommendations(false);
    });
  }

  $("#btn-load-more").addEventListener("click", () => {
    state.offset += state.limit;
    loadRecommendations(true);
  });

  $("#wine-grid").addEventListener("click", (e) => {
    const target = e.target.closest("[data-action]");
    if (!target) return;
    const action = target.dataset.action;
    const oid = Number(target.dataset.offerId);
    if (action === "detail") openOfferDetail(oid);
    if (action === "wishlist") toggleWishlist(oid, target);
  });

  $("#btn-modal-close").addEventListener("click", () => {
    $("#detail-modal").hidden = true;
  });
  $("#detail-modal").addEventListener("click", (e) => {
    if (e.target.id === "detail-modal") $("#detail-modal").hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") $("#detail-modal").hidden = true;
  });

  $("#tax-calc-form").addEventListener("submit", runTaxCalculator);
  $("#tax-calc-form").addEventListener("change", runTaxCalculator);

  $("#btn-trigger-collect").addEventListener("click", () => triggerCollection(null));
  $("#btn-run-full-collect").addEventListener("click", () => triggerCollection(null));

  $("#stores-grid").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-collect-store]");
    if (!btn) return;
    triggerCollection([btn.dataset.collectStore]);
  });
}

async function init() {
  bindEvents();
  try {
    await Promise.all([loadSummary(), loadRecommendations(false)]);
  } catch (err) {
    toast(`초기 데이터 로드 실패: ${err.message}`);
  }
}

init();
