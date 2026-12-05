#!/usr/bin/env python3
import json, os, secrets, subprocess, threading, ipaddress
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
ENGINE = Path(os.environ.get('FAST_NEWS_ENGINE_DIR', str(ROOT.parent))).expanduser().resolve()
PORT = int(os.environ.get('FAST_NEWS_WEB_PORT', '8790'))
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.Lock()

def target_url(value):
    value = value.strip()
    if '://' not in value: value = 'https://' + value
    p = urlsplit(value)
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ('','/') or p.port not in (None, 80 if p.scheme == 'http' else 443):
        raise ValueError('Enter a public website origin, e.g. https://oxu.az')
    host = p.hostname.lower().rstrip('.')
    if '.' not in host or host.endswith(('.local','.localhost','.internal')):
        raise ValueError('Public domains only')
    try: ip = ipaddress.ip_address(host)
    except ValueError: pass
    else:
        if not ip.is_global: raise ValueError('Public addresses only')
    return value

SEARCH_MODES = {
    'auto': [],
    'direct': ['--direct-only'],
    'fallback': ['--index-fallback'],
    'index': ['--index-only'],
    'feeds': ['--feeds-only'],
}

def scan(url, hours, mode='auto'):
    env = os.environ.copy()
    env.setdefault('FAST_NEWS_BRAIN_DB', str(ENGINE / 'data/brain.sqlite3'))
    proc = subprocess.run([str(ENGINE / '.venv/bin/fast-news'), url, '--time', str(hours), '--json', *SEARCH_MODES[mode]], cwd=ENGINE, env=env, capture_output=True, text=True, timeout=170)
    if proc.returncode:
        print('Engine exit:', proc.returncode, proc.stderr[-2000:], flush=True)
        raise RuntimeError('Engine failed; check the engine installation and terminal logs.')
    data = json.loads(proc.stdout)
    report = data['report']; articles = report.get('articles', [])
    confirmed = [a for a in articles if a.get('date_status') == 'CONFIRMED' and urlsplit(a.get('url','')).scheme in ('http','https')]
    confirmed.sort(key=lambda a: a.get('published_at') or '', reverse=True)
    return {'articles': [{k:a.get(k) for k in ('title','url','published_at','discovery_method')} for a in confirmed], 'mode':report['mode'], 'status':report['status'], 'incomplete':report['incomplete'], 'coverage':report['coverage_status'], 'unknown':sum(a.get('date_status')=='UNKNOWN_DATE' for a in articles), 'metrics':report['metrics'], 'saved':data.get('brain_saved',False), 'browser':data.get('browser'), 'warnings':(report.get('errors',[])[:19] + (['Browser recovery: ' + str(data['browser'].get('status'))] if (data.get('browser') or {}).get('attempted') else [])), 'index':data.get('index')}

class Handler(BaseHTTPRequestHandler):
    def respond(self, status, body, content_type='application/json'):
        if isinstance(body, dict): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type',content_type); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"); self.end_headers(); self.wfile.write(body)
    def valid_host(self): return self.headers.get('Host') in (f'127.0.0.1:{PORT}',f'localhost:{PORT}')
    def do_GET(self):
        if not self.valid_host(): return self.respond(403,{'error':'Invalid host'})
        if self.path=='/health': return self.respond(200,{'ok':True,'engine':(ENGINE/'.venv/bin/fast-news').is_file()})
        if self.path=='/session': return self.respond(200,{'token':TOKEN})
        files={'/':('index.html','text/html; charset=utf-8'),'/app.js':('app.js','application/javascript; charset=utf-8'),'/style.css':('style.css','text/css; charset=utf-8')}
        if self.path not in files: return self.respond(404,{'error':'Not found'})
        name,kind=files[self.path]; self.respond(200,(ROOT/name).read_bytes(),kind)
    def do_POST(self):
        if self.path!='/search': return self.respond(404,{'error':'Not found'})
        if not self.valid_host() or self.headers.get('Origin') not in (f'http://127.0.0.1:{PORT}',f'http://localhost:{PORT}') or not secrets.compare_digest(self.headers.get('X-Search-Token',''),TOKEN): return self.respond(403,{'error':'Invalid session'})
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=4096: raise ValueError('Invalid request size')
            obj=json.loads(self.rfile.read(n)); url=target_url(obj['url']); hours=obj['hours']; mode=obj.get('mode','auto')
            if not isinstance(mode, str) or mode not in SEARCH_MODES: raise ValueError('Invalid search mode')
            if type(hours) is not int or not 1<=hours<=720: raise ValueError('Choose 1–720 hours')
        except (ValueError,TypeError,KeyError,AttributeError): return self.respond(400,{'error':'Enter a public website URL and 1–720 hours.'})
        if not LOCK.acquire(blocking=False): return self.respond(409,{'error':'A scan is already running.'})
        try: self.respond(200,scan(url,hours,mode))
        except subprocess.TimeoutExpired: self.respond(504,{'error':'Engine timed out.'})
        except Exception as exc:
            print('Scan error:',repr(exc),flush=True); self.respond(502,{'error':'Engine failed. See web.log.'})
        finally: LOCK.release()

if __name__=='__main__':
    print(f'Fast News Web: http://127.0.0.1:{PORT}',flush=True)
    ThreadingHTTPServer(('127.0.0.1',PORT),Handler).serve_forever()
