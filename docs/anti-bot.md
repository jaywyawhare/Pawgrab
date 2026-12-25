# Anti-bot evasion

How Pawgrab fetches pages that try to block automated clients, and how to measure it.

## The stack

Pawgrab goes only as far down this list as a page requires:

1. **TLS fingerprint impersonation**: `curl_cffi` copies a real browser's TLS/HTTP2
   fingerprint (JA3/JA4). Each host gets a fixed identity, Safari by default (most bot
   filters assume Chrome).
2. **Coherent fingerprint profiles**: when a headless browser is needed, every
   signal (user agent, GPU/WebGL renderer, screen, hardware concurrency, device
   memory, timezone, locale, TLS target) is drawn from a single seed and locked
   to one OS identity, so cross-checks stay consistent.
3. **Stealth browser patches**: about 40 Chromium launch flags plus a per-context
   evasion script patch `navigator.webdriver`, plugins, WebGL vendor/renderer,
   canvas/audio noise, permissions, and more.
4. **Humanized interaction**: optional realistic mouse paths, click holds and
   per-character typing.
5. **Escalation ladder**: plain TLS fetch, then a different browser family after a
   challenge, then a headless browser, then an optional external CAPTCHA solver.
   Challenges of Cloudflare, reCAPTCHA, hCaptcha, Turnstile, AWS WAF, Akamai, Imperva,
   DataDome, PerimeterX and Sucuri are detected. The browser can also go through a
   rotating proxy when an address is blocked.

## Reproducible benchmark

`benchmarks/stealth.py` runs the fetch path of the API against public
detection endpoints and scores the result. The scoring is unit tested offline
(`tests/test_benchmark.py`); the live run needs network access.

```bash
pip install -e ".[dev]"
python -m benchmarks.stealth                                  # print a table
python -m benchmarks.stealth --json stealth.json              # + machine-readable
python -m benchmarks.stealth --markdown docs/anti-bot-results.md  # + this table
```

### Checks

| Check | What it proves | Scoring |
|-------|----------------|---------|
| `tls_echo` | The TLS/JA3 fingerprint echoed back is browser-like, not a library signature | pass/fail on fingerprint presence + non-library UA |
| `sannysoft` | Headless/webdriver property checks don't flag the browser | ratio of passed to failed result cells (pass ≥ 85%) |
| `incolumitas` | The behavioural scoring page is reachable without a hard block | reachability + challenge type (scores are client-side, not measured here) |

### Example output

The command writes a table like this one. Results depend on your network, your proxies and the
detection sites, which change over time.

```
| Check | Result | Score | Status | Browser | Challenge | Detail |
|-------|--------|------:|:------:|:-------:|:---------:|--------|
| tls_echo | ✅ pass | 100% | 200 | False | - | browser-like TLS fingerprint |
| sannysoft | ✅ pass | N% | 200 | True | - | N/M checks passed |
| incolumitas | ✅ pass | - | 200 | True | - | reached scoring page |
```

!!! note
    This harness calls third-party bot-test services and is not part of CI.
