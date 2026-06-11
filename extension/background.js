// ============================================================
// Service Worker
//   - config.js 로딩 (SERVER_URL 등)
//   - sidebar <-> content script <-> server 메시지 라우팅
//   - 세션 관리 (chrome.storage.local)
//   - REST 호출: 계획·대화·그래프 실행 결과 API
// ============================================================

importScripts("config.js");
const CFG = self.EEUM_CONFIG;

// ── 사이드 패널 자동 오픈 ───────────────────────────────────
chrome.sidePanel
  .setPanelBehavior({ openPanelOnActionClick: true })
  .catch(() => {});

// ── 세션 관리 (chrome.storage.local) ───────────────────────
async function getSession() {
  const { session_id, expires_at } = await chrome.storage.local.get([
    "session_id",
    "expires_at",
  ]);
  if (!session_id || !expires_at) return { session_id: null };
  if (new Date(expires_at).getTime() < Date.now()) {
    return { session_id: null };
  }
  return { session_id };
}

async function saveSession(session_id, expires_at) {
  await chrome.storage.local.set({ session_id, expires_at });
  await registerKnownSession(session_id);
}

async function clearSession() {
  await chrome.storage.local.remove(["session_id", "expires_at"]);
}

// 이 브라우저에서 발급받은 session_id 목록.
// 서버는 사용자 개념이 없어 자기 세션을 식별할 방법이 chrome.storage 뿐이다.
async function getKnownSessions() {
  const { known_sessions } = await chrome.storage.local.get("known_sessions");
  return Array.isArray(known_sessions) ? known_sessions : [];
}

async function registerKnownSession(session_id) {
  if (!session_id) return;
  const list = await getKnownSessions();
  if (!list.includes(session_id)) {
    list.unshift(session_id);
    await chrome.storage.local.set({ known_sessions: list });
  }
}

// ── 플래닝 엔드포인트 선택 ─────────────────────────────────
// /plan       — 자동 실행 + 안전 게이트 (기본)
// /plan/strict — 모든 액션 사용자 위임 (await_*)
// /navigate   — Qdrant + Neo4j 경로 탐색 (DB 사전 적재 필요)
const DEFAULT_ENDPOINT = "/plan";
const VALID_ENDPOINTS = new Set(["/plan", "/plan/strict", "/navigate"]);

async function getPlanningEndpoint() {
  const { planning_endpoint } = await chrome.storage.local.get("planning_endpoint");
  if (planning_endpoint && VALID_ENDPOINTS.has(planning_endpoint)) {
    return planning_endpoint;
  }
  return DEFAULT_ENDPOINT;
}

function deferClickAction(a) {
  // /navigate 결과나 strict 외 경로에서도 자동 click 을 막아야 할 때 쓰는 헬퍼.
  if (a.type === "click") {
    const name = a.semantic_locator?.accessible_name || a.text || "";
    return {
      ...a,
      type: "await_click",
      instruction: name ? `'${name}' 항목을 클릭해주세요.` : "강조된 항목을 클릭해주세요.",
    };
  }
  if (a.type === "click_text") {
    return {
      type: "await_click_text",
      text: a.text,
      instruction: `'${a.text}' 항목을 클릭해주세요.`,
    };
  }
  if (a.type === "type") return { ...a, type: "await_type" };
  if (a.type === "select") return { ...a, type: "await_select" };
  return a;
}

const AWAIT_INPUT_ACTIONS = new Set(["await_type", "await_select"]);

// ── 서버 URL ─────────────────────────────────────────────
async function getServerUrl() {
  return CFG.SERVER_URL.replace(/\/+$/, "");
}

// ── 서버 호출 헬퍼 ─────────────────────────────────────────
async function postJSON(path, body) {
  const baseUrl = await getServerUrl();
  const res = await fetch(`${baseUrl}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${text}`);
  }
  return res.json();
}

async function getJSON(path) {
  const baseUrl = await getServerUrl();
  const res = await fetch(`${baseUrl}${path}`);
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${text}`);
  }
  return res.json();
}

async function deleteJSON(path) {
  const baseUrl = await getServerUrl();
  const res = await fetch(`${baseUrl}${path}`, { method: "DELETE" });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${text}`);
  }
  return res.json();
}

async function unregisterKnownSession(session_id) {
  if (!session_id) return;
  const list = await getKnownSessions();
  const next = list.filter((s) => s !== session_id);
  if (next.length !== list.length) {
    await chrome.storage.local.set({ known_sessions: next });
  }
}

// ── 대화 로그 ──────────────────────────────────────────────
// 사이드바에 표시되는 모든 영구 bubble을 서버 DB로 push.
// transient placeholder("분석 중...")와 background와의 통신이 끊긴 상태에서
// 띄우는 에러는 제외 — 전자는 의미 없고 후자는 push 자체가 실패한다.
//
// 매 push마다 현재 탭 URL을 같이 보내 서버가 세션의 "마지막 사이트"를 갱신한다.
// 자동화가 navigate로 끝나면 AUTOMATION_COMPLETE 로그 시점의 URL이 곧 종착지가 된다.
async function getActiveTabUrl() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    const url = tab?.url || "";
    if (!url || RESTRICTED_URL_RE.test(url)) return null;
    return url;
  } catch {
    return null;
  }
}

