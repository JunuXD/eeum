export function buildCrawler(ctx) {
  const mode = document.getElementById("crawler-mode");
  const seed = document.getElementById("crawler-seed");
  const maxPages = document.getElementById("crawler-max-pages");
  const maxDepth = document.getElementById("crawler-max-depth");
  const clickEnabled = document.getElementById("crawler-click-enabled");
  const clickDepth = document.getElementById("crawler-click-depth");
  const maxClicks = document.getElementById("crawler-max-clicks");
  const start = document.getElementById("crawler-start-btn");
  const stop = document.getElementById("crawler-stop-btn");
  const refresh = document.getElementById("crawler-refresh-btn");
  const status = document.getElementById("crawler-status");
  let timer = null;

  function requestStatus() {
    ctx.send({ type: "BENCH_CRAWLER_STATUS" });
  }

  function startPolling() {
    if (timer == null) timer = setInterval(requestStatus, 2000);
  }

  function stopPolling() {
    if (timer != null) clearInterval(timer);
    timer = null;
  }

  function normalizeSeedUrl(raw) {
    const value = raw.trim();
    if (!value) return "";
    const candidate = /^[a-z][a-z0-9+.-]*:\/\//i.test(value)
      ? value
      : `https://${value}`;
    try {
      const parsed = new URL(candidate);
      return ["http:", "https:"].includes(parsed.protocol) && parsed.hostname
        ? parsed.href
        : "";
    } catch (_) {
      return "";
    }
  }

  function render(payload) {
    const running = ["starting", "running", "stopping"].includes(payload.state);
    start.disabled = running;
    stop.disabled = !running;
    if (running) startPolling();
    else stopPolling();
    status.textContent = JSON.stringify({
      state: payload.state,
      mode: payload.mode,
      current_url: payload.current_url,
      visited_states: payload.visited_states,
      created_states: payload.created_states,
      stored_transitions: payload.stored_transitions,
      errors: payload.errors,
      blocked_domains: payload.blocked_domains,
      skipped_login_pages: payload.skipped_login_pages,
      remaining: payload.remaining,
      last_error: payload.last_error,
    }, null, 2);
  }

  function syncMode() {
    const edgeMode = mode.value === "edges";
    seed.disabled = edgeMode;
    maxPages.disabled = edgeMode;
    maxDepth.disabled = edgeMode;
    clickEnabled.disabled = edgeMode;
    clickDepth.disabled = edgeMode || !clickEnabled.checked;
  }

  start.addEventListener("click", () => {
    const seedUrl = normalizeSeedUrl(seed.value);
    if (mode.value === "discover" && !seedUrl) {
      status.textContent = "올바른 Seed URL을 입력하세요. 예: https://example.com";
      return;
    }
    if (seedUrl) seed.value = seedUrl;
    ctx.send({
      type: "BENCH_CRAWLER_START",
      payload: {
        mode: mode.value,
        seed_url: seedUrl || null,
        server_url: self.EEUM_BENCH_CONFIG.SERVER_URL,
        max_pages: Number(maxPages.value) || 50,
        max_depth: Number(maxDepth.value) || 0,
        click_enabled: clickEnabled.checked,
        max_click_depth: Number(clickDepth.value) || 1,
        max_clicks_per_state: Number(maxClicks.value) || 10,
      },
    });
  });
  stop.addEventListener("click", () => ctx.send({ type: "BENCH_CRAWLER_STOP" }));
  refresh.addEventListener("click", requestStatus);
  clickEnabled.addEventListener("change", () => {
    syncMode();
  });
  mode.addEventListener("change", syncMode);
  ctx.subscribe((msg) => {
    if (msg.type === "CRAWLER_STATUS_RESULT") render(msg.payload || {});
    if (msg.type === "ERROR" && msg.payload?.error) status.textContent = msg.payload.error;
  });

  syncMode();
  requestStatus();
  window.addEventListener("unload", stopPolling, { once: true });
}
