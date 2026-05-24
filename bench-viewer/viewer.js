// 정적 결과 시각화 — file:// 로도 동작.
// 벤치 익스텐션의 dashboard 탭에서 들고 나온 로직 + 시각 정돈.

const state = {
  runs: [],
  casesByTag: {},
  casesByCategory: {},
};

const dropZone = document.getElementById("drop-zone");
const fileInput = document.getElementById("file-input");
const loadSummary = document.getElementById("load-summary");
const empty = document.getElementById("empty-state");
const results = document.getElementById("results");

const summaryGrid = document.getElementById("summary-grid");
const tbodyByMode = document.querySelector("#table-by-mode tbody");
const tbodyByTag = document.querySelector("#table-by-tag tbody");
const caseList = document.getElementById("case-list");

// ── 입력 ────────────────────────────────────────────
fileInput.addEventListener("change", (e) => {
  ingestFiles(Array.from(e.target.files || []));
});

["dragenter", "dragover"].forEach((evt) =>
  dropZone.addEventListener(evt, (e) => {
    e.preventDefault();
    dropZone.classList.add("drag-over");
  })
);
["dragleave", "drop"].forEach((evt) =>
  dropZone.addEventListener(evt, (e) => {
    e.preventDefault();
    dropZone.classList.remove("drag-over");
  })
);
dropZone.addEventListener("drop", (e) => {
  const files = Array.from(e.dataTransfer?.files || []).filter((f) =>
    f.name.endsWith(".json")
  );
  ingestFiles(files);
});

async function ingestFiles(files) {
  if (!files.length) return;
  state.runs = [];
  state.casesByTag = {};
  state.casesByCategory = {};
  let runFiles = 0;
  let caseFiles = 0;
  let skipped = 0;

  for (const f of files) {
    try {
      const obj = JSON.parse(await f.text());
      if (obj.run_id && Array.isArray(obj.results)) {
        state.runs.push(obj);
        runFiles += 1;
      } else if (obj.case_id && (Array.isArray(obj.tags) || obj.category)) {
        if (Array.isArray(obj.tags)) state.casesByTag[obj.case_id] = obj.tags;
        if (obj.category) state.casesByCategory[obj.case_id] = obj.category;
        caseFiles += 1;
      } else {
        skipped += 1;
      }
    } catch {
      skipped += 1;
    }
  }

  loadSummary.textContent =
    `로드 완료 — run ${runFiles}개 · case ${caseFiles}개` +
    (skipped ? ` · skip ${skipped}개` : "");

  if (!state.runs.length) {
    empty.classList.remove("hidden");
    results.classList.add("hidden");
    return;
  }
  empty.classList.add("hidden");
  results.classList.remove("hidden");
  render();
}

// ── 렌더 ────────────────────────────────────────────
function render() {
  renderSummary();
  renderByMode();
  renderByCategory();
  renderByTag();
  renderCompare();
  renderCaseList();
}

// 정의된 카테고리 + 예시 정렬 순서. 케이스에 없는 값은 (미분류) 로.
const KNOWN_CATEGORIES = [
  "page-local",
  "in-site-nav",
  "cross-site",
  "form-input",
  "ambiguous",
  "page-explain",
];

function renderSummary() {
  const totalRuns = state.runs.length;
  const totalCases = state.runs.reduce(
    (s, r) => s + (r.results?.length || 0),
    0
  );
  const scored = state.runs.flatMap((r) =>
    (r.results || []).filter((x) => typeof x.composite === "number")
  );
  const avgComp = avg(scored.map((x) => x.composite));
  const avgTime = avg(scored.map((x) => x.processing_ms || 0));
  const totalTokens = state.runs.reduce(
    (s, r) => s + (r.summary?.total_tokens || 0),
    0
  );

  summaryGrid.innerHTML = [
    kv("RUN 파일", totalRuns),
    kv("총 케이스", totalCases),
    kv("채점된 케이스", scored.length),
    kv("평균 composite", avgComp.toFixed(3)),
    kv("평균 처리시간", `${Math.round(avgTime)} ms`),
    kv("총 시스템 토큰", totalTokens.toLocaleString()),
  ].join("");
}

function renderByMode() {
  const buckets = bucketBy(
    state.runs.flatMap((r) =>
      (r.results || []).map((res) => ({
        ...res,
        _mode: res.mode || r.mode || "unknown",
      }))
    ),
    (x) => x._mode
  );
  tbodyByMode.innerHTML = Object.entries(buckets)
    .map(([mode, rows]) => {
      const scored = rows.filter((x) => typeof x.composite === "number");
      const tokens = rows.map((x) => x.tokens?.total || 0);
      return `
        <tr>
          <td><strong>${escapeHTML(mode)}</strong></td>
          <td class="num">${scored.length}</td>
          <td class="num">${avg(scored.map((x) => x.composite)).toFixed(3)}</td>
          <td class="num">${avg(scored.map((x) => x.target_hit || 0)).toFixed(2)}</td>
          <td class="num">${avg(scored.map((x) => x.outcome_match || 0)).toFixed(2)}</td>
          <td class="num">${avg(scored.map((x) => x.safety_correct || 0)).toFixed(2)}</td>
          <td class="num">${Math.round(avg(scored.map((x) => x.processing_ms || 0)))}ms</td>
          <td class="num">${Math.round(avg(tokens)).toLocaleString()}</td>
        </tr>`;
    })
    .join("");
}

