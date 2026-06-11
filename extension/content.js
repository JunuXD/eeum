// ============================================================
// Content Script
//   - 인터랙션 요소 추출 + XPath/semantic locator 계산
//   - background 의 REQUEST_DOM_SNAPSHOT 요청에 응답
//   - 서버 액션(xpath) → 현재 DOM 의 요소로 변환 후 실행
// ============================================================

(function () {
  "use strict";

  if (window.__EEUM_CONTENT_LOADED__) return;
  window.__EEUM_CONTENT_LOADED__ = true;

  const CFG = self.EEUM_CONFIG;
  const SHARED = self.EEUM_SHARED;

  // ── 1. xpath 생성 ──────────────────────────────────────────
  function getXPath(el) {
    if (!el || el.nodeType !== 1) return "";
    if (el === document.body) return "/html/body";

    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && node !== document.documentElement) {
      let index = 1;
      let sibling = node.previousSibling;
      while (sibling) {
        if (sibling.nodeType === 1 && sibling.tagName === node.tagName) index++;
        sibling = sibling.previousSibling;
      }
      parts.unshift(`${node.tagName.toLowerCase()}[${index}]`);
      node = node.parentNode;
    }
    return "/html/" + parts.join("/");
  }

  // ── 2. 인터랙션 요소 추출 ──────────────────────────────────
  const SELECTOR =
    'button, input, select, textarea, a, dialog, [role], [aria-label], [aria-modal], [aria-expanded]';
  const REAL_CONTROL_SELECTOR = "button, input, select, textarea, a";
  const REAL_CONTROL_TAGS = new Set(["BUTTON", "INPUT", "SELECT", "TEXTAREA", "A"]);

  function isVisible(el) {
    if (!el.isConnected) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) return false;
    const style = window.getComputedStyle(el);
    return style.visibility !== "hidden" && style.display !== "none";
  }

  function isMeaningful(el) {
    if (el.tagName === "DIALOG" || el.hasAttribute("aria-modal") || el.hasAttribute("aria-expanded")) {
      return true;
    }
    // 진짜 컨트롤(button/input/select/textarea/a) 은 그대로 통과.
    if (REAL_CONTROL_TAGS.has(el.tagName)) return true;
    // [role] / [aria-label] 매치된 wrapper 는 내부에 진짜 컨트롤이 없을 때만 채택.
    return !el.querySelector(REAL_CONTROL_SELECTOR);
  }

  // 사용자가 타이핑한 값(이메일/아이디/비밀번호 등 PII)은 절대 읽지 않는다.
  // value 가 라벨인 버튼류만 채택. 텍스트 입력류/textarea 는 빈 값.
  const SAFE_VALUE_TYPES = new Set(["button", "submit", "reset", "checkbox", "radio"]);
  function safeValue(el) {
    if (el.tagName === "INPUT") {
      const t = (el.getAttribute("type") || "text").toLowerCase();
      return SAFE_VALUE_TYPES.has(t) ? el.value : "";
    }
    return "";
  }

  function extractElements() {
    const nodes = Array.from(document.querySelectorAll(SELECTOR));
    const elements = [];
    for (const el of nodes) {
      if (!isVisible(el)) continue;
      if (!isMeaningful(el)) continue;
      const locator = SHARED.semanticLocator(el);
      elements.push({
        tag: el.tagName.toLowerCase(),
        text: (el.innerText || safeValue(el) || "").trim().slice(0, 200),
        aria_label: el.getAttribute("aria-label") || null,
        role: el.getAttribute("role") || null,
        xpath: getXPath(el),
        id: el.id || null,
        class_name: typeof el.className === "string" ? el.className : null,
        href: el.tagName === "A" ? el.getAttribute("href") : null,
        type: el.getAttribute("type") || null,
        name: el.getAttribute("name") || null,
        placeholder: el.getAttribute("placeholder") || null,
        semantic_locator: locator,
        _el: el, // 내부 참조 (직렬화 시 제거)
      });
    }
    return elements;
  }

  function stripInternal(elements) {
    return elements.map(({ _el, ...rest }) => rest);
  }

  function pageIdentity() {
    const clean = (value) => String(value || "").replace(/\s+/g, " ").trim();
    const uniqueText = (nodes, limit, maxLength = 160) => {
      const out = [];
      const seen = new Set();
      for (const el of nodes) {
        if (!isVisible(el)) continue;
        const text = clean(el.innerText || el.textContent).slice(0, maxLength);
        const key = text.toLowerCase();
        if (!text || seen.has(key)) continue;
        seen.add(key);
        out.push(text);
        if (out.length >= limit) break;
      }
      return out;
    };
    const activeNodes = Array.from(document.querySelectorAll(
      '[aria-current]:not([aria-current="false"]), [aria-selected="true"]'
    ));
    for (const el of document.querySelectorAll("a[href], [role='tab'], [role='menuitem']")) {
      const classes = String(el.className || "").toLowerCase().split(/\s+/);
      const matchesCurrentUrl =
        el.tagName === "A" && normalizeUrl(el.href) === normalizeUrl(location.href);
      const hasActiveClass = classes.some((name) =>
        ["active", "selected", "current", "on", "is-active", "is-selected"].includes(name)
      );
      if (matchesCurrentUrl || hasActiveClass) activeNodes.push(el);
    }
    const headingNodes = document.querySelectorAll("h1, h2, h3, [role='heading']");
    const main = document.querySelector("main, [role='main'], article");
    const mainNodes = main
      ? main.querySelectorAll("h1, h2, h3, [role='heading'], article a")
      : [];
    return {
      title: clean(document.title).slice(0, 200),
      active_navigation: uniqueText(activeNodes, 12, 80),
      headings: uniqueText(headingNodes, 16),
      main_content: uniqueText(mainNodes, 24),
    };
  }

  // ── 3. URL 정규화 / state_id ───────────────────────────────
  // 탐색 모드(관리자 익스텐션) 의 dom_capture.js 와 동일해야
  // 같은 페이지가 Qdrant 에 1개 state 로 매칭됨.
  function normalizeUrl(href) {
    return SHARED.normalizeUrl(href);
  }

  // ── 8. 다신호 스코어드 resolver (액션 실행 직전) ─────────────
  // 저장된 descriptor(xpath / semantic_locator / text)는 각각 후보 "수집" 신호일 뿐,
  // 최종 선택은 descriptor 전체와의 일치 점수로 한다.
  //  - DOM 재배열로 xpath 가 다른 요소를 가리키면 의미 신호 0점 → 기각 (오클릭 방지)
  //  - 이름이 살짝 바뀐 요소("장바구니" → "장바구니 (3)")는 fuzzy 이름 매칭으로 보정하고,
  //    보정 결과(heal)를 background 로 올려 서버 저장본을 갱신하게 한다.
  const RESOLVE_MIN_SCORE = 2;
  const RESOLVE_TIE_MARGIN = 0.25;

  // hover-driven 메뉴 대응 — visible 필터 무시하고 DOM 트리에서 target 찾기.
  // click 직전 hidden target 의 visible 조상에 hover event dispatch → JS 메뉴
  // 핸들러 (mouseenter/mouseover/pointerenter) 가 메뉴를 펼치게 유도.
  function findHiddenTargetByXpath(xpath) {
    try {
      const r = document.evaluate(
        xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null
      );
      return r.singleNodeValue || null;
    } catch (_) {
      return null;
    }
  }

  function elementText(el) {
    return ((el.innerText || el.textContent || "") + "").trim();
  }

  // 정확 일치 3 / 숫자 무시 일치 2.5 / 한쪽 포함 1.5 / 불일치 0
  function nameSimilarity(stored, actual) {
    if (!stored || !actual) return 0;
    if (stored === actual) return 3;
    const a = SHARED.normalizeText(stored, { numbers: false });
    const b = SHARED.normalizeText(actual, { numbers: false });
    if (a && a === b) return 2.5;
    if (a && b && (b.includes(a) || a.includes(b))) return 1.5;
    return 0;
  }

  function scoreCandidate(el, ctx) {
    const { locator, xpathEl, text } = ctx;
    let semantic = 0;
    let structural = 0;
    if (xpathEl && el === xpathEl) structural += 2;
    if (locator) {
      // role 이 둘 다 있는데 다르면 종류가 다른 컨트롤 — 후보 자격 박탈
      if (locator.role && SHARED.implicitRole(el) !== locator.role) {
        return null;
      }
      if (locator.role) semantic += 1.5;
      const nameScore = nameSimilarity(
        locator.accessible_name, SHARED.accessibleName(el)
      );
      semantic += nameScore;
      if (locator.accessible_name && nameScore === 0) semantic -= 1;
      if (locator.href) {
        const href = el.getAttribute
          ? SHARED.structuralHref(el.getAttribute("href"))
          : null;
        if (href && href === locator.href) semantic += 2;
        else if (href) semantic -= 2;
      }
    }
    if (text) {
      const elText = elementText(el);
      if (elText === text) semantic += 2.5;
      else if (elText && elText.includes(text)) semantic += 1.5;
    }
    const visible = isVisible(el) ? 0.75 : 0;
    return { total: semantic + structural + visible, semantic };
  }

  function collectCandidates(ctx) {
    const set = new Set();
    if (ctx.xpathEl) set.add(ctx.xpathEl);
    if (ctx.locator) {
      for (const el of SHARED.findBySemanticLocator(ctx.locator)) set.add(el);
    }
    // fuzzy 보정 후보 — 정확 매칭(findBySemanticLocator)이 못 잡는 이름/텍스트 변화 대응
    const storedName = (ctx.locator && ctx.locator.accessible_name) || "";
    const storedHref = (ctx.locator && ctx.locator.href) || null;
    if (storedName || storedHref || ctx.text) {
      for (const el of document.querySelectorAll(SELECTOR)) {
        if (set.has(el)) continue;
        if (storedName && nameSimilarity(storedName, SHARED.accessibleName(el)) > 0) {
          set.add(el);
          continue;
        }
        if (storedHref) {
          const href = SHARED.structuralHref(el.getAttribute("href"));
          if (href && href === storedHref) {
            set.add(el);
            continue;
          }
        }
        if (ctx.text) {
          const t = elementText(el);
          if (t && (t === ctx.text || t.includes(ctx.text))) set.add(el);
        }
      }
    }
    return [...set];
  }

  function resolveActionTarget(action) {
    const locator = action.semantic_locator || null;
    const text = (action.text || "").trim() || null;
    const xpathEl = action.xpath ? findHiddenTargetByXpath(action.xpath) : null;
    const ctx = { locator, text, xpathEl };

    // 의미 신호가 전혀 없는 legacy 액션 — xpath 단독 수용 (검증 불가)
    if (!locator && !text) {
      return xpathEl
        ? { el: xpathEl, healed: false }
        : {
            el: null,
            reason: action.xpath ? `XPath 불일치: ${action.xpath}` : "locator 없음",
          };
    }

    const scored = collectCandidates(ctx)
      .map((el) => {
        const score = scoreCandidate(el, ctx);
        return score && { el, ...score };
      })
      .filter((c) => c && c.semantic > 0 && c.total >= RESOLVE_MIN_SCORE)
      .sort((a, b) => b.total - a.total);

    if (!scored.length) {
      return { el: null, reason: "descriptor 와 일치하는 요소 없음" };
    }
    if (
      scored.length > 1 &&
      scored[0].total - scored[1].total < RESOLVE_TIE_MARGIN
    ) {
      return { el: null, reason: `후보 ${scored.length}개 동점 — 대상 특정 불가` };
    }
    const el = scored[0].el;
    const healed =
      (action.xpath && getXPath(el) !== action.xpath) ||
      (locator && locator.accessible_name &&
        SHARED.accessibleName(el) !== locator.accessible_name);
    return { el, healed: !!healed };
  }

  // 보정 매칭 결과 — background 가 서버 저장본(Qdrant target_elements / Neo4j edge)
  // 을 갱신할 수 있도록 새 descriptor 를 동봉.
  function buildHealPayload(action, el) {
    return {
      state_id: normalizeUrl(location.href),
      old_xpath: action.xpath || null,
      trigger_key: action.trigger_key || null,
      from_state_id: action.from_state_id || null,
      to_state_id: action.to_state_id || null,
      action_type: action.action_type || null,
      xpath: getXPath(el),
      text: elementText(el).slice(0, 120),
      semantic_locator: SHARED.semanticLocator(el),
    };
  }
  function dispatchHover(el) {
    const opts = { bubbles: true, cancelable: true, view: window };
    for (const type of ["pointerover", "pointerenter", "mouseover", "mouseenter"]) {
      try { el.dispatchEvent(new MouseEvent(type, opts)); } catch (_) {}
    }
  }
  async function tryAncestorHover(el) {
    // el 이 invisible 일 때 visible 한 조상 element 찾아서 hover dispatch.
    // 너무 위 (body/html) 까지 가지 않도록 5단계만 위로 탐색.
    let node = el.parentElement;
    let hops = 0;
    while (node && hops < 5 && node !== document.body) {
      if (isVisible(node)) {
        dispatchHover(node);
        await sleep(180);
        return true;
      }
      node = node.parentElement;
      hops += 1;
    }
    return false;
  }

  // ── 9. 액션 실행 ────────────────────────────────────────────
  function sleep(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  async function highlightElement(el, holdMs = 600) {
    const rect = el.getBoundingClientRect();
    const overlay = document.createElement("div");
    overlay.setAttribute("data-eeum-highlight", "1");
    overlay.style.cssText = [
      "position:fixed",
      `left:${rect.left}px`,
      `top:${rect.top}px`,
      `width:${rect.width}px`,
      `height:${rect.height}px`,
      "border:3px solid #4a90d9",
      "border-radius:6px",
      "box-shadow:0 0 0 2px rgba(74,144,217,0.25), 0 0 16px rgba(74,144,217,0.6)",
      "pointer-events:none",
      "z-index:2147483647",
      "transition:opacity 0.2s",
      "opacity:1",
    ].join(";");
    document.documentElement.appendChild(overlay);
    await sleep(holdMs);
    overlay.style.opacity = "0";
    setTimeout(() => overlay.remove(), 220);
  }

  // 유저 클릭 대기 중에도 요소를 추적하는 영구 하이라이트.
  // rAF 로 매 프레임 위치를 다시 잡아서 스크롤·sticky 모두 대응한다.
  function persistentHighlight(el) {
    const overlay = document.createElement("div");
    overlay.setAttribute("data-eeum-highlight", "await");
    overlay.style.cssText = [
      "position:fixed",
      "border:3px solid #f0a500",
      "border-radius:6px",
      "box-shadow:0 0 0 2px rgba(240,165,0,0.3), 0 0 18px rgba(240,165,0,0.7)",
      "pointer-events:none",
      "z-index:2147483647",
      "animation:eeumPulse 1.2s ease-in-out infinite",
    ].join(";");

    if (!document.getElementById("eeum-pulse-style")) {
      const style = document.createElement("style");
      style.id = "eeum-pulse-style";
      style.textContent =
        "@keyframes eeumPulse{0%,100%{opacity:1}50%{opacity:0.55}}";
      document.documentElement.appendChild(style);
    }

    document.documentElement.appendChild(overlay);

    let alive = true;
    function update() {
      if (!alive) return;
      const rect = el.getBoundingClientRect();
      overlay.style.left = `${rect.left}px`;
      overlay.style.top = `${rect.top}px`;
      overlay.style.width = `${rect.width}px`;
      overlay.style.height = `${rect.height}px`;
      requestAnimationFrame(update);
    }
    update();

    return () => {
      alive = false;
      overlay.remove();
    };
  }

  // 하이라이트 된 요소를 유저가 클릭했는지 감시. 다른 곳을 클릭하면 false.
  function waitForUserClick(targetEl, timeoutMs = 60000) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (matched) => {
        if (done) return;
        done = true;
        document.removeEventListener("click", onClick, true);
        clearTimeout(timer);
        resolve({ userClicked: matched, timedOut: false });
      };
      const onClick = (e) => {
        const t = e.target;
        const path = typeof e.composedPath === "function" ? e.composedPath() : [];
        let matched =
          targetEl === t || targetEl.contains(t) || path.includes(targetEl);
        // 행 전체가 클릭 영역인 메뉴 (li > a 등) — 대상의 가까운 조상(≤3단계)을
        // 클릭한 것도 대상 클릭으로 인정. 멀리 있는 컨테이너 클릭은 여전히 불인정.
        if (!matched && t instanceof Element && t.contains(targetEl)) {
          let node = targetEl.parentElement;
          for (let hops = 0; node && hops < 3; hops++, node = node.parentElement) {
            if (node === t) {
              matched = true;
              break;
            }
          }
        }
        finish(matched);
      };
      document.addEventListener("click", onClick, true);
      const timer = setTimeout(() => {
        if (done) return;
        done = true;
        document.removeEventListener("click", onClick, true);
        resolve({ userClicked: false, timedOut: true });
      }, timeoutMs);
    });
  }

  // USER_CONTINUED 신호(사이드패널 "계속" 버튼 → background → content) 대기.
  // 한 번에 하나의 대기만 활성. background 가 보내는 단발성 메시지.
  let pendingUserContinue = null;

  // 입력란/셀렉트에 대한 대기 헬퍼.
  // - 유저가 직접 타이핑/선택 → input/change 이벤트 → userInteracted=true, finalValue=el.value
  // - 유저가 "계속" → suggested value 자동 입력 → userInteracted=false
  // - 120초 무반응 → 타임아웃
  function waitForInput(el, suggestedValue, eventName, timeoutMs = 120000) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (payload) => {
        if (done) return;
        done = true;
        el.removeEventListener(eventName, onEvent);
        pendingUserContinue = null;
        clearTimeout(timer);
        resolve(payload);
      };
      const onEvent = () => {
        // 유저가 직접 값 변경 — 그 값을 그대로 사용
        finish({
          userInteracted: true,
          finalValue: el.value,
          timedOut: false,
        });
      };
      el.addEventListener(eventName, onEvent);
      pendingUserContinue = () => {
        // 계속 → 제안값 자동 입력
        el.focus();
        el.value = suggestedValue;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        finish({
          userInteracted: false,
          finalValue: suggestedValue,
          timedOut: false,
        });
      };
      const timer = setTimeout(() => {
        finish({
          userInteracted: false,
          finalValue: el.value,
          timedOut: true,
        });
      }, timeoutMs);
    });
  }

  // site_search 용 — 페이지의 검색 input 추측. selector 우선순위 순.
  // 추측이 빗나가면 null 반환해 LLM URL 추측보다 안전한 실패.
  const SEARCH_INPUT_SELECTORS = [
    'input[type="search"]',
    '[role="searchbox"]',
    'input[name="q"]',
    'input[name="query"]',
    'input[name="keyword"]',
    'input[name="kwd"]',
    'input[name="search_query"]',
    'input[name="searchWord"]',
    'input[name="searchKwd"]',
    'input[name="searchKeyword"]',
    'input[name="nttSj"]',
    'input[aria-label*="검색"]',
    'input[aria-label*="search" i]',
    'input[placeholder*="검색"]',
    'input[placeholder*="search" i]',
  ];

  function querySearchInput() {
    for (const sel of SEARCH_INPUT_SELECTORS) {
      const candidates = document.querySelectorAll(sel);
      for (const el of candidates) {
        if (!isVisible(el)) continue;
        if (el.disabled) continue;
        const t = (el.getAttribute("type") || "").toLowerCase();
        if (t === "password" || t === "hidden") continue;
        return el;
      }
    }
    return null;
  }

  async function findSearchInput(timeoutMs = 3000) {
    const deadline = Date.now() + timeoutMs;
    let el = querySearchInput();
    while (!el && Date.now() < deadline) {
      await sleep(150);
      el = querySearchInput();
    }
    return el;
  }

  async function executeSiteSearch(query) {
    const input = await findSearchInput();
    if (!input) {
      return { ok: false, error: "이 페이지에서 검색창을 찾지 못했어요." };
    }

    input.scrollIntoView({ block: "center", behavior: "smooth" });
    await sleep(200);
    await highlightElement(input);

    input.focus();
    input.value = query;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));

    // SPA(검색창 onKeyDown 핸들러) 대응
    const enterInit = {
      key: "Enter",
      code: "Enter",
      keyCode: 13,
      which: 13,
      bubbles: true,
      cancelable: true,
    };
    input.dispatchEvent(new KeyboardEvent("keydown", enterInit));
    input.dispatchEvent(new KeyboardEvent("keyup", enterInit));

    // 전통 form 사이트(정부24 등) 대응 — 합성 Enter는 native submit을 트리거하지 않음
    if (input.form) {
      try {
        if (typeof input.form.requestSubmit === "function") {
          input.form.requestSubmit();
        } else {
          input.form.submit();
        }
      } catch (_) {
        // SPA가 onSubmit을 가로채 e.preventDefault() 하는 경우 등 — 무시
      }
    }

    return { ok: true, navigated: true };
  }

  async function executeOne(action) {
    // navigate 는 페이지 전환이라 별도 처리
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
    if (action.type === "wait_for_user") {
      // sidebar 가 사용자 확인 받을 때까지 background 가 일시정지함
      return { ok: true, waitForUser: true, instruction: action.instruction };
    }
    if (action.type === "site_search") {
      return executeSiteSearch(action.query || "");
    }

    // 요소 기반 액션 — 다신호 스코어드 resolver 로 현재 DOM 에서 대상 재해석
    let elements = extractElements();
    const resolved = resolveActionTarget(action);
    const el = resolved.el;
    let index = el ? elements.findIndex((e) => e._el === el) : -1;

    // 매칭됐지만 visible 목록에 없음 — hover 메뉴 안 hidden element 가능성.
    // 조상에 hover dispatch 후 재추출. 여전히 hidden 이면 스코어 검증을 통과한
    // 요소이므로 그대로 강제 시도한다.
    if (el && index < 0) {
      await tryAncestorHover(el);
      elements = extractElements();
      index = elements.findIndex((e) => e._el === el);
    }

    if (!el) {
      return {
        ok: false,
        error: `요소를 찾을 수 없음 (${resolved.reason || "매칭 실패"})`,
      };
    }

    const heal = resolved.healed ? buildHealPayload(action, el) : null;

    // 새 창/탭으로 새지 않게 현재 탭 고정 — 사이드패널이 창 단위라 새 창으로
    // 흐름이 빠지면 이후 안내가 보이지 않는다. anchor/form 의 target 을 제거.
    // (window.open 류는 background 가 새 탭 URL 을 현재 탭으로 끌어와 처리)
    const anchor = el.closest ? el.closest("a[target]") : null;
    if (anchor && anchor.getAttribute("target") !== "_self") {
      anchor.setAttribute("target", "_self");
    }
    const ownerForm =
      el.tagName === "FORM" ? el : el.form || (el.closest ? el.closest("form") : null);
    if (ownerForm && ownerForm.getAttribute && ownerForm.getAttribute("target")) {
      ownerForm.setAttribute("target", "_self");
    }
    if (el.getAttribute && el.getAttribute("formtarget")) {
      el.setAttribute("formtarget", "_self");
    }

    el.scrollIntoView({ block: "center", behavior: "smooth" });
    await sleep(250);

    // await_click / await_click_text 는 영구 하이라이트 + 유저 클릭 대기.
    // 유저가 그 요소를 직접 클릭했는지(userClicked) 다음 액션 흐름에서 사용.
    if (action.type === "await_click" || action.type === "await_click_text") {
      const cleanup = persistentHighlight(el);
      const { userClicked, timedOut } = await waitForUserClick(el);
      cleanup();
      const tag = el.tagName.toLowerCase();
      const href = el.getAttribute("href");
      const navigates =
        userClicked &&
        ((tag === "a" && href && !href.startsWith("#")) ||
          el.getAttribute("type") === "submit");
      return { ok: true, userClicked, timedOut, navigated: navigates, index, heal };
    }

    // await_type — 입력란 영구 하이라이트 + 유저가 직접 타이핑 OR "계속" 버튼.
    // 계속 누르면 제안 value 자동 입력. 직접 타이핑하면 그 값을 그대로 사용.
    if (action.type === "await_type") {
      el.focus();
      const cleanup = persistentHighlight(el);
      const { userInteracted, finalValue, timedOut } = await waitForInput(
        el,
        action.value,
        "input"
      );
      cleanup();
      return { ok: true, userInteracted, finalValue, timedOut, index, heal };
    }

    // await_select — <select> 하이라이트 + 유저 직접 선택 OR "계속" 자동 선택.
    if (action.type === "await_select") {
      const cleanup = persistentHighlight(el);
      const { userInteracted, finalValue, timedOut } = await waitForInput(
        el,
        action.value,
        "change"
      );
      cleanup();
      return { ok: true, userInteracted, finalValue, timedOut, index, heal };
    }

    await highlightElement(el);

    switch (action.type) {
      case "click":
      case "click_text":
        if (action.action_type === "submit" && el.tagName === "FORM") el.requestSubmit();
        else el.click();
        return { ok: true, index, heal };
      case "type":
        el.focus();
        el.value = action.value;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        return { ok: true, index, heal };
      case "select":
        el.value = action.value;
        el.dispatchEvent(new Event("change", { bubbles: true }));
        return { ok: true, index, heal };
      case "highlight":
        // 강조만 — 클릭은 하지 않음 (위험 동작은 사용자가 직접 누르도록)
        return { ok: true, index, heal };
      default:
        return { ok: false, error: `알 수 없는 액션: ${action.type}` };
    }
  }

  // ── 10. background 메시지 수신 ─────────────────────────────
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    (async () => {
      if (msg.type === "USER_CONTINUED") {
        const resume = pendingUserContinue;
        pendingUserContinue = null;
        if (resume) resume();
        sendResponse({ ok: true });
        return;
      }
      if (msg.type === "REQUEST_DOM_SNAPSHOT") {
        const elements = extractElements();
        const url = normalizeUrl(location.href);
        sendResponse({
          state_id: url,
          url,
          referrer_state_id: null,
          trigger_xpath: null,
          page_identity: pageIdentity(),
          elements: stripInternal(elements),
        });
        return;
      }

      if (msg.type === "EXECUTE_ACTION") {
        const result = await executeOne(msg.payload.action);
        sendResponse(result);
        return;
      }
    })();
    return true; // async response
  });
})();
