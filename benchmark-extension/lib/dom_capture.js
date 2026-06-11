// ============================================================
// DOM 캡처 — 메인 익스텐션의 content.js 와 동일한 추출/정규화 로직.
// 케이스 라벨링 시점, 실행 직전, 실행 후 검증까지 같은 형태로 쓴다.
//
// self.EEUM_DOM 로 노출. content script 진입점에서 호출.
// ============================================================

(function () {
  "use strict";

  if (self.EEUM_DOM) return;
  const SHARED = self.EEUM_SHARED;

  const SELECTOR = "button, input, select, textarea, a, dialog, [role], [aria-label], [aria-modal], [aria-expanded]";
  const REAL_CONTROL_SELECTOR = "button, input, select, textarea, a";
  const REAL_CONTROL_TAGS = new Set(["BUTTON", "INPUT", "SELECT", "TEXTAREA", "A"]);

  // URL 정규화 — 같은 페이지가 utm_*, fragment, trailing-slash 차이로 별개 state 가
  // 되는 문제 방지. state_id 와 payload url 양쪽에서 같은 정규화된 값을 사용.
  function normalizeUrl(href) {
    return SHARED.normalizeUrl(href);
  }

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
    if (REAL_CONTROL_TAGS.has(el.tagName)) return true;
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
    const out = [];
    for (const el of nodes) {
      if (!isVisible(el)) continue;
      if (!isMeaningful(el)) continue;
      const locator = SHARED.semanticLocator(el);
      out.push({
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
        _el: el,
      });
    }
    return out;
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

  async function snapshot() {
    const elements = extractElements();
    const url = normalizeUrl(location.href);
    return {
      url,
      title: document.title,
      state_id: url,
      page_identity: pageIdentity(),
      elements: stripInternal(elements),
    };
  }

  function findElementByXPath(xpath) {
    const result = document.evaluate(
      xpath,
      document,
      null,
      XPathResult.FIRST_ORDERED_NODE_TYPE,
      null
    );
    return result.singleNodeValue;
  }

  self.EEUM_DOM = {
    getXPath,
    extractElements,
    stripInternal,
    pageIdentity,
    normalizeUrl,
    snapshot,
    findElementByXPath,
    isVisible,
    semanticLocator: SHARED.semanticLocator,
    findBySemanticLocator: SHARED.findBySemanticLocator,
    triggerKey: SHARED.triggerKey,
    SELECTOR,
  };
})();