async function postLog(role, content) {
  try {
    const sess = await getSession();
    const currentUrl = await getActiveTabUrl();
    const data = await postJSON("/conversations/log", {
      session_id: sess.session_id,
      role,
      content: content ?? "",
      current_url: currentUrl,
    });
    await saveSession(data.session_id, data.expires_at);
  } catch (err) {
    console.warn("[eeum] log push failed:", err);
  }
}

function describeAction(action) {
  switch (action.type) {
    case "navigate": {
      const host = _hostnameOf(action.url);
      return host ? `${host} 페이지로 이동` : "요청한 페이지로 이동";
    }
    case "click":      return "화면의 항목 클릭";
    case "click_text": return `"${action.text}" 클릭`;
    case "type": {
      const v = (action.value ?? "").length > 20
        ? action.value.slice(0, 20) + "..."
        : action.value;
      return `"${v}" 입력`;
    }
    case "select":    return `"${action.value}" 선택`;
    case "scroll":    return `${action.direction === "down" ? "아래로" : "위로"} 스크롤`;
    case "highlight": return "요청한 항목 표시";
    case "wait":      return "페이지 응답 대기";
    case "wait_for_user": return "사용자 확인 대기";
    case "await_click":
    case "await_click_text":
      return action.instruction || "강조된 항목을 클릭해주세요.";
    case "await_type":
    case "await_select":
      return instructionFor(action);
    default: return action.type;
  }
}

function userFacingError(error) {
  const text = String(error || "");
  console.warn("[eeum] action failed:", text);
  if (/로드|load|timeout|시간 초과/i.test(text)) {
    return "페이지 응답이 늦어 작업을 계속하지 못했습니다. 잠시 후 다시 시도해주세요.";
  }
  if (/찾|매칭|match|후보|동점|대상 특정|content script|응답 없음/i.test(text)) {
    return "요청한 항목을 정확히 찾지 못했습니다. 페이지를 확인한 뒤 다시 요청해주세요.";
  }
  if (/브라우저 내부 페이지|restricted|navigate 액션/i.test(text)) {
    return "현재 페이지에서는 이 작업을 실행할 수 없습니다. 이동할 사이트를 함께 알려주세요.";
  }
  return "작업을 완료하지 못했습니다. 페이지를 확인한 뒤 다시 시도해주세요.";
}

function userFacingAssistantText(content) {
  const text = String(content || "").trim();
  if (
    /fallback|qdrant|neo4j|state_id|xpath|semantic locator|rerank/i.test(text) ||
    (/후보|graph/i.test(text) && /검색|경로|선택|점수|페이지/i.test(text))
  ) {
    return "요청하신 작업을 진행할게요.";
  }
  return text;
}

function logFromOutgoing(msg) {
  switch (msg.type) {
    case "ASSISTANT_MESSAGE":
      return { role: "assistant", content: msg.payload.text };
    case "ACTION_START": {
      const { action, stepIndex, total } = msg.payload;
      return {
        role: "action",
        content: `단계 ${stepIndex + 1}/${total}: ${describeAction(action)}`,
      };
    }
    case "WAIT_FOR_USER":
      return { role: "wait", content: msg.payload.instruction };
    case "ACTION_ERROR":
      return { role: "error", content: msg.payload.error };
    case "AUTOMATION_COMPLETE":
      return { role: "complete", content: "✅ 작업이 완료되었습니다!" };
    default:
      return null;
  }
}

// 사이드바로 보내는 메시지 = DB에 남는 메시지. 두 경로를 한 함수로 묶어
// "UI에 보였는데 DB엔 없다"는 표류를 막는다.
async function notifySidebar(port, msg) {
  if (msg.type === "ASSISTANT_MESSAGE") {
    msg = {
      ...msg,
      payload: {
        ...msg.payload,
        text: userFacingAssistantText(msg.payload?.text),
      },
    };
  }
  port?.postMessage(msg);
  const log = logFromOutgoing(msg);
  if (log) await postLog(log.role, log.content);
}

