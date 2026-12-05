# Changelog

## 0.9.0-beta.1 - 2026-12-05

### Added

- Persistent SQLite adaptive source intelligence.
- Parallel HTTP discovery with shared resource budgets.
- RSS, Atom, JSON Feed, JSON:API and WordPress support.
- Bounded sitemap and HTML discovery.
- Authorized external structured source federation.
- Temporal archive prioritization.
- Unified multi-source article candidate selection.
- Publication conflict corroboration.
- Rolling sitemap inventory discovery.
- Long-idle strategy revalidation.
- Detailed source traces and acceptance diagnostics.

### Security

- Direct DNS validation and SSRF defenses.
- Robots and origin-scope enforcement.
- Bounded redirects and pagination.
- Server failure circuit breaker.
- Rate-limit cooldown handling.
- Separate temporary Brain databases for acceptance tests.

### Validation

- 390 regression tests passed.
- 25 targeted acceptance tests passed.
- 1536/1536 known offline URLs matched.
- 14 publishers in the final live benchmark.
- 99.9715% weighted observed URL recall.
- 5.0635x median actual-FAST speedup.
- 766.91 ms median actual-FAST latency.

### Known limitations

- Strict live acceptance did not pass.
- Complete publisher coverage remains unverified.
- Three sites were eligible for strict measurement.
- Strict-eligible median speedup was 4.2272x.
- Publication timestamp conflicts remain possible.
- Access restrictions and resource limits can prevent full discovery.
- Unknown custom API schemas are not inferred.
