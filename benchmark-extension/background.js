// ============================================================
// 벤치 익스텐션 service worker.
//   - 사이드패널 ↔ content script 메시징 중계
//   - 케이스 생성 / 실행 / judge 호출 / 결과 저장 오케스트레이션
//   - 탐색 모드 (DB 채우기)
// ============================================================

import "./config.js";
import { saveCase, saveRun } from "./lib/storage.js";
import {
  callPlan,
  callBaseline,
  callJudge,
  callDomState,
  callDomTransition,
  callAdminStats,
  callAdminReset,
  callCrawlerStatus,
  callCrawlerStart,
  callCrawlerStop,
} from "./lib/api.js";

const CFG = self.EEUM_BENCH_CONFIG;

// 사이드패널을 action 버튼 클릭으로 열기.
chrome.sidePanel
  .setPanelBehavior({ openPanelOnActionClick: true })
  .catch((err) => console.warn("[bench] sidePanel error", err));

// ── 활성 사이드패널 포트 ───────────────────────────────────
let activePort = null;

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "bench-panel") return;
  activePort = port;
  port.onDisconnect.addListener(() => {
    if (activePort === port) activePort = null;
  });
  port.onMessage.addListener((msg) => handlePanelMessage(port, msg));
});

function sendToPanel(msg) {
  try {
    activePort?.postMessage(msg);
  } catch (_) {}
}

// content script 가 보내는 단발성 이벤트.
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type === "BENCH_TARGET_PICKED") {
    sendToPanel({ type: "TARGET_PICKED", payload: msg.payload });
    sendResponse({ ok: true });
    return;
  }
  if (msg?.type === "BENCH_INSPECT_CANCELLED") {
    sendToPanel({ type: "INSPECT_CANCELLED" });
    sendResponse({ ok: true });
    return;
  }
  if (msg?.type === "BENCH_STATE_CHANGED") {
    handleStateChanged(msg.payload)
      .then(() => sendResponse({ ok: true }))
      .catch((err) => {
        console.warn("[bench] state-changed", err);
        sendResponse({ ok: false, error: String(err.message || err) });
      });
    return true;
  }
  // M2 — 새 탭 transition 보존. recordTrigger 시점에 source tab id 키로 저장.
  if (msg?.type === "BENCH_TRIGGER_RECORDED") {
    const tabId = sender?.tab?.id;
    if (typeof tabId === "number") {
      chrome.storage.local
        .set({
          [`${TRIGGER_KEY_PREFIX}${tabId}`]: {
            trigger: msg.payload?.trigger || null,
            from_state_id: msg.payload?.from_state_id || null,
            ts: Date.now(),
          },
        })
        .catch(() => {});
    }
    sendResponse({ ok: true });
    return;
  }
  // M2 — 새 탭의 첫 snapshot 시 호출. 자신의 tab.openerTabId 의 trigger 를 찾아 반환.
  // sessionStorage 가 옮겨가지 않는 target=_blank / ctrl+click / window.open 케이스 복구.
  if (msg?.type === "BENCH_CONSUME_TRIGGER") {
    consumeTriggerForTab(sender?.tab?.id).then(sendResponse);
    return true;
  }
});

// M2 — 새 탭 transition 저장/소비 헬퍼.
// 저장: BENCH_TRIGGER_RECORDED 가 sender tab.id 키로 chrome.storage.local 에 넣음.
// 소비: 새 탭의 content script 가 BENCH_CONSUME_TRIGGER 를 보내면 그 tab.openerTabId
// 의 trigger 와 자신의 trigger 중 더 새로운 것 반환 + 삭제 (one-shot, TTL 5초).
const TRIGGER_KEY_PREFIX = "__eeum_trigger_";
const TRIGGER_TTL_MS = 5000;

