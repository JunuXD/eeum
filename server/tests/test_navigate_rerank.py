import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from routers.query import (
    _boost,
    _build_deterministic,
    _build_from_llm,
    _current_dom_candidate,
    _element_rerank_scores,
    _find_link_to,
    _graph_path_intent_score,
    _hops_for_decision,
    _is_contextual_page_explain,
    _is_page_explain,
    _registered_domain,
    _relevant_ranked_candidates,
    _with_current_candidate,
    navigate,
)
from models.schemas import QueryRequest
from services import intent, page_summary


class ElementNamesTest(unittest.TestCase):
    def test_extracts_accessible_names_and_filters_noise(self):
        elements = [
            SimpleNamespace(
                semantic_locator={"accessible_name": "메일"},
                aria_label=None,
                text="메일",
                placeholder=None,
            ),
            SimpleNamespace(
                semantic_locator={"accessible_name": "광고 배너"},
                aria_label=None,
                text="광고 배너",
                placeholder=None,
            ),
            SimpleNamespace(
                semantic_locator={},
                aria_label="검색",
                text="",
                placeholder=None,
            ),
            SimpleNamespace(
                semantic_locator={"accessible_name": "메일"},
                aria_label=None,
                text="메일",
                placeholder=None,
            ),
        ]

        self.assertEqual(page_summary.element_names(elements), ["메일", "검색"])


class ElementRerankTest(unittest.IsolatedAsyncioTestCase):
    async def test_scores_only_first_stage_candidates_with_element_names(self):
        hits = [
            {
                "state_id": "main",
                "url": "https://www.naver.com/",
                "element_names": ["메일", "카페"],
            },
            {
                "state_id": "login",
                "url": "https://nid.naver.com/login",
                "element_names": ["로그인", "아이디"],
            },
            {"state_id": "legacy", "url": "https://example.com", "element_names": []},
        ]
        vectors = [
            [1.0, 0.0],
            [1.0, 0.0],
            [0.0, 1.0],
        ]

        with patch("routers.query.embedding.embed", AsyncMock(return_value=vectors)):
            scores = await _element_rerank_scores(
                hits,
                keyword="메일",
                element_name="메일",
                target_page="네이버 메인",
                site_hint="naver.com",
            )

        self.assertGreater(scores["main"], scores["login"])
        self.assertNotIn("legacy", scores)


