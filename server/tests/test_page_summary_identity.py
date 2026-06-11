import unittest
from types import SimpleNamespace

from services import page_summary


class PageSummaryIdentityTest(unittest.TestCase):
    def test_formats_identity_before_available_actions(self):
        identity = {
            "title": "IT/과학 : 네이버 뉴스",
            "active_navigation": ["IT/과학"],
            "headings": ["IT/과학"],
            "main_content": ["인공지능과 과학 뉴스"],
        }
        elements = [SimpleNamespace(
            tag="a",
            text="사회",
            aria_label=None,
            role="tab",
            href="/section/102",
        )]

        text = page_summary._format_elements("https://news.example/section/105", elements, identity)

        self.assertLess(text.index("[page_identity]"), text.index("[available_actions]"))
        self.assertIn("active_navigation: ['IT/과학']", text)
        self.assertIn("text='사회'", text)

    def test_rerank_text_labels_identity_and_actions_separately(self):
        text = page_summary.rerank_text(
            "https://news.example/section/105",
            ["정치", "사회"],
            {"title": "IT/과학", "active_navigation": ["IT/과학"]},
        )

        self.assertIn("현재 선택된 메뉴: IT/과학", text)
        self.assertIn("페이지에서 가능한 행동: 정치 / 사회", text)

    def test_fallback_prefers_identity_over_inactive_action(self):
        summary = page_summary._fallback_summary(
            "https://news.example/section/105",
            [SimpleNamespace(text="사회", aria_label=None)],
            {"title": "IT/과학", "active_navigation": ["IT/과학"]},
        )

        self.assertLess(summary.index("IT/과학"), summary.index("사회"))
