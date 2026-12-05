'use strict';
const $ = id => document.getElementById(id);
let articles = [], shown = 0;
function element(tag, cls, text) {
    const e = document.createElement(tag);
    e.className = cls;
    e.textContent = text;
    return e;
}
function more() {
    for (const a of articles.slice(shown, shown + 30)) {
        let u;
        try {
            u = new URL(a.url);
            if (!['http:', 'https:'].includes(u.protocol) || u.username || u.password) continue;
        } catch { continue; }
        const item = document.createElement('article');
        item.append(element('div', 'domain', u.hostname));
        const link = element('a', 'link', a.title || u.pathname || u.hostname);
        link.href = u.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        item.append(link);
        const isIndex = a.date_status === 'INDEX_DISCOVERED';
        const stamp = isIndex ? a.seen_at : a.published_at;
        const date = stamp ? new Date(stamp) : null;
        const formatted = date && !Number.isNaN(date.getTime()) ? date.toLocaleString() : 'unavailable';
        item.append(element('div', isIndex ? 'meta index-meta' : 'meta',
            isIndex ? `GDELT index · Seen: ${formatted} · Publication date not verified` : `Published: ${formatted} · Publisher-confirmed`));
        item.append(element('div', 'url', u.href));
        $('list').append(item);
    }
    shown += 30;
    $('more').hidden = shown >= articles.length;
}
$('more').addEventListener('click', more);
$('search').addEventListener('submit', async e => {
    e.preventDefault();
    document.body.classList.add('searched');
    $('results').hidden = false;
    $('list').replaceChildren();
    $('details').hidden = true;
    $('more').hidden = true;
    $('submit').disabled = true;
    $('status').textContent = 'Searching selected sources…';
    try {
        const session = await fetch('/session').then(r => r.json());
        const r = await fetch('/search', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-Search-Token': session.token},
            body: JSON.stringify({url: $('url').value, hours: Number($('hours').value), mode: $('mode').value})
        });
        const d = await r.json();
        if (!r.ok) throw Error(d.error || 'Search failed');
        const index = d.index;
        const indexed = index?.articles || [];
        articles = [...d.articles, ...indexed];
        shown = 0;
        let status = `${d.articles.length} confirmed results · ${d.mode} · ${d.status}`;
        if (d.mode !== 'INDEX') status += ` · ${(d.metrics.duration_ms / 1000).toFixed(2)} s`;
        if (index) status += `\n${indexed.length} independently indexed links · ${index.status} · ${(index.metrics.duration_ms / 1000).toFixed(2)} s\nIndex times indicate observation, not publication.`;
        status += `\n${d.unknown} unknown-date direct candidates · Brain saved: ${d.saved ? 'yes' : 'no'}`;
        status += d.incomplete ? '\nIncomplete scan — some news may be missing.' : '\nNo recorded truncation; full publisher coverage is not guaranteed.';
        $('status').textContent = status;
        $('diagnostics').textContent = JSON.stringify({coverage: d.coverage, metrics: d.metrics, warnings: d.warnings, index: index ? {...index, articles: undefined} : undefined}, null, 2);
        $('details').hidden = false;
        more();
    } catch (err) {
        $('status').textContent = err.message;
    } finally { $('submit').disabled = false; }
});
