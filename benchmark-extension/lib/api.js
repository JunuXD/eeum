// ============================================================
// eeum 서버 호출 헬퍼.
// service worker / panel 둘 다에서 사용.
// ============================================================

const CFG = self.EEUM_BENCH_CONFIG;

function baseUrl() {
  return CFG.SERVER_URL.replace(/\/+$/, "");
}

function crawlerUrl() {
  return CFG.CRAWLER_URL.replace(/\/+$/, "");
}

async function postJSON(path, body) {
  const res = await fetch(`${baseUrl()}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${text.slice(0, 200)}`);
  }
  return res.json();
}

async function getJSON(path) {
  const res = await fetch(`${baseUrl()}${path}`);
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${text.slice(0, 200)}`);
  }
  return res.json();
}

async function crawlerJSON(path, method = "GET", body = null) {
  const res = await fetch(`${crawlerUrl()}${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${text.slice(0, 200)}`);
  }
  return res.json();
}

export async function callPlan({
  endpoint = "/plan",
  query,
  currentStateId,
  currentUrl,
  currentElements,
}) {
  return postJSON(endpoint, {
    query,
    current_state_id: currentStateId || null,
    current_url: currentUrl,
    current_elements: currentElements,
  });
}

export async function callBaseline({ query, url, elements, history }) {
  return postJSON("/baseline", {
    query,
    url,
    elements,
    history: history || null,
  });
}

export async function callJudge({ query, groundTruth, systemResponse, postDomSummary }) {
  return postJSON("/judge", {
    query,
    ground_truth: groundTruth,
    system_response: systemResponse,
    post_dom_summary: postDomSummary || null,
  });
}

export async function callDomState(payload) {
  return postJSON("/dom/state", payload);
}

export async function callDomTransition(payload) {
  return postJSON("/dom/transition", payload);
}

export async function callAdminStats() {
  return getJSON("/admin/stats");
}

export async function callAdminReset() {
  return postJSON("/admin/reset", {});
}

export async function callCrawlerStatus() {
  return crawlerJSON("/jobs/current");
}

export async function callCrawlerStart(payload) {
  return crawlerJSON("/jobs/start", "POST", payload);
}

export async function callCrawlerStop() {
  return crawlerJSON("/jobs/stop", "POST", {});
}