// query에 명시적으로 다른 사이트가 등장하면 현재 페이지 elements를 무시하고
// 의도만 서버에 보낸다. 풍부한 페이지 요소가 LLM을 다른 방향으로 끌어가는 회귀를 막는다.
// 키워드는 server/services/site_rules.yaml 에 등록된 사이트들과 자주 쓰는 별칭.
const CROSS_SITE_KEYWORDS = [
  // 사이트명 (site_rules.yaml의 sites 키)
  "쿠팡", "네이버", "유튜브", "구글", "지마켓", "11번가",
  "정부24", "토스", "카카오", "당근", "배민", "배달의민족",
  "amazon", "youtube", "google", "naver", "coupang", "gmarket",
  // 정부24 직접 서비스명 (site_rules.yaml direct_services 와 동기화)
  "주민등록등본", "주민등록초본", "전입신고",
  "가족관계증명서", "기본증명서", "혼인관계증명서",
  "입양관계증명서", "친양자입양관계증명서",
  "인감증명서", "토지대장", "임야대장", "건축물대장", "자동차등록원부",
  "여권", "출입국", "외국인등록",
  "사업자등록증명", "납세증명서", "국세납세증명", "지방세납세증명", "소득금액증명",
  "운전경력증명서", "국민연금 가입", "건강보험자격득실",
];

function _hostnameOf(url) {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch (_) {
    return "";
  }
}

function looksLikeCrossSiteIntent(query, currentUrl) {
  const q = (query || "").toLowerCase();
  const host = _hostnameOf(currentUrl);
  return CROSS_SITE_KEYWORDS.some((kw) => {
    if (!q.includes(kw.toLowerCase())) return false;
    // 현재 호스트가 그 키워드와 매칭되면 cross-site 아님 (네이버에서 "네이버 메일")
    if (host && host.includes(kw.toLowerCase())) return false;
    return true;
  });
}

async function callPlan(query, snapshot) {
  const sess = await getSession();
  const endpoint = await getPlanningEndpoint();
  navFeedbackCtx = null;

  if (endpoint === "/navigate") {
    // NavigateResponse → 통일된 plan 형식으로 어댑트.
    // 모든 클릭은 await_click 으로 위임(자동 클릭 안 함).
    const data = await postJSON("/navigate", {
      session_id: sess.session_id,
      query,
      current_state_id: snapshot.state_id,
      current_url: snapshot.url,
      current_elements: snapshot.elements,
    });
    await saveSession(data.session_id, data.expires_at);
    const target = data.target_element;
    // 실행 결과 회신용 추적 ID — 서버 few-shot 자가 개선 루프의 입력
    navFeedbackCtx = data.navigation_id
      ? { navigation_id: data.navigation_id }
      : null;

    // 의도가 모호 — 사용자에게 다시 묻고 흐름 종료.
    if (data.resolution === "needs_clarification") {
      return {
        session_id: data.session_id,
        expires_at: data.expires_at,
        explanation: `❓ ${data.notice || "요청을 좀 더 구체적으로 알려주실 수 있을까요?"}`,
        actions: [],
        needs_more_elements: false,
      };
    }

    // 현재 페이지 설명 요청 — notice 에 요약, 어떤 액션도 실행하지 않음.
    if (data.resolution === "page_explain") {
      return {
        session_id: data.session_id,
        expires_at: data.expires_at,
        explanation: data.notice || "현재 페이지 정보를 확인했습니다.",
        actions: [],
        needs_more_elements: false,
      };
    }

    const navPath = (data.navigation_path || []).map(deferClickAction);
    // target 이 빈 객체 (xpath 없음) 면 direct_navigate 폴백 — 최종 click 없음.
    const hasTarget = target && (target.xpath || target.semantic_locator);
    const finalClick = hasTarget
      ? [{
          type: "await_click",
          xpath: target.xpath || "",
          semantic_locator: target.semantic_locator || null,
          instruction: `'${target.text || target.semantic_locator?.accessible_name || target.tag || "강조된 항목"}'을 클릭해주세요.`,
        }]
      : [];
    let explanation = "";
    if (data.notice) {
      explanation = data.notice;
    } else if (data.resolution === "same_page") {
      explanation = "현재 페이지에서 요청하신 항목을 찾았습니다.";
    } else if (data.resolution === "graph_path" || data.resolution === "find_link") {
      explanation = "요청하신 항목으로 이동할 수 있도록 안내할게요.";
    } else if (data.resolution === "direct_navigate" || data.resolution === "official_lookup") {
      explanation = "요청하신 페이지로 이동할게요.";
    } else if (target) {
      explanation = "요청하신 항목을 찾았습니다.";
    }
    return {
      session_id: data.session_id,
      expires_at: data.expires_at,
      explanation,
      actions: [...navPath, ...finalClick],
      needs_more_elements: !target,
    };
  }

  // /plan 또는 /plan/strict.
  // query 에 명시적으로 다른 사이트가 등장하면 elements 를 비워 LLM 이 페이지 요소에 끌려가지 않도록 함.
  const crossSite = looksLikeCrossSiteIntent(query, snapshot.url || "");
  if (crossSite) {
    console.log("[eeum] cross-site intent detected — sending empty elements", {
      query,
      currentUrl: snapshot.url,
    });
  }
  const data = await postJSON(endpoint, {
    session_id: sess.session_id,
    query,
    current_url: snapshot.url,
    current_elements: crossSite ? [] : snapshot.elements,
  });
  await saveSession(data.session_id, data.expires_at);
  return data;
}

