# Fast News Web

A lightweight Google-style news search interface.

## Installation

From the repository root:

```bash
uv python install 3.13
uv sync --locked
```

## Start

```bash
./fast-news-web/start.sh start
```

Open http://127.0.0.1:8790 in your browser.

Enter a website URL, select the publication window and click Search News.

## Search source

- **Publisher (default):** normal adaptive direct discovery.
- **Approved feeds only:** read the exact endpoints configured for the entered origin in `data/publisher-feeds.json` (repository root). No article-page crawling.
- **Publisher + index fallback:** direct discovery first; query GDELT only when direct results are incomplete or empty.
- **Index only:** query GDELT without contacting the publisher or writing Brain.

Index links are visibly marked as independently observed, not confirmed publication
records. The selected interval for them refers to the index observation timestamp.
See [alternative sources](../docs/alternative-sources.md) for setup and limitations.

## Service management

| Command | Description |
| --- | --- |
| `./fast-news-web/start.sh` | Interactive menu |
| `./fast-news-web/start.sh start` | Start |
| `./fast-news-web/start.sh stop` | Stop |
| `./fast-news-web/start.sh restart` | Restart |
| `./fast-news-web/start.sh status` | Status |
| `./fast-news-web/start.sh logs` | Recent logs |

## Configuration

| Variable | Default |
| --- | --- |
| FAST_NEWS_WEB_PORT | 8790 |
| FAST_NEWS_ENGINE_DIR | Parent repository directory |
| FAST_NEWS_BRAIN_DB | Engine data/brain.sqlite3 |

The CLI and web interface share the same persistent SQLite Brain.

No additional Python packages, Node.js or Docker are required.
The service manager requires Linux, Bash, curl and uv.

The service listens on localhost and allows one active scan at a time.
Only scan authorized publishers and respect their access policies.
Do not expose the service directly to the public internet.

The Automatic mode also supports operator-configured JSON article collections in `data/publisher-json-sources.json`. See [Configured JSON sources](../docs/configured-json-sources.md).
