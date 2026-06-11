"""Local Playwright crawler service controlled by the admin extension."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urljoin, urlparse

import httpx
import uvicorn
import tldextract
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from playwright.async_api import Page, async_playwright


ROOT = Path(__file__).resolve().parents[2]
SHARED_JS = ROOT / "benchmark-extension" / "generated" / "shared.js"
DOM_CAPTURE_JS = ROOT / "benchmark-extension" / "lib" / "dom_capture.js"
DEFAULT_PROFILE = ROOT / ".eeum" / "crawler-profile"

BLOCKED_STATUS = {429, 503}
BLOCKED_PATTERNS = (
    "captcha",
    "challenge",
    "cloudflare",
    "/cdn-cgi/",
    "incapsula",
    "mbuster",
    "are-you-human",
    "bot-check",
)
LOGIN_PATHS = ("/login", "/signin", "/sign-in", "/auth", "/member/login")
DANGER_WORDS = (
    "결제",
    "구매",
    "주문",
    "신청",
    "발급",
    "삭제",
    "탈퇴",
    "전송",
    "제출",
    "가입",
    "예약",
    "송금",
    "pay",
    "purchase",
    "delete",
    "submit",
    "send",
    "register",
)
TLD_EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)


class StartRequest(BaseModel):
    mode: Literal["discover", "edges"] = "discover"
    seed_url: Optional[str] = None
    server_url: str = "http://localhost:8000"
    max_pages: int = Field(default=50, ge=1, le=5000)
    max_depth: int = Field(default=0, ge=0, le=100)
    max_links_per_page: int = Field(default=30, ge=0, le=1000)
    click_enabled: bool = False
    max_click_depth: int = Field(default=1, ge=1, le=10)
    max_clicks_per_state: int = Field(default=10, ge=1, le=100)
    delay_ms: int = Field(default=500, ge=0, le=60000)
    settle_ms: int = Field(default=600, ge=0, le=30000)
    timeout_ms: int = Field(default=60000, ge=1000, le=300000)


@dataclass
class QueueItem:
    base_url: str
    page_depth: int
    click_path: list[dict] = field(default_factory=list)
    incoming: dict | None = None


@dataclass
class JobStatus:
    state: str = "idle"
    mode: str | None = None
    seed_url: str | None = None
    current_url: str | None = None
    visited_states: int = 0
    created_states: int = 0
    stored_transitions: int = 0
    errors: int = 0
    blocked_domains: list[str] = field(default_factory=list)
    skipped_login_pages: int = 0
    remaining: int = 0
    started_at: float | None = None
    finished_at: float | None = None
    last_error: str | None = None


class EeumClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session_id: str | None = None
        self.client = httpx.AsyncClient(timeout=90)

    async def _post(self, path: str, body: dict) -> dict:
        if self.session_id:
            body["session_id"] = self.session_id
        response = await self.client.post(f"{self.base_url}{path}", json=body)
        response.raise_for_status()
        data = response.json()
        self.session_id = data.get("session_id") or self.session_id
        return data

    async def state(self, snapshot: dict) -> bool:
        data = await self._post(
            "/dom/state",
            {
                "url": snapshot["url"],
                "elements": snapshot["elements"],
                "page_identity": snapshot.get("page_identity"),
            },
        )
        return bool(data.get("created"))

    async def states(self) -> list[dict]:
        response = await self.client.get(f"{self.base_url}/admin/states", params={"limit": 5000})
        response.raise_for_status()
        return response.json().get("states") or []

    async def transition(self, source: str, destination: str, trigger: dict) -> bool:
        data = await self._post(
            "/dom/transition",
            {
                "from_state_id": source,
                "to_state_id": destination,
                "action_type": "click",
                "trigger_key": trigger["trigger_key"],
                "semantic_locator": trigger["semantic_locator"],
                "xpath_fallback": trigger.get("xpath_fallback"),
                "trigger_text": trigger.get("trigger_text"),
                "action_value": None,
            },
        )
        return bool(data.get("stored"))

    async def close(self) -> None:
        await self.client.aclose()


def registered_domain(host: str) -> str:
    host = host.lower().strip(".")
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    extracted = TLD_EXTRACT(host)
    return extracted.registered_domain or host


def in_scope(url: str, domain: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and registered_domain(parsed.hostname or "") == domain


def normalize_seed_url(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return candidate


def blocked_reason(url: str, status: int | None, title: str) -> str | None:
    haystack = f"{url} {title}".lower()
    if status in BLOCKED_STATUS:
        return f"HTTP {status}"
    for pattern in BLOCKED_PATTERNS:
        if pattern in haystack:
            return pattern
    return None


def is_login_wall(snapshot: dict) -> bool:
    path = urlparse(snapshot["url"]).path.lower()
    if any(marker in path for marker in LOGIN_PATHS):
        return True
    elements = snapshot.get("elements") or []
    return any((element.get("type") or "").lower() == "password" for element in elements)


def is_safe_click(element: dict) -> bool:
    locator = element.get("semantic_locator") or {}
    role = locator.get("role") or element.get("role") or element.get("tag")
    if role not in {"button", "tab", "menuitem", "checkbox", "radio", "link"}:
        return False
    if element.get("href"):
        return False
    if (element.get("type") or "").lower() in {"submit", "reset", "image"}:
        return False
    label = " ".join(
        str(value or "")
        for value in (locator.get("accessible_name"), element.get("text"), element.get("aria_label"))
    ).lower()
    return bool(label.strip()) and not any(word in label for word in DANGER_WORDS)


def queue_key(item: QueueItem) -> str:
    path = [
        {
            "semantic_locator": action.get("semantic_locator"),
            "xpath_fallback": action.get("xpath_fallback"),
        }
        for action in item.click_path
    ]
    incoming = item.incoming or {}
    trigger = incoming.get("trigger") or {}
    return json.dumps(
        [
            item.base_url,
            path,
            incoming.get("from_state_id"),
            trigger.get("trigger_key"),
        ],
        sort_keys=True,
        ensure_ascii=False,
    )


class CrawlerManager:
    def __init__(self) -> None:
        self.status = JobStatus()
        self.task: asyncio.Task | None = None
        self.stop_event = asyncio.Event()

    def snapshot(self) -> dict:
        return asdict(self.status)

    async def start(self, request: StartRequest) -> dict:
        if self.task and not self.task.done():
            raise HTTPException(status_code=409, detail="crawler job already running")
        request.seed_url = normalize_seed_url(request.seed_url)
        if request.mode == "discover" and not request.seed_url:
            raise HTTPException(status_code=400, detail="seed_url must be an http(s) URL")
        self.stop_event = asyncio.Event()
        self.status = JobStatus(
            state="starting",
            mode=request.mode,
            seed_url=request.seed_url,
            started_at=time.time(),
        )
        self.task = asyncio.create_task(self._run(request))
        return self.snapshot()

    async def stop(self) -> dict:
        if self.task and not self.task.done():
            self.status.state = "stopping"
            self.stop_event.set()
        return self.snapshot()

    async def _run(self, request: StartRequest) -> None:
        client = EeumClient(request.server_url)
        try:
            await self._crawl(request, client)
            self.status.state = "stopped" if self.stop_event.is_set() else "completed"
        except Exception as exc:
            self.status.state = "failed"
            self.status.last_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.status.finished_at = time.time()
            await client.close()

    async def _crawl(self, request: StartRequest, client: EeumClient) -> None:
        if not SHARED_JS.exists() or not DOM_CAPTURE_JS.exists():
            raise RuntimeError("run `npm run build` before starting the crawler")
        init_script = (
            SHARED_JS.read_text(encoding="utf-8")
            + "\nself.EEUM_SHARED = EEUM_SHARED;\n"
            + DOM_CAPTURE_JS.read_text(encoding="utf-8")
        )
        if request.mode == "edges":
            await self._fill_existing_edges(request, client, init_script)
            return

        if not request.seed_url:
            raise RuntimeError("discover mode requires seed_url")
        domain = registered_domain(urlparse(request.seed_url).hostname or "")
        queue = deque([QueueItem(request.seed_url, 0)])
        queued = {queue_key(queue[0])}
        seen_states: set[str] = set()
        blocked_domains: set[str] = set()

        DEFAULT_PROFILE.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                str(DEFAULT_PROFILE),
                channel="chrome",
                headless=False,
            )
            await context.add_init_script(script=init_script)
            page = context.pages[0] if context.pages else await context.new_page()
            self.status.state = "running"
            try:
                while queue and len(seen_states) < request.max_pages and not self.stop_event.is_set():
                    item = queue.popleft()
                    self.status.remaining = len(queue)
                    host = urlparse(item.base_url).hostname or ""
                    if registered_domain(host) in blocked_domains:
                        continue
                    self.status.current_url = item.base_url
                    response = await self._load_item(page, item, request)
                    if response is None:
                        self.status.errors += 1
                        continue
                    snapshot = await self._snapshot(page)
                    try:
                        body_sample = await page.locator("body").inner_text(timeout=1000)
                    except Exception:
                        body_sample = ""
                    reason = blocked_reason(
                        snapshot["url"],
                        response.status,
                        f"{snapshot.get('title') or ''} {body_sample[:500]}",
                    )
                    if reason:
                        blocked_domains.add(registered_domain(urlparse(snapshot["url"]).hostname or ""))
                        self.status.blocked_domains = sorted(blocked_domains)
                        continue
                    if is_login_wall(snapshot):
                        self.status.skipped_login_pages += 1
                        continue

                    state_id = snapshot["state_id"]
                    if state_id not in seen_states:
                        seen_states.add(state_id)
                        self.status.visited_states = len(seen_states)
                        if await client.state(snapshot):
                            self.status.created_states += 1
                    if item.incoming and item.incoming["from_state_id"] != state_id:
                        if await client.transition(item.incoming["from_state_id"], state_id, item.incoming["trigger"]):
                            self.status.stored_transitions += 1

                    if request.max_depth == 0 or item.page_depth < request.max_depth:
                        await self._enqueue_links(page, queue, queued, item, snapshot, state_id, domain, request)
                    if request.click_enabled and len(item.click_path) < request.max_click_depth:
                        await self._enqueue_clicks(page, queue, queued, item, snapshot, state_id, request)
                    self.status.remaining = len(queue)
                    if request.delay_ms:
                        await page.wait_for_timeout(request.delay_ms)
            finally:
                await context.close()

    async def _fill_existing_edges(
        self,
        request: StartRequest,
        client: EeumClient,
        init_script: str,
    ) -> None:
        states = await client.states()
        existing_ids = {state["state_id"] for state in states}
        urls = list(dict.fromkeys(state["url"] for state in states if state.get("url")))
        queue = deque(QueueItem(url, 0) for url in urls)
        processed_ids: set[str] = set()
        queued_ids: set[str] = set()
        self.status.remaining = len(queue)

        DEFAULT_PROFILE.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                str(DEFAULT_PROFILE),
                channel="chrome",
                headless=False,
            )
            await context.add_init_script(script=init_script)
            page = context.pages[0] if context.pages else await context.new_page()
            self.status.state = "running"
            try:
                while queue and not self.stop_event.is_set():
                    item = queue.popleft()
                    self.status.remaining = len(queue)
                    self.status.current_url = item.base_url
                    if await self._load_item(page, item, request) is None:
                        self.status.errors += 1
                        continue
                    source = await self._snapshot(page)
                    source_id = source["state_id"]
                    if source_id not in existing_ids or source_id in processed_ids:
                        continue
                    processed_ids.add(source_id)
                    self.status.visited_states = len(processed_ids)
                    await self._store_existing_link_edges(
                        page,
                        client,
                        source,
                        existing_ids,
                        request.max_links_per_page,
                    )
                    triggers = []
                    for element in source.get("elements") or []:
                        if len(triggers) >= request.max_clicks_per_state:
                            break
                        if not is_safe_click(element):
                            continue
                        trigger = self._trigger(element)
                        if trigger:
                            triggers.append(await self._with_trigger_key(page, trigger))

                    for trigger in triggers:
                        if self.stop_event.is_set():
                            break
                        if await self._load_item(page, item, request) is None:
                            self.status.errors += 1
                            continue
                        replayed_source = await self._snapshot(page)
                        if replayed_source["state_id"] != source_id:
                            self.status.errors += 1
                            continue
                        if not await self._click(page, trigger):
                            self.status.errors += 1
                            continue
                        await page.wait_for_timeout(request.settle_ms)
                        destination = await self._snapshot(page)
                        destination_id = destination["state_id"]
                        if destination_id not in existing_ids or destination_id == source_id:
                            continue
                        if await client.transition(source_id, destination_id, trigger):
                            self.status.stored_transitions += 1
                        if destination_id not in processed_ids and destination_id not in queued_ids:
                            queue.append(
                                QueueItem(
                                    base_url=item.base_url,
                                    page_depth=item.page_depth,
                                    click_path=[*item.click_path, trigger],
                                )
                            )
                            queued_ids.add(destination_id)
                        if request.delay_ms:
                            await page.wait_for_timeout(request.delay_ms)
                    self.status.remaining = len(queue)
            finally:
                await context.close()

    async def _store_existing_link_edges(
        self,
        page: Page,
        client: EeumClient,
        source: dict,
        existing_ids: set[str],
        max_links: int,
    ) -> None:
        source_id = source["state_id"]
        stored_keys: set[tuple[str, str]] = set()
        for element in source.get("elements") or []:
            href = element.get("href")
            trigger = self._trigger(element)
            if not href or not trigger:
                continue
            destination_id = await page.evaluate(
                "(href) => self.EEUM_SHARED.normalizeUrl(href)",
                href,
            )
            if destination_id not in existing_ids or destination_id == source_id:
                continue
            trigger = await self._with_trigger_key(page, trigger)
            edge_key = (destination_id, trigger["trigger_key"])
            if edge_key in stored_keys:
                continue
            if max_links and len(stored_keys) >= max_links:
                break
            stored_keys.add(edge_key)
            if await client.transition(source_id, destination_id, trigger):
                self.status.stored_transitions += 1

    async def _load_item(self, page: Page, item: QueueItem, request: StartRequest):
        response = None
        for attempt in range(2):
            try:
                response = await page.goto(
                    item.base_url,
                    wait_until="domcontentloaded",
                    timeout=request.timeout_ms,
                )
                await page.wait_for_timeout(request.settle_ms)
                for action in item.click_path:
                    clicked = await self._click(page, action)
                    if not clicked:
                        raise RuntimeError("click path could not be replayed")
                    await page.wait_for_timeout(request.settle_ms)
                return response
            except Exception:
                if attempt == 1:
                    return None
        return None

    async def _snapshot(self, page: Page) -> dict:
        return await page.evaluate("() => self.EEUM_DOM.snapshot()")

    async def _click(self, page: Page, action: dict) -> bool:
        marker = await page.evaluate(
            """(action) => {
              let el = self.EEUM_SHARED.findBySemanticLocator(action.semantic_locator)[0] || null;
              if (!el && action.xpath_fallback) el = self.EEUM_DOM.findElementByXPath(action.xpath_fallback);
              if (!el) return null;
              const marker = `eeum-${Date.now()}-${Math.random().toString(16).slice(2)}`;
              el.setAttribute("data-eeum-crawler-target", marker);
              return marker;
            }""",
            action,
        )
        if not marker:
            return False
        try:
            await page.locator(f'[data-eeum-crawler-target="{marker}"]').click(
                timeout=3000,
                no_wait_after=True,
            )
            return True
        except Exception:
            return False
        finally:
            try:
                await page.evaluate(
                    "(marker) => document.querySelector(`[data-eeum-crawler-target=\"${marker}\"]`)?.removeAttribute('data-eeum-crawler-target')",
                    marker,
                )
            except Exception:
                pass

    def _trigger(self, element: dict) -> dict | None:
        locator = element.get("semantic_locator")
        if not locator:
            return None
        return {
            "semantic_locator": locator,
            "xpath_fallback": element.get("xpath"),
            "trigger_text": element.get("text") or element.get("aria_label"),
            "trigger_key": "",
        }

    async def _with_trigger_key(self, page: Page, trigger: dict) -> dict:
        trigger["trigger_key"] = await page.evaluate(
            "(locator) => self.EEUM_SHARED.triggerKey('click', locator)",
            trigger["semantic_locator"],
        )
        return trigger

    async def _enqueue_links(
        self,
        page: Page,
        queue: deque,
        queued: set[str],
        item: QueueItem,
        snapshot: dict,
        state_id: str,
        domain: str,
        request: StartRequest,
    ) -> None:
        added = 0
        for element in snapshot.get("elements") or []:
            href = element.get("href")
            trigger = self._trigger(element)
            if not href or not trigger:
                continue
            trigger = await self._with_trigger_key(page, trigger)
            absolute = urljoin(snapshot["url"], href)
            if not in_scope(absolute, domain):
                continue
            if request.max_links_per_page and added >= request.max_links_per_page:
                break
            next_item = QueueItem(
                base_url=absolute,
                page_depth=item.page_depth + 1,
                incoming={"from_state_id": state_id, "trigger": trigger},
            )
            key = queue_key(next_item)
            if key in queued:
                continue
            queued.add(key)
            queue.append(next_item)
            added += 1

    async def _enqueue_clicks(
        self,
        page: Page,
        queue: deque,
        queued: set[str],
        item: QueueItem,
        snapshot: dict,
        state_id: str,
        request: StartRequest,
    ) -> None:
        added = 0
        for element in snapshot.get("elements") or []:
            if not is_safe_click(element):
                continue
            trigger = self._trigger(element)
            if not trigger:
                continue
            trigger = await self._with_trigger_key(page, trigger)
            next_item = QueueItem(
                base_url=item.base_url,
                page_depth=item.page_depth,
                click_path=[*item.click_path, trigger],
                incoming={"from_state_id": state_id, "trigger": trigger},
            )
            key = queue_key(next_item)
            if key in queued:
                continue
            queued.add(key)
            queue.append(next_item)
            added += 1
            if added >= request.max_clicks_per_state:
                break

manager = CrawlerManager()
app = FastAPI(title="eeum local crawler")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^chrome-extension://.*$",
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/jobs/current")
async def current_job() -> dict:
    return manager.snapshot()


@app.post("/jobs/start")
async def start_job(request: StartRequest) -> dict:
    return await manager.start(request)


@app.post("/jobs/stop")
async def stop_job() -> dict:
    return await manager.stop()


def main() -> None:
    uvicorn.run("tools.crawler_service:app", host="127.0.0.1", port=8765, reload=False)


if __name__ == "__main__":
    main()
