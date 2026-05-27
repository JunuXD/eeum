"""페이지의 로그인 관련 메타 감지.

두 가지 분류:
  - is_login_page: 페이지 자체가 로그인 폼인가 (password input + 짧은 폼)
  - requires_auth: 로그인 후에만 보이는 페이지로 추정 (URL path heuristic)

자동 휴리스틱이라 false positive 가능. /navigate 응답에서 "필요할 수 있음" 정도의
hint 로만 사용. site_rules.yaml 의 사이트별 규칙으로 보강 가능.
"""
from __future__ import annotations

from urllib.parse import urlparse


# URL path 에 등장하면 로그인 페이지 자체로 판정
_LOGIN_PATH_HINTS = (
    "/login",
    "/signin",
    "/sign_in",
    "/sign-in",
    "/auth/login",
    "/account/login",
    "/users/login",
    "/user/login",
    "/member/login",
    "/auth/signin",
)

# URL path 에 등장하면 로그인 후 접근 가능한 페이지로 추정
_AUTH_REQUIRED_PATTERNS = (
    "/mypage",
    "/my-page",
    "/my_page",
    "/account",
    "/profile",
    "/orders",
    "/order/list",
    "/cart",
    "/checkout",
    "/billing",
    "/payment",
    "/dashboard",
    "/admin",
    "/settings",
    "/wishlist",
    "/inbox",
    "/messages",
    "/notifications",
    "/subscription",
)

# DOM 시그널 — 로그인 폼 키워드
_LOGIN_KEYWORDS = (
    "로그인",
    "log in",
    "login",
    "sign in",
    "signin",
    "비밀번호",
    "password",
    "아이디",
    "이메일",
)


def _path(url: str) -> str:
    try:
        return (urlparse(url).path or "").lower()
    except Exception:
        return ""


def _has_password_input(elements) -> bool:
    for el in elements or []:
        tag = getattr(el, "tag", None) or (isinstance(el, dict) and el.get("tag"))
        if (tag or "").lower() != "input":
            continue
        t = getattr(el, "type", None) or (isinstance(el, dict) and el.get("type"))
        if (t or "").lower() == "password":
            return True
        # type 미보고 시 name/id/aria_label 로 추정
        for attr in ("aria_label", "name", "id", "placeholder"):
            v = getattr(el, attr, None) or (isinstance(el, dict) and el.get(attr))
            if isinstance(v, str) and "password" in v.lower():
                return True
            if isinstance(v, str) and "비밀번호" in v:
                return True
    return False


def _login_keyword_density(elements) -> int:
    """로그인 관련 키워드를 가진 인터랙션 요소 수."""
    count = 0
    for el in elements or []:
        bag_parts = []
        for attr in ("text", "aria_label", "name", "id", "placeholder"):
            v = getattr(el, attr, None) or (isinstance(el, dict) and el.get(attr))
            if isinstance(v, str):
                bag_parts.append(v)
        bag = " ".join(bag_parts).lower()
        if any(k in bag for k in _LOGIN_KEYWORDS):
            count += 1
    return count


def detect(url: str | None, elements) -> dict[str, bool]:
    """URL + DOM 요소를 보고 로그인 메타 분류.

    is_login_page: URL 에 login path 가 있거나, password input 이 있고 폼이 단순한 경우.
    requires_auth: URL path 에 마이페이지/주문/장바구니 등 패턴.
    """
    path = _path(url or "")
    is_login_by_url = any(p in path for p in _LOGIN_PATH_HINTS)
    has_pw = _has_password_input(elements)
    is_short_form = bool(elements) and len(elements) <= 12
    keyword_hits = _login_keyword_density(elements)

    is_login_page = bool(
        is_login_by_url
        or (has_pw and is_short_form and keyword_hits >= 1)
    )

    requires_auth = bool(any(p in path for p in _AUTH_REQUIRED_PATTERNS))
    # 로그인 페이지 자체는 requires_auth=False (그게 진입점이라)
    if is_login_page:
        requires_auth = False

    return {"is_login_page": is_login_page, "requires_auth": requires_auth}
