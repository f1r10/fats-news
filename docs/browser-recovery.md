# Local browser recovery (optional)

The supplied News Gatherer archive has a separate browser fetcher, a browser
worker and a scheduler for browser discovery. Fast News uses a smaller,
independently implemented local CLI adapter. It does not import the other
project's code or dependencies.

## Install and run

Normal `fast-news` usage is unchanged. The new tool is opt-in and does not add
Playwright to the base dependencies or uv lockfile. On Linux, an installed
`chromium` or `chromium-browser` is used when available. Otherwise install the
Playwright Chromium build:

```sh
uv run --with 'playwright>=1.48' python -m playwright install chromium
```

Run as your ordinary desktop user, with the Chromium sandbox available. Do not
disable the sandbox. Headless rendering is the default, `--headed` shows the
isolated browser. A normal scan is attempted first. Only eligible empty results
can start rendering, after a fresh robots check and successful public HTTP 200
HTML response. No access restriction or rate limit is automatically bypassed.

```sh
uv run --with 'playwright>=1.48' python tools/browser_recovery.py \
  https://www.cbc.ca/ --hours 24 --confirm-authorized --open-on-failure
```

For debugging a permitted page without another full normal scan, add
`--render-only`. `--json` returns complete, separate normal and browser reports;
`--limit N` affects only the human-readable display. For an already-known
blocked site use manual review instead of another automated probe:

```sh
uv run python tools/browser_recovery.py https://apa.az/ --open-only
```

`--open-only` just requests a tab in the default desktop browser. It does not
read tabs, scrape, click consent dialogs, solve challenges, use login state, or
extract data from that browser. `--open-on-failure` requests the same manual
review if both ordinary and eligible rendering paths return no confirmed news.
The OS may decline the request (e.g. on a headless server).

## Rendering boundary

The isolated Playwright context uses a fresh ephemeral browser session; the
existing HTTP client checks robots, exact origin, public DNS and resource
budgets for allowed GET requests. Only same-origin scripts and XHR/fetch are
routed through that client. Other resource types, external origins, POST,
WebSockets and service workers are blocked. A local unreachable proxy is an
additional guard against accidental unrouted browser requests; it is not a
proxy rotation or a substitute for OS-level network isolation. Use this tool
locally, not as a multi-tenant web service. Some sites need cross-origin assets,
authentication, or a more complete browser environment and will not render.
Browser phase caps: 24 HTTP requests, 16 MiB response bytes, 30 seconds; each
response and rendered DOM is capped at 4 MiB. The ordinary scan retains its own
existing budget. The browser does not share the user's normal profile or
write Brain. Normal scan learning remains as before.

Structured response and rendered listing dates use the existing strict parsers.
Unverified link candidates are reported separately. Publisher coverage is always
unverified. No new pagination or persistent browser state is introduced.

## Verification

```sh
uv run python -m pytest -q tests/test_browser_recovery.py
uv run python -m pytest -q
```

Tests use HTTP mock transports and a fake renderer to verify the policy gates,
result classification and wrapper behavior. A real Chromium launch also needs
a compatible sandbox and local browser installation. Live publisher behavior
is not established by the tests. Do not use manual opening to claim an automated
scan succeeded. No change has been made to the web server or 1000-site batch tool.

## Automatic integration (standard CLI / web / batch)

Install Playwright in the normal project environment (not only a temporary
`uv run --with` environment), so the web server's `.venv/bin/fast-news` and
batch subprocesses see the same dependency:

```bash
uv add 'playwright>=1.48,<2'
uv run python -m playwright install chromium
```

Standard `uv run fast-news https://publisher.example/ --time 24` now runs
bounded headless recovery for eligible empty results, without opening a GUI.
The web UI's Automatic source selection and `tools/validate_publishers.py`
use that same CLI. Explicit `--direct-only`, `--no-browser`, `--cold`, `--audit`,
`--feeds-only`, `--index-only`, and `--index-fallback` retain their existing
non-browser semantics. `--open-on-failure` is an explicit CLI-only request to
open the user's default browser for manual review; no automatic extraction
from that browser. A missing Playwright installation is reported without
making the HTTP path fail.

The automatic browser uses only the remaining normal request, decoded-byte,
source-document, and elapsed-time budgets, capped at 24 requests, 16 MiB,
30 seconds. When captured structured data and rendered listings contain no
confirmed news, it verifies up to eight ranked same-origin article candidates
through the existing policy-checked HTTP client. Dates require explicit
publication evidence; all browser snapshots remain incomplete/unverified.
No automatic recovery after a robots denial, access challenge, authentication
or rate-limit response. The renderer does not use a personal browser profile,
stealth, cookies from the user, proxy rotation or CAPTCHA solving.

Successful browser-only routes may be remembered in the existing Brain SQLite
file using an additive `browser_strategies` table. Only origin, successful
window length and success count are persisted; no article URLs or documents.
A matching subsequent automatic scan may start with the remembered route;
normal discovery is retried after every five successful browser uses, when a
wider time window is requested, or when the browser route fails without a
terminal restriction. Explicit configured RSS/JSON snapshots retain priority.
`--no-learn` prevents route mutations. `fast-news --brain-stats` exposes
`browser_strategy_count` separately from the ordinary source-profile count.

Batch validation never opens a GUI. Its optional `--retry-empty` switch
rechecks only journal rows with zero confirmed URLs, leaving previously
successful and unattempted publishers alone. The operator must explicitly
confirm authorized access; the same restrictions still apply. `--no-browser`
disables batch headless recovery. For example:

```bash
uv run python tools/validate_publishers.py --confirm-authorized --learn \
  --workers 3 --hours 24 --retry-empty
```

Browser recovery does not guarantee publisher access or complete coverage.
The explicit independent index remains separately labelled and is not used
as publication-date evidence.
