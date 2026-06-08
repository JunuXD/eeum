"""자동 그래프 크롤러 — Playwright 로 seed URL 부터 BFS 하며 `/dom/upload` 적재.

탐색 모드(관리자 익스텐션)를 사람 없이 자동화한다. content.js / dom_capture.js 와
**동일한 추출·해시 로직**을 page.evaluate 로 주입해서, 봇이 만든 state_id 가 사용자가
만든 것과 정확히 일치하도록 보장한다(데이터 호환성).

수행하는 것:
  - seed → 페이지 열기 → DOM 추출 → state_id 계산 → `/dom/check` → miss 면 `/dom/upload`
  - 페이지의 <a href> 링크를 따라가며 BFS. 링크 추종 = 그래프 엣지(referrer→dest, trigger_xpath).

선택: --click 으로 안전 버튼 클릭까지 (SPA·숨은 전환 발견)
  - services.safety 의 위험 키워드(결제/발급/삭제/전송/제출/가입...)·폼 전송(submit)은 클릭 안 함.
  - URL 이 바뀌면 일반 BFS 로, 같은 URL 인데 DOM 만 바뀌면(SPA) 노드+엣지 인라인 적재.
  - 로그인 벽에 의존하지 않고 코드 레벨에서 위험을 거른다.

기본(--click 없음): GET 링크 추종만 — 부작용 0.
  - 로그인 안 함. 로그인 페이지는 서버 auth.detect 가 분류만 한다.

봇 차단 대응:
  - 안티봇 챌린지(mbuster/cloudflare/captcha 등) URL 로 튕기거나 요소 0개면
    DB 에 아무것도 안 쌓고(노드·벡터 0) 사이트만 기록.
  - 차단/빈응답 사이트는 --blocked-out (기본 tools/blocked_sites.txt) 에 누적.
    다음 실행 때 로드해서 seed 가 차단 이력 있으면 경고.

비용 주의: `/dom/upload` 는 페이지당 LLM 요약 1회 + 임베딩 1회를 쓴다. max-pages 로 상한을
두고, --dry-run 으로 토큰 0 으로 먼저 state_id/링크 구조만 확인할 수 있다.

사용:
  cd server
  pip install -r requirements.txt
  python -m playwright install chromium          # 최초 1회 (브라우저 다운로드)

  python -m tools.crawl --seed https://www.example.com --max-pages 30
  python -m tools.crawl --seed https://... --dry-run            # 업로드 없이 구조만
  python -m tools.crawl --seed https://www.gov.kr --site-suffix gov.kr --max-pages 80
  python -m tools.crawl --seed https://... --server http://localhost:8000 --delay 1.0

윤리: robots.txt 를 따로 파싱하지 않는다. 평가 대상 사이트에만, 낮은 동시성(직렬)+딜레이로
사용할 것. 공개적으로 운영하려면 robots 준수·rate limit 를 반드시 추가.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import sys
from collections import deque
from urllib.parse import urljoin, urlparse

import httpx
from playwright.async_api import async_playwright

from services.safety import COMBO_KEYWORDS, DANGER_KEYWORDS


# ── content.js / dom_capture.js 와 동일한 추출 로직 (페이지 컨텍스트에서 실행) ──────
# crypto.subtle 는 http 페이지에서 못 쓰므로(secure context 한정) 해시는 Python 에서.
# 여기서는 elements + normalizeUrl(location.href) 만 반환한다.
_JS_EXTRACT = r"""
() => {
  const SELECTOR = "button, input, select, textarea, a, [role], [aria-label]";
  const REAL_CONTROL_SELECTOR = "button, input, select, textarea, a";
  const REAL_CONTROL_TAGS = new Set(["BUTTON","INPUT","SELECT","TEXTAREA","A"]);

  const _TRACKING_PARAM_PREFIXES = ["utm_","mc_","ga_"];
  const _TRACKING_PARAM_NAMES = new Set([
    "gclid","fbclid","ref","_ga","_gl","igshid","yclid","msclkid",
    "dclid","ttclid","li_fat_id","vero_id","wickedid","mkt_tok",
  ]);
  function normalizeUrl(href) {
    try {
      const u = new URL(href, location.href);
      const toDelete = [];
      for (const k of u.searchParams.keys()) {
        const kl = k.toLowerCase();
        if (_TRACKING_PARAM_NAMES.has(kl)) { toDelete.push(k); continue; }
        if (_TRACKING_PARAM_PREFIXES.some((p) => kl.startsWith(p))) toDelete.push(k);
      }
      for (const k of toDelete) u.searchParams.delete(k);
      const sorted = [...u.searchParams.entries()].sort(([a],[b]) => a.localeCompare(b));
      u.search = "";
      for (const [k,v] of sorted) u.searchParams.append(k, v);
      if (u.pathname.length > 1 && u.pathname.endsWith("/")) {
        u.pathname = u.pathname.replace(/\/+$/, "");
      }
      if (u.hash === "#") u.hash = "";
      return u.toString();
    } catch (_) { return href; }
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

  // PII 차단 — 사용자 입력값은 안 읽음 (extension 과 동일).
  const SAFE_VALUE_TYPES = new Set(["button","submit","reset","checkbox","radio"]);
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
      });
    }
    return out;
  }

  // 페이지 제목/헤딩/breadcrumb/활성 메뉴 — dom_hash 엔 안 들어가고 요약용으로만.
  // 페이지 "정체성"(전입신고/IT섹션 등) 식별력을 높여 벡터 검색 오매칭을 줄인다.
  function pageText() {
    const parts = [];
    if (document.title) parts.push(document.title.trim());
    document.querySelectorAll("h1, h2, h3").forEach((h) => {
      const t = (h.innerText || "").trim();
      if (t && t.length <= 80) parts.push(t);
    });
    // breadcrumb (사이트 내 위치 = 가장 강한 정체성 신호. 예: "홈 > 민원 > 전입신고")
    document.querySelectorAll(
      "[class*='breadcrumb' i], [class*='location' i], [class*='lnb_path' i], " +
      "nav[aria-label*='breadcrumb' i], ol[class*='crumb' i]"
    ).forEach((el) => {
      const t = (el.innerText || "").replace(/\s+/g, " ").trim();
      if (t && t.length <= 120) parts.push(t);
    });
    // 활성 탭/메뉴 (현재 섹션 식별)
    document.querySelectorAll(
      "[aria-current], [aria-selected='true'], .active, .on, .selected"
    ).forEach((el) => {
      const t = (el.innerText || "").trim();
      if (t && t.length <= 40) parts.push(t);
    });
    // 중복 제거 후 상위 일부만
    return [...new Set(parts)].slice(0, 30).join(" | ").slice(0, 500);
  }

  return { url: normalizeUrl(location.href), elements: extractElements(), page_text: pageText() };
}
"""


# ── dom_hash / state_id (content.js computeDomHash 와 동일) ──────────────────────
def _stable_signature(e: dict) -> str | None:
    # 주의: 이 해시 로직은 extension/content.js, benchmark-extension/lib/dom_capture.js 의
    # stableSignature 와 반드시 동일해야 state_id 가 호환됨. 바꾸려면 3파일 모두 동시 수정.
    text = (e.get("text") or "").strip()
    stable_text = 1 <= len(text) <= 20 and re.search(r"\d", text) is None
    if not e.get("id") and not e.get("aria_label") and not e.get("name") and not stable_text:
        return None
    return "|".join([
        e.get("tag") or "",
        e.get("id") or "",
        e.get("aria_label") or "",
        e.get("name") or "",
        e.get("role") or "",
        text if stable_text else "",
    ])


def compute_dom_hash(elements: list[dict]) -> str:
    parts = [s for s in (_stable_signature(e) for e in elements) if s]
    parts.sort()
    sig = "\n".join(parts)
    digest = hashlib.sha256(sig.encode("utf-8")).digest()
    return digest[:16].hex()  # 16바이트 = 헥스 32자 (content.js 와 동일 길이)


def make_state_id(url: str, dom_hash: str) -> str:
    return f"{url}|{dom_hash}"


# ── 링크 추출 / 스코프 ──────────────────────────────────────────────────────────
_SKIP_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "blob:", "#")


def resolve_links(base_url: str, elements: list[dict]) -> list[tuple[str, str]]:
    """(absolute_url, source_xpath) 리스트. http(s) 링크만."""
    out: list[tuple[str, str]] = []
    for e in elements:
        if e.get("tag") != "a":
            continue
        href = (e.get("href") or "").strip()
        if not href or href.lower().startswith(_SKIP_SCHEMES):
            continue
        absu = urljoin(base_url, href)
        if urlparse(absu).scheme not in ("http", "https"):
            continue
        out.append((absu, e.get("xpath") or ""))
    return out


# ── 클릭 확장 (--click) — 안전 필터 ─────────────────────────────────────────────
# 기존 services.safety 의 키워드를 재사용해 결제·발급·삭제·전송류 버튼은 클릭 안 함.
_CLICK_ROLES = {"button", "tab", "menuitem"}
_SUBMIT_TYPES = {"submit", "reset", "image"}


def _is_dangerous(e: dict) -> bool:
    hay = " ".join(str(e.get(k) or "") for k in ("text", "aria_label", "placeholder", "name", "id"))
    if any(c in hay for c in COMBO_KEYWORDS):
        return True
    return any(k in hay for k in DANGER_KEYWORDS)


def click_candidates(elements: list[dict]) -> list[dict]:
    """클릭해도 안전한 네비게이션/UI 요소만. 위험·폼전송·링크·장식 요소는 제외."""
    out: list[dict] = []
    seen_xp: set[str] = set()
    for e in elements:
        xp = e.get("xpath")
        if not xp or xp in seen_xp:
            continue
        tag = (e.get("tag") or "").lower()
        typ = (e.get("type") or "").lower()
        role = (e.get("role") or "").lower()
        if tag == "a" and e.get("href"):
            continue  # href 링크는 GET 으로 따라감
        is_candidate = tag == "button" or role in _CLICK_ROLES or (tag == "a" and not e.get("href"))
        if not is_candidate:
            continue
        if typ in _SUBMIT_TYPES:
            continue  # 폼 전송류
        if _is_dangerous(e):
            continue  # 위험 키워드
        if not (e.get("text") or e.get("aria_label")):
            continue  # 라벨 없는 장식 요소
        seen_xp.add(xp)
        out.append(e)
    return out


async def click_expand(page, landed_url, origin_norm, origin_state_id,
                       candidates, settle, max_clicks, timeout_s):
    """후보를 하나씩 클릭 → 전환 감지 → 원위치 복귀.

    반환: (nav_links, spa_states)
      nav_links  : [(url, trigger_xpath)]            — URL 이 바뀐 전환(일반 BFS 큐로)
      spa_states : [(norm_url, dom_hash, elements, trigger_xpath)] — 같은 URL DOM 전환(인라인 적재)
    """
    nav_links: list[tuple[str, str]] = []
    spa_states: list[tuple[str, str, list, str]] = []
    clicked = 0
    for el in candidates:
        if clicked >= max_clicks:
            break
        xp = el["xpath"]
        try:
            loc = page.locator(f"xpath={xp}")
            if await loc.count() == 0:
                continue
            await loc.first.click(timeout=3000, no_wait_after=True)
        except Exception:
            await _reset(page, landed_url, settle, timeout_s)
            continue
        clicked += 1
        await page.wait_for_timeout(settle)
        try:
            data = await page.evaluate(_JS_EXTRACT)
        except Exception:
            await _reset(page, landed_url, settle, timeout_s)
            continue
        new_norm = data["url"]
        if new_norm != origin_norm:
            nav_links.append((page.url, xp))  # 실제 페이지 이동 → BFS 가 처리
        else:
            new_els = data["elements"]
            new_hash = compute_dom_hash(new_els)
            new_sid = make_state_id(new_norm, new_hash)
            if new_sid != origin_state_id:
                spa_states.append((new_norm, new_hash, new_els, xp))
        await _reset(page, landed_url, settle, timeout_s)
    return nav_links, spa_states


async def _reset(page, url, settle, timeout_s):
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
        await page.wait_for_timeout(settle)
    except Exception:
        pass


# ── 봇 차단 / 빈 페이지 감지 ─────────────────────────────────────────────────────
# 안티봇 시스템이 리다이렉트하는 챌린지 URL 패턴. landed URL 에 등장하면 차단으로 판정.
_ANTIBOT_PATTERNS: tuple[str, ...] = (
    "mbuster",            # 정부·공공 사이트 (정부24 등)
    "/cdn-cgi/",          # Cloudflare
    "captcha", "recaptcha",
    "challenge",
    "incapsula", "_incapsula_resource",
    "distil",
    "access-denied", "accessdenied", "access_denied",
    "/blocked", "bot-check", "are-you-human",
    "perimeterx", "datadome",
)


def blocked_reason(landed_url: str) -> str | None:
    low = (landed_url or "").lower()
    for p in _ANTIBOT_PATTERNS:
        if p in low:
            return f"anti-bot:{p}"
    return None


def load_blocked_registry(path) -> dict[str, str]:
    """blocked_sites.txt 읽어서 {host: reason}. 없으면 빈 dict."""
    reg: dict[str, str] = {}
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            host, _, reason = line.partition("#")
            host = host.strip()
            if host:
                reg[host] = reason.strip() or "blocked"
    except FileNotFoundError:
        pass
    return reg


def save_blocked_registry(path, reg: dict[str, str]) -> None:
    lines = ["# 봇 차단/빈응답으로 자동 크롤 불가한 사이트 (crawl.py 자동 기록)",
             "# host  # 사유 — 이 사이트들은 관리자 수동 탐색으로 채울 것", ""]
    for host in sorted(reg):
        lines.append(f"{host}  # {reg[host]}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _browser_dead(exc: Exception, page) -> bool:
    """브라우저/페이지가 닫혔는지 — CDP 크롬을 사용자가 닫으면 더 진행 불가."""
    name = type(exc).__name__
    if "TargetClosed" in name or "BrowserClosed" in name:
        return True
    msg = str(exc).lower()
    if "target page, context or browser has been closed" in msg or "browser has been closed" in msg:
        return True
    try:
        return page.is_closed()
    except Exception:
        return True


def _host(u: str) -> str:
    return (urlparse(u).hostname or "").lower()


def make_scope(seed_url: str, site_suffix: str | None):
    seed_host = _host(seed_url)

    def in_scope(u: str) -> bool:
        h = _host(u)
        if not h:
            return False
        if site_suffix:
            s = site_suffix.lower().lstrip(".")
            return h == s or h.endswith("." + s)
        return h == seed_host or h.endswith("." + seed_host)

    return in_scope


# 큐 dedup 용 가벼운 정규화 (JS normalizeUrl 근사 — 중복 방문 줄이는 용도).
def _dedup_key(u: str) -> str:
    p = urlparse(u)
    qs = [kv for kv in p.query.split("&") if kv and not re.match(r"(?i)(utm_|mc_|ga_)", kv)
          and kv.split("=")[0].lower() not in {
              "gclid", "fbclid", "ref", "_ga", "_gl", "igshid", "yclid",
              "msclkid", "dclid", "ttclid", "li_fat_id", "vero_id", "wickedid", "mkt_tok"}]
    qs.sort()
    path = p.path.rstrip("/") or "/"
    return f"{p.scheme}://{p.netloc}{path}?{'&'.join(qs)}"


# ── 서버 통신 ───────────────────────────────────────────────────────────────────
class Server:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.session_id: str | None = None
        self.client = httpx.AsyncClient(timeout=60.0)

    async def check(self, state_id: str, url: str, dom_hash: str) -> bool:
        r = await self.client.post(f"{self.base}/dom/check", json={
            "session_id": self.session_id, "state_id": state_id,
            "url": url, "dom_hash": dom_hash,
        })
        r.raise_for_status()
        d = r.json()
        self.session_id = d["session_id"]
        return bool(d["cache_miss"])

    async def upload(self, state_id, url, dom_hash, elements, referrer, trigger, page_text=None) -> int:
        r = await self.client.post(f"{self.base}/dom/upload", json={
            "session_id": self.session_id, "state_id": state_id, "url": url,
            "dom_hash": dom_hash, "referrer_state_id": referrer,
            "trigger_xpath": trigger, "elements": elements, "page_text": page_text,
        })
        r.raise_for_status()
        d = r.json()
        self.session_id = d["session_id"]
        return int(d["stored"])

    async def close(self):
        await self.client.aclose()


# ── 메인 크롤 루프 ──────────────────────────────────────────────────────────────
async def crawl(args) -> None:
    in_scope = make_scope(args.seed, args.site_suffix)
    skip_re = re.compile(args.skip_url_regex) if args.skip_url_regex else None
    server = None if args.dry_run else Server(args.server)

    # 큐 항목: (url, referrer_state_id, trigger_xpath, depth)
    queue: deque[tuple[str, str | None, str | None, int]] = deque([(args.seed, None, None, 0)])
    queued = {_dedup_key(args.seed)}
    seen_states: set[str] = set()
    pages = uploaded = skipped = errors = blocked = empty = 0

    # 차단 사이트 레지스트리 — 기존 기록 로드 후 누적
    blocked_hosts: dict[str, str] = load_blocked_registry(args.blocked_out)
    if blocked_hosts:
        print(f"(기존 차단 기록 {len(blocked_hosts)}개 로드: {args.blocked_out})")
    seed_host = _host(args.seed)
    if seed_host in blocked_hosts:
        print(f"⚠️  seed 호스트 '{seed_host}' 는 이전에 차단으로 기록됨: {blocked_hosts[seed_host]}")

    async with async_playwright() as pw:
        if args.cdp:
            # 진짜 크롬(--remote-debugging-port)에 attach. 실제 지문·로그인 세션을
            # 그대로 써서 봇 차단(mbuster 등)을 자주 통과. 브라우저는 우리가 안 닫는다.
            browser = await pw.chromium.connect_over_cdp(args.cdp)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            owns_browser = False
            print(f"(CDP 연결: {args.cdp} — 진짜 크롬 조종, 세션/쿠키 그대로)")
        else:
            browser = await pw.chromium.launch(headless=not args.headed)
            context = await browser.new_context(
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Safari/537.36"),
            )
            page = await context.new_page()
            owns_browser = True

        while queue and pages < args.max_pages:
            url, referrer_sid, trigger_xpath, depth = queue.popleft()
            # goto — 일시적 실패(타임아웃 등)는 재시도. 브라우저 닫힘은 즉시 중단.
            resp = None
            dead = failed = False
            for attempt in range(args.retries + 1):
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded",
                                           timeout=args.timeout * 1000)
                    failed = False
                    break
                except Exception as e:
                    if _browser_dead(e, page):
                        dead = True
                        break
                    failed = True
                    last_err = type(e).__name__
                    if attempt < args.retries:
                        await page.wait_for_timeout(800)  # 잠깐 쉬고 재시도
            if dead:
                print(f"  ⛔ 브라우저/페이지가 닫힘 — 크롤 중단")
                break
            if failed:
                errors += 1
                print(f"  ✗ goto 실패(재시도 {args.retries}회): {url}  ({last_err})")
                continue
            if resp is not None and resp.status >= 400:
                if resp.status in (401, 403, 429, 503):  # 안티봇이 흔히 쓰는 상태코드
                    h = _host(url)
                    blocked_hosts.setdefault(h, f"HTTP {resp.status} (차단 의심)")
                    blocked += 1
                    print(f"  ⛔ 차단됨 (HTTP {resp.status}): {url}")
                else:
                    errors += 1
                    print(f"  ✗ HTTP {resp.status}: {url}")
                continue

            await page.wait_for_timeout(args.settle)  # 동적 콘텐츠 정착 대기

            try:
                data = await page.evaluate(_JS_EXTRACT)
            except Exception as e:
                if _browser_dead(e, page):
                    print(f"  ⛔ 브라우저/페이지가 닫힘 — 크롤 중단 ({type(e).__name__})")
                    break
                errors += 1
                print(f"  ✗ 추출 실패: {url}  ({type(e).__name__})")
                continue

            norm_url = data["url"]
            elements = data["elements"]
            page_text = data.get("page_text") or ""
            landed = page.url

            # 봇 차단 감지 — 챌린지 URL 로 튕겼으면 DB 에 아무것도 안 쌓고 사이트만 기록
            reason = blocked_reason(landed) or blocked_reason(norm_url)
            if reason:
                h = _host(landed) or _host(url)
                if h and h not in blocked_hosts:
                    blocked_hosts[h] = reason
                blocked += 1
                print(f"  ⛔ 차단됨 ({reason}): {url}")
                continue

            # 빈 페이지 (요소 0) — 미렌더 또는 은폐형 차단. 업로드/큐 추가 안 함.
            if not elements:
                h = _host(landed) or _host(url)
                blocked_hosts.setdefault(h, "empty(els=0) — 차단 의심")
                empty += 1
                print(f"  ⚪ 빈 페이지(els=0, 스킵): {url}")
                continue

            dom_hash = compute_dom_hash(elements)
            state_id = make_state_id(norm_url, dom_hash)

            if state_id in seen_states:
                continue
            seen_states.add(state_id)
            pages += 1

            tag = "?"
            if args.dry_run:
                tag = "dry"
            else:
                try:
                    miss = True if args.force else await server.check(state_id, norm_url, dom_hash)
                    if miss:
                        await server.upload(state_id, norm_url, dom_hash,
                                             elements, referrer_sid, trigger_xpath, page_text)
                        uploaded += 1
                        tag = "RE" if args.force else "NEW"
                    else:
                        skipped += 1
                        tag = "hit"
                except Exception as e:
                    errors += 1
                    print(f"  ✗ 업로드 실패: {norm_url}  ({type(e).__name__}: {e})")
                    continue

            print(f"[{pages:>4}/{args.max_pages}] {tag:<3} "
                  f"els={len(elements):>3}  {norm_url}")

            # 링크 추종 (BFS) — 큐 추가.
            # 페이지당 상한을 두면 허브(링크 수백 개)가 예산을 독식하지 않고
            # BFS 가 깊이까지 퍼져서 다단계 경로(2~3 hop)가 생긴다.
            # --max-depth 도달 시 더 깊이 안 감.
            if not (args.max_depth and depth >= args.max_depth):
                added = 0
                for absu, xp in resolve_links(landed, elements):
                    if args.max_links_per_page and added >= args.max_links_per_page:
                        break
                    if not in_scope(absu):
                        continue
                    if skip_re and skip_re.search(absu):
                        continue  # 콘텐츠 페이지(기사/상세) 제외
                    key = _dedup_key(absu)
                    if key in queued:
                        continue
                    queued.add(key)
                    queue.append((absu, state_id, xp, depth + 1))
                    added += 1

            # 클릭 확장 (--click) — 안전 버튼만 눌러 SPA/숨은 전환 발견
            if args.click and not (args.max_depth and depth >= args.max_depth):
                cands = click_candidates(elements)
                nav_links, spa_states = await click_expand(
                    page, landed, norm_url, state_id, cands,
                    args.settle, args.max_clicks, args.timeout,
                )
                for absu, xp in nav_links:
                    if not in_scope(absu):
                        continue
                    if skip_re and skip_re.search(absu):
                        continue
                    key = _dedup_key(absu)
                    if key in queued:
                        continue
                    queued.add(key)
                    queue.append((absu, state_id, xp, depth + 1))
                for s_url, s_hash, s_els, xp in spa_states:
                    s_sid = make_state_id(s_url, s_hash)
                    if s_sid in seen_states:
                        continue
                    seen_states.add(s_sid)
                    if args.dry_run:
                        print(f"        ↳ [click] SPA state  {s_sid}")
                        continue
                    try:
                        if await server.check(s_sid, s_url, s_hash):
                            await server.upload(s_sid, s_url, s_hash, s_els, state_id, xp)
                            uploaded += 1
                            print(f"        ↳ [click] NEW SPA  els={len(s_els):>3}  {s_url}")
                    except Exception as e:
                        errors += 1
                        print(f"        ↳ [click] 업로드 실패 ({type(e).__name__})")

            if args.delay > 0:
                await page.wait_for_timeout(int(args.delay * 1000))

        await page.close()
        if owns_browser:
            await browser.close()  # CDP(진짜 크롬)면 닫지 않음

    if server:
        await server.close()

    # 차단 레지스트리 저장 (이번 run 에서 새로 감지된 것 포함)
    save_blocked_registry(args.blocked_out, blocked_hosts)

    print("\n" + "─" * 60)
    print(f"방문 state: {pages}   신규 업로드: {uploaded}   "
          f"기존 스킵: {skipped}   에러: {errors}")
    print(f"차단됨: {blocked}   빈 페이지(스킵): {empty}")
    print(f"큐에 남은 미방문 링크: {len(queue)}")
    if blocked_hosts:
        print(f"\n차단/빈응답 사이트 ({len(blocked_hosts)}개) → {args.blocked_out}:")
        for h in sorted(blocked_hosts):
            print(f"  - {h}  ({blocked_hosts[h]})")
    if args.dry_run:
        print("(dry-run — 업로드/토큰 없음)")


def main(argv=None):
    if sys.platform == "win32":  # cp949 콘솔에서 한글/em-dash 출력 깨짐 방지
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    p = argparse.ArgumentParser(description="eeum 자동 그래프 크롤러 (Playwright)")
    p.add_argument("--seed", required=True, help="시작 URL")
    p.add_argument("--server", default="http://localhost:8000", help="eeum API base URL")
    p.add_argument("--max-pages", type=int, default=50, help="방문할 최대 state 수 (비용 상한)")
    p.add_argument("--max-links-per-page", type=int, default=30,
                   help="페이지당 큐에 추가할 링크 상한. 허브 독식 방지 → BFS 가 깊이까지 퍼짐. 0=무제한")
    p.add_argument("--skip-url-regex", default=None,
                   help="콘텐츠 페이지(기사/상품 상세 등) 제외 정규식. 매칭 URL 은 방문/적재 안 함. "
                        r"예(네이버 기사): 'news\.naver\.com/article|n\.news\.naver\.com'")
    p.add_argument("--site-suffix", default=None,
                   help="크롤 범위 도메인 접미사 (예: gov.kr → *.gov.kr 허용). 미지정 시 seed 호스트+서브도메인")
    p.add_argument("--delay", type=float, default=0.5, help="페이지 간 대기 (초)")
    p.add_argument("--settle", type=int, default=600, help="goto 후 동적 콘텐츠 정착 대기 (ms)")
    p.add_argument("--timeout", type=int, default=60,
                   help="goto 타임아웃 (초). 무거운 정부/SPA 사이트 대비 기본 60")
    p.add_argument("--retries", type=int, default=1,
                   help="goto 일시적 실패 시 재시도 횟수 (브라우저 닫힘은 즉시 중단). 기본 1")
    p.add_argument("--max-depth", type=int, default=0,
                   help="seed 로부터 BFS 깊이 상한 (0=무제한). 그래프 모양 통제용")
    p.add_argument("--headed", action="store_true", help="브라우저 창 띄우기 (디버깅)")
    p.add_argument("--cdp", default=None,
                   help="진짜 크롬에 attach (예: http://localhost:9222). 헤드리스 대신 실제 브라우저·로그인 세션으로 크롤 → 봇 차단 통과율↑. 크롬을 --remote-debugging-port=9222 로 먼저 실행할 것")
    p.add_argument("--dry-run", action="store_true", help="업로드 없이 state/링크만 출력 (토큰 0)")
    p.add_argument("--force", action="store_true",
                   help="/dom/check 무시하고 항상 재업로드(요약 갱신). 기존 페이지 요약을 새 로직으로 덮어쓸 때")
    p.add_argument("--click", action="store_true",
                   help="안전 버튼 클릭으로 SPA/숨은 전환까지 발견 (위험 키워드·폼전송 제외). 기본 OFF")
    p.add_argument("--max-clicks", type=int, default=10, help="페이지당 클릭 시도 상한 (--click 시)")
    p.add_argument("--blocked-out", default="tools/blocked_sites.txt",
                   help="봇 차단/빈응답 사이트 기록 파일 (누적). 기본 tools/blocked_sites.txt")
    args = p.parse_args(argv)

    if urlparse(args.seed).scheme not in ("http", "https"):
        p.error("--seed 는 http(s) URL 이어야 합니다")

    try:
        asyncio.run(crawl(args))
    except KeyboardInterrupt:
        print("\n중단됨.")
        sys.exit(130)


if __name__ == "__main__":
    main()
