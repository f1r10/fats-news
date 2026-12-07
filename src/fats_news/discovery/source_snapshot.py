"""Bounded, validator-only snapshots of parsed structured sources.

Not article history, not a substitute for robots or a failed network response.
Only exact same-origin 200 -> 304 revalidation can reuse a representation.
"""
from dataclasses import asdict,dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from contextlib import closing
import json
import re
import sqlite3

import httpx

from fats_news.core.client import HTTPClient
from fats_news.core.models import Article,DateStatus,SourceKind
from fats_news.core.publication_context import publication_settings
from fats_news.parsers.registry import ParsedDocument

KINDS={SourceKind.RSS,SourceKind.ATOM,SourceKind.SITEMAP_INDEX}
MAX_PAYLOAD=2*1024*1024
MAX_ROWS=128
TTL_SECONDS=7*86400
SCHEMA="""CREATE TABLE IF NOT EXISTS snapshots(
scope TEXT NOT NULL,url TEXT NOT NULL,checked REAL NOT NULL,
etag TEXT,modified TEXT,payload TEXT NOT NULL,PRIMARY KEY(scope,url))"""


def snapshot_path(db):
    path=Path(db)
    return path.with_name(path.stem+".source-snapshots.sqlite3")


@lru_cache(maxsize=1)
def parser_fingerprint():
    # Invalidate on parser implementation changes, not just a hand-maintained
    # parser version number. Package modules are ordinary source files.
    from fats_news.parsers import registry
    from fats_news.core import publication_context
    from importlib.metadata import version,PackageNotFoundError
    paths=sorted(Path(registry.__file__).parent.glob("*.py"))+[Path(publication_context.__file__)]
    digest=sha256(b"source-snapshot-v1")
    for p in paths:
        digest.update(p.name.encode());digest.update(p.read_bytes())
    for name in ("lxml","python-dateutil","persiantools","tzdata"):
        try:
            digest.update(f"{name}:{version(name)}".encode())
        except PackageNotFoundError:
            digest.update(f"{name}:absent".encode())
    return digest.hexdigest()


def stamp(value):
    if value is None:
        return None
    result=datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Naive cached timestamp")
    return result


def decode(payload):
    data=json.loads(payload)
    kind=SourceKind(data["kind"])
    if kind not in KINDS:
        raise ValueError("Unsupported snapshot kind")
    rows=[]
    for row in data["articles"]:
        row["published_at"]=stamp(row["published_at"])
        row["date_status"]=DateStatus(row["date_status"])
        rows.append(Article(**row))
    return ParsedDocument(kind=kind,parser_id=data["parser_id"],
        parser_version=data["parser_version"],articles=rows,links=data["links"],
        lastmods={u:stamp(d) for u,d in data["lastmods"].items()},
        structure_signature=data["structure_signature"])


def validators(response):
    headers=response.headers
    control={v.split("=",1)[0].strip().lower() for v in headers.get("cache-control","").split(",")}
    vary={v.strip().lower() for v in headers.get("vary","").split(",") if v.strip()}
    if control & {"no-store","private"} or vary-{"accept-encoding"} or headers.get("set-cookie"):
        return None,None
    etag=headers.get("etag")
    if not etag or len(etag)>512 or not re.fullmatch(r'(?:W/)?"[\x21\x23-\x7e]*"',etag):
        etag=None
    modified=headers.get("last-modified")
    try:
        if not modified or len(modified)>128 or parsedate_to_datetime(modified).utcoffset() is None:
            modified=None
    except (ValueError,TypeError,OverflowError,AttributeError):
        modified=None
    return etag,modified


@dataclass
class Snapshot:
    etag: str|None
    modified: str|None
    document: ParsedDocument

    @property
    def headers(self):
        return {**({"If-None-Match":self.etag} if self.etag else {}),
                **({"If-Modified-Since":self.modified} if self.modified else {})}


class SourceSnapshotCache:
    def __init__(self,path):
        self.path=Path(path)
        self.hits=0
        self.errors=0

    def scope(self,policy,url):
        if not policy.robots_fingerprint or not policy.permits(url):
            return None
        try:
            key=[policy.root_url,policy.robots_fingerprint,policy.authorized_source_roots,
                 publication_settings(policy.root_url),parser_fingerprint(),HTTPClient.HEADERS,httpx.__version__]
            return sha256(json.dumps(key,sort_keys=True).encode()).hexdigest()
        except (OSError,ValueError):
            self.errors+=1
            return None

    def connect(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(self.path,timeout=1)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(SCHEMA)
            return db
        except Exception:
            db.close()
            raise

    def lookup(self,scope,url,now):
        try:
            if not self.path.is_file():
                return None
            with closing(self.connect()) as db:
                row=db.execute("SELECT etag,modified,payload FROM snapshots WHERE scope=? AND url=? AND checked BETWEEN ? AND ? AND length(payload)<=?",
                    (scope,url,now.timestamp()-TTL_SECONDS,now.timestamp(),MAX_PAYLOAD)).fetchone()
            if not row or not (row[0] or row[1]):
                return None
            return Snapshot(row[0],row[1],decode(row[2]))
        except (OSError,sqlite3.Error,ValueError,KeyError,TypeError,OverflowError):
            self.errors+=1
            return None

    def invalidate(self,scope,url,now):
        try:
            if self.path.is_file():
                with closing(self.connect()) as db,db:
                    db.execute("DELETE FROM snapshots WHERE scope=? AND url=? AND checked<=?",(scope,url,now.timestamp()))
        except (OSError,sqlite3.Error):
            self.errors+=1

    def compatible_304(self,saved,response):
        # A 304 with contradictory validators or cache policy is not proof.
        etag,modified=validators(response)
        control=response.headers.get("cache-control","").lower()
        if ("no-store" in control or "private" in control or response.headers.get("set-cookie")
                or {v.strip().lower() for v in response.headers.get("vary","").split(",") if v.strip()}-{"accept-encoding"}):
            return False
        if response.headers.get("etag") and etag!=saved.etag:
            return False
        if response.headers.get("last-modified") and modified!=saved.modified:
            return False
        return bool(saved.headers)

    def store(self,scope,url,now,response,document):
        if document.kind not in KINDS or response.status_code!=200 or response.url!=url:
            return
        etag,modified=validators(response)
        if not (etag or modified):
            return
        try:
            # Persist only the unmodified parse, before publication filtering,
            # date reconciliation, article crawling or pagination expansion.
            payload=json.dumps(asdict(document),ensure_ascii=False,default=lambda x:x.isoformat())
            if len(payload.encode())>MAX_PAYLOAD:
                return
            with closing(self.connect()) as db,db:
                db.execute("DELETE FROM snapshots WHERE checked<?",(now.timestamp()-TTL_SECONDS,))
                db.execute("""INSERT INTO snapshots VALUES(?,?,?,?,?,?)
                    ON CONFLICT(scope,url) DO UPDATE SET checked=excluded.checked,etag=excluded.etag,
                    modified=excluded.modified,payload=excluded.payload WHERE excluded.checked>=snapshots.checked""",
                    (scope,url,now.timestamp(),etag,modified,payload))
                db.execute("DELETE FROM snapshots WHERE rowid IN (SELECT rowid FROM snapshots ORDER BY checked DESC,rowid DESC LIMIT -1 OFFSET ?)",(MAX_ROWS,))
        except (OSError,sqlite3.Error,ValueError,TypeError):
            self.errors+=1