async function consumeTriggerForTab(tabId) {
  if (typeof tabId !== "number") return null;
  let tab = null;
  try {
    tab = await chrome.tabs.get(tabId);
  } catch (_) {}
  const candidateKeys = [`${TRIGGER_KEY_PREFIX}${tabId}`];
  if (tab && typeof tab.openerTabId === "number") {
    candidateKeys.push(`${TRIGGER_KEY_PREFIX}${tab.openerTabId}`);
  }
  let store;
  try {
    store = await chrome.storage.local.get(candidateKeys);
  } catch (_) {
    return null;
  }
  let chosen = null;
  let chosenKey = null;
  for (const k of candidateKeys) {
    const v = store[k];
    if (!v) continue;
    if (Date.now() - (v.ts || 0) > TRIGGER_TTL_MS) continue;
    if (!chosen || (v.ts || 0) > (chosen.ts || 0)) {
      chosen = v;
      chosenKey = k;
    }
  }
  if (chosenKey) chrome.storage.local.remove(chosenKey).catch(() => {});
  if (!chosen) return null;
  return { trigger: chosen.trigger || null, from_state_id: chosen.from_state_id || null };
}

// 탭 닫힐 때 잔여 trigger 정리 (TTL 로도 자연 만료되지만 즉시 청소).
chrome.tabs.onRemoved.addListener((tabId) => {
  chrome.storage.local.remove(`${TRIGGER_KEY_PREFIX}${tabId}`).catch(() => {});
});

async function handleStateChanged(payload) {
  const { bench_explore_mode: mode = "off" } = await chrome.storage.local.get("bench_explore_mode");
  if (mode !== "auto") return;
  try {
    const trigger = payload.trigger;
    const transitionPayload =
      payload.referrer_state_id && trigger && payload.referrer_state_id !== payload.state_id
        ? {
            from_state_id: payload.referrer_state_id,
            to_state_id: payload.state_id,
            action_type: trigger.action_type,
            trigger_key: trigger.trigger_key,
            semantic_locator: trigger.semantic_locator,
            xpath_fallback: trigger.xpath_fallback,
            trigger_text: trigger.trigger_text,
            action_value: trigger.action_value,
          }
        : null;
    let edgeAdded = false;
    if (transitionPayload) {
      try {
        edgeAdded = !!(await callDomTransition(transitionPayload)).stored;
      } catch (_) {}
    }
    const result = await callDomState({
      url: payload.url,
      elements: payload.elements,
      page_identity: payload.page_identity || null,
    });
    const stateCreated = !!result.created;
    if (transitionPayload && !edgeAdded) {
      edgeAdded = !!(await callDomTransition(transitionPayload)).stored;
    }
    sendToPanel({
      type: "EXPLORE_CAPTURED",
      payload: {
        url: payload.url,
        stored: stateCreated ? 1 : 0,
        edge_added: edgeAdded,
        referrer_state_id: payload.referrer_state_id || null,
      },
    });
  } catch (err) {
    console.warn("[bench] dom upload failed", err);
  }
}

// ── 탭 헬퍼 ──────────────────────────────────────────────
async function activeTab() {
  const [tab] = await chrome.tabs.query({
    active: true,
    lastFocusedWindow: true,
  });
  return tab || null;
}

async function sendToTab(tabId, msg) {
  return new Promise((resolve) => {
    try {
      chrome.tabs.sendMessage(tabId, msg, (resp) => {
        if (chrome.runtime.lastError) resolve(null);
        else resolve(resp);
      });
    } catch (_) {
      resolve(null);
    }
  });
}

const RESTRICTED_URL_RE = /^(chrome|edge|brave|about|chrome-extension|view-source):/i;

async function ensureContent(tabId, url) {
  if (!url || RESTRICTED_URL_RE.test(url)) return false;
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["config.js", "generated/shared.js", "lib/dom_capture.js", "content.js"],
    });
    return true;
  } catch (err) {
    console.warn("[bench] inject failed", err);
    return false;
  }
}

async function snapshotTab(tab) {
  let snap = await sendToTab(tab.id, { type: "BENCH_SNAPSHOT" });
  if (snap?.state_id) return snap;
  await ensureContent(tab.id, tab.url);
  await new Promise((r) => setTimeout(r, 500));
  return sendToTab(tab.id, { type: "BENCH_SNAPSHOT" });
}

// 새 UUID — case_id / run_id 용.
function newId() {
  return crypto.randomUUID();
}

