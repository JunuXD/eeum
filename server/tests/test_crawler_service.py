import unittest

from tools.crawler_service import CrawlerManager, normalize_seed_url


class NormalizeSeedUrlTest(unittest.TestCase):
    def test_adds_https_to_hostname(self):
        self.assertEqual(
            normalize_seed_url("library.sogang.ac.kr"),
            "https://library.sogang.ac.kr",
        )

    def test_preserves_http_url(self):
        self.assertEqual(
            normalize_seed_url("http://localhost:3000/path"),
            "http://localhost:3000/path",
        )

    def test_rejects_invalid_or_unsupported_url(self):
        self.assertIsNone(normalize_seed_url(""))
        self.assertIsNone(normalize_seed_url("file:///tmp/page.html"))


class ExistingLinkEdgesTest(unittest.IsolatedAsyncioTestCase):
    async def test_stores_links_only_when_both_states_already_exist(self):
        class FakePage:
            async def evaluate(self, expression, value):
                if "normalizeUrl" in expression:
                    return {
                        "/existing?utm_source=test": "https://example.com/existing",
                        "/new": "https://example.com/new",
                    }[value]
                return f"click:{value['accessible_name']}"

        class FakeClient:
            def __init__(self):
                self.transitions = []

            async def transition(self, source, destination, trigger):
                self.transitions.append((source, destination, trigger))
                return True

        manager = CrawlerManager()
        client = FakeClient()
        source = {
            "state_id": "https://example.com/source",
            "elements": [
                {
                    "href": "/new",
                    "semantic_locator": {"role": "link", "accessible_name": "new"},
                },
                {
                    "href": "/existing?utm_source=test",
                    "semantic_locator": {"role": "link", "accessible_name": "existing"},
                },
            ],
        }

        await manager._store_existing_link_edges(
            FakePage(),
            client,
            source,
            {"https://example.com/source", "https://example.com/existing"},
            max_links=1,
        )

        self.assertEqual(len(client.transitions), 1)
        self.assertEqual(client.transitions[0][0:2], (
            "https://example.com/source",
            "https://example.com/existing",
        ))
        self.assertEqual(manager.status.stored_transitions, 1)
