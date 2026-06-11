import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from routers.dom import _store_state


class DomStateRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_existing_state_refreshes_target_descriptors(self):
        req = SimpleNamespace(
            url="https://example.com/menu",
            elements=[SimpleNamespace(text="새 메뉴")],
        )
        meta = {"is_login_page": False, "requires_auth": False}

        with (
            patch("routers.dom.graph.state_exists", AsyncMock(return_value=True)),
            patch("routers.dom.auth.detect", return_value=meta),
            patch("routers.dom.page_summary.summarize", AsyncMock(return_value="fresh summary")),
            patch("routers.dom.page_summary.element_names", return_value=["새 메뉴"]),
            patch("routers.dom.page_summary.target_elements", return_value=[{"text": "새 메뉴"}]),
            patch("routers.dom.embedding.embed", AsyncMock(return_value=[[0.1], [0.2]])),
            patch("routers.dom.vector_store.upsert_state", AsyncMock()) as upsert,
            patch("routers.dom.graph.upsert_state", AsyncMock()),
        ):
            created = await _store_state(req)

        self.assertFalse(created)
        upsert.assert_awaited_once()
        self.assertEqual(upsert.await_args.kwargs["target_elements"], [{"text": "새 메뉴"}])

    async def test_new_state_reports_created(self):
        req = SimpleNamespace(url="https://example.com/new", elements=[])
        meta = {"is_login_page": False, "requires_auth": False}

        with (
            patch("routers.dom.graph.state_exists", AsyncMock(return_value=False)),
            patch("routers.dom.auth.detect", return_value=meta),
            patch("routers.dom.page_summary.summarize", AsyncMock(return_value="summary")),
            patch("routers.dom.page_summary.element_names", return_value=[]),
            patch("routers.dom.page_summary.target_elements", return_value=[]),
            patch("routers.dom.embedding.embed_one", AsyncMock(return_value=[0.1])),
            patch("routers.dom.vector_store.upsert_state", AsyncMock()),
            patch("routers.dom.graph.upsert_state", AsyncMock()),
        ):
            created = await _store_state(req)

        self.assertTrue(created)

    async def test_page_identity_is_used_for_summary_and_payload(self):
        identity = {
            "title": "IT/과학 : 네이버 뉴스",
            "active_navigation": ["IT/과학"],
            "headings": ["IT/과학"],
            "main_content": ["인공지능 뉴스"],
        }
        req = SimpleNamespace(
            url="https://news.example.com/section/105",
            elements=[],
            page_identity=identity,
        )
        meta = {"is_login_page": False, "requires_auth": False}

        with (
            patch("routers.dom.graph.state_exists", AsyncMock(return_value=False)),
            patch("routers.dom.auth.detect", return_value=meta),
            patch("routers.dom.page_summary.summarize", AsyncMock(return_value="IT 뉴스")) as summarize,
            patch("routers.dom.page_summary.element_names", return_value=[]),
            patch("routers.dom.page_summary.target_elements", return_value=[]),
            patch("routers.dom.embedding.embed_one", AsyncMock(return_value=[0.1])),
            patch("routers.dom.vector_store.upsert_state", AsyncMock()) as upsert,
            patch("routers.dom.graph.upsert_state", AsyncMock()),
        ):
            await _store_state(req)

        summarize.assert_awaited_once_with(req.url, req.elements, identity)
        self.assertEqual(upsert.await_args.kwargs["page_identity"], identity)
