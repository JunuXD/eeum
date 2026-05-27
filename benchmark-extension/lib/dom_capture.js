// ============================================================
// DOM 캡처 — 메인 익스텐션의 content.js 와 동일한 추출/해시 로직.
// 케이스 라벨링 시점, 실행 직전, 실행 후 검증까지 같은 형태로 쓴다.
//
// self.EEUM_DOM 로 노출. content script 진입점에서 호출.
// ============================================================

(function () {
  "use strict";

  if (self.EEUM_DOM) return;

  const SELECTOR = "button, input, select, textarea, a, [role], [aria-label]";
  const REAL_CONTROL_SELECTOR = "button, input, select, textarea, a";
  const REAL_CONTROL_TAGS = new Set(["BUTTON", "INPUT", "SELECT", "TEXTAREA", "A"]);

  // URL 정규화 — 같은 페이지가 utm_*, fragment, trailing-slash 차이로 별개 state 가
  // 되는 문제 방지. state_id 와 payload url 양쪽에서 같은 정규화된 값을 사용.
  const _TRACKING_PARAM_PREFIXES = ["utm_", "mc_", "ga_"];
  const _TRACKING_PARAM_NAMES = new Set([
    "gclid", "fbclid", "ref", "_ga", "_gl", "igshid", "yclid", "msclkid",
    "dclid", "ttclid", "li_fat_id", "vero_id", "wickedid", "mkt_tok",
  ]);
  function normalizeUrl(href) {
    try {
      const u = new URL(href, location.href);
      // tracking params 제거
      const toDelete = [];
      for (const k of u.searchParams.keys()) {
        const kl = k.toLowerCase();
        if (_TRACKING_PARAM_NAMES.has(kl)) { toDelete.push(k); continue; }
        if (_TRACKING_PARAM_PREFIXES.some((p) => kl.startsWith(p))) toDelete.push(k);
      }
      for (const k of toDelete) u.searchParams.delete(k);
      // search 키 정렬 (순서만 다르면 같은 페이지로 처리)
      const sorted = [...u.searchParams.entries()].sort(([a], [b]) => a.localeCompare(b));
      u.search = "";
      for (const [k, v] of sorted) u.searchParams.append(k, v);
      // trailing slash 정리 — path 가 "/" 만 있으면 유지, 그 외는 끝 "/" 제거
      if (u.pathname.length > 1 && u.pathname.endsWith("/")) {
        u.pathname = u.pathname.replace(/\/+$/, "");
      }
      // hash 는 그대로 (SPA 라우팅 가능성 — 단 빈 "#" 는 제거)
      if (u.hash === "#") u.hash = "";
      return u.toString();
    } catch (_) {
      return href;
    }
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
      out.push({
        tag: el.tagName.toLowerCase(),
        text: (el.innerText || safeValue(el) || "").trim().slice(0, 200),
        aria_label: el.getAttribute("aria-label") || null,
        role: el.getAttribute("role") || null,
        xpath: getXPath(el),
        id: el.id || null,
        href: el.tagName === "A" ? el.getAttribute("href") : null,
        type: el.getAttribute("type") || null,
        name: el.getAttribute("name") || null,
        placeholder: el.getAttribute("placeholder") || null,
        _el: el,
      });
    }
    return out;
  }

  function stripInternal(elements) {
    return elements.map(({ _el, ...rest }) => rest);
  }

  function stableSignature(e) {
    const text = (e.text || "").trim();
    const stableText = text.length >= 1 && text.length <= 20 && !/\d/.test(text);
    if (!e.id && !e.aria_label && !e.name && !stableText) return null;
    return [
      e.tag,
      e.id || "",
      e.aria_label || "",
      e.name || "",
      e.role || "",
      stableText ? text : "",
    ].join("|");
  }

  async function computeDomHash(elements) {
    const parts = elements.map(stableSignature).filter(Boolean);
    parts.sort();
    const sig = parts.join("\n");
    const data = new TextEncoder().encode(sig);
    const buf = await crypto.subtle.digest("SHA-256", data);
    // SHA-256 앞 16 바이트 = 헥스 32자. collision 확률을 더 낮추기 위해 8→16 (I).
    // extension/content.js 의 computeDomHash 와 동일 길이 유지 필수 (state_id 일관성).
    return Array.from(new Uint8Array(buf))
      .slice(0, 16)
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  }

  function makeStateId(url, hash) {
    return `${url}|${hash}`;
  }

  async function snapshot() {
    const elements = extractElements();
    const hash = await computeDomHash(elements);
    const url = normalizeUrl(location.href);
    return {
      url,
      title: document.title,
      dom_hash: hash,
      state_id: makeStateId(url, hash),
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
    computeDomHash,
    makeStateId,
    normalizeUrl,
    snapshot,
    findElementByXPath,
    isVisible,
    SELECTOR,
  };
})();