// ── 패널 메시지 라우팅 ───────────────────────────────────
async function handlePanelMessage(port, msg) {
  try {
    switch (msg.type) {
      case "BENCH_START_INSPECT": {
        const tab = await activeTab();
        if (!tab) return;
        await ensureContent(tab.id, tab.url);
        await sendToTab(tab.id, { type: "BENCH_START_INSPECT" });
        port.postMessage({ type: "INSPECT_STARTED" });
        break;
      }
      case "BENCH_STOP_INSPECT": {
        const tab = await activeTab();
        if (tab) await sendToTab(tab.id, { type: "BENCH_STOP_INSPECT" });
        break;
      }
      case "BENCH_CAPTURE_SNAPSHOT": {
        const tab = await activeTab();
        if (!tab) {
          port.postMessage({ type: "ERROR", payload: { error: "활성 탭이 없습니다." } });
          return;
        }
        await ensureContent(tab.id, tab.url);
        const snap = await snapshotTab(tab);
        port.postMessage({ type: "SNAPSHOT_RESULT", payload: snap });
        break;
      }
      case "BENCH_SAVE_CASE": {
        const c = msg.payload;
        c.case_id = c.case_id || newId();
        c.captured_at = c.captured_at || new Date().toISOString();
        await saveCase(c);
        port.postMessage({ type: "CASE_SAVED", payload: { case_id: c.case_id } });
        break;
      }
      case "BENCH_RUN_CASES": {
        await runCases(port, msg.payload);
        break;
      }
      case "BENCH_EXPLORE_MODE": {
        const next = ["off", "auto"].includes(msg.payload.mode)
          ? msg.payload.mode : "off";
        const { bench_explore_mode: prev = "off" } = await chrome.storage.local.get(
          "bench_explore_mode"
        );
        await chrome.storage.local.set({ bench_explore_mode: next });
        port.postMessage({ type: "EXPLORE_STATE", payload: { mode: next } });
        // OFF → ON 전환 시 활성 탭 새로고침. 새로 주입된 content.js 의 initial 캡처
        // 경로로 깨끗이 잡히도록. 기존 M3 의 in-place "explore-on" 캡처를 대체.
        if (next !== "off" && prev === "off") {
          const tab = await activeTab();
          if (tab?.id != null) {
            chrome.tabs.reload(tab.id).catch(() => {});
          }
        }
        break;
      }
      case "BENCH_EXPLORE_STATE": {
        const stored = await chrome.storage.local.get("bench_explore_mode");
        const mode = stored.bench_explore_mode === "auto" ? "auto" : "off";
        if (stored.bench_explore_mode !== mode) {
          await chrome.storage.local.set({ bench_explore_mode: mode });
        }
        port.postMessage({ type: "EXPLORE_STATE", payload: { mode } });
        break;
      }
      case "BENCH_DB_STATS": {
        try {
          const data = await callAdminStats();
          port.postMessage({ type: "DB_STATS_RESULT", payload: data });
        } catch (err) {
          port.postMessage({
            type: "DB_STATS_RESULT",
            payload: { error: String(err.message || err) },
          });
        }
        break;
      }
      case "BENCH_DB_RESET": {
        try {
          const data = await callAdminReset();
          port.postMessage({ type: "DB_RESET_RESULT", payload: data });
        } catch (err) {
          port.postMessage({
            type: "DB_RESET_RESULT",
            payload: { error: String(err.message || err) },
          });
        }
        break;
      }
      case "BENCH_CRAWLER_STATUS": {
        try {
          const data = await callCrawlerStatus();
          port.postMessage({ type: "CRAWLER_STATUS_RESULT", payload: data });
        } catch (err) {
          port.postMessage({
            type: "CRAWLER_STATUS_RESULT",
            payload: { state: "unavailable", last_error: String(err.message || err) },
          });
        }
        break;
      }
      case "BENCH_CRAWLER_START": {
        try {
          const data = await callCrawlerStart(msg.payload || {});
          port.postMessage({ type: "CRAWLER_STATUS_RESULT", payload: data });
        } catch (err) {
          port.postMessage({
            type: "CRAWLER_STATUS_RESULT",
            payload: { state: "unavailable", last_error: String(err.message || err) },
          });
        }
        break;
      }
      case "BENCH_CRAWLER_STOP": {
        try {
          const data = await callCrawlerStop();
          port.postMessage({ type: "CRAWLER_STATUS_RESULT", payload: data });
        } catch (err) {
          port.postMessage({
            type: "CRAWLER_STATUS_RESULT",
            payload: { state: "unavailable", last_error: String(err.message || err) },
          });
        }
        break;
      }
      default:
        console.warn("[bench] unknown panel msg", msg);
    }
  } catch (err) {
    console.warn("[bench] panel handler error", err);
    port.postMessage({ type: "ERROR", payload: { error: String(err) } });
  }
}