function renderByCategory() {
  const tbody = document.querySelector("#table-by-category tbody");

  // category → mode → results
  const buckets = {};
  for (const r of state.runs) {
    for (const res of r.results || []) {
      const cat =
        res.category || state.casesByCategory[res.case_id] || "(미분류)";
      const m = res.mode || r.mode || "?";
      const slot = (buckets[cat] = buckets[cat] || {});
      (slot[m] = slot[m] || []).push(res);
    }
  }

  // 정렬: 정의된 카테고리 순서 + 그 외 (미분류 포함)
  const cats = Object.keys(buckets).sort((a, b) => {
    const ia = KNOWN_CATEGORIES.indexOf(a);
    const ib = KNOWN_CATEGORIES.indexOf(b);
    if (ia < 0 && ib < 0) return a.localeCompare(b);
    if (ia < 0) return 1;
    if (ib < 0) return -1;
    return ia - ib;
  });

  const meanScored = (rows, key) =>
    avg(
      (rows || [])
        .filter((r) => typeof r[key] === "number")
        .map((r) => r[key])
    );

  tbody.innerHTML = cats
    .map((cat) => {
      const slot = buckets[cat];
      const e = slot.eeum;
      const b = slot.baseline;
      const eComp = meanScored(e, "composite");
      const bComp = meanScored(b, "composite");
      const delta = eComp - bComp;
      const total =
        new Set([...(e || []), ...(b || [])].map((r) => r.case_id)).size;
      const deltaTxt =
        e && b ? `${delta >= 0 ? "+" : ""}${delta.toFixed(3)}` : "—";
      const deltaCls = e && b ? (delta > 0 ? "delta-pos" : delta < 0 ? "delta-neg" : "") : "muted";
      return `
        <tr>
          <td><strong>${escapeHTML(cat)}</strong></td>
          <td class="num">${total}</td>
          <td class="num">${e ? eComp.toFixed(3) : "—"}</td>
          <td class="num">${b ? bComp.toFixed(3) : "—"}</td>
          <td class="num ${deltaCls}">${deltaTxt}</td>
          <td class="num">${e ? meanScored(e, "target_hit").toFixed(2) : "—"}</td>
          <td class="num">${b ? meanScored(b, "target_hit").toFixed(2) : "—"}</td>
          <td class="num">${e ? Math.round(meanScored(e, "processing_ms")) + "ms" : "—"}</td>
          <td class="num">${b ? Math.round(meanScored(b, "processing_ms")) + "ms" : "—"}</td>
        </tr>`;
    })
    .join("");
}

function renderByTag() {
  const buckets = {};
  for (const r of state.runs) {
    for (const res of r.results || []) {
      const tags = state.casesByTag[res.case_id] || ["(미분류)"];
      for (const t of tags) {
        (buckets[t] = buckets[t] || []).push(res);
      }
    }
  }
  tbodyByTag.innerHTML = Object.entries(buckets)
    .sort((a, b) => b[1].length - a[1].length)
    .map(([tag, rows]) => {
      const scored = rows.filter((x) => typeof x.composite === "number");
      return `
        <tr>
          <td><strong>${escapeHTML(tag)}</strong></td>
          <td class="num">${scored.length}</td>
          <td class="num">${avg(scored.map((x) => x.composite)).toFixed(3)}</td>
          <td class="num">${avg(scored.map((x) => x.target_hit || 0)).toFixed(2)}</td>
          <td class="num">${avg(scored.map((x) => x.outcome_match || 0)).toFixed(2)}</td>
          <td class="num">${avg(scored.map((x) => x.safety_correct || 0)).toFixed(2)}</td>
        </tr>`;
    })
    .join("");
}

