import pytest

from pawgrab.engine.antibot import (
    CHROME_TARGETS,
    EDGE_TARGETS,
    SAFARI_TARGETS,
    detect_challenge,
    fallback_impersonate,
    random_impersonate,
    random_referer,
    random_user_agent,
    stealth_headers,
    targets_for_platform,
)


def test_targets_for_platform_matches_identity():
    assert targets_for_platform("macos") == SAFARI_TARGETS
    assert targets_for_platform("windows") == CHROME_TARGETS

    assert targets_for_platform("nonsense") == SAFARI_TARGETS


def test_no_challenge_on_normal_page():
    result = detect_challenge(200, {}, "<html><body>Hello world</body></html>")
    assert result.detected is False
    assert result.challenge_type is None


@pytest.mark.parametrize(
    "status,headers,body,challenge_type",
    [
        pytest.param(
            403,
            {"server": "cloudflare"},
            """
    <html><head><title>Just a moment...</title></head>
    <body>
    <script>cpo.src = '/cdn-cgi/challenge-platform/h/b/orchestrate/jsch/v1?ray=abc'</script>
    </body></html>
    """,
            "cloudflare_js",
            id="cloudflare_js_challenge",
        ),
        pytest.param(
            403,
            {"server": "cloudflare"},
            """<script>cpo.src='/cdn-cgi/challenge-platform/x/orchestrate/managed/v1'</script>""",
            "cloudflare_managed",
            id="cloudflare_managed_captcha",
        ),
        pytest.param(403, {}, """<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>""", "cloudflare_turnstile", id="cloudflare_turnstile"),
        pytest.param(503, {"server": "cloudflare"}, "<html><title>Just a moment...</title></html>", "cloudflare_interstitial", id="cloudflare_interstitial"),
        pytest.param(200, {}, '<div class="g-recaptcha" data-sitekey="abc"></div>', "recaptcha", id="recaptcha"),
        pytest.param(200, {}, '<div class="h-captcha" data-sitekey="abc"></div>', "hcaptcha", id="hcaptcha"),
        pytest.param(403, {}, "<html><body><h1>bot detected</h1><p>You have been blocked.</p></body></html>", "generic_block", id="generic_block"),
        pytest.param(403, {}, '<script src="https://captcha.awswaf.com/x/abc.js"></script>', "aws_waf", id="aws_waf"),
        pytest.param(403, {}, '<script src="/_sec/cp_challenge/verify"></script>', "akamai", id="akamai_bot_manager"),
        pytest.param(403, {}, '<script>var visid_incap = "abc123";</script>', "imperva", id="imperva"),
        pytest.param(403, {}, '<script src="https://api.datadome.co/js/123.js"></script>', "datadome", id="datadome"),
        pytest.param(403, {}, '<div id="px-captcha" class="px-captcha"></div>', "perimeterx", id="perimeterx"),
        pytest.param(403, {"server": "sucuri/cloudproxy"}, "<p>Access denied by sucuri.net firewall</p>", "sucuri", id="sucuri"),
        pytest.param(200, {}, '<html><head><meta http-equiv="refresh" content="5;url=https://example.com/verify"></head></html>', "meta_refresh", id="meta_refresh"),
    ],
)
def test_challenge_is_detected(status, headers, body, challenge_type):
    result = detect_challenge(status, headers, body)
    assert result.detected is True
    assert result.challenge_type == challenge_type


def test_no_false_positive_on_403_without_markers():
    body = "<html><body><h1>Forbidden</h1><p>You don't have permission.</p></body></html>"
    result = detect_challenge(403, {}, body)
    assert result.detected is False


def test_cloudflare_requires_matching_server_header():
    body = """<script>cpo.src='/cdn-cgi/challenge-platform/x/orchestrate/jsch/v1'</script>"""
    result = detect_challenge(403, {"server": "nginx"}, body)
    assert result.challenge_type != "cloudflare_js"


def test_safari_targets_are_preferred():
    assert len(SAFARI_TARGETS) >= len(CHROME_TARGETS)
    assert len(SAFARI_TARGETS) >= len(EDGE_TARGETS)


def test_all_safari_targets_start_with_safari():
    for t in SAFARI_TARGETS:
        assert t.startswith("safari")


def test_random_impersonate_returns_valid_target():
    target = random_impersonate()
    assert target in SAFARI_TARGETS + CHROME_TARGETS + EDGE_TARGETS


def test_random_impersonate_heavily_favours_safari():
    targets = [random_impersonate() for _ in range(200)]
    safari_count = sum(1 for t in targets if t.startswith("safari"))

    assert safari_count > 80


def test_random_impersonate_varies():
    targets = {random_impersonate() for _ in range(50)}
    assert len(targets) > 1


@pytest.mark.parametrize("blocked,family", [("chrome124", "safari"), ("edge101", "safari"), ("safari184", "chrome"), ("safari184_ios", "chrome")])
def test_fallback_switches_browser_family(blocked, family):
    for _ in range(20):
        assert fallback_impersonate(blocked).startswith(family)


def test_random_user_agent_is_safari():
    ua = random_user_agent()
    assert "Safari/" in ua
    assert "Version/" in ua
    assert "Macintosh" in ua


def test_random_user_agent_varies():
    agents = {random_user_agent() for _ in range(20)}
    assert len(agents) > 1


def test_random_user_agent_no_chrome():
    for _ in range(20):
        ua = random_user_agent()
        assert "Chrome/" not in ua


def test_stealth_headers_safari_format():
    headers = stealth_headers()
    assert "User-Agent" in headers
    assert "Sec-Fetch-Dest" in headers
    assert headers["Sec-Fetch-Dest"] == "document"

    assert "Sec-Ch-Ua" not in headers


def test_stealth_headers_accept_matches_safari():
    headers = stealth_headers()

    assert "text/html" in headers["Accept"]
    assert "avif" not in headers["Accept"]


def test_no_false_positive_access_denied_200():
    body = "<html><body><h1>Access Denied</h1></body></html>"
    result = detect_challenge(200, {}, body)
    assert result.detected is False


def test_stealth_headers_has_sec_fetch_user():
    headers = stealth_headers()
    assert headers.get("Sec-Fetch-User") == "?1"


def test_random_referer_returns_valid_or_none():
    for _ in range(50):
        ref = random_referer()
        if ref is not None:
            assert ref.startswith("https://")


def test_random_referer_varies():
    refs = {random_referer() for _ in range(100)}
    assert len(refs) > 1


def test_stealth_headers_language():
    headers = stealth_headers()
    assert "en-US" in headers["Accept-Language"]


def test_stealth_headers_language_varies():
    assert len({stealth_headers()["Accept-Language"] for _ in range(50)}) > 1