// ── content script 통신 ────────────────────────────────────
async function getActiveTabId() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  return tab?.id;
}

function sendToTab(tabId, message) {
  return new Promise((resolve) => {
    chrome.tabs.sendMessage(tabId, message, (response) => {
      if (chrome.runtime.lastError) {
        resolve(null);
      } else {
        resolve(response);
      }
    });
  });
}

async function ensureContentScript(tabId) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["config.js", "generated/shared.js", "content.js"],
    });
    return true;
  } catch (err) {
    console.warn("[eeum] content script injection failed:", err);
    return false;
  }
}

async function fetchCurrentSnapshot(tabId) {
  let resp = await sendToTab(tabId, { type: "REQUEST_DOM_SNAPSHOT" });
  if (resp?.state_id) return resp;

  const injected = await ensureContentScript(tabId);
  if (!injected) return null;

  // 초기 스냅샷이 잡힐 시간 약간 대기
  await new Promise((r) => setTimeout(r, 600));
  resp = await sendToTab(tabId, { type: "REQUEST_DOM_SNAPSHOT" });
  return resp;
}

const RESTRICTED_URL_RE = /^(chrome|edge|brave|about|chrome-extension|view-source):/i;

function isRestrictedUrl(url) {
  return !url || RESTRICTED_URL_RE.test(url);
}

function instructionFor(action) {
  if (action.type === "await_click" || action.type === "await_click_text") {
    return action.instruction || "강조된 항목을 클릭해주세요.";
  }
  if (action.type === "await_type") {
    return `'${action.value}' 를 입력란에 직접 입력하거나 "계속" 버튼을 누르면 자동으로 입력합니다.`;
  }
  if (action.type === "await_select") {
    return `'${action.value}' 를 드롭다운에서 직접 고르거나 "계속" 버튼을 누르면 자동 선택합니다.`;
  }
  return "";
}

// 액션 실행 동안 openerTabId 가 현재 탭인 onCreated 탭을 수집하는 watcher.
// stop() 이 생성된 탭 id 목록을 반환.
// 사이드패널이 창 단위라 흐름이 새 창/탭으로 빠지면 이후 안내가 보이지 않는다 —
// content.js 가 target="_blank" 를 미리 제거하고, 그래도 window.open 류로 새 탭이
// 뜨면 여기서 그 URL 을 현재 탭으로 끌어오고 새 탭은 닫는다 (현재 탭 고정).
function watchOpenedTabs(openerTabId) {
  const created = [];
  const listener = (tab) => {
    if (tab.openerTabId === openerTabId) created.push(tab.id);
  };
  chrome.tabs.onCreated.addListener(listener);
  return () => {
    chrome.tabs.onCreated.removeListener(listener);
    return created;
  };
}

// 새 탭이 실제 URL 을 받을 때까지 잠깐 대기 (window.open 직후엔 about:blank)
async function waitForTabUrl(tabId, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab) return null;
    const url = tab.pendingUrl || tab.url;
    if (url && !/^about:/i.test(url)) return url;
    await new Promise((r) => setTimeout(r, 150));
  }
  return null;
}

// 클릭 후 탭이 실제로 이동하는지 관찰 — content.js 의 navigated 휴리스틱은 예측일
// 뿐이라 (같은 URL 클릭/SPA 는 false positive, JS 이동 버튼은 false negative)
// 짧은 grace 동안 loading 전환 또는 URL 변경을 직접 본다.
async function observeNavigation(tabId, beforeUrl, graceMs) {
  const deadline = Date.now() + graceMs;
  while (Date.now() < deadline) {
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab) return false;
    if (tab.status === "loading" || (tab.url && tab.url !== beforeUrl)) return true;
    await new Promise((r) => setTimeout(r, 120));
  }
  return false;
}

async function waitForTabReady(tabId, previousUrl, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  let sawTransition = false;
  while (Date.now() < deadline) {
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (tab && (tab.status === "loading" || tab.url !== previousUrl)) {
      sawTransition = true;
    }
    if (sawTransition && tab?.status === "complete" && !isRestrictedUrl(tab.url)) {
      await ensureContentScript(tabId);
      await new Promise((r) => setTimeout(r, 500));
      return true;
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  return false;
}

// 새 탭/chrome:// 같은 곳에서도 "X 사이트로 가줘" 류 요청은 처리한다 —
// 빈 snapshot으로 /plan 받고, 첫 액션이 navigate면 chrome.tabs.update 로 직접 이동.
async function navigateTabAndWait(tabId, url, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    let done = false;
    const finish = (err) => {
      if (done) return;
      done = true;
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      err ? reject(err) : resolve();
    };
    const listener = (updatedTabId, info) => {
      if (updatedTabId === tabId && info.status === "complete") finish();
    };
    chrome.tabs.onUpdated.addListener(listener);
    const timer = setTimeout(() => finish(), timeoutMs);
    chrome.tabs.update(tabId, { url }, () => {
      if (chrome.runtime.lastError) finish(new Error(chrome.runtime.lastError.message));
    });
  });
}