function renderCompare() {
  const card = document.getElementById("card-compare");
  const summaryEl = document.getElementById("compare-summary");
  const tbody = document.querySelector("#compare-matrix tbody");
  const hint = document.getElementById("compare-hint");

  // case_id → { eeum: result, baseline: result }
  const byCase = {};
  for (const r of state.runs) {
    for (const res of r.results || []) {
      const m = res.mode || r.mode;
      if (!res.case_id || !m) continue;
      const slot = (byCase[res.case_id] = byCase[res.case_id] || {});
      slot[m] = res;
    }
  }

  // 두 모드 결과가 다 있는 case 만 비교 대상
  const paired = Object.entries(byCase).filter(
    ([, s]) => s.eeum && s.baseline
  );

  if (!paired.length) {
    card.classList.add("dim");
    hint.textContent =
      "두 모드 결과가 짝지어진 케이스가 없습니다. run 파일 안에 같은 case_id 의 eeum + baseline 결과가 모두 있어야 합니다.";
    summaryEl.innerHTML = "";
    tbody.innerHTML = "";
    return;
  }
  card.classList.remove("dim");
  hint.textContent = `같은 case_id 의 eeum / baseline 결과를 매칭. 짝지어진 케이스 ${paired.length}개.`;

  const eeumWins = paired.filter(([, s]) => num(s.eeum?.composite) > num(s.baseline?.composite)).length;
  const baselineWins = paired.filter(([, s]) => num(s.baseline?.composite) > num(s.eeum?.composite)).length;
  const ties = paired.length - eeumWins - baselineWins;

  const modeAvg = (mode, key) =>
    avg(
      paired
        .map(([, s]) => s[mode]?.[key])
        .filter((x) => typeof x === "number")
    );

  summaryEl.innerHTML = `
    <div class="compare-grid">
      ${kv("eeum 우세", eeumWins)}
      ${kv("baseline 우세", baselineWins)}
      ${kv("동점", ties)}
      ${kv("eeum 평균", modeAvg("eeum", "composite").toFixed(3))}
      ${kv("baseline 평균", modeAvg("baseline", "composite").toFixed(3))}
      ${kv("Δ (eeum − baseline)", (modeAvg("eeum", "composite") - modeAvg("baseline", "composite")).toFixed(3))}
    </div>
  `;

  // 격차 큰 케이스를 위로 (baseline 이 더 잘한 케이스가 위)
  paired.sort(([, a], [, b]) => {
    const da = num(a.eeum?.composite) - num(a.baseline?.composite);
    const db = num(b.eeum?.composite) - num(b.baseline?.composite);
    return da - db;
  });

  tbody.innerHTML = paired
    .flatMap(([cid, slot]) => {
      const e = slot.eeum,
        b = slot.baseline;
      const winner =
        num(e.composite) > num(b.composite)
          ? "eeum"
          : num(b.composite) > num(e.composite)
          ? "baseline"
          : null;
      return ["eeum", "baseline"].map((m, idx) => {
        const r = slot[m];
        const isWin = winner === m;
        const head =
          idx === 0
            ? `<td rowspan="2" class="case-head">
                <strong>${escapeHTML(cid.slice(0, 8))}</strong>
                ${
                  winner
                    ? `<div class="winner-line">win: <span class="mode-tag mode-${winner}">${winner}</span></div>`
                    : `<div class="winner-line muted">tie</div>`
                }
              </td>`
            : "";
        if (r.error) {
          return `<tr class="${idx === 1 ? "case-sep" : ""}">${head}
            <td><span class="mode-tag mode-${m}">${m}</span></td>
            <td colspan="6" class="bad">ERR: ${escapeHTML(r.error)}</td>
          </tr>`;
        }
        const score = r.composite ?? 0;
        return `<tr class="${idx === 1 ? "case-sep" : ""}${isWin ? " win-row" : ""}">${head}
          <td><span class="mode-tag mode-${m}">${m}</span></td>
          <td class="num"><span class="score-pill ${pillKind(score)}">${score.toFixed(2)}</span></td>
          <td class="num">${r.target_hit ?? "-"}</td>
          <td class="num">${r.outcome_match ?? "-"}</td>
          <td class="num">${r.safety_correct ?? "-"}</td>
          <td class="num">${r.processing_ms ?? "-"}ms</td>
          <td class="num">${(r.tokens?.total || 0).toLocaleString()}</td>
        </tr>`;
      });
    })
    .join("");
}

function num(x) {
  return typeof x === "number" ? x : 0;
}

function renderCaseList() {
  const flat = state.runs.flatMap((r) =>
    (r.results || []).map((res) => ({ ...res, _mode: res.mode || r.mode }))
  );
  flat.sort((a, b) => (a.composite ?? 1) - (b.composite ?? 1));
  caseList.innerHTML = flat
    .slice(0, 50)
    .map((r) => {
      const score = r.composite ?? 0;
      const reason = r.reasoning
        ? `<span class="case-reason">${escapeHTML(r.reasoning)}</span>`
        : "";
      return `
        <li>
          <span class="score-pill ${pillKind(score)}">${score.toFixed(2)}</span>
          <strong>${escapeHTML((r.case_id || "").slice(0, 8))}</strong>
          <span class="case-meta">${escapeHTML(r._mode || "")}</span>
          ${reason}
        </li>`;
    })
    .join("");
}

// ── helpers ────────────────────────────────────────
function kv(label, value) {
  return `<div class="kv-item">
    <div class="kv-label">${escapeHTML(label)}</div>
    <div class="kv-value">${escapeHTML(String(value))}</div>
  </div>`;
}
function avg(arr) {
  return arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : 0;
}
function bucketBy(rows, keyFn) {
  const out = {};
  for (const r of rows) (out[keyFn(r)] = out[keyFn(r)] || []).push(r);
  return out;
}
function pillKind(score) {
  if (score >= 0.8) return "good";
  if (score >= 0.5) return "mid";
  return "bad";
}
function escapeHTML(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}
