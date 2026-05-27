// Explorer — 사용자가 페이지를 직접 돌아다니면 STATE_CHANGED → /dom/check + /dom/upload.
// 상태 라인 + 최근 캡처 리스트 (시간 / edge 표시 / 호스트+경로 단축).
const CAPTURE_LIST_LIMIT = 12;

export function buildExplorer(ctx) {
  const btn = document.getElementById("explore-toggle-btn");
  const status = document.getElementById("explore-status");
  const listEl = document.getElementById("explore-captures");

  let captured = [];
  let edgesAdded = 0;

  function render(on) {
    btn.textContent = on ? "탐색 ON (DB 채우는 중)" : "탐색 OFF";
    btn.style.background = on ? "var(--danger)" : "";
    btn.style.color = on ? "#fff" : "";
    refreshStatus();
  }

  function refreshStatus() {
    const on = btn.classList.contains("on");
    if (!on) {
      status.textContent = captured.length
        ? `(이전 세션) 페이지 ${captured.length} / 추적된 transition ${edgesAdded}`
        : "";
      status.className = "status-line";
      return;
    }
    status.textContent = `🔴 자동 적재 중. 페이지 ${captured.length} / 추적된 transition ${edgesAdded}`;
    status.className = "status-line warn";
  }

  function shortUrl(raw) {
    try {
      const u = new URL(raw);
      const path = u.pathname.length > 40
        ? u.pathname.slice(0, 38) + "…"
        : u.pathname;
      const tail = u.search ? "?…" : "";
      return `${u.hostname}${path === "/" ? "" : path}${tail}`;
    } catch (_) {
      return raw.length > 60 ? raw.slice(0, 58) + "…" : raw;
    }
  }

  function timeOf(ts) {
    const d = new Date(ts || Date.now());
    return d.toTimeString().slice(0, 8);
  }

  function appendItem(payload) {
    const li = document.createElement("li");
    li.className = "capture-item";
    const ts = document.createElement("span");
    ts.className = "ts";
    ts.textContent = timeOf(payload._ts);
    const mark = document.createElement("span");
    mark.className = payload.edge_added ? "mark edge" : "mark";
    mark.textContent = payload.edge_added ? "↩" : "·";
    mark.title = payload.edge_added
      ? `referrer: ${payload.referrer_state_id || ""}`
      : "neutral entry (no referrer)";
    const url = document.createElement("span");
    url.className = "url";
    url.textContent = shortUrl(payload.url || "");
    url.title = payload.url || "";
    li.append(ts, mark, url);
    listEl.prepend(li);
    while (listEl.childElementCount > CAPTURE_LIST_LIMIT) {
      listEl.lastElementChild?.remove();
    }
  }

  btn.addEventListener("click", () => {
    const on = !btn.classList.contains("on");
    btn.classList.toggle("on", on);
    if (on) {
      captured = [];
      edgesAdded = 0;
      listEl.innerHTML = "";
    }
    ctx.send({ type: "BENCH_EXPLORE_TOGGLE", payload: { on } });
    render(on);
  });

  ctx.subscribe((msg) => {
    if (msg.type === "EXPLORE_STATE") {
      btn.classList.toggle("on", !!msg.payload.on);
      render(!!msg.payload.on);
    } else if (msg.type === "EXPLORE_CAPTURED") {
      const item = { ...msg.payload, _ts: Date.now() };
      captured.push(item);
      if (item.edge_added) edgesAdded += 1;
      appendItem(item);
      refreshStatus();
    }
  });

  ctx.send({ type: "BENCH_EXPLORE_STATE" });
}