async function handleRestrictedPage(tabId, query, port) {
  // 현재 페이지 elements 없이 의도만 보내 navigate 의도 추출
  const response = await callPlan(query, { url: "", elements: [] });

  if (response.explanation) {
    await notifySidebar(port, {
      type: "ASSISTANT_MESSAGE",
      payload: { text: response.explanation },
    });
  }

  const actions = response.actions || [];
  const firstNav = actions[0];
  if (!firstNav || firstNav.type !== "navigate" || !firstNav.url) {
    throw new Error(
      "현재 브라우저 페이지에서는 요청을 바로 실행하기 어려워요. " +
        "'쿠팡에서 X 검색해줘' / '주민등록등본 발급받고 싶어' 처럼 갈 사이트를 알려주시면 곧장 이동해드릴게요."
    );
  }

  await notifySidebar(port, {
    type: "ACTION_START",
    payload: { action: firstNav, stepIndex: 0, total: actions.length },
  });
  await navigateTabAndWait(tabId, firstNav.url);
  port.postMessage({ type: "ACTION_DONE", payload: { stepIndex: 0 } });

  const remaining = actions.slice(1);
  if (remaining.length === 0) {
    await postNavigateFeedback({ completed: true }, tabId);
    await notifySidebar(port, {
      type: "AUTOMATION_COMPLETE",
      payload: { navigation_id: navFeedbackCtx?.navigation_id ?? null },
    });
    return;
  }

  // navigate된 새 페이지에 content script 주입 후 남은 액션 실행
  await ensureContentScript(tabId);
  await new Promise((r) => setTimeout(r, 800));
  await runActions(remaining, tabId, port, { query });
}

// ── /navigate 실행 피드백 (few-shot 자가 개선 루프) ─────────
// 완료 시 도착 URL 을 서버로 회신 → "전 단계 완료 AND 도착 일치 (또는 👍)"
// 를 통과한 사례만 코퍼스 적재. 실패해도 본 흐름에는 영향 없음.
let navFeedbackCtx = null;

async function postNavigateFeedback({ completed, abandoned = false, rating = null }, tabId) {
  const navigationId = navFeedbackCtx?.navigation_id;
  if (!navigationId) return;
  try {
    const sess = await getSession();
    const tab = tabId ? await chrome.tabs.get(tabId).catch(() => null) : null;
    const finalUrl =
      tab?.url && !RESTRICTED_URL_RE.test(tab.url) ? tab.url : null;
    await postJSON("/navigate/feedback", {
      navigation_id: navigationId,
      session_id: sess.session_id,
      completed,
      final_url: finalUrl,
      abandoned,
      rating,
    });
  } catch (err) {
    console.warn("[eeum] navigate feedback failed:", err);
  }
}

// ── 액션 실행 파이프라인 ───────────────────────────────────
const runtime = {
  running: false,
  resumeResolver: null,
  awaitingInputTabId: null, // await_type/await_select 진행 중일 때 set
};

// 요소 매칭이 필요한 액션 — 실패 시 도착 후 재계획 대상
const ELEMENT_ACTION_TYPES = new Set([
  "click", "click_text", "type", "select", "highlight",
  "await_click", "await_click_text", "await_type", "await_select",
]);

// 도착 후 재계획 — 실행 중 요소 매칭이 실패하면 지금 페이지의 fresh DOM 으로
// 같은 질의를 1회 재질의한다. 저장 descriptor 가 페이지 변경으로 통째로 죽었을 때의
// 복구 경로. replanned 플래그로 무한 루프 방지.
async function tryReplan(query, tabId, port) {
  try {
    const snapshot = await fetchCurrentSnapshot(tabId);
    if (!snapshot?.state_id) return false;
    await notifySidebar(port, {
      type: "ASSISTANT_MESSAGE",
      payload: { text: "페이지가 변경된 것 같아요. 현재 화면에서 다시 찾아볼게요." },
    });
    const response = await callPlan(query, snapshot);
    const actions = response.actions || [];
    if (!actions.length) return false;
    if (response.explanation) {
      await notifySidebar(port, {
        type: "ASSISTANT_MESSAGE",
        payload: { text: response.explanation },
      });
    }
    await runActions(actions, tabId, port, { query, replanned: true });
    return true;
  } catch (err) {
    console.warn("[eeum] replan failed:", err);
    return false;
  }
}

