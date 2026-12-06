"""Bounded publication metadata cache for incremental learned scans.

Only explicit verified publication metadata is stored, never article bodies.
A cached URL must be advertised by a currently fetched source and permitted
by current robots policy. Independent strategy evaluation never reads it.
"""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import sqlite3

from fats_news.core.models import Article
from fats_news.discovery.article_identity import article_identity
from fats_news.parsers.dates import parse_publication_date

TTL_SECONDS=6*3600
MAX_ROWS=5000
STRONG={"jsonld:datePublished","og:article:published_time","microdata:datePublished"}
SCHEMA="""CREATE TABLE IF NOT EXISTS metadata (
    origin TEXT NOT NULL, scope TEXT NOT NULL, url TEXT NOT NULL,
    checked REAL NOT NULL, expires REAL NOT NULL, published TEXT NOT NULL,
    title TEXT, document TEXT NOT NULL, field TEXT NOT NULL,
    PRIMARY KEY(origin,scope,url)
)"""


def metadata_path(learning_db):
    p=Path(learning_db).resolve()
    return p.with_name(p.name+".metadata.sqlite3")


class MetadataCache:
    def __init__(self,path,root,zone,calendar,now,*,read=True):
        self.path=Path(path)
        self.root=root
        self.scope=json.dumps([1,zone,calendar],ensure_ascii=False)
        self.now=now
        self.read=read
        self.pending={}
        self.hits=set()
        self.errors=0

    def record(self,requested,response,article,policy):
        """Accept actual successful article responses, never copied rows."""
        if (response.status_code!=200 or requested!=response.url
                or not policy.permits(requested) or not policy.permits(article.url)
                or article_identity(requested)!=article_identity(article.url)
                or article.metadata.get("publication_conflict")):
            return
        stamp=parse_publication_date(article.published_at)
        if stamp is None or stamp>self.now:
            return
        fields={e.get("field") for e in article.metadata.get("publication_evidence",())
                if isinstance(e,dict) and parse_publication_date(e.get("value"))==stamp}
        field=next(iter(sorted(fields & STRONG)),None)
        if field is None:
            return
        # Respect explicit origin cache restrictions, even though this is
        # metadata and not an HTTP response/body cache.
        control=response.headers.get("cache-control","").lower()
        directives={part.strip().split("=",1)[0] for part in control.split(",")}
        if directives & {"no-store","no-cache","private"} or response.headers.get("vary","").strip()=="*":
            return
        ttl=TTL_SECONDS
        match=re.search(r"(?:^|,)\s*max-age\s*=\s*\"?(\d+)",control)
        if match:
            ttl=min(ttl,int(match[1]))
        if ttl<=0:
            return
        checked=self.now.timestamp()
        self.pending[requested]=(self.root,self.scope,requested,checked,checked+ttl,
            stamp.isoformat(),(article.title or "")[:1000],response.url,field)

    def get_many(self,urls,policy):
        if not self.read or not self.path.is_file():
            return []
        permitted=sorted({u for u in urls if policy.permits(u)})[:MAX_ROWS]
        if not permitted:
            return []
        result=[]
        try:
            with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
                for start in range(0,len(permitted),200):
                    batch=permitted[start:start+200]
                    placeholders=",".join("?" for _ in batch)
                    query=("SELECT url,checked,expires,published,title,document,field FROM metadata "
                        "WHERE origin=? AND scope=? AND checked<=? AND expires>? AND url IN ("+placeholders+")")
                    for u,checked,expires,published,title,document,field in db.execute(query,(
                            self.root,self.scope,self.now.timestamp(),self.now.timestamp(),*batch)):
                        stamp=parse_publication_date(published)
                        if (stamp is None or stamp>self.now or field not in STRONG
                                or document!=u or not policy.permits(document)
                                or expires>checked+TTL_SECONDS or checked<self.now.timestamp()-TTL_SECONDS):
                            continue
                        result.append(Article(u,title,published_at=stamp,source=self.root,
                            discovery_method="cached_article_metadata",metadata={
                            "source_document":document,"publication_field":field,
                            "publication_evidence":[{"field":field,"value":stamp.isoformat(),"source_document":document}],
                            "metadata_cache":True,"metadata_verified_at":checked}))
                        self.hits.add(u)
        except (OSError,sqlite3.Error,ValueError):
            self.errors+=1
            return []
        return result

    def flush(self):
        if not self.pending:
            return
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            # Cache is separate from the strategy DB and can be removed safely.
            with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
                db.execute(SCHEMA)
                db.executemany("""INSERT INTO metadata VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(origin,scope,url) DO UPDATE SET
                    checked=excluded.checked,expires=excluded.expires,published=excluded.published,
                    title=excluded.title,document=excluded.document,field=excluded.field
                    WHERE excluded.checked>=metadata.checked""",self.pending.values())
                db.execute("DELETE FROM metadata WHERE expires<=?",(self.now.timestamp(),))
                db.execute("""DELETE FROM metadata WHERE origin=? AND rowid NOT IN
                    (SELECT rowid FROM metadata WHERE origin=? ORDER BY checked DESC,rowid DESC LIMIT ?)""",
                    (self.root,self.root,MAX_ROWS))
            self.pending.clear()
        except (OSError,sqlite3.Error):
            self.errors+=1
