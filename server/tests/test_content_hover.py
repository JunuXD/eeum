import unittest
from pathlib import Path

from playwright.async_api import async_playwright


ROOT = Path(__file__).resolve().parents[2]


class HiddenMenuExecutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_clicks_hidden_naver_style_menu_after_hover(self):
        try:
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(headless=True)
        except Exception as exc:
            self.skipTest(f"Playwright Chromium unavailable: {exc}")

        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <nav id="naver-menu" style="width:200px;height:40px">
                  더보기
                  <div id="submenu" style="display:none">
                    <a id="target" href="#news">뉴스</a>
                  </div>
                </nav>
                <script>
                  document.querySelector("#naver-menu").addEventListener("pointerenter", () => {
                    document.querySelector("#submenu").style.display = "block";
                  });
                  document.querySelector("#target").addEventListener("click", (event) => {
                    event.preventDefault();
                    window.__clicked = true;
                  });
                  window.chrome = {
                    runtime: {
                      onMessage: { addListener: (fn) => { window.__eeumListener = fn; } }
                    }
                  };
                  window.EEUM_CONFIG = { ACTION_DELAY_MS: 0 };
                </script>
                """
            )
            await page.add_script_tag(path=ROOT / "extension/generated/shared.js")
            await page.evaluate("self.EEUM_SHARED = EEUM_SHARED")
            await page.add_script_tag(path=ROOT / "extension/content.js")

            result = await page.evaluate(
                """() => new Promise((resolve) => {
                  window.__eeumListener(
                    {
                      type: "EXECUTE_ACTION",
                      payload: {
                        action: {
                          type: "click",
                          semantic_locator: {role: "link", accessible_name: "뉴스"}
                        }
                      }
                    },
                    null,
                    resolve
                  );
                })"""
            )

            self.assertTrue(result["ok"])
            self.assertTrue(await page.evaluate("window.__clicked === true"))
        finally:
            await browser.close()
            await playwright.stop()