async function runActions(actions, tabId, port, opts = {}) {
  runtime.running = true;
  const total = actions.length;

  for (let i = 0; i < total; i++) {
    if (!runtime.running) break;

    const action = actions[i];
    await notifySidebar(port, {
      type: "ACTION_START",
      payload: { action, stepIndex: i, total },
    });

    // restricted 페이지(chrome://newtab 등)에서는 content script 주입 불가.
    // navigate 만 chrome.tabs.update 로 직접 처리하고, 그 외 액션은 에러.
    const tabInfo = await chrome.tabs.get(tabId).catch(() => null);
    const onRestricted = isRestrictedUrl(tabInfo?.url);
    const beforeActionUrl = tabInfo?.url || "";

    let result;
    let openedTabIds = [];
    if (onRestricted) {
      if (action.type === "navigate") {
        try {
          await chrome.tabs.update(tabId, { url: action.url });
          // 페이지 로드 + content script 정착 대기
          await new Promise((r) => setTimeout(r, 1800));
          result = { ok: true, navigated: true };
        } catch (err) {
          result = { ok: false, error: String(err.message || err) };
        }
      } else {
        result = {
          ok: false,
          error:
            "현재 브라우저 내부 페이지에서는 실행할 수 없습니다. 먼저 navigate 액션이 필요합니다.",
        };
      }
    } else {
      // await_type/await_select 는 content.js 가 끝날 때까지 블록되므로
      // 사이드패널 안내(WAIT_FOR_USER) 를 먼저 띄우고, RESUME 신호를 content 로 포워딩.
      if (AWAIT_INPUT_ACTIONS.has(action.type)) {
        runtime.awaitingInputTabId = tabId;
        await notifySidebar(port, {
          type: "WAIT_FOR_USER",
          payload: { instruction: instructionFor(action) },
        });
      }
      if (action.type === "await_click" || action.type === "await_click_text") {
        await notifySidebar(port, {
          type: "ASSISTANT_MESSAGE",
          payload: { text: instructionFor(action) },
        });
      }

      const stopTabWatch = watchOpenedTabs(tabId);
      result = await sendToTab(tabId, {
        type: "EXECUTE_ACTION",
        payload: { action },
      });
      openedTabIds = stopTabWatch();

      runtime.awaitingInputTabId = null;
    }

    if (!result || !result.ok) {
      if (action.trigger_key && action.from_state_id && action.to_state_id) {
        postJSON("/dom/transition/result", {
          from_state_id: action.from_state_id,
          to_state_id: action.to_state_id,
          trigger_key: action.trigger_key,
          located: false,
          action_succeeded: false,
          xpath_fallback: action.xpath || null,
        }).catch(() => {});
      }
      // 요소 매칭 실패 — 지금 보고 있는 fresh DOM 으로 1회 재계획 시도
      if (
        !opts.replanned &&
        opts.query &&
        !onRestricted &&
        ELEMENT_ACTION_TYPES.has(action.type) &&
        (await tryReplan(opts.query, tabId, port))
      ) {
        return;
      }
      await notifySidebar(port, {
        type: "ACTION_ERROR",
        payload: {
          stepIndex: i,
          error: userFacingError(result?.error ?? "content script 응답 없음"),
        },
      });
      runtime.running = false;
      return;
    }

    // resolver 가 보정 매칭(heal)했으면 서버 저장본 갱신 — 페이지 변경 적응
    if (result.heal) {
      postJSON("/dom/element/heal", result.heal).catch(() => {});
    }

    if (action.trigger_key && action.from_state_id && action.to_state_id) {
      const actionSucceeded =
        action.type === "await_click" || action.type === "await_click_text"
          ? !!result.userClicked
          : true;
      postJSON("/dom/transition/result", {
        from_state_id: action.from_state_id,
        to_state_id: action.to_state_id,
        trigger_key: action.trigger_key,
        located: true,
        action_succeeded: actionSucceeded,
        xpath_fallback: action.xpath || null,
      }).catch(() => {});
    }

    if (result.waitForUser) {
      await notifySidebar(port, {
        type: "WAIT_FOR_USER",
        payload: { instruction: result.instruction },
      });
      await new Promise((resolve) => {
        runtime.resumeResolver = resolve;
      });
      runtime.resumeResolver = null;
    }

    // await_click 결과: 사용자가 강조된 요소를 클릭하지 않으면 시퀀스 중단.
    if (action.type === "await_click" || action.type === "await_click_text") {
      if (!result.userClicked) {
        port?.postMessage({ type: "ACTION_DONE", payload: { stepIndex: i } });
        const text = result.timedOut
          ? "대기 시간이 초과되어 작업을 중단합니다. 필요하면 다시 요청해주세요."
          : "사용자가 다른 동작을 선택하여 이후 단계를 중단합니다.";
        await notifySidebar(port, {
          type: "ASSISTANT_MESSAGE",
          payload: { text },
        });
        // 사용자 선택에 의한 중단 — 경로 고장이 아니므로 abandoned 로만 기록
        await postNavigateFeedback({ completed: false, abandoned: true }, tabId);
        await notifySidebar(port, { type: "AUTOMATION_COMPLETE" });
        runtime.running = false;
        return;
      }
    }

    port?.postMessage({ type: "ACTION_DONE", payload: { stepIndex: i } });

    // 클릭이 그래도 새 탭/창을 열었으면 (window.open 류) 그 URL 을 현재 탭으로
    // 끌어오고 새 탭은 닫는다 — 흐름과 사이드패널을 현재 탭에 고정.
    const openedTabId = openedTabIds.length
      ? openedTabIds[openedTabIds.length - 1]
      : null;
    if (openedTabId !== null) {
      const openedUrl = await waitForTabUrl(openedTabId);
      for (const id of openedTabIds) {
        await chrome.tabs.remove(id).catch(() => {});
      }
      if (openedUrl) {
        await chrome.tabs.update(tabId, { url: openedUrl }).catch(() => {});
        const ready = await waitForTabReady(tabId, beforeActionUrl);
        if (!ready) {
          await notifySidebar(port, {
            type: "ACTION_ERROR",
            payload: {
              stepIndex: i,
              error: "이동한 페이지의 로드가 완료되지 않아 다음 동작을 안내하지 못했습니다.",
            },
          });
          runtime.running = false;
          return;
        }
      }
    } else if (action.type === "navigate") {
      // 명시적 navigate 는 이동이 보장된 액션 — 로드 완료를 그대로 기다린다
      const ready = await waitForTabReady(tabId, beforeActionUrl);
      if (!ready) {
        await notifySidebar(port, {
          type: "ACTION_ERROR",
          payload: {
            stepIndex: i,
            error: "이동한 페이지의 로드가 완료되지 않아 다음 동작을 안내하지 못했습니다.",
          },
        });
        runtime.running = false;
        return;
      }
    } else {
      // 클릭류 — 이동 여부를 관찰로 판단. 휴리스틱(result.navigated)은 grace 를
      // 늘리는 힌트로만 쓰고, 이동이 관찰되지 않으면 에러 없이 다음 단계 진행.
      const observed = await observeNavigation(
        tabId, beforeActionUrl, result.navigated ? 4000 : 1200
      );
      if (observed) {
        const ready = await waitForTabReady(tabId, beforeActionUrl);
        if (!ready) {
          await notifySidebar(port, {
            type: "ACTION_ERROR",
            payload: {
              stepIndex: i,
              error: "이동한 페이지의 로드가 완료되지 않아 다음 동작을 안내하지 못했습니다.",
            },
          });
          runtime.running = false;
          return;
        }
      } else {
        await new Promise((r) => setTimeout(r, CFG.ACTION_DELAY_MS));
      }
    }
  }

  const aborted = !runtime.running; // 사용자 STOP 으로 끊긴 경우
  await postNavigateFeedback({ completed: !aborted, abandoned: aborted }, tabId);
  // navigation_id 가 있으면 사이드바가 완료 버블에 👍/👎 평가 버튼을 띄운다
  await notifySidebar(port, {
    type: "AUTOMATION_COMPLETE",
    payload: {
      navigation_id: !aborted ? navFeedbackCtx?.navigation_id ?? null : null,
    },
  });
  runtime.running = false;
}

