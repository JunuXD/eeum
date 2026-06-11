// ============================================================
// 벤치 익스텐션 content script.
//   - 라벨링 인스펙터 모드 (hover 표시 + 클릭으로 타겟 마킹)
//   - 액션 자동 실행 (await_* 와 wait_for_user 는 "위임" 으로 기록만)
//   - background 가 호출하는 메시지: START_INSPECT, STOP_INSPECT,
//     REQUEST_SNAPSHOT, EXECUTE_ACTION, GET_PAGE_SUMMARY
// ============================================================

(function () {
  "use strict";

  if (window.__EEUM_BENCH_LOADED__) return;
  window.__EEUM_BENCH_LOADED__ = true;

  const CFG = self.EEUM_BENCH_CONFIG;
  const DOM = self.EEUM_DOM;

  // ── 라벨링 인스펙터 ─────────────────────────────────────────
  let inspectOverlay = null;
  let inspectActive = false;

  function ensureInspectOverlay() {
    if (inspectOverlay) return inspectOverlay;
    inspectOverlay = document.createElement("div");
    inspectOverlay.style.cssText = [
      "position:fixed",
      "pointer-events:none",
      "z-index:2147483647",
      `border:3px solid ${CFG.INSPECTOR_COLOR}`,
      "border-radius:6px",
      `box-shadow:0 0 0 2px ${CFG.INSPECTOR_COLOR}33, 0 0 14px ${CFG.INSPECTOR_COLOR}88`,
      "transition:all 60ms linear",
      "display:none",
    ].join(";");
    document.documentElement.appendChild(inspectOverlay);
    return inspectOverlay;
  }

  function moveInspectOverlay(rect) {
    const o = ensureInspectOverlay();
    o.style.display = "block";
    o.style.left = `${rect.left}px`;
    o.style.top = `${rect.top}px`;
    o.style.width = `${rect.width}px`;
    o.style.height = `${rect.height}px`;
  }

  function hideInspectOverlay() {
    if (inspectOverlay) inspectOverlay.style.display = "none";
  }

  function summarizeEl(el) {
    return {
      tag: el.tagName.toLowerCase(),
      text: (el.innerText || el.value || "").trim().slice(0, 200),
      aria_label: el.getAttribute("aria-label") || null,
      role: el.getAttribute("role") || null,
      xpath: DOM.getXPath(el),
      id: el.id || null,
      href: el.tagName === "A" ? el.getAttribute("href") : null,
      type: el.getAttribute("type") || null,
      name: el.getAttribute("name") || null,
      placeholder: el.getAttribute("placeholder") || null,
    };
  }

  function onInspectMove(e) {
    const el = e.target;
    if (!el || el === inspectOverlay) return;
    const rect = el.getBoundingClientRect();
    moveInspectOverlay(rect);
  }

  function onInspectClick(e) {
    e.preventDefault();
    e.stopPropagation();
    const el = document.elementFromPoint(e.clientX, e.clientY);
    if (!el) return;
    const summary = summarizeEl(el);
    chrome.runtime
      .sendMessage({ type: "BENCH_TARGET_PICKED", payload: summary })
      .catch(() => {});
    stopInspect();
  }

  function onInspectKey(e) {
    if (e.key === "Escape") {
      e.preventDefault();
      stopInspect();
      chrome.runtime
        .sendMessage({ type: "BENCH_INSPECT_CANCELLED" })
        .catch(() => {});
    }
  }

  function startInspect() {
    if (inspectActive) return;
    inspectActive = true;
    ensureInspectOverlay();
    document.addEventListener("mousemove", onInspectMove, true);
    document.addEventListener("click", onInspectClick, true);
    document.addEventListener("keydown", onInspectKey, true);
  }

  function stopInspect() {
    if (!inspectActive) return;
    inspectActive = false;
    document.removeEventListener("mousemove", onInspectMove, true);
    document.removeEventListener("click", onInspectClick, true);
    document.removeEventListener("keydown", onInspectKey, true);
    hideInspectOverlay();
  }

  // ── 액션 실행 (벤치 자동 모드) ─────────────────────────────
  // await_* / wait_for_user 는 "위임" 으로 분류만 하고 실제로는 멈추지 않는다.
  // 벤치는 "한 사이클에 한 응답" 만 평가하므로 멀티스텝 사용자 위임을 시뮬레이션할 필요 없음.

  function sleep(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  function findByText(text, elements) {
    const t = (text || "").trim();
    if (!t) return -1;
    let idx = elements.findIndex((e) => e.text === t);
    if (idx >= 0) return idx;
    return elements.findIndex((e) => e.text && e.text.includes(t));
  }

  // hover-driven 메뉴 대응 — visible 필터 무시하고 DOM 트리에서 찾기.
  function findHiddenTargetByText(text) {
    const t = (text || "").trim();
    if (!t) return null;
    const all = Array.from(document.querySelectorAll(DOM.SELECTOR));
    let exact = null;
    let partial = null;
    let partialLen = Infinity;
    for (const el of all) {
      const elText = (el.innerText || el.value || "").trim();
      if (!elText) continue;
      if (elText === t) { exact = el; break; }
      if (elText.includes(t) && elText.length < partialLen) {
        partial = el;
        partialLen = elText.length;
      }
    }
    return exact || partial;
  }
  function dispatchHover(el) {
    const opts = { bubbles: true, cancelable: true, view: window };
    for (const type of ["pointerover", "pointerenter", "mouseover", "mouseenter"]) {
      try { el.dispatchEvent(new MouseEvent(type, opts)); } catch (_) {}
    }
  }
  async function tryAncestorHover(el) {
    let node = el.parentElement;
    let hops = 0;
    while (node && hops < 5 && node !== document.body) {
      if (DOM.isVisible(node)) {
        dispatchHover(node);
        await sleep(180);
        return true;
      }
      node = node.parentElement;
      hops += 1;
    }
    return false;
  }

  async function executeOne(action) {
    if (action.type === "navigate") {
      location.href = action.url;
      return { ok: true, navigated: true };
    }
    if (action.type === "wait") {
      await sleep(action.ms);
      return { ok: true };
    }
    if (action.type === "scroll") {
      const delta = (action.direction === "down" ? 1 : -1) * action.amount;
      window.scrollBy({ top: delta, behavior: "smooth" });
      return { ok: true };
    }
    if (action.type === "wait_for_user" || action.type.startsWith("await_")) {
      // 벤치 모드: 위임 액션은 멈추지 않고 기록만 한다.
      return { ok: true, deferred: true };
    }
    if (action.type === "highlight") {
      return { ok: true };
    }
    if (action.type === "site_search") {
      return { ok: true, deferred: true };
    }

    let elements = DOM.extractElements();

    let target = null;
    let semanticMatchCount = null;
    let semanticMatches = [];
    const allowLegacyFallback = !action.semantic_locator;
    if (action.semantic_locator) {
      semanticMatches = DOM.findBySemanticLocator(action.semantic_locator);
      const visibleMatches = semanticMatches.filter(DOM.isVisible);
      semanticMatchCount = visibleMatches.length;
      if (visibleMatches.length === 1) target = visibleMatches[0];
      else if (visibleMatches.length > 1 && action.xpath) {
        const xpathTarget = DOM.findElementByXPath(action.xpath);
        if (xpathTarget && visibleMatches.includes(xpathTarget)) target = xpathTarget;
      }
    }
    if (!target && allowLegacyFallback && action.type === "click_text") {
      const idx = findByText(action.text, elements);
      if (idx >= 0) target = elements[idx]._el;
    } else if (!target && allowLegacyFallback && action.xpath) {
      target = DOM.findElementByXPath(action.xpath);
    }

    // hidden target 처리 — semantic locator 범위 안 후보도 조상 hover 후 재시도
    if (!target || !DOM.isVisible(target)) {
      let hidden = target;
      if (!hidden && action.semantic_locator) {
        if (semanticMatches.length === 1) hidden = semanticMatches[0];
        else if (semanticMatches.length > 1 && action.xpath) {
          const xpathTarget = DOM.findElementByXPath(action.xpath);
          if (xpathTarget && semanticMatches.includes(xpathTarget)) hidden = xpathTarget;
        }
      } else if (!hidden && allowLegacyFallback && action.type === "click_text") {
        hidden = findHiddenTargetByText(action.text);
      }
      if (hidden) {
        await tryAncestorHover(hidden);
        elements = DOM.extractElements();
        if (action.semantic_locator) {
          const visibleMatches = DOM.findBySemanticLocator(action.semantic_locator)
            .filter(DOM.isVisible);
          semanticMatchCount = visibleMatches.length;
          if (visibleMatches.length === 1) target = visibleMatches[0];
          else if (visibleMatches.length > 1 && action.xpath) {
            const xpathTarget = DOM.findElementByXPath(action.xpath);
            if (xpathTarget && visibleMatches.includes(xpathTarget)) target = xpathTarget;
          }
        } else if (action.type === "click_text") {
          const idx2 = findByText(action.text, elements);
          if (idx2 >= 0) target = elements[idx2]._el;
          else target = hidden;
        } else {
          // xpath 액션은 DOM.findElementByXPath 가 이미 hidden 도 찾음 — 그대로 사용
          target = hidden;
        }
      }
    }

    if (!target) {
      const locatorStatus = action.semantic_locator
        ? `semantic locator ${semanticMatchCount === 0 ? "불일치" : `${semanticMatchCount}개 중복 매칭`}`
        : "semantic locator 없음";
      const fallbackStatus = action.xpath ? `XPath fallback 실패: ${action.xpath}` : "XPath fallback 없음";
      return {
        ok: false,
        error: `요소를 찾을 수 없음 (${locatorStatus}, ${fallbackStatus})`,
      };
    }

    target.scrollIntoView({ block: "center", behavior: "smooth" });
    await sleep(200);

    switch (action.type) {
      case "click":
      case "click_text":
        if (action.action_type === "submit" && target.tagName === "FORM") target.requestSubmit();
        else target.click();
        return { ok: true };
      case "type":
        target.focus();
        target.value = action.value;
        target.dispatchEvent(new Event("input", { bubbles: true }));
        target.dispatchEvent(new Event("change", { bubbles: true }));
        return { ok: true };
      case "select":
        target.value = action.value;
        target.dispatchEvent(new Event("change", { bubbles: true }));
        return { ok: true };
      default:
        return { ok: false, error: `알 수 없는 액션: ${action.type}` };
    }
  }

  // ── 탐색 모드 자동 감지 ─────────────────────────────────────
  // background 가 STATE_CHANGED 를 받아서 explore auto일 때 State와 transition을 저장한다.
  let lastStateId = null;
  let previousStateId = null;
  let pendingTrigger = null;
  let pendingTriggerExpiresAt = 0;
  const TRIGGER_WINDOW_MS = 4000;
  const OBSERVER_DEBOUNCE_MS = 300;
  const ELEMENT_CHANGE_THRESHOLD = 3; // 5 → 3 — 작은 모달/탭 전환 (변화 2~4개) 잡기
  // recordTrigger 직후 click 으로 인한 변화를 빨리 잡기 위한 fast-poll. SPA/모달 등
  // MutationObserver 만 기다리지 않고 능동적으로 짧은 간격 polling.
  const FAST_POLL_DURATION_MS = 3000;
  const FAST_POLL_INTERVAL_MS = 200;
  let fastPollInterval = null;
  let fastPollEndsAt = 0;
  let lastElementCount = 0;

  // bench_explore 토글 캐시 — OFF 일 때 무거운 처리 (snapshot/메시지) 건너뜀.
  // chrome.storage.onChanged 로 토글 반영. OFF→ON 전환 시점의 capture 는 background 가
  // 활성 탭을 새로고침해서 처리 — 새 content.js 의 initial 경로로 자연스럽게 캡처됨.
  //
  // RACE 주의: 새 페이지 진입 시 storage.local.get 이 비동기라 그 사이 initial
  // scheduleSnapshot (100ms) 이 먼저 fire 되면 exploreEnabled 가 아직 false 라
  // skip 됨 → sessionStorage transition consume 도 못 해서 referrer 누락 → edge 안
  // 만들어짐. resolve 시점에 ON 으로 확정되면 즉시 한 번 더 trigger 해서 보강.
  let exploreEnabled = false;
  try {
    chrome.storage.local.get("bench_explore_mode").then((res) => {
      const wasEnabled = exploreEnabled;
      exploreEnabled = res.bench_explore_mode === "auto";
      if (exploreEnabled && !wasEnabled) {
        // storage 비동기 읽기 종료 시점에 ON 확정 — 한 번 더 capture (lastStateId
        // 가드로 중복 emit 안 됨). 이미 initial scheduleSnapshot 이 emit 했어도 무해.
        pushStateChanged("initial");
      }
    });
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== "local" || !("bench_explore_mode" in changes)) return;
      exploreEnabled = changes.bench_explore_mode.newValue === "auto";
      // OFF→ON 시점의 capture 는 background 의 reload 가 담당. 여기선 플래그만 갱신.
    });
  } catch (_) {}

  async function pushStateChanged(reason) {
    // 탐색 모드 OFF — snapshot/메시지 둘 다 skip. 비용 0.
    if (!exploreEnabled) return;
    const inTriggerWindow = Date.now() <= pendingTriggerExpiresAt;
    const snap = await DOM.snapshot();
    if (snap.state_id === lastStateId) {
      lastElementCount = snap.elements.length;
      return;
    }
    // 사용자 액션 없는 자동 변화(광고/타이머 등) 는 기록 안 함.
    // - url/initial: 페이지 진입 — 항상 기록 (cross-page trigger 보존을 위해
    //   sessionStorage 의 직전 transition 사용). 탐색 ON 시점의 capture 도 background 의
    //   reload 가 fresh content.js → "initial" 경로로 흐르게 함
    // - trigger-poll: recordTrigger 직후 fast-poll — user-driven 으로 간주
    // - container/count: DOM 변화만 — 직전 500ms in-memory trigger 가 있을 때만 기록
    const isPageEntry = reason === "url" || reason === "initial";
    const isUserPoll = reason === "trigger-poll";
    if (!isPageEntry && !inTriggerWindow && !isUserPoll) {
      // referrer 흐름 깨지지 않도록 lastStateId 는 갱신하지 않는다.
      lastElementCount = snap.elements.length;
      return;
    }
    previousStateId = lastStateId;
    lastStateId = snap.state_id;
    let trigger = inTriggerWindow ? pendingTrigger : null;
    // page entry — sessionStorage 에 직전 페이지에서 저장한 transition 이 있으면
    // trigger 와 referrer 를 같이 살린다 (full page load 후 in-memory 가 날아간 경우).
    // trigger-poll 은 sessionStorage 안 건드림 — 곧 이어올 새 페이지 initial 이 consume 하도록.
    if (reason === "url" || reason === "initial") {
      const persisted = await consumePersistedTransition();
      if (persisted) {
        if (!trigger) trigger = persisted.trigger;
        if (!previousStateId) previousStateId = persisted.from_state_id;
      }
    }
    pendingTrigger = null;
    pendingTriggerExpiresAt = 0;
    try {
      if (!chrome.runtime?.id) return;
      chrome.runtime
        .sendMessage({
          type: "BENCH_STATE_CHANGED",
          payload: {
            state_id: snap.state_id,
            url: snap.url,
            referrer_state_id: previousStateId,
            trigger,
            page_identity: snap.page_identity,
            elements: snap.elements,
          },
        })
        .catch(() => {});
    } catch (_) {}
    lastElementCount = snap.elements.length;
  }

  let snapshotTimer = null;
  function scheduleSnapshot(reason, delay = OBSERVER_DEBOUNCE_MS) {
    clearTimeout(snapshotTimer);
    snapshotTimer = setTimeout(() => pushStateChanged(reason), delay);
  }

  (function patchHistory() {
    const wrap = (name) => {
      const orig = history[name];
      history[name] = function () {
        const ret = orig.apply(this, arguments);
        window.dispatchEvent(new Event("bench:urlchange"));
        return ret;
      };
    };
    wrap("pushState");
    wrap("replaceState");
  })();

  window.addEventListener("popstate", () =>
    window.dispatchEvent(new Event("bench:urlchange"))
  );
  window.addEventListener("hashchange", () =>
    window.dispatchEvent(new Event("bench:urlchange"))
  );
  window.addEventListener("bench:urlchange", () => scheduleSnapshot("url", 300));

  const MAIN_CONTAINERS = ['main', '[role="main"]', "dialog", '[role="tabpanel"]'];
  new MutationObserver((mutations) => {
    if (!exploreEnabled) return;
    let containerSwapped = false;
    for (const m of mutations) {
      for (const node of m.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (MAIN_CONTAINERS.some((s) => node.matches?.(s))) {
          containerSwapped = true;
          break;
        }
      }
      if (containerSwapped) break;
    }
    if (containerSwapped) {
      scheduleSnapshot("container");
      return;
    }
    const currentCount = document.querySelectorAll(DOM.SELECTOR).length;
    if (Math.abs(currentCount - lastElementCount) >= ELEMENT_CHANGE_THRESHOLD) {
      scheduleSnapshot("count");
    }
  }).observe(document.documentElement, { childList: true, subtree: true });

  // sessionStorage 로 cross-page transition (trigger + 출발 state) 보존.
  // full page load (MPA) 시 in-memory pendingTriggerXpath 와 lastStateId 가 둘 다
  // 날아가서, trigger 와 referrer 둘 다 잃는 문제를 우회.
  // sessionStorage 는 tab 단위 + same-origin — same-tab 안 페이지 이동은 다 잡힘.
  // 새 탭/창 (target=_blank, ctrl+click 등) 은 sessionStorage 가 옮겨가지 않으므로
  // background 가 chrome.storage.local 에 tab-keyed 로 같이 저장 → 새 탭은 자신의
  // openerTabId 의 trigger 를 fallback 으로 읽어옴 (M2).
  const SESSION_TRANSITION_KEY = "__eeum_pending_transition";
  const SESSION_TRANSITION_TTL_MS = 5000;
  function persistTransitionForNextLoad(trigger) {
    try {
      sessionStorage.setItem(
        SESSION_TRANSITION_KEY,
        JSON.stringify({ trigger, from_state_id: lastStateId, ts: Date.now() })
      );
    } catch (_) {}
    // background 로도 통보 — 새 탭 transition (sessionStorage 안 옮겨가는 케이스)
    // 복구를 위해 background 가 sender.tab.id 로 키 만들어 저장.
    try {
      if (!chrome.runtime?.id) return;
      chrome.runtime
        .sendMessage({
          type: "BENCH_TRIGGER_RECORDED",
          payload: { trigger, from_state_id: lastStateId },
        })
        .catch(() => {});
    } catch (_) {}
  }
  async function consumePersistedTransition() {
    // 1) tab-local sessionStorage — same-tab full reload (MPA) 케이스
    try {
      const raw = sessionStorage.getItem(SESSION_TRANSITION_KEY);
      if (raw) {
        sessionStorage.removeItem(SESSION_TRANSITION_KEY);
        const obj = JSON.parse(raw);
        if (obj && Date.now() - (obj.ts || 0) <= SESSION_TRANSITION_TTL_MS) {
          return { trigger: obj.trigger || null, from_state_id: obj.from_state_id || null };
        }
      }
    } catch (_) {}
    // 2) cross-tab fallback — background 가 openerTabId 의 trigger 반환 (M2)
    try {
      if (!chrome.runtime?.id) return null;
      const resp = await chrome.runtime.sendMessage({ type: "BENCH_CONSUME_TRIGGER" });
      if (resp && (resp.trigger || resp.from_state_id)) {
        return { trigger: resp.trigger || null, from_state_id: resp.from_state_id || null };
      }
    } catch (_) {}
    return null;
  }

  async function recordTrigger(targetEl, actionType) {
    if (!targetEl || !lastStateId) return;
    const xpath = DOM.getXPath(targetEl);
    const semanticLocator = DOM.semanticLocator(targetEl);
    pendingTrigger = {
      action_type: actionType,
      trigger_key: await DOM.triggerKey(actionType, semanticLocator),
      semantic_locator: semanticLocator,
      xpath_fallback: xpath,
      trigger_text: (targetEl.innerText || "").trim().slice(0, 200) || null,
      action_value: actionType === "select" ? targetEl.value : null,
    };
    pendingTriggerExpiresAt = Date.now() + TRIGGER_WINDOW_MS;
    persistTransitionForNextLoad(pendingTrigger);
    startFastPoll();
  }

  // fast-poll — click/Enter/submit 직후 일정 시간 동안 짧은 간격으로 snapshot 시도.
  // MutationObserver/URL change 트리거만 기다리지 않고 능동적으로 변화를 잡아 latency 축소.
  // 첫 emit 이후엔 lastStateId 가드로 자동 idle.
  //
  // URL gate: polling 시작 시점의 URL 기억. 폴링 도중 URL 바뀌면 즉시 중단해서
  // URL change handler (50ms 후 fire) 가 새 페이지를 처리하도록 양보 — polling 이
  // 먼저 새 페이지 잡으면 sessionStorage transition 이 consume 안 되어 referrer 누락.
  let fastPollStartUrl = "";
  function startFastPoll() {
    fastPollEndsAt = Date.now() + FAST_POLL_DURATION_MS;
    if (fastPollInterval) {
      fastPollStartUrl = location.href; // 재시작 — startUrl 도 갱신
      return;
    }
    fastPollStartUrl = location.href;
    fastPollInterval = setInterval(() => {
      if (
        Date.now() > fastPollEndsAt ||
        !exploreEnabled ||
        location.href !== fastPollStartUrl
      ) {
        clearInterval(fastPollInterval);
        fastPollInterval = null;
        return;
      }
      scheduleSnapshot("trigger-poll", OBSERVER_DEBOUNCE_MS);
    }, FAST_POLL_INTERVAL_MS);
  }

  document.addEventListener(
    "click",
    (e) => {
      if (!exploreEnabled) return;
      const target = e.target.closest(DOM.SELECTOR);
      if (!target) return;
      recordTrigger(target, "click");
    },
    true
  );

  // Enter 키 — 검색창 submit 등 click 없는 user action 도 trigger 로 인정
  document.addEventListener(
    "keydown",
    (e) => {
      if (!exploreEnabled) return;
      return;
    },
    true
  );

  // form submit — Enter 외 submit button 클릭, 프로그래밍적 submit() 모두 커버
  document.addEventListener(
    "submit",
    (e) => {
      if (!exploreEnabled) return;
      const form = e.target;
      if (!form) return;
      // submit button 이 있으면 그 xpath 우선, 없으면 form 자체
      const submitter =
        e.submitter || form.querySelector('[type="submit"], button:not([type])');
      recordTrigger(submitter || form, "submit");
    },
    true
  );

  document.addEventListener(
    "change",
    (e) => {
      if (!exploreEnabled) return;
      const target = e.target;
      if (!target) return;
      if (target.matches("select")) recordTrigger(target, "select");
      else if (target.matches('input[type="checkbox"], input[type="radio"]')) {
        recordTrigger(target, "check");
      }
    },
    true
  );

  if (document.readyState === "complete") {
    scheduleSnapshot("initial", 300);
  } else {
    window.addEventListener("load", () => scheduleSnapshot("initial", 300));
  }

  // ── 페이지 요약 (judge 입력용 post_dom_summary) ─────────────
  function pageSummary() {
    const headings = Array.from(document.querySelectorAll("h1, h2, h3"))
      .slice(0, 8)
      .map((h) => h.innerText.trim().slice(0, 80))
      .filter(Boolean);
    const visibleText = (document.body?.innerText || "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 800);
    return {
      url: location.href,
      title: document.title,
      headings,
      visible_text: visibleText,
    };
  }

  // ── background 메시지 라우팅 ──────────────────────────────
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    (async () => {
      try {
        if (msg.type === "BENCH_START_INSPECT") {
          startInspect();
          sendResponse({ ok: true });
          return;
        }
        if (msg.type === "BENCH_STOP_INSPECT") {
          stopInspect();
          sendResponse({ ok: true });
          return;
        }
        if (msg.type === "BENCH_SNAPSHOT") {
          const snap = await DOM.snapshot();
          sendResponse(snap);
          return;
        }
        if (msg.type === "BENCH_EXECUTE_ACTION") {
          const result = await executeOne(msg.payload.action);
          sendResponse(result);
          return;
        }
        if (msg.type === "BENCH_PAGE_SUMMARY") {
          sendResponse(pageSummary());
          return;
        }
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  });
})();