class SamePageDecisionTest(unittest.TestCase):
    def test_upgrades_direct_navigate_to_available_graph_path(self):
        locator = {"role": "link", "accessible_name": "뉴스"}
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": -1,
                "resolution": "direct_navigate",
                "reasoning": "뉴스 페이지로 직접 이동합니다.",
            },
            candidates=[{
                "state_id": "https://news.naver.com/",
                "url": "https://news.naver.com/",
            }],
            graph_hops=[{
                "from_state_id": "https://www.naver.com/",
                "to_state_id": "https://news.naver.com/",
                "from_url": "https://www.naver.com/",
                "to_url": "https://news.naver.com/",
                "action_type": "click",
                "trigger_key": "news-key",
                "semantic_locator": locator,
                "trigger_xpath": "/html/body/a[1]",
                "trigger_text": "뉴스",
            }],
            current_state_id="https://www.naver.com/",
            current_elements=[],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )

        self.assertEqual(response.resolution, "graph_path")
        self.assertEqual(response.navigation_path[0].type, "click")
        self.assertEqual(response.navigation_path[0].semantic_locator, locator)
        self.assertEqual(response.navigation_path[0].trigger_key, "news-key")

    def test_uses_persisted_descriptor_for_same_page(self):
        locator = {"role": "button", "accessible_name": "로그인"}
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": 1,
                "resolution": "same_page",
                "reasoning": "",
                "notice": None,
            },
            candidates=[{
                "state_id": "https://example.com",
                "url": "https://example.com",
                "target_elements": [
                    {"tag": "button", "text": "가입", "xpath": "/html/body/button[1]"},
                    {
                        "tag": "button",
                        "text": "로그인",
                        "xpath": "/html/body/main/button",
                        "hierarchy": ["body", "main"],
                        "semantic_locator": locator,
                    },
                ],
            }],
            graph_hops=[],
            current_state_id="https://example.com",
            current_elements=[],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )

        self.assertEqual(response.navigation_path, [])
        self.assertEqual(response.target_element.xpath, "/html/body/main/button")
        self.assertEqual(response.target_element.semantic_locator, locator)
        self.assertEqual(response.target_element.hierarchy, ["body", "main"])

    def test_same_page_hint_for_other_state_degrades_to_direct_navigate(self):
        # LLM 의 resolution 힌트가 사실과 어긋나도 결정을 폐기하지 않고
        # 서버가 도출한 resolution 으로 강등한다 (all-or-nothing 제거).
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": -1,
                "resolution": "same_page",
            },
            candidates=[{"state_id": "other", "url": "https://example.com/other"}],
            graph_hops=[],
            current_state_id="current",
            current_elements=[],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )
        self.assertEqual(response.resolution, "direct_navigate")
        self.assertEqual(response.navigation_path[0].type, "navigate")
        self.assertEqual(response.navigation_path[0].url, "https://example.com/other")

    def test_builds_direct_navigate_path_server_side(self):
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": -1,
                "resolution": "direct_navigate",
            },
            candidates=[{"state_id": "target", "url": "https://example.com/target"}],
            graph_hops=[],
            current_state_id="current",
            current_elements=[],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )
        # LLM 이 URL 을 작성하지 않는다 — 경로는 항상 선택된 후보의 URL 로 서버가 생성
        navigate_steps = [a for a in response.navigation_path if a.type == "navigate"]
        self.assertEqual(
            [a.url for a in navigate_steps], ["https://example.com/target"]
        )

    def test_find_link_hint_without_matching_link_degrades(self):
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": -1,
                "resolution": "find_link",
            },
            candidates=[{"state_id": "target", "url": "https://example.com/target"}],
            graph_hops=[],
            current_state_id="current",
            current_elements=[
                SimpleNamespace(href="https://example.com/other", xpath="/a[1]")
            ],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )
        self.assertEqual(response.resolution, "direct_navigate")

    def test_graph_path_hint_for_unreached_state_degrades(self):
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": None,  # null 도 -1 로 수용
                "resolution": "graph_path",
            },
            candidates=[{"state_id": "target", "url": "https://example.com/target"}],
            graph_hops=[{"to_state_id": "other", "to_url": "https://example.com/other"}],
            current_state_id="current",
            current_elements=[],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )
        self.assertEqual(response.resolution, "direct_navigate")

    def test_same_page_derived_when_target_is_current_state(self):
        response = _build_from_llm(
            decision={
                "target_index": 0,
                "target_element_index": 0,
                # resolution 힌트가 틀려도 (direct_navigate) 사실로 도출
                "resolution": "direct_navigate",
            },
            candidates=[{
                "state_id": "https://example.com",
                "url": "https://example.com",
                "target_elements": [
                    {"tag": "button", "text": "로그인", "xpath": "/html/body/button[1]"},
                ],
            }],
            graph_hops=[],
            current_state_id="https://example.com",
            current_elements=[],
            direct_url=None,
            used_official=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )
        self.assertEqual(response.resolution, "same_page")
        self.assertEqual(response.navigation_path, [])

    def test_deterministic_same_page_selects_matching_target_element(self):
        locator = {"role": "button", "accessible_name": "로그인"}
        response = _build_deterministic(
            candidates=[{
                "state_id": "https://example.com",
                "url": "https://example.com",
                "rerank_score": 1.0,
                "target_elements": [
                    {"tag": "button", "text": "가입", "xpath": "/button[1]"},
                    {
                        "tag": "button",
                        "text": "로그인",
                        "xpath": "/button[2]",
                        "semantic_locator": locator,
                    },
                ],
            }],
            graph_hops=[],
            current_state_id="https://example.com",
            current_url="https://example.com",
            current_elements=[],
            operation="click",
            value=None,
            keyword="로그인",
            direct_url=None,
            used_official=False,
            used_direct=False,
            session_id="s",
            expires_at="e",
            t0=0,
        )
        self.assertEqual(response.target_element.xpath, "/button[2]")
        self.assertEqual(response.target_element.semantic_locator, locator)


class HopsForDecisionTest(unittest.IsolatedAsyncioTestCase):
    async def test_requeries_graph_for_llm_selected_target(self):
        # 사전 조회 hops 는 다른 후보용 — LLM 이 고른 target 까지 재조회해야
        # graph_path 가 실행마다 direct_navigate 로 갈리지 않는다.
        prefetched = [{"to_state_id": "https://a.com/x", "to_url": "https://a.com/x"}]
        requeried = [{"to_state_id": "https://a.com/y", "to_url": "https://a.com/y"}]
        with patch(
            "routers.query.graph.shortest_path",
            AsyncMock(return_value=requeried),
        ) as sp:
            hops = await _hops_for_decision(
                {"target_index": 0},
                [{"state_id": "https://a.com/y", "url": "https://a.com/y"}],
                "https://a.com/",
                prefetched,
            )
        self.assertEqual(hops, requeried)
        sp.assert_awaited_once_with("https://a.com/", "https://a.com/y")

    async def test_keeps_prefetched_hops_when_already_matching(self):
        prefetched = [{"to_state_id": "https://a.com/y", "to_url": "https://a.com/y"}]
        with patch(
            "routers.query.graph.shortest_path", AsyncMock()
        ) as sp:
            hops = await _hops_for_decision(
                {"target_index": 0},
                [{"state_id": "https://a.com/y", "url": "https://a.com/y"}],
                "https://a.com/",
                prefetched,
            )
        self.assertEqual(hops, prefetched)
        sp.assert_not_awaited()


