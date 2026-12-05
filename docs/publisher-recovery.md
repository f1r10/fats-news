# Targeted publisher recovery

The first 20-site batch produced zero confirmed URLs for six publishers. This tool is an independently implemented targeted recovery route using URL facts and field mappings from the supplied local News Gatherer archive and public publisher documents. It is not a bypass, a bulk crawler, or an assertion of live availability. No foreign source-code or full profile collection is included. The ordinary engine and existing Brain remain unchanged.

```bash
uv run python tools/recover_publishers.py
uv run python tools/recover_publishers.py --site english.news.cn --confirm-authorized --hours 24
```

The default English Xinhua probe does not assume a timezone for naive dates. The archive's `profiles/overrides/english.news.cn.json` specifies `datasource`, `publishUrl`, `publishTime`, `title`, and UTC+8. Once the operator verifies that the publisher's naive `publishTime` really is China local time, `--confirm-timezone` enables the explicitly configured `Asia/Shanghai` timezone. Explicit offsets remain authoritative; ambiguous/nonexistent DST times and date-only values remain unknown.

```bash
uv run python tools/recover_publishers.py --site english.news.cn --confirm-authorized --confirm-timezone --save
```

`--save` activates the selected local structured profile only if all selected sources executed, the combined report contains confirmed URLs, and no unknown dates remain. It does not update Brain, guarantee that a feed covers the entire publisher or ensure future availability. Existing mappings are merged; conflicting JSON descriptors are rejected rather than overwritten. Avoid running multiple profile writers simultaneously. The CLI/Web Automatic route then reads the same local configuration. `--direct-only` still selects the original engine.

| Publisher | Targeted strategy | Evidence and limitations |
| --- | --- | --- |
| english.news.cn | Explicit JSON mapping; optional verified timezone | News Gatherer `profiles/overrides/english.news.cn.json`; live JSON not verified here |
| apa.az | `/rss`; optional same-origin `sitemap_az.xml` catalog hint | Public robots document lists the AZ sitemap without `Sitemap:` prefix; RSS candidate inferred from site's link; archive English APA profile is different |
| azertag.az | `/rss`; AZ sitemap catalog hint | Archive base `profiles/azertag.az_en.json` includes AZ sitemap among index children; English override feeds are not the AZ edition; RSS candidate also listed in independent RSS directory |
| elpais.com | Spain + latest official RSS | https://elpais.com/info/rss/; previous feed-host robots HTTP 403, not a new working route |
| www.news.cn | Candidate HTTPS variants of legacy political/world feeds on xinhuanet.com | https://www.news.cn/linktous.htm lists HTTP legacy feeds; current HTTPS access, article timestamps and destination host unverified; separate external-origin permission needed, no host rewriting |
| reuters.com | Independent index or permission/licensed endpoint | https://www.reuters.com/robots.txt restricts generic automated access; archive sitemap documented but not requested by this tool |

English APA and English EL PAIS profiles are optional separate targets, never substitutes for the corresponding failed root domains. AZERTAC English `/en/rss` is not activated for the AZ root. The tool does not copy an English Xinhua JSON descriptor onto the Chinese origin.

For authorized sources, test exactly one publisher at a time:

```bash
uv run python tools/recover_publishers.py --site apa.az --confirm-authorized --save
uv run python tools/recover_publishers.py --site azertag.az --confirm-authorized --save
```

Catalog hints can be installed without network access (they do not authorize any future request):

```bash
uv run python tools/recover_publishers.py --site apa.az --hints
uv run python tools/recover_publishers.py --site azertag.az --hints
```

Only after access is available, a normal authorized COLD/direct scan can consume these hints. An ordinary sitemap's lastmod must not be used as publication evidence. If access remains denied, do not repeat or bypass the challenge.

For independent index discovery, where use of the index provider is permitted:

```bash
uv run python tools/recover_publishers.py --site reuters.com --index --confirm-authorized
```

This invokes the existing GDELT lookup without requesting Reuters articles, and does not upgrade observation timestamps to confirmed publication dates. Previous live GDELT timeout remains unresolved. `--index` can also be used for other targets. No live network claims are made here. Keep prior batch results as historical evidence; a recovery probe does not modify the validation journal.
