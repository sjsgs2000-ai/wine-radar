/* WineRadar charts — small dependency-free SVG charts (price history, vintage chart, sparklines).
 *
 * Rules followed (see README "차트"): one y-axis, 2px lines, recessive grid, categorical colours
 * in a fixed order that follow the store (never its rank), legend + end labels for 2+ series,
 * crosshair/tooltip on hover, and every chart is paired with a table for exact values.
 */
(function () {
  const SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
  // Sequential blue ramp (light -> dark) for vintage scores
  const SEQ = ["#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced", "#257de0", "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e"];
  const NS = "http://www.w3.org/2000/svg";

  const escH = (s) =>
    String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  function el(tag, attrs = {}, parent) {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    if (parent) parent.appendChild(n);
    return n;
  }

  function niceTicks(min, max, count = 4) {
    if (min === max) {
      const pad = Math.abs(min) * 0.05 || 1;
      min -= pad;
      max += pad;
    }
    const span = max - min;
    const step0 = span / count;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const norm = step0 / mag;
    const step = (norm >= 5 ? 10 : norm >= 2 ? 5 : norm >= 1 ? 2 : 1) * mag;
    const lo = Math.floor(min / step) * step;
    const hi = Math.ceil(max / step) * step;
    const ticks = [];
    for (let v = lo; v <= hi + step / 2; v += step) ticks.push(v);
    return { lo, hi, ticks };
  }

  const shortKrw = (v) => {
    const n = Math.round(Number(v));
    if (Math.abs(n) >= 10000) {
      const man = n / 10000;
      return `${man >= 100 ? man.toFixed(0) : man.toFixed(1).replace(/\.0$/, "")}만`;
    }
    return n.toLocaleString("ko-KR");
  };

  /** Tiny trend line for list rows. points: [{date, price}] */
  function sparkline(points, { width = 120, height = 32 } = {}) {
    if (!points || points.length < 2) return `<span class="spark-empty">이력 수집 중</span>`;
    const ys = points.map((p) => Number(p.price));
    const min = Math.min(...ys);
    const max = Math.max(...ys);
    const span = max - min || 1;
    const x = (i) => 2 + (i / (points.length - 1)) * (width - 4);
    const y = (v) => height - 3 - ((v - min) / span) * (height - 6);
    const d = points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(Number(p.price)).toFixed(1)}`).join("");
    const last = points[points.length - 1];
    return `<svg class="sparkline" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="최근 가격 추이">
      <path d="${d}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
      <circle cx="${x(points.length - 1).toFixed(1)}" cy="${y(Number(last.price)).toFixed(1)}" r="3" fill="currentColor" stroke="#fff" stroke-width="2"/>
    </svg>`;
  }

  /**
   * Landed-price history, one line per store listing.
   * series: [{name, points: [{date, value}]}]
   */
  function lineChart(container, series, { height = 240, valueLabel = "실구매가", fmt = shortKrw } = {}) {
    container.innerHTML = "";
    const all = series.flatMap((s) => s.points);
    if (!all.length) {
      container.innerHTML = `<p class="muted small">아직 가격 이력이 없습니다. 매일 수집할 때마다 하루 1개씩 쌓입니다.</p>`;
      return;
    }
    const width = Math.max(320, container.clientWidth || 640);
    const multi = series.length > 1;
    const m = { top: 12, right: multi ? 96 : 20, bottom: 26, left: 52 };
    const iw = width - m.left - m.right;
    const ih = height - m.top - m.bottom;
    const dates = [...new Set(all.map((p) => p.date))].sort();
    const t = (d) => new Date(d + "T00:00:00").getTime();
    const t0 = t(dates[0]);
    const t1 = t(dates[dates.length - 1]);
    const vals = all.map((p) => p.value);
    const { lo, hi, ticks } = niceTicks(Math.min(...vals), Math.max(...vals));
    const x = (d) => m.left + (t1 === t0 ? iw / 2 : ((t(d) - t0) / (t1 - t0)) * iw);
    const y = (v) => m.top + ih - ((v - lo) / (hi - lo || 1)) * ih;

    const svg = el("svg", { width, height, viewBox: `0 0 ${width} ${height}`, class: "line-chart", role: "img", "aria-label": `${valueLabel} 추이` }, container);
    // grid + y axis labels (recessive)
    ticks.forEach((v) => {
      el("line", { x1: m.left, x2: m.left + iw, y1: y(v), y2: y(v), class: "grid" }, svg);
      const tx = el("text", { x: m.left - 8, y: y(v) + 4, class: "axis", "text-anchor": "end" }, svg);
      tx.textContent = fmt(v);
    });
    // x labels: first, middle, last
    const xl = [dates[0], dates[Math.floor(dates.length / 2)], dates[dates.length - 1]].filter((d, i, a) => a.indexOf(d) === i);
    xl.forEach((d) => {
      const tx = el("text", { x: x(d), y: height - 6, class: "axis", "text-anchor": "middle" }, svg);
      tx.textContent = d.slice(5).replace("-", ".");
    });

    const ends = [];
    series.forEach((s, i) => {
      const color = SERIES[i % SERIES.length];
      const pts = s.points.slice().sort((a, b) => (a.date < b.date ? -1 : 1));
      if (pts.length === 1) {
        el("circle", { cx: x(pts[0].date), cy: y(pts[0].value), r: 4, fill: color, stroke: "#fff", "stroke-width": 2 }, svg);
      } else {
        // step line: a price holds until it changes
        let d = `M${x(pts[0].date)},${y(pts[0].value)}`;
        for (let k = 1; k < pts.length; k++) d += `H${x(pts[k].date)}V${y(pts[k].value)}`;
        el("path", { d, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round" }, svg);
      }
      const last = pts[pts.length - 1];
      ends.push({ y: y(last.value), name: s.name, color });
    });
    // direct end labels (2-4 series), nudged apart
    if (multi && series.length <= 4) {
      ends.sort((a, b) => a.y - b.y);
      for (let k = 1; k < ends.length; k++) if (ends[k].y - ends[k - 1].y < 13) ends[k].y = ends[k - 1].y + 13;
      ends.forEach((e) => {
        const tx = el("text", { x: m.left + iw + 6, y: e.y + 4, class: "end-label" }, svg);
        tx.textContent = e.name.length > 12 ? e.name.slice(0, 11) + "…" : e.name;
      });
    }

    // hover: crosshair + tooltip
    const cross = el("line", { y1: m.top, y2: m.top + ih, class: "crosshair", visibility: "hidden" }, svg);
    const dots = series.map((s, i) => el("circle", { r: 4, fill: SERIES[i % SERIES.length], stroke: "#fff", "stroke-width": 2, visibility: "hidden" }, svg));
    const tip = document.createElement("div");
    tip.className = "chart-tip hidden";
    container.style.position = "relative";
    container.appendChild(tip);
    const hit = el("rect", { x: m.left, y: m.top, width: iw, height: ih, fill: "transparent" }, svg);
    const valueAt = (pts, d) => {
      let v = null;
      for (const p of pts) if (p.date <= d) v = p.value;
      return v;
    };
    hit.addEventListener("mousemove", (ev) => {
      const r = svg.getBoundingClientRect();
      const px = ev.clientX - r.left;
      let best = dates[0];
      for (const d of dates) if (Math.abs(x(d) - px) < Math.abs(x(best) - px)) best = d;
      cross.setAttribute("x1", x(best));
      cross.setAttribute("x2", x(best));
      cross.setAttribute("visibility", "visible");
      const rows = [];
      series.forEach((s, i) => {
        const pts = s.points.slice().sort((a, b) => (a.date < b.date ? -1 : 1));
        const v = valueAt(pts, best);
        if (v == null) {
          dots[i].setAttribute("visibility", "hidden");
          return;
        }
        dots[i].setAttribute("cx", x(best));
        dots[i].setAttribute("cy", y(v));
        dots[i].setAttribute("visibility", "visible");
        rows.push(`<div><i style="background:${SERIES[i % SERIES.length]}"></i>${escH(s.name)} <b>${Math.round(v).toLocaleString("ko-KR")}원</b></div>`);
      });
      tip.innerHTML = `<div class="tip-date">${best}</div>${rows.join("")}`;
      tip.classList.remove("hidden");
      const left = Math.min(x(best) + 12, width - tip.offsetWidth - 4);
      tip.style.left = `${Math.max(4, left)}px`;
      tip.style.top = `${m.top}px`;
    });
    hit.addEventListener("mouseleave", () => {
      cross.setAttribute("visibility", "hidden");
      dots.forEach((d) => d.setAttribute("visibility", "hidden"));
      tip.classList.add("hidden");
    });

    if (multi) {
      const lg = document.createElement("div");
      lg.className = "chart-legend";
      lg.innerHTML = series.map((s, i) => `<span><i style="background:${SERIES[i % SERIES.length]}"></i>${escH(s.name)}</span>`).join("");
      container.appendChild(lg);
    }
  }

  function seqColor(score, min = 80, max = 99) {
    const k = Math.max(0, Math.min(1, (score - min) / (max - min)));
    return SEQ[Math.round(k * (SEQ.length - 1))];
  }

  /**
   * Regional vintage chart as bars, with this wine's vintage outlined and the vintages on
   * sale marked under the axis. chart: {label, points:[{vintage, score}]}; onSale: {year: label}
   */
  function vintageBars(container, chart, { current = null, onSale = {} } = {}) {
    container.innerHTML = "";
    if (!chart || !chart.points?.length) {
      container.innerHTML = `<p class="muted small">이 산지는 빈티지 차트가 아직 없습니다.</p>`;
      return;
    }
    const pts = chart.points;
    const width = Math.max(320, container.clientWidth || 640);
    const height = 190;
    const m = { top: 18, right: 8, bottom: 34, left: 30 };
    const iw = width - m.left - m.right;
    const ih = height - m.top - m.bottom;
    const lo = 75;
    const hi = 100;
    const bw = iw / pts.length;
    const y = (v) => m.top + ih - ((v - lo) / (hi - lo)) * ih;
    const svg = el("svg", { width, height, viewBox: `0 0 ${width} ${height}`, class: "vintage-chart", role: "img", "aria-label": `${chart.label} 빈티지 점수` }, container);
    [80, 90, 100].forEach((v) => {
      el("line", { x1: m.left, x2: m.left + iw, y1: y(v), y2: y(v), class: "grid" }, svg);
      const tx = el("text", { x: m.left - 6, y: y(v) + 4, class: "axis", "text-anchor": "end" }, svg);
      tx.textContent = v;
    });
    const tip = document.createElement("div");
    tip.className = "chart-tip hidden";
    container.style.position = "relative";
    container.appendChild(tip);

    pts.forEach((p, i) => {
      const x0 = m.left + i * bw + 1; // 2px gap between bars
      const w = Math.max(2, bw - 2);
      const top = y(p.score);
      const h = m.top + ih - top;
      const isCur = current && Number(current) === p.vintage;
      const r = Math.min(4, w / 2);
      // rounded data-end, square at the baseline
      const d = `M${x0},${m.top + ih}V${top + r}Q${x0},${top} ${x0 + r},${top}H${x0 + w - r}Q${x0 + w},${top} ${x0 + w},${top + r}V${m.top + ih}Z`;
      const bar = el("path", { d, fill: seqColor(p.score), class: isCur ? "bar current" : "bar" }, svg);
      if (isCur) {
        const lab = el("text", { x: x0 + w / 2, y: top - 5, class: "bar-label", "text-anchor": "middle" }, svg);
        lab.textContent = p.score;
      }
      if (onSale[p.vintage]) {
        el("circle", { cx: x0 + w / 2, cy: m.top + ih + 7, r: 3.5, class: "on-sale-dot" }, svg);
      }
      if (p.vintage % 5 === 0 || isCur) {
        const tx = el("text", { x: x0 + w / 2, y: height - 6, class: isCur ? "axis axis-strong" : "axis", "text-anchor": "middle" }, svg);
        tx.textContent = `'${String(p.vintage).slice(2)}`;
      }
      // hit target wider than the bar
      const hitR = el("rect", { x: m.left + i * bw, y: m.top, width: bw, height: ih + 14, fill: "transparent" }, svg);
      hitR.addEventListener("mouseenter", () => {
        bar.classList.add("hover");
        tip.innerHTML = `<div class="tip-date">${p.vintage} 빈티지</div><div>차트 점수 <b>${p.score}</b></div>${onSale[p.vintage] ? `<div>판매 중: <b>${escH(onSale[p.vintage])}</b></div>` : ""}`;
        tip.classList.remove("hidden");
        tip.style.left = `${Math.max(4, Math.min(x0 + w + 6, width - tip.offsetWidth - 4))}px`;
        tip.style.top = `${m.top}px`;
      });
      hitR.addEventListener("mouseleave", () => {
        bar.classList.remove("hover");
        tip.classList.add("hidden");
      });
    });
  }

  /** Regions x vintages heat table (exact score printed in every cell). */
  function vintageHeatTable(charts, { from = 2000, to = 2024, highlight = null } = {}) {
    const years = [];
    for (let yv = to; yv >= from; yv--) years.push(yv);
    const head = `<tr><th class="sticky-col">산지</th>${years.map((yv) => `<th class="${yv === highlight ? "hl" : ""}">'${String(yv).slice(2)}</th>`).join("")}</tr>`;
    const rows = charts
      .map((c) => {
        const by = Object.fromEntries(c.points.map((p) => [p.vintage, p.score]));
        const cells = years
          .map((yv) => {
            const s = by[yv];
            if (!s) return `<td class="na">·</td>`;
            const dark = s >= 93;
            return `<td style="background:${seqColor(s)};color:${dark ? "#fff" : "#1e1916"}" title="${escH(c.label)} ${yv}: ${s}점">${s}</td>`;
          })
          .join("");
        return `<tr><th class="sticky-col">${escH(c.label)}</th>${cells}</tr>`;
      })
      .join("");
    return `<div class="heat-wrap"><table class="heat-table"><thead>${head}</thead><tbody>${rows}</tbody></table></div>`;
  }

  /** Smooth path through points (Catmull-Rom → cubic Bézier), gaps start a new segment. */
  function smoothPath(pts, yMin = -Infinity, yMax = Infinity) {
    // Control points are clamped to the plot, so the curve (inside their hull) never leaves it
    const cy = (v) => Math.max(yMin, Math.min(yMax, v));
    let d = "";
    let seg = [];
    const flush = () => {
      if (!seg.length) return;
      d += `M${seg[0][0].toFixed(1)},${seg[0][1].toFixed(1)}`;
      for (let i = 0; i < seg.length - 1; i++) {
        const p0 = seg[i - 1] || seg[i];
        const p1 = seg[i];
        const p2 = seg[i + 1];
        const p3 = seg[i + 2] || p2;
        const c1x = p1[0] + (p2[0] - p0[0]) / 6;
        const c1y = cy(p1[1] + (p2[1] - p0[1]) / 6);
        const c2x = p2[0] - (p3[0] - p1[0]) / 6;
        const c2y = cy(p2[1] - (p3[1] - p1[1]) / 6);
        d += `C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
      }
      seg = [];
    };
    pts.forEach((p) => (p ? seg.push(p) : flush()));
    flush();
    return d;
  }

  /**
   * Regional vintage scores as lines, one per selected region, scrollable sideways.
   * charts: [{key,label,points:[{vintage,score}]}] (already selected, colour order fixed by caller)
   * focus: the highlighted vintage (dashed line); onFocus(year) on click.
   */
  function vintageLines(container, charts, { colors = SERIES, focus = null, onFocus = null, from = 1995, to = 2024 } = {}) {
    container.innerHTML = "";
    if (!charts.length) {
      container.innerHTML = `<p class="muted small">위에서 비교할 산지를 하나 이상 고르세요.</p>`;
      return;
    }
    const years = [];
    for (let yv = from; yv <= to; yv++) years.push(yv);
    const colW = 34;
    const m = { top: 30, right: 22, bottom: 30, left: 36 };
    const width = Math.max(container.clientWidth || 640, m.left + m.right + colW * (years.length - 1));
    const height = 300;
    const iw = width - m.left - m.right;
    const ih = height - m.top - m.bottom;
    const all = charts.flatMap((c) => c.points.filter((p) => p.vintage >= from && p.vintage <= to).map((p) => p.score));
    const lo = Math.max(70, Math.floor((Math.min(...all) - 2) / 3) * 3);
    const hi = 100;
    const x = (yv) => m.left + ((yv - from) / (to - from)) * iw;
    const y = (v) => m.top + ih - ((v - lo) / (hi - lo)) * ih;

    const scroller = document.createElement("div");
    scroller.className = "vl-scroll";
    container.appendChild(scroller);
    const svg = el("svg", { width, height, viewBox: `0 0 ${width} ${height}`, class: "vintage-lines", role: "img", "aria-label": "산지별 빈티지 점수 비교" }, scroller);
    for (let v = lo; v <= hi; v += 3) {
      const yy = y(Math.min(v, hi));
      el("line", { x1: m.left, x2: m.left + iw, y1: yy, y2: yy, class: "grid" }, svg);
      const tx = el("text", { x: m.left - 8, y: yy + 4, class: "axis", "text-anchor": "end" }, svg);
      tx.textContent = Math.min(v, hi);
    }
    years.forEach((yv) => {
      const tx = el("text", { x: x(yv), y: height - 8, class: yv === focus ? "axis axis-strong" : "axis", "text-anchor": "middle" }, svg);
      tx.textContent = yv % 5 === 0 || yv === focus ? yv : `'${String(yv).slice(2)}`;
    });
    if (focus) {
      el("line", { x1: x(focus), x2: x(focus), y1: m.top - 6, y2: m.top + ih, class: "vl-focus" }, svg);
      const ft = el("text", { x: x(focus), y: m.top - 9, class: "vl-focus-label", "text-anchor": "middle" }, svg);
      ft.textContent = `${focus} VINTAGE`;
    }
    charts.forEach((c, i) => {
      const color = colors[i % colors.length];
      const by = Object.fromEntries(c.points.map((p) => [p.vintage, p.score]));
      const pts = years.map((yv) => (by[yv] ? [x(yv), y(by[yv])] : null));
      el("path", { d: smoothPath(pts, m.top, m.top + ih), fill: "none", stroke: color, "stroke-width": 2.2, "stroke-linecap": "round" }, svg);
      years.forEach((yv) => {
        if (!by[yv]) return;
        const isF = yv === focus;
        el("circle", { cx: x(yv), cy: y(by[yv]), r: isF ? 5 : 3.2, fill: "#fff", stroke: color, "stroke-width": isF ? 2.5 : 1.8 }, svg);
      });
    });

    // hover tooltip + click to focus a vintage
    const tip = document.createElement("div");
    tip.className = "chart-tip hidden";
    scroller.style.position = "relative";
    scroller.appendChild(tip);
    years.forEach((yv) => {
      const hitR = el("rect", { x: x(yv) - colW / 2, y: m.top - 10, width: colW, height: ih + 34, fill: "transparent", class: "vl-hit" }, svg);
      hitR.addEventListener("mouseenter", () => {
        const rows = charts
          .map((c, i) => {
            const p = c.points.find((pp) => pp.vintage === yv);
            return p ? `<div><i style="background:${colors[i % colors.length]}"></i>${escH(c.label)} <b>${p.score}</b></div>` : "";
          })
          .join("");
        tip.innerHTML = `<div class="tip-date">${yv} 빈티지</div>${rows}`;
        tip.classList.remove("hidden");
        tip.style.left = `${Math.max(4, Math.min(x(yv) + 14, width - tip.offsetWidth - 4))}px`;
        tip.style.top = `${m.top}px`;
      });
      hitR.addEventListener("mouseleave", () => tip.classList.add("hidden"));
      if (onFocus) hitR.addEventListener("click", () => onFocus(yv));
    });
    // start scrolled to the focused (or latest) vintage
    requestAnimationFrame(() => {
      const target = x(focus || to) - scroller.clientWidth * 0.7;
      scroller.scrollLeft = Math.max(0, target);
    });
  }

  window.WRCharts = { sparkline, lineChart, vintageBars, vintageHeatTable, vintageLines, seqColor, SERIES, shortKrw };
})();
