(() => {
  let metadata = null;
  let viewMode = "buyer";
  let clarificationRound = 0;
  let lastResponse = null;
  let gisData = null;
  let gisSummary = null;
  let gisZoom = "urban";
  let gisLayer = "price"; // "price" | "hospital" | "school"
  let nextSlot = "a";
  let ragSources = [];

  const SVG_NS = "http://www.w3.org/2000/svg";
  const COS_LAT = Math.cos((24.2 * Math.PI) / 180);
  const CHOROPLETH = ["#ccece6", "#8fd3c8", "#4eb3a8", "#1d857e", "#0c4a5a"];
  const CHOROPLETH_HOSP = ["#fee2e2", "#fca5a5", "#f87171", "#dc2626", "#7f1d1d"];
  const CHOROPLETH_SCHOOL = ["#fef3c7", "#fde68a", "#fbbf24", "#d97706", "#78350f"];
  const COLOR_DEFAULT = "#c8dde0";
  const COLOR_SPARSE = "#cbd5e1";

  const SOURCE_FRIENDLY_NAMES = {
    "RAG-MVP-01-MOI-LVR-FAQ": "內政部實價登錄常見問題（車位、單價、屋齡）",
    "RAG-MVP-02-TAICHUNG-103038-CATALOG": "臺中市實價登錄資料說明與欄位清單",
    "RAG-MVP-03-OGL-V1": "政府開放資料授權條款",
    "RAG-MVP-04-MOI-PLVR-TERMS": "內政部全國批次下載申請說明",
    "RAG-LAW-05-INCOME-TAX": "所得稅法（含房地合一稅）",
    "RAG-LAW-06-LAND-TAX": "土地稅法（土增稅、地價稅）",
    "RAG-LAW-07-DEED-TAX": "契稅條例",
    "RAG-LAW-08-HOUSE-TAX": "房屋稅條例",
    "RAG-LAW-09-AVG-LAND-RIGHTS": "平均地權條例（預售屋／實價制度）",
    "RAG-POL-10-CBC-CREDIT": "中央銀行不動產貸款總體審慎措施",
    "RAG-POL-11-MOI-LVR2": "內政部實價登錄 2.0 新制專區",
  };

  const $ = (id) => document.getElementById(id);

  function fmtNtd(v) {
    if (v === null || v === undefined) return "—";
    return "NT$" + Number(v).toLocaleString("zh-TW");
  }

  function fmtWan(v) {
    if (v === null || v === undefined) return "—";
    return (Number(v) / 10000).toLocaleString("zh-TW", { maximumFractionDigits: 1 }) + " 萬";
  }

  function fmtPct(v) {
    if (v === null || v === undefined) return "—";
    return (Number(v) * 100).toFixed(1) + "%";
  }

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k === "style") node.setAttribute("style", v);
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("data-")) node.setAttribute(k, v);
      else node[k] = v;
    }
    for (const child of children) {
      if (typeof child === "string") node.appendChild(document.createTextNode(child));
      else if (child) node.appendChild(child);
    }
    return node;
  }

  function populateSelect(selectEl, items, getVal, getLabel) {
    for (const item of items) {
      selectEl.appendChild(el("option", { value: getVal(item), text: getLabel(item) }));
    }
  }

  function renderLimitations(list) {
    const ul = $("limitations-list");
    ul.innerHTML = "";
    const replacements = [
      ["DESCRIPTIVE_ONLY（", "（"],
      ["）為「", "）為「"],
      ["UNKNOWN", "尚未經官方正式確認"],
      ["（詳見各區 unknown_blank_remark_n 品質旗標）", "（請留意各區「未填寫備註」筆數）"],
    ];
    for (const raw of list || []) {
      let item = raw;
      for (const [k, v] of replacements) item = item.split(k).join(v);
      ul.appendChild(el("li", { text: item }));
    }
  }

  function setStatusPill(text, variant) {
    const pill = $("status-pill");
    if (!text) {
      pill.className = "pill hidden";
      return;
    }
    pill.textContent = text;
    pill.className = `pill pill-${variant}`;
  }

  function applyParsedToForm(parsed) {
    if (parsed.districts && parsed.districts.length >= 1) $("district-a").value = parsed.districts[0];
    if (parsed.districts && parsed.districts.length >= 2) $("district-b").value = parsed.districts[1];
    if (parsed.budget_ntd !== null) $("budget-ntd").value = parsed.budget_ntd;
    if (parsed.building_type) $("building-type").value = parsed.building_type;
    if (parsed.rooms !== null) $("rooms").value = parsed.rooms;
    if (parsed.parking) $("parking").value = parsed.parking;
    if (parsed.area_min_m2 !== null) $("area-min").value = parsed.area_min_m2;
    if (parsed.area_max_m2 !== null) $("area-max").value = parsed.area_max_m2;
  }

  function renderWarnings(container, warnings) {
    if (!warnings || warnings.length === 0) return;
    const ul = el("ul", {}, warnings.map((w) => el("li", {
      text: w
        .replace(/UNKNOWN/g, "尚未經官方正式確認")
        .replace(/MIN_N = (\d+)/g, "至少 $1 筆")
        .replace(/CP01 Evidence Gate 白名單目前僅鎖定 115q3/g, "完整自動數字核對目前僅套用於 115 年第 3 季")
        .replace(/SPECIAL_REMARK 規則/g, "特殊交易過濾規則"),
    })));
    container.appendChild(el("div", { class: "alert alert-warn" }, [el("strong", { text: "提示與注意事項" }), ul]));
  }

  function renderCitedResponse(data) {
    const body = $("result-body");
    body.innerHTML = "";
    const isSparse = data.comparison_status === "INSUFFICIENT_SAMPLE";
    setStatusPill(
      isSparse ? `樣本數偏少（未滿 ${data.min_n_gate} 筆）` : "僅供歷史參考（非估價）",
      isSparse ? "warn" : "ok"
    );
    $("result-heading").textContent =
      viewMode === "analyst"
        ? "比較結果｜各區統計與篩選過程"
        : "比較結果｜符合條件的歷史成交統計";

    renderWarnings(body, data.warnings);

    const f = data.applied_filters;
    const relLabel = data.release_display || data.release_key || "115q3";
    const filterSummary = `[${relLabel}] ${f.districts[0]} vs ${f.districts[1]} · ${f.rooms} 房 · ${f.building_type} · ${
      f.parking === "with" ? "含車位" : "不含車位"
    } · 登記面積 ${f.area_min_m2}–${f.area_max_m2} m² · 預算 ${fmtNtd(f.budget_ntd)}（單一期別，未套用日期篩選）`;
    body.appendChild(el("p", { class: "field-label", text: "實際套用條件：" + filterSummary }));

    const sides = [data.results.left, data.results.right];
    const maxN = Math.max(...sides.map((s) => s.n), 1);

    for (const s of sides) {
      const totalPct = (s.n / maxN) * 100;
      const budgetPct = (s.at_or_below_budget_n / maxN) * 100;
      const shareText = s.meets_min_n
        ? `預算內（≤ ${fmtWan(f.budget_ntd)}）：${s.at_or_below_budget_n} / ${s.n} 筆（${fmtPct(s.budget_share)}）`
        : `預算內（≤ ${fmtWan(f.budget_ntd)}）：${s.at_or_below_budget_n} / ${s.n} 筆（樣本少於 ${data.min_n_gate} 筆，不顯示比例）`;
      const block = el("div", { class: "district-bar-block" }, [
        el("div", { class: "district-bar-head" }, [
          el("span", { class: "district-name", text: s.district }),
          el("span", { class: "district-count", text: `符合條件共 ${s.n} 筆` }),
        ]),
        el("div", { class: "bar-track" }, [
          el("div", { class: "bar-total", style: `width:${totalPct.toFixed(1)}%` }),
          el("div", { class: "bar-budget", style: `width:${budgetPct.toFixed(1)}%` }),
        ]),
        el("div", { class: "bar-sub" }, [
          el("span", { text: shareText }),
          el("span", { text: `未填寫備註：${s.unknown_blank_remark_n} 筆（無法自動排除特殊交易）` }),
        ]),
      ]);
      body.appendChild(block);
    }

    // Price distribution box (P25 / median / P75) — pre-budget cohort
    const distBox = el("div", { class: "dist-box" }, [
      el("h4", { text: "成交總價區間（依預算篩選前）：低標 25% ／ 中間價 ／ 高標 75%（黃線為您的預算）" }),
    ]);
    const validPrices = [f.budget_ntd];
    for (const s of sides) {
      if (s.p25_total_ntd) validPrices.push(s.p25_total_ntd, s.median_total_ntd, s.p75_total_ntd);
    }
    const minP = Math.min(...validPrices) * 0.9;
    const maxP = Math.max(...validPrices) * 1.1;
    const spanP = Math.max(maxP - minP, 1);

    for (const s of sides) {
      if (!s.meets_min_n || s.median_total_ntd === null) {
        distBox.appendChild(
          el("div", { class: "range-row" }, [
            el("strong", { text: s.district }),
            el("span", { class: "field-label", text: `僅 ${s.n} 筆（少於 ${data.min_n_gate} 筆，暫不顯示價格區間）` }),
            el("span", { text: "—" }),
          ])
        );
        continue;
      }
      const leftPct = ((s.p25_total_ntd - minP) / spanP) * 100;
      const widthPct = Math.max(((s.p75_total_ntd - s.p25_total_ntd) / spanP) * 100, 1.5);
      const medPct = ((s.median_total_ntd - minP) / spanP) * 100;
      const budPct = ((f.budget_ntd - minP) / spanP) * 100;
      const track = el("div", { class: "range-track" }, [
        el("div", { class: "range-iqr", style: `left:${leftPct.toFixed(1)}%;width:${widthPct.toFixed(1)}%` }),
        el("div", { class: "range-median", style: `left:${medPct.toFixed(1)}%` }),
        el("div", { class: "range-budget-line", style: `left:${budPct.toFixed(1)}%`, title: `預算 ${fmtNtd(f.budget_ntd)}` }),
      ]);
      distBox.appendChild(
        el("div", { class: "range-row" }, [
          el("strong", { text: s.district }),
          track,
          el("span", { text: `${fmtWan(s.p25_total_ntd)} / ${fmtWan(s.median_total_ntd)} / ${fmtWan(s.p75_total_ntd)}` }),
        ])
      );
    }
    body.appendChild(distBox);

    // Analyst view: add screening funnel table
    if (viewMode === "analyst") {
      const funnelBox = el("div", { class: "dist-box" }, [
        el("h4", { text: "篩選漏斗（各階段排除與剩餘筆數）" }),
      ]);
      const table = el("table", { class: "stats-table" });
      const thead = el("thead", {}, [
        el("tr", {}, [
          el("th", { text: "篩選階段" }),
          el("th", { class: "num", text: `${sides[0].district} 剩餘` }),
          el("th", { class: "num", text: `${sides[1].district} 剩餘` }),
        ]),
      ]);
      const tbody = el("tbody");
      const maxLen = Math.max(sides[0].funnel.length, sides[1].funnel.length);
      for (let i = 0; i < maxLen; i++) {
        const lStep = sides[0].funnel[i];
        const rStep = sides[1].funnel[i];
        const label = (lStep || rStep).label;
        tbody.appendChild(
          el("tr", {}, [
            el("td", { text: i === 0 ? "行政區全檔筆數" : label }),
            el("td", { class: "num", text: lStep ? `${lStep.remaining_n}${lStep.excluded_n ? ` (-${lStep.excluded_n})` : ""}` : "—" }),
            el("td", { class: "num", text: rStep ? `${rStep.remaining_n}${rStep.excluded_n ? ` (-${rStep.excluded_n})` : ""}` : "—" }),
          ])
        );
      }
      table.appendChild(thead);
      table.appendChild(tbody);
      funnelBox.appendChild(table);
      body.appendChild(funnelBox);
    }

    // Cross-release trend section (loaded on demand; NEVER pools across years)
    const trendBox = el("div", { class: "dist-box", id: "trend-box" });
    const trendBtn = el("button", {
      type: "button",
      class: "btn btn-secondary btn-sm",
      text: "載入 110–115 Q3 跨期趨勢（不跨年混算）",
    });
    const trendContent = el("div", { id: "trend-content" });
    trendBtn.addEventListener("click", async () => {
      trendBtn.disabled = true;
      trendBtn.textContent = "載入各期資料並獨立計算中…";
      try {
        const res = await fetch("/api/trend", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data.applied_filters),
        });
        const tdata = await res.json();
        renderTrendContent(trendContent, tdata);
        trendBtn.textContent = "重新計算跨期趨勢";
      } catch (_err) {
        trendContent.textContent = "無法載入跨期趨勢，請稍後再試。";
        trendBtn.textContent = "重試載入跨期趨勢";
      } finally {
        trendBtn.disabled = false;
      }
    });
    trendBox.appendChild(
      el("div", { class: "row-between" }, [
        el("h4", { style: "margin:0", text: "同區跨期趨勢並列檢視（各期獨立計算）" }),
        trendBtn,
      ])
    );
    trendBox.appendChild(trendContent);
    body.appendChild(trendBox);

    // Evidence Gate & Audit Trace summary (plain wording; hashes tucked inside collapsible details)
    const gateEl = $("gate-summary");
    if (gateEl && data.evidence_gate) {
      const g = data.evidence_gate;
      gateEl.innerHTML = "";
      gateEl.className = g.status === "VALIDATED_DESCRIPTIVE" ? "gate-summary" : "gate-summary gate-warn";
      let headline = "";
      if (g.status === "VALIDATED_DESCRIPTIVE") {
        headline = `✅ 數據核對通過：共自動核實 ${g.validated_claims_count} 項統計數字，皆與官方原始資料一致。`;
      } else if (g.status === "SKIPPED_NON_PINNED_RELEASE") {
        headline = "ℹ️ 歷史期別參考：此份資料已完成檔案完整性檢查；完整自動數字核對目前僅套用於 115 年第 3 季。";
      } else {
        headline = `⚠️ 部分區域樣本偏少：已核實 ${g.validated_claims_count} 項筆數，少於 ${data.min_n_gate} 筆之區域不顯示中位數。`;
      }
      gateEl.appendChild(el("strong", { text: headline }));
      if (data.audit_trace && data.audit_trace.length) {
        const det = el("details", { class: "trace-details" }, [
          el("summary", { text: `查看技術驗證紀錄與編號（供查核用，共 ${data.audit_trace.length} 筆）` }),
          el("p", {
            class: "field-label",
            style: "margin:4px 0",
            text: `驗證碼：${g.response_hash} ｜ 領域規則審核：${g.domain_gates_review_status === "OPEN" ? "尚未定案" : g.domain_gates_review_status}`,
          }),
          el(
            "ul",
            { class: "trace-list" },
            data.audit_trace.map((ev) =>
              el("li", {
                text: `步驟 ${ev.sequence + 1}：${ev.kind} | 雜湊=${String(ev.event_hash || "").slice(0, 12)} | ${ev.at}`,
              })
            )
          ),
        ]);
        gateEl.appendChild(det);
      }
    }

    // Provenance & trace
    const prov = data.provenance;
    const provEl = $("provenance-body");
    provEl.innerHTML = "";
    provEl.appendChild(
      el("span", { text: `來源：${prov.catalog_title} ｜ 授權：${prov.license} ｜ ` })
    );
    provEl.appendChild(el("a", { href: prov.catalog_url, target: "_blank", rel: "noopener", text: "前往政府資料開放平臺查看" }));
    provEl.appendChild(el("br"));
    provEl.appendChild(
      el("span", { text: `檔案指紋 (SHA-256)：${prov.sha256.slice(0, 20)}… ｜ 規則版本：${prov.rule_version}` })
    );
    $("footer-trace").textContent = `查詢編號：${data.trace_id}`;
    renderLimitations(data.limitations);
  }

  function renderTrendContent(container, tdata) {
    container.innerHTML = "";
    if (!tdata || tdata.status !== "ok" || !tdata.releases || !tdata.releases.length) {
      container.appendChild(el("p", { class: "field-label", text: (tdata && tdata.message) || "無可用跨期資料。" }));
      return;
    }
    const dists = tdata.districts;
    const rels = tdata.releases;
    const colors = ["#0c4a5a", "#d97706"];

    // Collect valid medians + budget for Y-axis scaling
    const vals = [tdata.budget_ntd];
    for (const d of dists) {
      for (const pt of tdata.series[d]) {
        if (pt.meets_min_n && pt.median_total_ntd !== null) vals.push(pt.median_total_ntd);
      }
    }
    const minY = Math.min(...vals) * 0.88;
    const maxY = Math.max(...vals) * 1.1;
    const spanY = Math.max(maxY - minY, 1);

    const W = 540, H = 190, padL = 52, padR = 16, padT = 18, padB = 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const xAt = (i) => (rels.length === 1 ? padL + plotW / 2 : padL + (i / (rels.length - 1)) * plotW);
    const yAt = (v) => padT + plotH - ((v - minY) / spanY) * plotH;

    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("class", "trend-svg");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "同區跨期中間價趨勢圖（各期獨立計算）");

    // Horizontal gridlines (3)
    for (let k = 0; k <= 2; k++) {
      const v = minY + (k / 2) * spanY;
      const y = yAt(v);
      const gl = document.createElementNS(SVG_NS, "line");
      gl.setAttribute("x1", padL); gl.setAttribute("x2", W - padR);
      gl.setAttribute("y1", y.toFixed(1)); gl.setAttribute("y2", y.toFixed(1));
      gl.setAttribute("stroke", "#e2e8f0"); gl.setAttribute("stroke-width", "1");
      svg.appendChild(gl);
      const lbl = document.createElementNS(SVG_NS, "text");
      lbl.setAttribute("x", padL - 6); lbl.setAttribute("y", (y + 3).toFixed(1));
      lbl.setAttribute("text-anchor", "end"); lbl.setAttribute("font-size", "9"); lbl.setAttribute("fill", "#64748b");
      lbl.textContent = fmtWan(v).replace(" 萬", "萬");
      svg.appendChild(lbl);
    }

    // Vertical divider between annual (110-114) and quarterly (115q1-q3)
    const firstQ = rels.findIndex((r) => r.includes("q"));
    if (firstQ > 0) {
      const vx = (xAt(firstQ - 1) + xAt(firstQ)) / 2;
      const vl = document.createElementNS(SVG_NS, "line");
      vl.setAttribute("x1", vx.toFixed(1)); vl.setAttribute("x2", vx.toFixed(1));
      vl.setAttribute("y1", padT); vl.setAttribute("y2", H - padB);
      vl.setAttribute("stroke", "#94a3b8"); vl.setAttribute("stroke-dasharray", "3 3");
      svg.appendChild(vl);
      const tag = document.createElementNS(SVG_NS, "text");
      tag.setAttribute("x", vx.toFixed(1)); tag.setAttribute("y", padT - 5);
      tag.setAttribute("text-anchor", "middle"); tag.setAttribute("font-size", "8.5"); tag.setAttribute("fill", "#64748b");
      tag.textContent = "← 全年檔 ｜ 季檔 →";
      svg.appendChild(tag);
    }

    // Budget dashed line
    const by = yAt(tdata.budget_ntd);
    const bl = document.createElementNS(SVG_NS, "line");
    bl.setAttribute("x1", padL); bl.setAttribute("x2", W - padR);
    bl.setAttribute("y1", by.toFixed(1)); bl.setAttribute("y2", by.toFixed(1));
    bl.setAttribute("stroke", "#f59e0b"); bl.setAttribute("stroke-dasharray", "4 3"); bl.setAttribute("stroke-width", "1.4");
    svg.appendChild(bl);

    // X-axis labels
    const firstSeries = tdata.series[dists[0]];
    firstSeries.forEach((pt, i) => {
      const xl = document.createElementNS(SVG_NS, "text");
      xl.setAttribute("x", xAt(i).toFixed(1)); xl.setAttribute("y", H - 10);
      xl.setAttribute("text-anchor", "middle"); xl.setAttribute("font-size", "9"); xl.setAttribute("fill", "#475569");
      xl.textContent = pt.short_label;
      svg.appendChild(xl);
    });

    // Series lines (break segments across n < 20 gaps) & dots
    dists.forEach((d, di) => {
      const color = colors[di % colors.length];
      let pathD = "";
      tdata.series[d].forEach((pt, i) => {
        if (pt.meets_min_n && pt.median_total_ntd !== null) {
          const x = xAt(i).toFixed(1), y = yAt(pt.median_total_ntd).toFixed(1);
          pathD += (pathD && !pathD.endsWith(" ") ? "L" : "M") + `${x},${y}`;
          const c = document.createElementNS(SVG_NS, "circle");
          c.setAttribute("cx", x); c.setAttribute("cy", y); c.setAttribute("r", "3.6");
          c.setAttribute("fill", color); c.setAttribute("stroke", "#fff"); c.setAttribute("stroke-width", "1.2");
          const ttl = document.createElementNS(SVG_NS, "title");
          ttl.textContent = `${d} ${pt.short_label}：中間價 ${fmtWan(pt.median_total_ntd)}（${pt.n} 筆）`;
          c.appendChild(ttl);
          svg.appendChild(c);
        } else {
          if (pathD && !pathD.endsWith(" ")) pathD += " ";
        }
      });
      if (pathD.trim()) {
        const pl = document.createElementNS(SVG_NS, "path");
        pl.setAttribute("d", pathD.trim()); pl.setAttribute("fill", "none");
        pl.setAttribute("stroke", color); pl.setAttribute("stroke-width", "2.2");
        svg.insertBefore(pl, svg.querySelector("circle"));
      }
    });
    container.appendChild(svg);

    // Legend
    const leg = el("div", { class: "trend-legend" });
    dists.forEach((d, di) => {
      leg.appendChild(el("span", {}, [el("span", { class: "swatch", style: `background:${colors[di % colors.length]}` }), d]));
    });
    leg.appendChild(el("span", {}, [el("span", { class: "swatch", style: "background:#f59e0b" }), `預算 ${fmtWan(tdata.budget_ntd)}`]));
    container.appendChild(leg);

    // Side-by-side compact table
    const table = el("table", { class: "stats-table" });
    table.appendChild(
      el("thead", {}, [
        el("tr", {}, [
          el("th", { text: "期別（單位）" }),
          ...dists.map((d) => el("th", { class: "num", text: `${d} 中間價（筆數）` })),
        ]),
      ])
    );
    const tbody = el("tbody");
    rels.forEach((rkey, i) => {
      const refPt = tdata.series[dists[0]][i];
      const kind = refPt.period_kind === "annual" ? "全年" : "季檔";
      tbody.appendChild(
        el("tr", {}, [
          el("td", { text: `${refPt.short_label}（${kind}）` }),
          ...dists.map((d) => {
            const pt = tdata.series[d][i];
            const txt = pt.meets_min_n ? `${fmtWan(pt.median_total_ntd)}（${pt.n} 筆）` : `—（${pt.n} 筆，不足 ${tdata.min_n}）`;
            return el("td", { class: "num", text: txt });
          }),
        ])
      );
    });
    table.appendChild(tbody);
    container.appendChild(table);
    container.appendChild(el("p", { class: "hint-text", text: tdata.note }));
  }

  function renderClarification(data) {
    clarificationRound = data.clarification_round;
    const body = $("result-body");
    body.innerHTML = "";
    setStatusPill(`需要補問（第 ${data.clarification_round} / ${data.max_clarification_rounds} 輪）`, "info");
    if (data.parsed_so_far) applyParsedToForm(data.parsed_so_far);
    renderWarnings(body, data.warnings);
    const ul = el("ul", {}, data.questions.map((q) => el("li", { text: q })));
    body.appendChild(el("div", { class: "alert alert-info" }, [el("strong", { text: data.message }), ul]));
    $("footer-trace").textContent = `查詢編號：${data.trace_id}`;
  }

  function renderSafeFailure(data) {
    const body = $("result-body");
    body.innerHTML = "";
    setStatusPill("已停止查詢", "err");
    const box = el("div", { class: "alert alert-err" }, [
      el("strong", { text: "系統已安全停止（未輸出價格數字）" }),
      el("p", { text: data.message, style: "margin:6px 0 0" }),
    ]);
    if (data.suggestions && data.suggestions.length) {
      box.appendChild(el("ul", {}, data.suggestions.map((s) => el("li", { text: s }))));
    }
    body.appendChild(box);
    $("footer-trace").textContent = `查詢編號：${data.trace_id}`;
  }

  function proj(lon, lat) {
    return [lon * COS_LAT * 1000, -lat * 1000];
  }

  function ringsToPath(geom) {
    const polys = geom.type === "Polygon" ? [geom.coordinates] : geom.coordinates;
    const parts = [];
    for (const poly of polys) {
      for (const ring of poly) {
        if (!ring.length) continue;
        const [x0, y0] = proj(ring[0][0], ring[0][1]);
        let d = `M${x0.toFixed(2)},${y0.toFixed(2)}`;
        for (let i = 1; i < ring.length; i++) {
          const [xi, yi] = proj(ring[i][0], ring[i][1]);
          d += `L${xi.toFixed(2)},${yi.toFixed(2)}`;
        }
        parts.push(d + "Z");
      }
    }
    return parts.join(" ");
  }

  function getDistrictFill(name) {
    if (gisLayer === "hospital" && gisData && gisData.district_context) {
      const ctx = gisData.district_context[name];
      if (!ctx) return COLOR_SPARSE;
      const total = ctx.medical_center + ctx.regional_hospital + ctx.district_hospital;
      if (total === 0) return "#f1f5f9";
      const maxH = Math.max(
        1,
        ...Object.values(gisData.district_context).map((c) => c.medical_center + c.regional_hospital + c.district_hospital)
      );
      const idx = Math.min(CHOROPLETH_HOSP.length - 1, Math.floor((total / maxH) * (CHOROPLETH_HOSP.length - 0.01)));
      return CHOROPLETH_HOSP[idx];
    }
    if (gisLayer === "school" && gisData && gisData.district_context) {
      const ctx = gisData.district_context[name];
      if (!ctx) return COLOR_SPARSE;
      const total = ctx.elementary_school + ctx.junior_high_school + ctx.senior_high_school;
      if (total === 0) return "#f1f5f9";
      const maxS = Math.max(
        1,
        ...Object.values(gisData.district_context).map((c) => c.elementary_school + c.junior_high_school + c.senior_high_school)
      );
      const idx = Math.min(CHOROPLETH_SCHOOL.length - 1, Math.floor((total / maxS) * (CHOROPLETH_SCHOOL.length - 0.01)));
      return CHOROPLETH_SCHOOL[idx];
    }
    if (!gisSummary || gisSummary.status !== "ok") return COLOR_DEFAULT;
    const info = gisSummary.districts[name];
    if (!info || !info.meets_min_n || info.median_total_ntd === null) return COLOR_SPARSE;
    const lo = gisSummary.median_min_ntd;
    const hi = gisSummary.median_max_ntd;
    if (lo === null || hi === null || hi === lo) return CHOROPLETH[2];
    const t = Math.max(0, Math.min(1, (info.median_total_ntd - lo) / (hi - lo)));
    const idx = Math.min(CHOROPLETH.length - 1, Math.floor(t * CHOROPLETH.length));
    return CHOROPLETH[idx];
  }

  function renderGisContextInfo() {
    const box = $("gis-context-info");
    if (!box || !gisData || !gisData.district_context) return;
    box.innerHTML = "";
    const da = $("district-a").value;
    const db = $("district-b").value;
    const selected = [da, db].filter((d) => d && gisData.district_context[d]);
    if (selected.length) {
      box.appendChild(el("div", { class: "ctx-title", text: "已選區域醫療與學校家數（健保署／115學年）" }));
      for (const name of selected) {
        const c = gisData.district_context[name];
        const h = c.medical_center + c.regional_hospital + c.district_hospital;
        const s = c.elementary_school + c.junior_high_school + c.senior_high_school;
        const mc = c.medical_center ? `含醫中${c.medical_center}` : `區${c.regional_hospital}/地${c.district_hospital}`;
        box.appendChild(
          el("div", { class: "ctx-line" }, [
            el("strong", { text: name }),
            el("span", { text: `醫院 ${h}（${mc}）｜學校 ${s}（小${c.elementary_school}/中${c.junior_high_school}/高${c.senior_high_school}）` }),
          ])
        );
      }
    } else if (gisData.district_context_totals) {
      const t = gisData.district_context_totals;
      const h = t.medical_center + t.regional_hospital + t.district_hospital;
      const s = t.elementary_school + t.junior_high_school + t.senior_high_school;
      box.appendChild(el("div", { class: "ctx-title", text: "全臺中醫療與學校總計（選區後顯示個別家數）" }));
      box.appendChild(
        el("div", { text: `醫院 ${h} 家（醫中 ${t.medical_center}／區域 ${t.regional_hospital}／地區 ${t.district_hospital}）` })
      );
      box.appendChild(
        el("div", { text: `學校 ${s} 所（國小 ${t.elementary_school}／國中 ${t.junior_high_school}／高中 ${t.senior_high_school}）` })
      );
    }
    box.classList.remove("hidden");
  }

  function setGisViewBox() {
    const svg = $("gis-svg");
    if (!svg) return;
    // Urban western basin vs full Taichung (including eastern Heping District)
    const [minLon, minLat, maxLon, maxLat] =
      gisZoom === "urban" ? [120.46, 23.99, 120.84, 24.31] : [120.44, 23.98, 121.46, 24.47];
    const [x1, y2] = proj(minLon, minLat);
    const [x2, y1] = proj(maxLon, maxLat);
    svg.setAttribute("viewBox", `${x1.toFixed(1)} ${y1.toFixed(1)} ${(x2 - x1).toFixed(1)} ${(y2 - y1).toFixed(1)}`);
  }

  function updateGisStylesAndLegend() {
    const svg = $("gis-svg");
    if (!svg || !gisData) return;
    const da = $("district-a").value;
    const db = $("district-b").value;
    svg.querySelectorAll("path.gis-district").forEach((path) => {
      const name = path.getAttribute("data-name");
      path.setAttribute("fill", getDistrictFill(name));
      path.classList.toggle("sel-a", name === da);
      path.classList.toggle("sel-b", name === db);
    });
    const legend = $("gis-legend");
    legend.innerHTML = "";
    if (gisLayer === "hospital" && gisData.district_context) {
      const maxH = Math.max(1, ...Object.values(gisData.district_context).map((c) => c.medical_center + c.regional_hospital + c.district_hospital));
      legend.appendChild(el("div", { class: "gis-legend-bar" }, CHOROPLETH_HOSP.map((c) => el("div", { style: `flex:1;background:${c}` }))));
      legend.appendChild(el("div", { class: "gis-legend-row" }, [el("span", { text: "1 家" }), el("span", { text: "健保特約醫院家數（區級）" }), el("span", { text: `${maxH} 家` })]));
    } else if (gisLayer === "school" && gisData.district_context) {
      const maxS = Math.max(1, ...Object.values(gisData.district_context).map((c) => c.elementary_school + c.junior_high_school + c.senior_high_school));
      legend.appendChild(el("div", { class: "gis-legend-bar" }, CHOROPLETH_SCHOOL.map((c) => el("div", { style: `flex:1;background:${c}` }))));
      legend.appendChild(el("div", { class: "gis-legend-row" }, [el("span", { text: "1 所" }), el("span", { text: "115 學年國中小高中家數" }), el("span", { text: `${maxS} 所` })]));
    } else if (gisSummary && gisSummary.status === "ok" && gisSummary.qualified_district_count > 0) {
      const bar = el("div", { class: "gis-legend-bar" }, CHOROPLETH.map((c) => el("div", { style: `flex:1;background:${c}` })));
      legend.appendChild(bar);
      legend.appendChild(
        el("div", { class: "gis-legend-row" }, [
          el("span", { text: `中間價 ${fmtWan(gisSummary.median_min_ntd)}` }),
          el("span", { text: `合格 ${gisSummary.qualified_district_count}/29 區` }),
          el("span", { text: fmtWan(gisSummary.median_max_ntd) }),
        ])
      );
      legend.appendChild(
        el("div", { class: "gis-legend-row" }, [
          el("span", {}, [el("span", { class: "swatch", style: `background:${COLOR_SPARSE}` }), `樣本少於 ${gisSummary.min_n} 筆（隱藏中間價）`]),
        ])
      );
    } else {
      legend.appendChild(el("span", { text: "點擊地圖可輪流選取地區 A（黑框）／B（橘框）" }));
    }
    legend.classList.remove("hidden");
    renderGisContextInfo();
  }

  function renderGisMap() {
    if (!gisData || !gisData.enabled) return;
    const card = $("gis-card");
    card.classList.remove("card-placeholder");
    card.classList.add("card-gis-active");
    const badge = $("gis-badge");
    badge.textContent = "僅顯示行政區（無精確門牌）";
    badge.className = "badge badge-teal";
    $("gis-zoom-toggle").classList.remove("hidden");
    if (gisData.district_context) $("gis-layer-row").classList.remove("hidden");
    $("gis-map-wrap").classList.remove("hidden");

    const svg = $("gis-svg");
    svg.innerHTML = "";
    const tooltip = $("gis-tooltip");
    setGisViewBox();

    const labelsToShow = new Set(["北屯區", "西屯區", "南屯區", "太平區", "大里區", "豐原區", "清水區", "沙鹿區", "烏日區", "霧峰區", "大甲區", "東勢區", "和平區"]);

    for (const feat of gisData.geojson.features) {
      const name = feat.properties.TOWNNAME;
      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute("d", ringsToPath(feat.geometry));
      path.setAttribute("class", "gis-district");
      path.setAttribute("data-name", name);
      path.addEventListener("mouseenter", () => {
        let base = "";
        if (gisSummary && gisSummary.status === "ok") {
          const info = gisSummary.districts[name];
          if (info && info.meets_min_n) {
            base = `${name}｜${info.n} 筆｜中間價 ${fmtWan(info.median_total_ntd)}｜預算內 ${info.at_or_below_budget_n} 筆`;
          } else if (info) {
            base = `${name}｜${info.n} 筆（少於 ${gisSummary.min_n} 筆，暫不顯示中間價）`;
          } else {
            base = name;
          }
        } else {
          base = `${name}（點擊選取為地區 ${nextSlot.toUpperCase()}）`;
        }
        const ctx = gisData && gisData.district_context ? gisData.district_context[name] : null;
        if (ctx) {
          const h = ctx.medical_center + ctx.regional_hospital + ctx.district_hospital;
          base += `\n醫院 ${h} 家（醫中${ctx.medical_center}/區${ctx.regional_hospital}/地${ctx.district_hospital}）｜學校：小${ctx.elementary_school}/中${ctx.junior_high_school}/高${ctx.senior_high_school}`;
        }
        tooltip.textContent = base;
        tooltip.style.whiteSpace = "pre-line";
        tooltip.classList.remove("hidden");
      });
      path.addEventListener("mouseleave", () => tooltip.classList.add("hidden"));
      path.addEventListener("click", () => {
        const da = $("district-a");
        const db = $("district-b");
        if (nextSlot === "a") {
          if (db.value === name) db.value = "";
          da.value = name;
          nextSlot = "b";
        } else {
          if (da.value === name) da.value = "";
          db.value = name;
          nextSlot = "a";
        }
        updateGisStylesAndLegend();
      });
      svg.appendChild(path);
    }

    for (const feat of gisData.geojson.features) {
      const name = feat.properties.TOWNNAME;
      if (!labelsToShow.has(name)) continue;
      const [lon, lat] = feat.properties.centroid;
      const [x, y] = proj(lon, lat);
      const t = document.createElementNS(SVG_NS, "text");
      t.setAttribute("x", x.toFixed(1));
      t.setAttribute("y", y.toFixed(1));
      t.setAttribute("class", "gis-label");
      t.textContent = name.replace("區", "");
      svg.appendChild(t);
    }
    updateGisStylesAndLegend();
  }

  async function refreshGisSummary(filters) {
    if (!gisData || !gisData.enabled) return;
    try {
      const res = await fetch("/api/gis/summary", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(filters),
      });
      const data = await res.json();
      if (data.status === "ok") {
        gisSummary = data;
        updateGisStylesAndLegend();
      }
    } catch (_err) {
      // Optional GIS failure must never invalidate core comparison
    }
  }

  function populateRagPassages(sourceId) {
    const pSel = $("rag-passage");
    pSel.innerHTML = "";
    const src = ragSources.find((s) => s.source_id === sourceId);
    if (!src) return;
    pSel.appendChild(el("option", { value: "", text: `— 請選擇要閱讀的段落（共 ${src.passage_count} 段）—` }));
    src.passages.forEach((p, idx) => {
      const tag = p.semantic_status === "UNKNOWN" ? "（欄位定義待確認）" : "";
      pSel.appendChild(el("option", { value: p.passage_id, text: `第 ${idx + 1} 段${tag}：${p.preview}` }));
    });
    $("rag-output").classList.add("hidden");
  }

  async function loadRagPassage() {
    const sid = $("rag-source").value;
    const pid = $("rag-passage").value;
    const asOf = $("rag-as-of").value;
    const box = $("rag-output");
    if (!sid || !pid) {
      box.classList.add("hidden");
      return;
    }
    box.textContent = "載入中…";
    box.classList.remove("hidden");
    try {
      const qs = asOf ? `?as_of=${encodeURIComponent(asOf)}` : "";
      const res = await fetch(`/api/rag/passage/${encodeURIComponent(sid)}/${encodeURIComponent(pid)}${qs}`);
      const data = await res.json();
      box.innerHTML = "";
      if (data.status === "ok" && data.passage) {
        const p = data.passage;
        box.appendChild(document.createTextNode(p.text));
        const meta = el("div", { class: "rag-meta" }, [
          document.createTextNode(
            `狀態：待團隊複核 ｜ 原文位置：第 ${p.start_offset}–${p.end_offset} 字 ｜ `
          ),
          el("a", { href: p.url, target: "_blank", rel: "noopener", text: "查看官方網頁" }),
        ]);
        box.appendChild(meta);
      } else {
        box.textContent = `檢索拒絕：${data.error_code || "UNKNOWN"}（${data.message || ""}）`;
      }
    } catch (_err) {
      box.textContent = "無法連線 RAG 檢索 API。";
    }
  }

  async function initRag() {
    try {
      const res = await fetch("/api/rag/sources");
      const data = await res.json();
      if (!data || !data.enabled) return;
      ragSources = data.sources || [];
      const card = $("rag-card");
      card.classList.remove("card-placeholder");
      card.classList.add("card-gis-active");
      const badge = $("rag-badge");
      badge.textContent = "待團隊複核";
      badge.className = "badge badge-warn";
      badge.style.background = "var(--amber-bg)";
      badge.style.color = "var(--amber-text)";
      $("rag-panel").classList.remove("hidden");

      const sSel = $("rag-source");
      sSel.innerHTML = "";
      for (const s of ragSources) {
        const friendly = SOURCE_FRIENDLY_NAMES[s.source_id] || s.title;
        sSel.appendChild(el("option", { value: s.source_id, text: `${friendly}（${s.passage_count} 段）` }));
      }
      if (ragSources.length) populateRagPassages(ragSources[0].source_id);
      sSel.addEventListener("change", () => populateRagPassages(sSel.value));
      $("rag-passage").addEventListener("change", loadRagPassage);
      $("rag-as-of").addEventListener("change", loadRagPassage);
    } catch (_err) {
      // Keep placeholder
    }
  }

  function renderXaiResult(data) {
    const box = $("xai-result");
    if (!box) return;
    box.innerHTML = "";
    box.classList.remove("hidden");

    if (data.status !== "provisional_estimate") {
      box.appendChild(el("div", { class: "xai-assump", text: data.message || "無法完成估價試算。" }));
      return;
    }

    const head = el("div", { class: "xai-price-head" }, [
      el("span", { class: "xai-price-main", text: fmtWan(data.predicted_total_ntd) }),
      el("span", { class: "xai-price-unit", text: `約 ${fmtWan(data.predicted_unit_ntd_per_ping)} / 坪` }),
    ]);
    box.appendChild(head);

    const [lo, hi] = data.mondrian_90_interval_ntd || [null, null];
    box.appendChild(
      el("div", {
        class: "xai-interval",
        text: `90% 合理預估區間（${data.mondrian_group}校準）：${fmtWan(lo)} ～ ${fmtWan(hi)}`,
      })
    );

    if (data.spatial_context) {
      const sp = data.spatial_context;
      const distLine = `最近捷運：${sp.nearest_mrt_name}（約 ${sp.dist_nearest_mrt_km} km）｜醫院：${sp.dist_nearest_hospital_km} km｜學校：${sp.dist_nearest_school_km} km`;
      const uncLine = `定位精度：${sp.tier_label}（誤差範圍約 ±${Number(sp.loc_uncertainty_m).toLocaleString("zh-TW")} 公尺，非單一門牌）`;
      box.appendChild(
        el("div", { class: "xai-spatial-box" }, [
          el("div", { class: "xai-spatial-dist", text: distLine }),
          el("div", { class: "xai-spatial-unc", text: uncLine }),
        ])
      );
    }

    const factors = data.top_factors || [];
    if (factors.length) {
      box.appendChild(el("div", { class: "xai-shap-title", text: "主要影響因素（AI 預測歸因，非因果）" }));
      const maxAbs = Math.max(...factors.map((f) => Math.abs(f.approx_ntd_impact || 0)), 1);
      const list = el("div", { class: "xai-shap-list" });
      for (const f of factors) {
        const imp = Number(f.approx_ntd_impact || 0);
        const dir = imp >= 0 ? "up" : "down";
        const pctWidth = Math.max(8, Math.min(100, Math.round((Math.abs(imp) / maxAbs) * 100)));
        const signStr = `${imp >= 0 ? "+" : ""}${(imp / 10000).toFixed(1)}萬`;
        list.appendChild(
          el("div", { class: "xai-shap-row" }, [
            el("span", { class: "xai-shap-label", text: f.label || f.feature, title: f.label || f.feature }),
            el("div", { class: "xai-shap-track" }, [
              el("div", { class: `xai-shap-bar ${dir}`, style: `width:${pctWidth}%` }),
            ]),
            el("span", { class: `xai-shap-val ${dir}`, text: signStr }),
          ])
        );
      }
      box.appendChild(list);
    }

    if (data.assumptions && data.assumptions.length) {
      box.appendChild(el("div", { class: "xai-assump", text: "註：" + data.assumptions.join("；") }));
    }
  }

  async function runXaiEstimate() {
    const btn = $("btn-xai-run");
    if (!btn) return;
    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = "計算中…";
    try {
      const payload = {
        district: $("xai-district").value,
        road_segment: $("xai-road") && $("xai-road").value.trim() ? $("xai-road").value.trim() : null,
        building_type: $("xai-btype").value,
        area_ping: parseFloat($("xai-area").value) || 35,
        age_years: $("xai-age").value !== "" ? parseFloat($("xai-age").value) : null,
        rooms: parseInt($("xai-rooms").value, 10) || 3,
        baths: parseInt($("xai-baths").value, 10) || 2,
        transfer_floor: parseInt($("xai-floor").value, 10) || 8,
        total_floors: parseInt($("xai-total-floors").value, 10) || 15,
        has_parking: Boolean($("xai-parking").checked),
      };
      const res = await fetch("/api/xai/estimate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      renderXaiResult(data);
    } catch (_err) {
      renderXaiResult({ status: "error", message: "無法連線 AI 試算介面，請確認後端服務。" });
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }

  function syncLeftToXai() {
    const da = $("district-a") ? $("district-a").value : "";
    if (da && $("xai-district")) $("xai-district").value = da;
    const bt = $("building-type") ? $("building-type").value : "";
    if (bt && $("xai-btype")) $("xai-btype").value = bt;
    const rm = $("rooms") ? $("rooms").value : "";
    if (rm !== "" && $("xai-rooms")) $("xai-rooms").value = rm;
    const pk = $("parking") ? $("parking").value : "";
    if (pk && $("xai-parking")) $("xai-parking").checked = pk !== "without_parking";
    const amin = $("area-min") && $("area-min").value ? parseFloat($("area-min").value) : null;
    const amax = $("area-max") && $("area-max").value ? parseFloat($("area-max").value) : null;
    if (amin || amax) {
      const midM2 = amin && amax ? (amin + amax) / 2 : (amin || amax);
      if ($("xai-area")) $("xai-area").value = (midM2 / 3.305785).toFixed(1);
    }
  }

  async function initXai() {
    const card = $("xai-card");
    if (!card) return;
    try {
      const res = await fetch("/api/xai/summary");
      const data = await res.json();
      const badge = $("xai-badge");
      const panel = $("xai-panel");
      const reason = $("xai-reason");
      if (!data.live_model_ready) {
        badge.textContent = "本機尚未建置模型檔";
        badge.className = "badge badge-muted";
        reason.textContent = "請先於本機執行 python -m app.xai_pilot --build 以啟用前導估價試算。";
        return;
      }

      card.classList.remove("card-placeholder");
      badge.textContent = "前導模型 v0.3 試算（含捷運／醫院／學校距離・非正式估價）";
      badge.className = "badge badge-amber";
      panel.classList.remove("hidden");
      reason.classList.add("hidden");
      if ($("btn-xai-sync")) $("btn-xai-sync").classList.remove("hidden");

      const dSel = $("xai-district");
      dSel.innerHTML = "";
      const dists = (metadata && metadata.allowed_districts) || ["北屯區", "西屯區", "南屯區"];
      populateSelect(dSel, dists, (x) => x, (x) => x);
      dSel.value = dists.includes("北屯區") ? "北屯區" : dists[0];

      const bm = data.benchmark || {};
      $("xai-benchmark").textContent =
        `前導模型指標（v0.3 未來測試）：R² ${bm.fold2_r2 ?? "0.843"}・誤差約 ${fmtWan(bm.fold2_segmented_mae_ntd || 2458000)}・` +
        `跨未見行政區誤差降 ${bm.spatial_5fold_mae_reduction_pct ?? -10.3}%・90% 區間實測涵蓋 ${bm.mondrian_90_picp ? (bm.mondrian_90_picp * 100).toFixed(1) + "%" : "91.3%"}`;
      $("xai-disclaimer").textContent = data.disclaimer || "";

      $("xai-form").addEventListener("submit", (e) => {
        e.preventDefault();
        runXaiEstimate();
      });
      if ($("btn-xai-sync")) {
        $("btn-xai-sync").addEventListener("click", () => {
          syncLeftToXai();
          runXaiEstimate();
        });
      }
      // Run one initial example estimate so users immediately see how XAI works
      runXaiEstimate();
    } catch (_err) {
      // Keep placeholder
    }
  }

  async function init() {
    try {
      const res = await fetch("/api/metadata");
      metadata = await res.json();
      populateSelect($("district-a"), metadata.allowed_districts, (x) => x, (x) => x);
      populateSelect($("district-b"), metadata.allowed_districts, (x) => x, (x) => x);
      populateSelect($("building-type"), metadata.allowed_building_types, (x) => x, (x) => x);
      populateSelect($("parking"), metadata.allowed_parking, (x) => x.value, (x) => x.label);
      if (metadata.releases && metadata.releases.length) {
        const rSel = $("release-key");
        rSel.innerHTML = "";
        for (const r of metadata.releases) {
          const rowsTxt = r.rows ? ` (${Number(r.rows).toLocaleString("zh-TW")} 筆)` : "";
          const pinTxt = r.cp01_gate_pinned ? "（最新完整驗證）" : "";
          const availTxt = r.available ? "" : "（未下載）";
          const opt = el("option", { value: r.release_key, text: `${r.display_label}${rowsTxt}${pinTxt}${availTxt}` });
          if (!r.available) opt.disabled = true;
          rSel.appendChild(opt);
        }
        rSel.value = metadata.default_release || "115q3";
      }
      renderLimitations(metadata.limitations);

      const sb = $("snapshot-badge");
      if (metadata.snapshot_ready) {
        sb.textContent = "官方資料已載入（115 年第 3 季）";
        sb.className = "badge badge-ok";
      } else {
        sb.textContent = "資料尚未載入";
        sb.className = "badge badge-err";
      }
      if (metadata.optional_modules) {
        $("gis-reason").textContent = metadata.optional_modules.gis.enabled
          ? "僅顯示行政區範圍，不含個別門牌；樣本少於 20 筆的區域以灰底顯示。"
          : "目前尚未載入行政區地圖檔案。";
        $("rag-reason").textContent = metadata.optional_modules.rag_evidence.enabled
          ? `已載入 ${metadata.optional_modules.rag_evidence.reason.match(/\d+/)?.[0] || 4} 份官方說明文件，請於上方下拉選單點閱。`
          : "尚未載入官方說明文件。";
      }
      // Load optional G5-Phase 1 GeoJSON (graceful degradation if missing)
      try {
        const gRes = await fetch("/api/gis/districts");
        gisData = await gRes.json();
        if (gisData && gisData.enabled) renderGisMap();
      } catch (_err) {
        // Keep placeholder
      }
      // Load optional CP05 Versioned RAG sources
      initRag();
      // Load ML Pilot v0.2/v0.3 XAI estimator (PROVISIONAL_PILOT)
      initXai();
    } catch (err) {
      $("snapshot-badge").textContent = "無法連線 API";
      $("snapshot-badge").className = "badge badge-err";
    }
  }

  document.querySelectorAll(".header-controls .toggle-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".header-controls .toggle-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      viewMode = btn.getAttribute("data-view");
      if (lastResponse && lastResponse.status === "cited_response") {
        renderCitedResponse(lastResponse);
      }
    });
  });

  document.querySelectorAll("#gis-zoom-toggle .toggle-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#gis-zoom-toggle .toggle-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      gisZoom = btn.getAttribute("data-zoom");
      setGisViewBox();
    });
  });

  document.querySelectorAll("#gis-layer-toggle .toggle-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#gis-layer-toggle .toggle-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      gisLayer = btn.getAttribute("data-layer");
      updateGisStylesAndLegend();
    });
  });

  $("district-a").addEventListener("change", updateGisStylesAndLegend);
  $("district-b").addEventListener("change", updateGisStylesAndLegend);

  $("btn-parse").addEventListener("click", async () => {
    const res = await fetch("/api/parse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query_text: $("query-text").value }),
    });
    const parsed = await res.json();
    applyParsedToForm(parsed);
    if (parsed.warnings && parsed.warnings.length) {
      const body = $("result-body");
      body.innerHTML = "";
      renderWarnings(body, parsed.warnings);
    }
  });

  $("btn-demo").addEventListener("click", () => {
    if (!metadata) return;
    const p = metadata.demo_preset;
    $("query-text").value = "比較北屯與西屯三房住宅大樓，含車位，90-150平方公尺，預算1,500萬";
    $("district-a").value = p.districts[0];
    $("district-b").value = p.districts[1];
    $("budget-ntd").value = p.budget_ntd;
    $("building-type").value = p.building_type;
    $("rooms").value = p.rooms;
    $("parking").value = p.parking;
    $("area-min").value = p.area_min_m2;
    $("area-max").value = p.area_max_m2;
    $("preset-note").classList.remove("hidden");
    clarificationRound = 0;
    updateGisStylesAndLegend();
  });

  $("btn-reset").addEventListener("click", () => {
    $("compare-form").reset();
    $("preset-note").classList.add("hidden");
    clarificationRound = 0;
    lastResponse = null;
    gisSummary = null;
    updateGisStylesAndLegend();
    setStatusPill("", "");
    $("result-body").innerHTML = "";
    $("result-body").appendChild(
      el("div", { class: "empty-state" }, [
        el("p", { class: "empty-title", text: "已清除條件" }),
        el("p", { class: "empty-sub", text: "請重新輸入條件後按「開始比較」。" }),
      ])
    );
    $("footer-trace").textContent = "查詢編號：—";
    if ($("gate-summary")) $("gate-summary").classList.add("hidden");
  });

  $("compare-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("btn-submit");
    btn.disabled = true;
    const da = $("district-a").value;
    const db = $("district-b").value;
    const payload = {
      query_text: $("query-text").value,
      view_mode: viewMode,
      release_key: $("release-key") ? $("release-key").value : "115q3",
      districts: da || db ? [da, db].filter(Boolean) : null,
      budget_ntd: $("budget-ntd").value ? parseInt($("budget-ntd").value, 10) : null,
      building_type: $("building-type").value || null,
      rooms: $("rooms").value !== "" ? parseInt($("rooms").value, 10) : null,
      parking: $("parking").value || null,
      area_min_m2: $("area-min").value ? parseFloat($("area-min").value) : null,
      area_max_m2: $("area-max").value ? parseFloat($("area-max").value) : null,
      clarification_round: clarificationRound,
    };
    try {
      const res = await fetch("/api/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      lastResponse = data;
      if (data.status === "cited_response") {
        clarificationRound = 0;
        renderCitedResponse(data);
        updateGisStylesAndLegend();
        refreshGisSummary({ ...data.applied_filters, release_key: data.release_key || "115q3" });
      } else if (data.status === "clarification_request") {
        renderClarification(data);
      } else {
        clarificationRound = 0;
        renderSafeFailure(data);
      }
    } catch (err) {
      renderSafeFailure({
        trace_id: "client-error",
        reason_code: "NETWORK_ERROR",
        message: "無法連線後端 API，請確認 uvicorn 服務是否正在執行。",
        suggestions: [],
      });
    } finally {
      btn.disabled = false;
    }
  });

  init();
})();
