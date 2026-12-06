# Individual publisher recovery (experimental, V5)

V4 identified successful separate routes for Sky News (11 URLs / 4 HTTP requests from three feeds) and English Xinhua (122 URLs / 9 requests when using the supplied archive's UTC+8 setting). The generic crawler will not be used by this opt-in experiment.

Run `uv run python -m tools.individual_recovery --all --confirm-authorized --output data/individual-v5.json`. Or repeat `--site DOMAIN`. Existing output is not overwritten. Up to 24 article verification candidates per HTML publisher by default; no sitemap-index expansion, speculative probes or fabricated article IDs. Distinct advertised lists are sampled in round-robin order. Exact-origin robots checks and publisher crawl delays apply. Foreign hosts are not treated as publisher aliases. The Sky route uses seven publisher RSS feeds (the first three were live-tested in V4; four additional section feeds were listed in the supplied archive); the Xinhua route directly fetches its exact JSON collection.

The HTML profiles use observed paths rather than inferred URL templates. Masrawy uses /Today and /channel/news; Alanbat uses the news sitemap and front pages; Alwakaai uses its homepage rather than the out-of-scope RSS links; Almamlaka uses /ar/news and /ar; Al-Sharq uses its latest-news page; Gunaz uses its three language lists; Maspero uses the public news sections; Gazeta uses /news/ (only links on the original origin). Local clock patterns near a matching article heading are evaluated for the reviewed sites. Timestamp zone hypotheses do not become confirmed articles. At least three matching distinct aware same-article timestamps and zero contradictory observations are required to report corroboration; even then configuration is not activated automatically.

Sources inspected 2026-12-06:
- https://www.masrawy.com/Today (relative freshness labels, article paths); https://alanbatnews.net/article/487469 (explicit publication label).
- https://alwakaai.com/article/768199 (weekday, date, AM/PM); https://gunaz.tv/az/post/146854 (local date and time).
- https://almamlakatv.com/ar/news (creation label in article examples); https://al-sharq.com/category/latestNews/1; https://www.gazeta.ru/news/ (some links point outside origin; not followed).
- Local archive news-gatherer-source.zip, authoritative profiles and override facts, no copied crawler implementation.
- V4 diagnostic archive provided by operator.

The output includes confirmed URLs with explicit dates, separate timezone hypotheses, aggregate metrics and bounded source traces. Xinhua results under the archive's unverified timezone assumption are deliberately reported as conditional. No production config/Brain changes. Coverage is unverified. A zero result is not proof of no published news.