// ── sidebar 와의 Port ──────────────────────────────────────
let activePort = null;

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "sidebar") return;
  activePort = port;

  port.onMessage.addListener(async (msg) => {
    if (msg.type === "USER_MESSAGE") {
      try {
        await postLog("user", msg.payload.text);
        port.postMessage({ type: "ASSISTANT_THINKING" });

        const tabId = await getActiveTabId();
        if (!tabId) throw new Error("활성 탭을 찾을 수 없습니다.");

        const tabInfo = await chrome.tabs.get(tabId).catch(() => null);
        const tabUrl = tabInfo?.url || "";
        if (!tabUrl || RESTRICTED_URL_RE.test(tabUrl)) {
          // 브라우저 내부 페이지면 빈 snapshot으로 의도만 추출해 곧장 navigate.
          await handleRestrictedPage(tabId, msg.payload.text, port);
          return;
        }

        const snapshot = await fetchCurrentSnapshot(tabId);
        if (!snapshot?.state_id) {
          throw new Error(
            "페이지 콘텐츠를 인식하지 못했습니다. 페이지를 새로고침한 뒤 다시 시도해주세요."
          );
        }

        const response = await callPlan(msg.payload.text, snapshot);

        if (response.explanation) {
          await notifySidebar(port, {
            type: "ASSISTANT_MESSAGE",
            payload: { text: response.explanation },
          });
        }

        if (response.needs_more_elements) {
          await notifySidebar(port, {
            type: "ASSISTANT_MESSAGE",
            payload: { text: "요청하신 항목을 찾지 못했어요. 페이지를 스크롤하거나 다른 표현으로 다시 요청해주세요." },
          });
        }

        await runActions(response.actions || [], tabId, port, {
          query: msg.payload.text,
        });
      } catch (err) {
        console.error("[eeum] request failed:", err);
        await notifySidebar(port, {
          type: "ACTION_ERROR",
          payload: { stepIndex: -1, error: userFacingError(err.message || err) },
        });
      }
    } else if (msg.type === "RATE_NAVIGATION") {
      // 완료 버블의 👍/👎 — 코퍼스 적재 확정/철회의 골드 라벨
      try {
        const sess = await getSession();
        await postJSON("/navigate/feedback", {
          navigation_id: msg.payload.navigation_id,
          session_id: sess.session_id,
          rating: msg.payload.rating,
        });
      } catch (err) {
        console.warn("[eeum] rating feedback failed:", err);
      }
    } else if (msg.type === "STOP_AUTOMATION") {
      runtime.running = false;
      if (runtime.resumeResolver) {
        runtime.resumeResolver();
        runtime.resumeResolver = null;
      }
      await postLog("assistant", "작업이 중지되었습니다.");
    } else if (msg.type === "RESUME_AUTOMATION") {
      if (runtime.resumeResolver) {
        runtime.resumeResolver();
        runtime.resumeResolver = null;
      }
      // await_type/await_select 진행 중이면 content.js 의 "계속" 누른 효과로 RESUME 포워딩.
      if (runtime.awaitingInputTabId !== null) {
        sendToTab(runtime.awaitingInputTabId, { type: "RESUME_AWAIT_INPUT" });
      }
    } else if (msg.type === "DB_STATS") {
      try {
        const baseUrl = await getServerUrl();
        const res = await fetch(`${baseUrl}/admin/stats`);
        const data = await res.json();
        port.postMessage({ type: "DB_STATS_RESULT", payload: data });
      } catch (err) {
        port.postMessage({
          type: "DB_STATS_RESULT",
          payload: { error: String(err.message || err) },
        });
      }
    } else if (msg.type === "CLEAR_CONVERSATION") {
      await clearSession();
      port.postMessage({ type: "CONVERSATION_CLEARED" });
    } else if (msg.type === "REQUEST_HISTORY") {
      try {
        const known = await getKnownSessions();
        const { session_id: current } = await getSession();
        if (known.length === 0) {
          port.postMessage({
            type: "HISTORY_LIST",
            payload: { sessions: [], current_session_id: current },
          });
          return;
        }
        const data = await postJSON("/conversations/sessions", {
          session_ids: known,
        });
        // known_sessions 순서대로 정렬 (최신 발급 순)
        const byId = new Map((data.sessions || []).map((s) => [s.session_id, s]));
        const ordered = known
          .map((sid) => byId.get(sid) || { session_id: sid, title: null, last_activity: null });
        port.postMessage({
          type: "HISTORY_LIST",
          payload: { sessions: ordered, current_session_id: current },
        });
      } catch (err) {
        console.warn("[eeum] history fetch failed:", err);
        port.postMessage({
          type: "HISTORY_LIST",
          payload: { sessions: [], current_session_id: null, error: String(err.message || err) },
        });
      }
    } else if (msg.type === "NEW_SESSION") {
      await clearSession();
      port.postMessage({ type: "SESSION_LOADED", payload: { session_id: null, messages: [] } });
    } else if (msg.type === "DELETE_SESSION") {
      try {
        const sid = msg.payload.session_id;
        await deleteJSON(`/conversations/${encodeURIComponent(sid)}`);
        const { session_id: current } = await getSession();
        const wasCurrent = current === sid;
        if (wasCurrent) await clearSession();
        await unregisterKnownSession(sid);
        port.postMessage({
          type: "SESSION_DELETED",
          payload: { session_id: sid, was_current: wasCurrent },
        });
      } catch (err) {
        port.postMessage({
          type: "SESSION_DELETE_ERROR",
          payload: { error: String(err.message || err) },
        });
      }
    } else if (msg.type === "SWITCH_SESSION") {
      try {
        const sid = msg.payload.session_id;
        const data = await getJSON(`/conversations/${encodeURIComponent(sid)}`);
        // 사이드바에서 새로 보낼 메시지가 이 세션에 이어지도록 storage에도 반영.
        // expires_at은 다음 서버 응답에서 정확한 값으로 덮어쓰여진다.
        const fakeExpires = new Date(Date.now() + 7 * 24 * 60 * 60 * 1000).toISOString();
        await saveSession(sid, fakeExpires);
        port.postMessage({
          type: "SESSION_LOADED",
          payload: { session_id: sid, messages: data.messages || [] },
        });
        // 세션의 마지막 사이트로 활성 탭 이동.
        // 현재 URL과 같으면 새로고침 안 함 (스크롤/입력 상태 보존).
        if (data.last_url) {
          try {
            const tabId = await getActiveTabId();
            if (tabId) {
              const tab = await chrome.tabs.get(tabId).catch(() => null);
              if (tab && tab.url !== data.last_url) {
                await chrome.tabs.update(tabId, { url: data.last_url });
              }
            }
          } catch (navErr) {
            console.warn("[eeum] session URL restore failed:", navErr);
          }
        }
      } catch (err) {
        port.postMessage({
          type: "SESSION_LOAD_ERROR",
          payload: { error: String(err.message || err) },
        });
      }
    }
  });

  port.onDisconnect.addListener(() => {
    if (activePort === port) activePort = null;
  });
});