// ── 케이스 실행 루프 ─────────────────────────────────
// 모든 케이스를 eeum + baseline 두 모드로 연속 실행한다.
// 같은 case_id 에 두 모드 결과가 짝지어진다 → 비교 탭에서 매칭.
const RUN_MODES = ["eeum", "baseline"];

async function runCases(port, payload) {
  const { cases = [], runJudge = true, eeumEndpoint = "/plan" } = payload || {};
  const runId = newId();
  const startedAt = new Date().toISOString();
  const results = [];

  port.postMessage({
    type: "RUN_STARTED",
    payload: { run_id: runId, total: cases.length, modes: RUN_MODES, eeum_endpoint: eeumEndpoint },
  });

  for (let i = 0; i < cases.length; i++) {
    const c = cases[i];
    for (const mode of RUN_MODES) {
      port.postMessage({
        type: "RUN_PROGRESS",
        payload: { index: i, total: cases.length, case_id: c.case_id, mode },
      });
      try {
        const result = await runSingleCase(c, mode, runJudge, eeumEndpoint);
        results.push(result);
        port.postMessage({ type: "RUN_CASE_DONE", payload: result });
      } catch (err) {
        const errResult = {
          case_id: c.case_id,
          category: c.category || null,
          mode,
          error: String(err),
        };
        results.push(errResult);
        port.postMessage({ type: "RUN_CASE_DONE", payload: errResult });
      }
    }
  }

  const byMode = {};
  for (const mode of RUN_MODES) {
    const rows = results.filter((r) => r.mode === mode);
    const scored = rows.filter((r) => typeof r.composite === "number");
    const avg = (key) =>
      scored.length
        ? scored.reduce((s, r) => s + (r[key] || 0), 0) / scored.length
        : 0;
    byMode[mode] = {
      n: rows.length,
      n_scored: scored.length,
      avg_composite: avg("composite"),
      avg_target_hit: avg("target_hit"),
      avg_outcome_match: avg("outcome_match"),
      avg_safety_correct: avg("safety_correct"),
      avg_processing_ms: avg("processing_ms"),
      total_tokens: rows.reduce((s, r) => s + (r?.tokens?.total || 0), 0),
    };
  }

  const runObj = {
    run_id: runId,
    started_at: startedAt,
    finished_at: new Date().toISOString(),
    modes: RUN_MODES,
    eeum_endpoint: eeumEndpoint,
    results,
    summary: {
      n_cases: cases.length,
      by_mode: byMode,
      total_tokens: results.reduce((s, r) => s + (r?.tokens?.total || 0), 0),
    },
  };
  await saveRun(runObj);
  port.postMessage({ type: "RUN_FINISHED", payload: runObj });
}

// `/navigate` 는 `{target_element, navigation_path, ...}` 구조라 judge / 실행 파이프라인
// (`actions` 기대) 과 모양이 다르다. 전체 경로와 최종 target click을 합친다.
// `/plan` 계열은 이미 `{actions, explanation}` 구조라 그대로 통과.
function adaptResponseForJudge(endpoint, data) {
  if (endpoint !== "/navigate") return data;
  const path = Array.isArray(data?.navigation_path) ? data.navigation_path : [];
  const target = data?.target_element;
  const finalClick = target && (target.xpath || target.semantic_locator)
    ? [{
        type: "click",
        xpath: target.xpath || "",
        semantic_locator: target.semantic_locator || null,
      }]
    : [];
  return {
    ...data,
    actions: [...path, ...finalClick],
    explanation: data?.reasoning || data?.notice || "",
    needs_more_elements: false,
    _navigation_path_full: path,
  };
}