class QueryHeuristicsTest(unittest.TestCase):
    def test_graph_path_intent_score_prefers_exact_trigger_name(self):
        hops = [{
            "trigger_text": "뉴스",
            "semantic_locator": {"accessible_name": "뉴스"},
        }]
        self.assertEqual(
            _graph_path_intent_score(hops, keyword="뉴스", element_name="뉴스"),
            2,
        )
        self.assertEqual(
            _graph_path_intent_score(hops, keyword="쇼핑", element_name="쇼핑"),
            0,
        )

    def test_graph_path_intent_score_ignores_matching_intermediate_hop(self):
        hops = [
            {"trigger_text": "IT/과학", "semantic_locator": {"accessible_name": "it/과학"}},
            {"trigger_text": "생활/문화", "semantic_locator": {"accessible_name": "생활/문화"}},
            {"trigger_text": "사회", "semantic_locator": {"accessible_name": "사회"}},
        ]
        self.assertEqual(
            _graph_path_intent_score(hops, keyword="IT/과학", element_name="IT/과학"),
            0,
        )

    def test_page_explain_does_not_capture_navigation_request(self):
        self.assertFalse(_is_page_explain("여기서 결제 기능 찾아줘"))
        self.assertFalse(_is_page_explain("이 사이트에서 주문 내역 요약 보여줘"))
        self.assertTrue(_is_page_explain("이 페이지 요약해줘"))
        self.assertTrue(_is_page_explain("이 페이지가 뭐야?"))

    def test_contextual_page_explain_uses_current_site_hint(self):
        self.assertTrue(
            _is_contextual_page_explain(
                "도서관 소개",
                "inspect",
                "library.sogang.ac.kr",
                "https://library.sogang.ac.kr/",
            )
        )
        self.assertFalse(
            _is_contextual_page_explain(
                "네이버 소개",
                "inspect",
                "naver.com",
                "https://library.sogang.ac.kr/",
            )
        )

    def test_unrelated_domain_and_weak_hits_are_removed(self):
        ranked = [
            {"state_id": "naver", "url": "https://www.naver.com/", "score": 0.4},
        ]
        self.assertEqual(
            _relevant_ranked_candidates(
                ranked,
                target_domain="sogang.ac.kr",
                weak_unscoped_search=False,
            ),
            [],
        )
        self.assertEqual(
            _relevant_ranked_candidates(
                ranked,
                target_domain="",
                weak_unscoped_search=True,
            ),
            [],
        )

    def test_path_keyword_decodes_percent_encoding(self):
        score = _boost(
            {"url": "https://example.com/%EC%A3%BC%EB%AC%B8"},
            "주문",
            "",
            "",
        )
        self.assertEqual(score, 0.05)

    def test_find_link_requires_exact_path(self):
        links = [
            SimpleNamespace(href="https://example.com/footer", xpath="/a[1]"),
        ]
        self.assertIsNone(_find_link_to("https://example.com/orders", links))

    def test_current_dom_candidate_is_kept_independently_of_qdrant_top_five(self):
        elements = [
            SimpleNamespace(
                tag="button",
                text="로그인",
                xpath="/button",
                semantic_locator={"role": "button", "accessible_name": "로그인"},
                aria_label=None,
                placeholder=None,
                role="button",
                id=None,
                class_name=None,
                href=None,
            )
        ]
        current = _current_dom_candidate(
            current_state_id="https://example.com/current",
            current_url="https://example.com/current",
            current_elements=elements,
            keyword="로그인",
            element_name="로그인",
            target_page=None,
        )
        ranked = [
            {
                "state_id": f"https://example.com/{i}",
                "url": f"https://example.com/{i}",
                "rerank_score": 1.0 - i * 0.01,
            }
            for i in range(5)
        ]
        candidates = _with_current_candidate(
            ranked, current, target_domain="example.com"
        )
        self.assertEqual(len(candidates), 5)
        self.assertEqual(candidates[-1]["state_id"], "https://example.com/current")
        self.assertEqual(candidates[-1]["target_elements"][0]["text"], "로그인")

    def test_registered_domain_uses_public_suffix_rules(self):
        self.assertEqual(
            _registered_domain("https://sub.example.co.uk/path"),
            "example.co.uk",
        )


class NavigateDirectServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_direct_service_returns_before_embedding_and_search(self):
        with (
            patch(
                "routers.query.session.touch_or_create",
                AsyncMock(return_value=("s", "e")),
            ),
            patch(
                "routers.query.conversations.get_recent_messages",
                AsyncMock(return_value=[]),
            ) as history,
            patch(
                "routers.query.intent.extract",
                AsyncMock(return_value={
                    "keyword": "네이버 메일",
                    "operation": "navigate",
                    "element_name": None,
                    "target_page": "네이버 메일",
                    "site_hint": "naver.com",
                    "value": None,
                    "ambiguous": False,
                    "clarifying_question": None,
                }),
            ) as extract,
            patch(
                "routers.query.site_rules.lookup_direct_service",
                return_value=("네이버", "네이버 메일", "https://mail.naver.com"),
            ),
            patch("routers.query.embedding.embed_one", AsyncMock()) as embed_one,
            patch("routers.query.vector_store.search", AsyncMock()) as search,
        ):
            response = await navigate(QueryRequest(query="네이버 메일"))

        self.assertEqual(response.target_element.url, "https://mail.naver.com")
        self.assertEqual(response.navigation_path[0].url, "https://mail.naver.com")
        history.assert_not_awaited()
        extract.assert_not_awaited()
        embed_one.assert_not_awaited()
        search.assert_not_awaited()


class TargetElementsTest(unittest.TestCase):
    def test_preserves_xpath_hierarchy_attributes_and_locator(self):
        locator = {"role": "button", "accessible_name": "로그인", "title": "계정 로그인"}
        elements = [
            SimpleNamespace(
                tag="button",
                text=" 로그인 ",
                xpath="/html/body/main[1]/section[2]/button[1]",
                semantic_locator=locator,
                role="button",
                id="login-main",
                class_name="primary login",
                href=None,
                aria_label="로그인",
                placeholder=None,
            )
        ]

        targets = page_summary.target_elements(elements)

        self.assertEqual(targets[0]["xpath"], "/html/body/main[1]/section[2]/button[1]")
        self.assertEqual(targets[0]["hierarchy"], ["body", "main", "section"])
        self.assertEqual(targets[0]["attributes"]["id"], "login-main")
        self.assertEqual(targets[0]["attributes"]["class"], "primary login")
        self.assertEqual(targets[0]["semantic_locator"], locator)


class IntentFieldsTest(unittest.IsolatedAsyncioTestCase):
    async def test_extracts_element_name_and_target_page(self):
        payload = {
            "keyword": "메일",
            "operation": "click",
            "element_name": "메일",
            "target_page": "네이버 메인",
            "site_hint": "naver.com",
            "value": None,
            "ambiguous": False,
            "clarifying_question": None,
        }
        response = SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))],
        )
        create = AsyncMock(return_value=response)
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        with patch("services.intent._openai", return_value=client):
            parsed = await intent.extract(
                "메일 버튼 눌러줘",
                history=[
                    {"role": "user", "content": "로그인 말고 메일을 찾고 있어"},
                    {"role": "assistant", "content": "어느 사이트의 메일인가요?"},
                ],
                current_url="https://www.naver.com/",
            )

        messages = create.await_args.kwargs["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertIn("[현재 페이지]\nhttps://www.naver.com/", messages[1]["content"])
        self.assertIn("- 사용자: 로그인 말고 메일을 찾고 있어", messages[1]["content"])
        self.assertIn("- 어시스턴트: 어느 사이트의 메일인가요?", messages[1]["content"])
        self.assertIn("[현재 요청]\n메일 버튼 눌러줘", messages[1]["content"])
        self.assertEqual(parsed["operation"], "click")
        self.assertEqual(parsed["element_name"], "메일")
        self.assertEqual(parsed["target_page"], "네이버 메인")

    async def test_discards_unknown_operation(self):
        payload = {
            "keyword": "메일",
            "operation": "execute_script",
            "element_name": "메일",
            "target_page": "네이버 메인",
            "site_hint": "naver.com",
            "value": None,
            "ambiguous": False,
            "clarifying_question": None,
        }
        response = SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))],
        )
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(return_value=response))
            )
        )

        with patch("services.intent._openai", return_value=client):
            parsed = await intent.extract("메일 버튼 눌러줘")

        self.assertIsNone(parsed["operation"])


if __name__ == "__main__":
    unittest.main()