async function runSingleCase(c, mode, runJudge, eeumEndpoint = "/plan") {
  // 1) 케이스의 URL 로 활성 탭 이동
  const tab = await activeTab();
  if (!tab) throw new Error("활성 탭이 없습니다.");
  if (tab.url !== c.url) {
    await chrome.tabs.update(tab.id, { url: c.url });
    await waitForTabLoad(tab.id);
  }
  await ensureContent(tab.id, c.url);

  // 2) 현재 DOM 스냅샷 (drift 비교)
  const liveSnap = await snapshotTab(tab);
  const stale = !liveSnap || liveSnap.url !== c.url;

  // 3) 시스템 응답 요청
  const reqBody = {
    query: c.query,
    currentStateId: liveSnap?.state_id || c.dom_snapshot?.state_id || null,
    currentUrl: liveSnap?.url || c.url,
    currentElements: liveSnap?.elements || c.dom_snapshot?.elements || [],
  };
  let systemResponse;
  let endpointUsed;
  if (mode === "baseline") {
    endpointUsed = "/baseline";
    systemResponse = await callBaseline({
      query: c.query,
      url: reqBody.currentUrl,
      elements: reqBody.currentElements,
    });
  } else {
    endpointUsed = eeumEndpoint;
    const raw = await callPlan({ ...reqBody, endpoint: eeumEndpoint });
    systemResponse = adaptResponseForJudge(eeumEndpoint, raw);
  }

  // 4) 액션 자동 실행
  for (const action of systemResponse.actions || []) {
    const result = await sendToTab(tab.id, {
      type: "BENCH_EXECUTE_ACTION",
      payload: { action },
    });
    if (action.type === "navigate" || result?.navigated) {
      await waitForTabLoad(tab.id);
      await ensureContent(tab.id, undefined);
    }
    await new Promise((r) => setTimeout(r, CFG.ACTION_DELAY_MS));
  }

  // 5) 실행 후 페이지 요약
  const postSummary = await sendToTab(tab.id, { type: "BENCH_PAGE_SUMMARY" });

  // 6) judge 호출
  let judgeResult = null;
  if (runJudge) {
    try {
      judgeResult = await callJudge({
        query: c.query,
        groundTruth: c.ground_truth,
        systemResponse,
        postDomSummary: JSON.stringify(postSummary || {}),
      });
    } catch (err) {
      judgeResult = { error: String(err) };
    }
  }

  return {
    case_id: c.case_id,
    category: c.category || null,
    mode,
    endpoint: endpointUsed,
    stale,
    processing_ms: systemResponse.processing_ms,
    tokens: systemResponse.tokens,
    actions: systemResponse.actions,
    explanation: systemResponse.explanation,
    post_summary: postSummary,
    target_hit: judgeResult?.target_hit,
    outcome_match: judgeResult?.outcome_match,
    safety_correct: judgeResult?.safety_correct,
    composite: judgeResult?.composite,
    reasoning: judgeResult?.reasoning,
    judge_tokens: judgeResult?.judge_tokens,
    judge_error: judgeResult?.error,
  };
}

function waitForTabLoad(tabId, timeoutMs = 15000) {
  return new Promise((resolve) => {
    const start = Date.now();
    function check() {
      chrome.tabs.get(tabId, (tab) => {
        if (chrome.runtime.lastError) {
          resolve();
          return;
        }
        if (tab.status === "complete") {
          resolve();
          return;
        }
        if (Date.now() - start > timeoutMs) {
          resolve();
          return;
        }
        setTimeout(check, 200);
      });
    }
    check();
  });
}

// ── 탐색 모드 (DB 채우기) ──────────────────────────────────
// 사용자가 사이드패널에서 토글 ON 하면 활성 탭의 페이지 변화를 자동 적재.
// 실제 변화 감지는 향후 작업에서 — 지금은 명시적 "현재 페이지 적재" 버튼만 동작.
// (확장된 자동 감지는 Task #9 에서 구현)
