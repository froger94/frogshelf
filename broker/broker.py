#!/usr/bin/env python3
"""
Frogshelf request broker.

Sits between the Frogshelf app and LazyLibrarian so the LazyLibrarian API key never leaves the server:
- Users are Audiobookshelf accounts. Callers send their Audiobookshelf token; the broker asks
  Audiobookshelf who they are (GET /api/me) and whether they're an admin.
- Admin book requests go straight to LazyLibrarian. Other users' requests wait for admin approval.
- People without an account can ask for one. Once an admin approves, they choose a password and the
  broker creates the Audiobookshelf account with it. Passwords are never stored.
- New book and account requests are announced through ntfy, and pushed to admins' phones in the Frogshelf app
  (Firebase Cloud Messaging) with Approve/Deny buttons. The buttons carry a one-off key, so they work without signing in.
- When a requested book reaches the library, the person who asked for it gets a push.
- Admins can invite someone by name: the invite link opens a small page where they choose their password, which
  creates the account. Users can have a monthly allowance of book requests that go through without approval.

Standard library only, so it runs on a stock python image. Configuration comes from a JSON file
(BROKER_CONFIG, default /config/config.json); see config.example.json.
"""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = 1
log = logging.getLogger('broker')

# ---------------------------------------------------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------------------------------------------------

DEFAULTS = {
    'port': 8080,
    'db_path': '/data/broker.db',
    'abs_url': '',
    'abs_api_key': '',
    'll_url': '',
    'll_api_key': '',
    'ntfy_url': '',
    'ntfy_token': '',
    # Firebase service account JSON (Project settings > Service accounts), for push notifications in the app
    'fcm_service_account': '/config/firebase-service-account.json',
    'fcm_api_url': 'https://fcm.googleapis.com',
    # How often to look for requested books that reached the library
    'ready_check_seconds': 120,
    'signup_enabled': True,
    # Signup limits: per client address per day, and how many can wait for approval at once
    'signup_per_ip_per_day': 3,
    'signup_max_pending': 25,
    'signup_expiry_days': 14,
    'invite_expiry_days': 30,
    # Permissions for accounts created through signup (merged over Audiobookshelf's "user" defaults)
    'friend_permissions': {
        'download': True,
        'update': False,
        'delete': False,
        'upload': False,
        'createEreader': False,
        'accessAllLibraries': True,
        'accessAllTags': True,
        'accessExplicitContent': True
    }
}


def load_config():
    path = os.environ.get('BROKER_CONFIG', '/config/config.json')
    config = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path) as f:
            config.update(json.load(f))
    for key in ('abs_url', 'll_url', 'ntfy_url'):
        config[key] = (config.get(key) or '').rstrip('/')
    missing = [k for k in ('abs_url', 'abs_api_key', 'll_url', 'll_api_key') if not config.get(k)]
    if missing:
        raise SystemExit(f'Missing config values: {", ".join(missing)} (config file {path})')
    return config


CONFIG = {}

# ---------------------------------------------------------------------------------------------------------------------
# Small HTTP client
# ---------------------------------------------------------------------------------------------------------------------


class UpstreamError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def http_call(method, url, headers=None, body=None, timeout=15):
    """Returns (status, text). Never raises for HTTP error statuses, only for connection problems."""
    data = None
    headers = dict(headers or {})
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            headers.setdefault('Content-Type', 'application/json')
        else:
            data = body.encode() if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise UpstreamError(f'Unable to reach {urllib.parse.urlsplit(url).netloc}: {e}')


# ---------------------------------------------------------------------------------------------------------------------
# Audiobookshelf
# ---------------------------------------------------------------------------------------------------------------------

_auth_cache = {}
_auth_lock = threading.Lock()
AUTH_CACHE_SECONDS = 60


def abs_identify(token):
    """Who owns this Audiobookshelf token. Returns {id, username, isAdmin} or None if the token is rejected."""
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with _auth_lock:
        cached = _auth_cache.get(key)
        if cached and now - cached[0] < AUTH_CACHE_SECONDS:
            return cached[1]
    status, text = http_call('GET', f"{CONFIG['abs_url']}/api/me", {'Authorization': f'Bearer {token}'})
    if status in (401, 403):
        return None
    if status != 200:
        raise UpstreamError(f'Audiobookshelf returned HTTP {status}')
    me = json.loads(text)
    if not me.get('isActive', True):
        return None
    user = {'id': me['id'], 'username': me['username'], 'isAdmin': me.get('type') in ('root', 'admin')}
    with _auth_lock:
        _auth_cache[key] = (now, user)
        if len(_auth_cache) > 500:
            for k in [k for k, v in _auth_cache.items() if now - v[0] > AUTH_CACHE_SECONDS]:
                _auth_cache.pop(k, None)
    return user


def abs_admin(method, path, body=None):
    status, text = http_call(method, f"{CONFIG['abs_url']}{path}", {'Authorization': f"Bearer {CONFIG['abs_api_key']}"}, body)
    return status, text


def abs_username_taken(username):
    status, text = abs_admin('GET', '/api/users')
    if status != 200:
        raise UpstreamError(f'Audiobookshelf returned HTTP {status} listing users')
    users = json.loads(text).get('users', [])
    return any(u.get('username', '').lower() == username.lower() for u in users)


def abs_create_user(username, password):
    body = {
        'username': username,
        'password': password,
        'type': 'user',
        # Audiobookshelf creates accounts disabled unless isActive is sent
        'isActive': True,
        'permissions': CONFIG['friend_permissions']
    }
    status, text = abs_admin('POST', '/api/users', body)
    if status != 200:
        raise UpstreamError(text.strip() or f'Audiobookshelf returned HTTP {status}', 400 if status == 400 else 502)
    try:
        return (json.loads(text).get('user') or {}).get('id')
    except ValueError:
        return None


# ---------------------------------------------------------------------------------------------------------------------
# LazyLibrarian (same behaviour as the app's old direct client)
# ---------------------------------------------------------------------------------------------------------------------

AUDIO_STATUS_MAP = {
    'Open': 'library',
    'Have': 'library',
    'Wanted': 'requested',
    'Snatched': 'downloading',
    'Seeding': 'downloading',
    'Processed': 'downloading'
}


def ll_request(cmd, params=None, timeout=15):
    query = urllib.parse.urlencode({**(params or {}), 'cmd': cmd, 'apikey': CONFIG['ll_api_key']})
    status, text = http_call('GET', f"{CONFIG['ll_url']}/api?{query}", timeout=timeout)
    if status >= 400:
        raise UpstreamError(f'LazyLibrarian returned HTTP {status}')
    try:
        data = json.loads(text)
    except ValueError:
        # Action commands answer in plain text ("OK", "Invalid id: ...")
        data = text.strip()
        if not data or data.startswith('<'):
            raise UpstreamError('Unexpected response from LazyLibrarian')
    if isinstance(data, dict) and data.get('Success') is False:
        raise UpstreamError((data.get('Error') or {}).get('Message') or 'LazyLibrarian request failed')
    return data


def ll_command(cmd, params=None, timeout=15):
    data = ll_request(cmd, params, timeout)
    if data != 'OK':
        raise UpstreamError(data if isinstance(data, str) else f'LazyLibrarian {cmd} failed')


def ll_cover_url(book_img):
    if not book_img or 'nocover' in book_img:
        return None
    if re.match(r'^https?://', book_img):
        return book_img
    # Covers are served from LazyLibrarian; friends can't reach it, so the app proxies through /api/covers
    return f"/api/covers/{urllib.parse.quote(book_img.lstrip('/'), safe='/')}"


def ll_books():
    books = ll_request('getAllBooks')
    return books if isinstance(books, list) else []


def ll_raw_statuses(books=None):
    books = ll_books() if books is None else books
    return {b['BookID']: AUDIO_STATUS_MAP[b['AudioStatus']] for b in books if b.get('BookID') and b.get('AudioStatus') in AUDIO_STATUS_MAP}


def effective_status(status, book_id, active_ids):
    # LazyLibrarian can leave a book "Snatched" after its torrent vanished from the download client (e.g. the add
    # failed, or a cleanup removed it). Nothing will ever finish, so show it as wanted, where "Search again" applies.
    if status == 'downloading' and book_id not in active_ids:
        return 'requested'
    return status


def ll_statuses():
    raw = ll_raw_statuses()
    active = {d['BookID'] for d in ll_downloads()} if 'downloading' in raw.values() else set()
    return {book_id: effective_status(status, book_id, active) for book_id, status in raw.items()}


def ll_downloads():
    data = ll_request('getDownloadProgress')
    return [d for d in (data.get('Data') or []) if d.get('AuxInfo') == 'AudioBook' and d.get('BookID')] if isinstance(data, dict) else []


def ll_add_and_search(book_id):
    # addBook returns false both for failures and for books LazyLibrarian already has, so success is
    # checked indirectly: queueBook rejects ids that aren't in its database
    ll_request('addBook', {'id': book_id, 'wait': 1}, timeout=60)
    ll_command('queueBook', {'id': book_id, 'type': 'AudioBook'})
    ll_command('searchBook', {'id': book_id, 'type': 'AudioBook'})


def ll_try_another_release(book_id):
    """Marks the current release failed (web UI endpoint; the API has no equivalent) and searches again.
    Returns 'new', 'same' (the same torrent came back) or 'none'."""
    download = next((d for d in ll_downloads() if d['BookID'] == book_id), None)
    if not download or download.get('rowid') is None:
        raise UpstreamError('This download is no longer active in LazyLibrarian', 409)
    old_id = download.get('DownloadID')
    old_rowid = urllib.parse.quote(str(download['rowid']))
    status, _ = http_call('GET', f"{CONFIG['ll_url']}/markhistory?rowid={old_rowid}")
    if status >= 400:
        raise UpstreamError(f'LazyLibrarian returned HTTP {status}')
    if ll_statuses().get(book_id) != 'requested':
        raise UpstreamError("LazyLibrarian didn't mark the release as failed. If its user accounts are on, mark it failed on its History page instead.")
    result = ll_request('searchBook', {'id': book_id, 'type': 'AudioBook', 'wait': 1}, timeout=120)
    if isinstance(result, str) and result != 'OK':
        raise UpstreamError(result)
    new = ll_clear_stale_history(book_id)
    if not new:
        return 'none'
    return 'same' if old_id and new.get('DownloadID') == old_id else 'new'


def ll_clear_stale_history(book_id):
    """Drops Failed/Aborted history rows for the torrent the book is now downloading, and returns that download.
    A search can pick a torrent that failed before (another indexer's link to it), and with DEL_FAILED on,
    LazyLibrarian's cleanup of those old rows deletes the torrent from the client, killing the live download."""
    download = next((d for d in ll_downloads() if d['BookID'] == book_id), None)
    download_id = (download or {}).get('DownloadID')
    if not download_id:
        return download
    query = urllib.parse.urlencode({'iDisplayStart': 0, 'iDisplayLength': 100, 'sSearch': download_id})
    status, text = http_call('GET', f"{CONFIG['ll_url']}/get_history?{query}")
    try:
        rows = json.loads(text).get('aaData') or [] if status < 400 else []
    except ValueError:
        rows = []
    # Columns: 6 status, 8 download id, 10 rowid
    for row in rows:
        if len(row) > 10 and row[8] == download_id and row[6] in ('Failed', 'Aborted'):
            log.info('Dropping stale %s history row %s for %s', row[6], row[10], book_id)
            http_call('GET', f"{CONFIG['ll_url']}/deletehistory?rowid={urllib.parse.quote(str(row[10]))}")
    return download


def ll_search_and_clear(book_id):
    try:
        ll_request('searchBook', {'id': book_id, 'type': 'AudioBook', 'wait': 1}, timeout=180)
        ll_clear_stale_history(book_id)
    except UpstreamError as e:
        log.warning('Search for %s failed: %s', book_id, e)


# ---------------------------------------------------------------------------------------------------------------------
# ntfy
# ---------------------------------------------------------------------------------------------------------------------


def notify(title, message, tags='books'):
    if not CONFIG.get('ntfy_url'):
        return

    def send():
        headers = {'Title': title.encode('utf-8').decode('latin-1', 'replace'), 'Tags': tags, 'Priority': 'default'}
        if CONFIG.get('ntfy_token'):
            headers['Authorization'] = f"Bearer {CONFIG['ntfy_token']}"
        try:
            status, _ = http_call('POST', CONFIG['ntfy_url'], headers, message, timeout=10)
            if status >= 400:
                log.warning('ntfy returned HTTP %s', status)
        except UpstreamError as e:
            log.warning('ntfy failed: %s', e)

    threading.Thread(target=send, daemon=True).start()


# Push notifications (Firebase Cloud Messaging, HTTP v1)
# ---------------------------------------------------------------------------------------------------------------------
# Google's OAuth wants a JWT signed with the service account's RSA key. The standard library has no RSA, so the
# signature (RS256: PKCS#1 v1.5 over SHA-256) is computed here; it needs only the private key's n and d.

FCM_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')


def _der_read(data, pos):
    """One DER element at pos: (tag, value, next position)."""
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        count = length & 0x7f
        length = int.from_bytes(data[pos:pos + count], 'big')
        pos += count
    return tag, data[pos:pos + length], pos + length


def _der_sequence(data):
    items, pos = [], 0
    while pos < len(data):
        tag, value, pos = _der_read(data, pos)
        items.append((tag, value))
    return items


def rsa_private_key(pem):
    """(n, d) of a PEM private key, PKCS#8 (as Google issues them) or PKCS#1."""
    lines = [line for line in pem.strip().splitlines() if not line.startswith('-----')]
    der = base64.b64decode(''.join(lines))
    _, outer, _ = _der_read(der, 0)
    items = _der_sequence(outer)
    if len(items) >= 3 and items[1][0] == 0x30 and items[2][0] == 0x04:
        _, inner, _ = _der_read(items[2][1], 0)   # PKCS#8 wraps the PKCS#1 key in an OCTET STRING
        items = _der_sequence(inner)
    ints = [int.from_bytes(value, 'big') for tag, value in items if tag == 0x02]
    return ints[1], ints[3]


def rs256_sign(message, n, d):
    k = (n.bit_length() + 7) // 8
    digest = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    encoded = b'\x00\x01' + b'\xff' * (k - len(digest) - 3) + b'\x00' + digest
    return pow(int.from_bytes(encoded, 'big'), d, n).to_bytes(k, 'big')


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


_fcm = {'token': None, 'expires': 0, 'account': None}
_fcm_lock = threading.Lock()


def fcm_account():
    path = CONFIG.get('fcm_service_account')
    if not path or not os.path.exists(path):
        return None
    if _fcm['account'] is None:
        with open(path) as f:
            _fcm['account'] = json.load(f)
    return _fcm['account']


def fcm_access_token(account):
    with _fcm_lock:
        if _fcm['token'] and time.time() < _fcm['expires'] - 60:
            return _fcm['token']
        now = int(time.time())
        token_uri = account.get('token_uri') or 'https://oauth2.googleapis.com/token'
        header = _b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())
        claims = _b64url(json.dumps({'iss': account['client_email'], 'scope': FCM_SCOPE, 'aud': token_uri,
                                     'iat': now, 'exp': now + 3600}).encode())
        n, d = rsa_private_key(account['private_key'])
        jwt = f'{header}.{claims}.' + _b64url(rs256_sign(f'{header}.{claims}'.encode(), n, d))
        form = urllib.parse.urlencode({'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                                       'assertion': jwt})
        status, raw = http_call('POST', token_uri, {'Content-Type': 'application/x-www-form-urlencoded'}, form)
        if status != 200:
            raise UpstreamError(f'Google OAuth returned HTTP {status}')
        answer = json.loads(raw)
        _fcm.update(token=answer['access_token'], expires=time.time() + int(answer.get('expires_in', 3600)))
        return _fcm['token']


def fcm_message(token, title, body, data, channel):
    """Data-only, so the app's own messaging service builds the notification (buttons included)."""
    payload = {'title': title, 'body': body, 'channel': channel}
    payload.update({k: str(v) for k, v in data.items()})
    return {'message': {'token': token, 'android': {'priority': 'high'}, 'data': payload}}


def push(tokens, title, body, data, channel):
    """Sends to the given devices in the background. Devices Firebase no longer knows are forgotten."""
    account = fcm_account()
    if not account or not tokens:
        return

    def send():
        try:
            access = fcm_access_token(account)
        except (UpstreamError, KeyError, ValueError) as e:
            log.warning('Firebase sign-in failed: %s', e)
            return
        url = f"{CONFIG['fcm_api_url']}/v1/projects/{account['project_id']}/messages:send"
        gone = []
        for token in tokens:
            try:
                status, raw = http_call('POST', url, {'Authorization': f'Bearer {access}', 'Content-Type': 'application/json'},
                                        json.dumps(fcm_message(token, title, body, data, channel)), timeout=10)
            except UpstreamError as e:
                log.warning('Push failed: %s', e)
                continue
            if status in (404, 410) or (status == 400 and 'registration token' in str(raw)):
                gone.append(token)
            elif status >= 400:
                log.warning('Firebase returned HTTP %s', status)
        if gone:
            conn = sqlite3.connect(CONFIG['db_path'], timeout=10)
            conn.executemany('DELETE FROM push_devices WHERE token=?', [(t,) for t in gone])
            conn.commit()
            conn.close()

    threading.Thread(target=send, daemon=True).start()


def push_admins(title, body, data, channel):
    push([r['token'] for r in db().execute('SELECT token FROM push_devices WHERE is_admin=1')], title, body, data, channel)


def push_user(user_id, title, body, data, channel):
    push([r['token'] for r in db().execute('SELECT token FROM push_devices WHERE user_id=?', (user_id,))], title, body, data, channel)


# ---------------------------------------------------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  book_id TEXT NOT NULL,
  title TEXT NOT NULL,
  author TEXT NOT NULL DEFAULT '',
  cover_url TEXT,
  user_id TEXT NOT NULL,
  username TEXT NOT NULL,
  status TEXT NOT NULL,              -- pending | approved | denied | cancelled
  created_at REAL NOT NULL,
  decided_at REAL,
  decided_by TEXT,
  admin_hash TEXT,                   -- one-off key in the admins' push buttons; only its hash is kept
  ready_notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS requests_book ON requests(book_id);
CREATE INDEX IF NOT EXISTS requests_user ON requests(user_id);

CREATE TABLE IF NOT EXISTS signups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  token_hash TEXT NOT NULL,          -- the requester's secret; only its hash is kept
  admin_hash TEXT,                   -- one-off key in the admins' push buttons; only its hash is kept
  client_ip TEXT NOT NULL,
  status TEXT NOT NULL,              -- pending | approved | denied | completed | expired
  created_at REAL NOT NULL,
  decided_at REAL,
  decided_by TEXT
);

CREATE TABLE IF NOT EXISTS invites (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL,
  code_hash TEXT NOT NULL,           -- the secret in the invite link; only its hash is kept
  monthly_books INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- open | used | revoked
  created_at REAL NOT NULL,
  created_by TEXT NOT NULL,
  used_at REAL,
  user_id TEXT
);

-- Book requests a user may make each calendar month without approval
CREATE TABLE IF NOT EXISTS allowances (
  user_id TEXT PRIMARY KEY,
  username TEXT NOT NULL,
  monthly_books INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS push_devices (
  token TEXT PRIMARY KEY,            -- the device's FCM registration token
  user_id TEXT NOT NULL,             -- the Audiobookshelf user it was registered by
  is_admin INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL
);
"""

_db_local = threading.local()


def db():
    conn = getattr(_db_local, 'conn', None)
    if conn is None:
        conn = sqlite3.connect(CONFIG['db_path'], timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        _db_local.conn = conn
    return conn


def init_db():
    os.makedirs(os.path.dirname(CONFIG['db_path']) or '.', exist_ok=True)
    db().executescript(SCHEMA)
    # Columns added after the first release
    for table, column, ddl in (('requests', 'admin_hash', 'TEXT'), ('signups', 'admin_hash', 'TEXT'),
                               ('requests', 'ready_notified', 'INTEGER NOT NULL DEFAULT 0')):
        columns = [r[1] for r in db().execute(f'PRAGMA table_info({table})')]
        if column not in columns:
            db().execute(f'ALTER TABLE {table} ADD COLUMN {column} {ddl}')
            if column == 'ready_notified':
                # Books requested before push existed: don't announce them all at once
                db().execute('UPDATE requests SET ready_notified=1')
    db().commit()


def expire_signups():
    cutoff = time.time() - CONFIG['signup_expiry_days'] * 86400
    db().execute("UPDATE signups SET status='expired' WHERE status IN ('pending','approved') AND created_at < ?", (cutoff,))
    db().commit()


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------------------------------------------------
# HTTP handling
# ---------------------------------------------------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


ROUTES = []
# Through the Cloudflare Tunnel the broker shares Audiobookshelf's domain under this path
PATH_PREFIX = '/frogshelf'


def route(method, pattern):
    regex = re.compile('^' + re.sub(r'\{(\w+)\}', r'(?P<\1>[^/]+)', pattern) + '$')

    def wrap(fn):
        ROUTES.append((method, regex, fn))
        return fn
    return wrap


USERNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{3,32}$')


def request_row_json(row):
    return {
        'id': row['id'],
        'bookId': row['book_id'],
        'title': row['title'],
        'author': row['author'],
        'coverUrl': row['cover_url'],
        'username': row['username'],
        'status': row['status'],
        'createdAt': int(row['created_at'] * 1000)
    }


@route('GET', '/api/info')
def info(ctx):
    return {'app': 'frogshelf-broker', 'version': VERSION, 'signup': bool(CONFIG['signup_enabled'])}


@route('GET', '/api/me')
def me(ctx):
    return ctx.require_user()


@route('GET', '/api/books/status')
def book_statuses(ctx):
    """Audiobook status per Open Library work id, for the Discover sheet. Includes the caller's pending requests
    (every pending request for admins) so the app can show "Waiting for approval"."""
    user = ctx.require_user()
    statuses = {}
    query = "SELECT book_id FROM requests WHERE status='pending'" + ('' if user['isAdmin'] else ' AND user_id=?')
    for row in db().execute(query, () if user['isAdmin'] else (user['id'],)):
        statuses[row['book_id']] = 'pending'
    statuses.update(ll_statuses())
    return {'statuses': statuses}


ALLOWANCE_DECIDER = 'monthly allowance'


def month_start(now=None):
    t = time.localtime(now or time.time())
    return time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1))


def monthly_allowance(user_id):
    """(books allowed without approval this calendar month, how many of those are used)."""
    row = db().execute('SELECT monthly_books FROM allowances WHERE user_id=?', (user_id,)).fetchone()
    if not row or row['monthly_books'] <= 0:
        return 0, 0
    used = db().execute('SELECT COUNT(*) FROM requests WHERE user_id=? AND decided_by=? AND created_at >= ?',
                        (user_id, ALLOWANCE_DECIDER, month_start())).fetchone()[0]
    return row['monthly_books'], used


@route('POST', '/api/requests')
def create_request(ctx):
    user = ctx.require_user()
    body = ctx.json()
    book_id = str(body.get('bookId') or '').strip()
    title = str(body.get('title') or '').strip()[:300]
    if not re.match(r'^OL\d+W$', book_id) or not title:
        raise ApiError(400, 'bookId (an Open Library work id) and title are required')
    author = str(body.get('author') or '').strip()[:300]
    cover_url = str(body.get('coverUrl') or '').strip()[:500] or None

    existing = ll_statuses().get(book_id)
    if existing:
        return {'status': existing}

    now = time.time()
    if user['isAdmin']:
        ll_add_and_search(book_id)
        db().execute("""INSERT INTO requests (book_id,title,author,cover_url,user_id,username,status,created_at,decided_at,decided_by)
                        VALUES (?,?,?,?,?,?, 'approved', ?, ?, ?)""", (book_id, title, author, cover_url, user['id'], user['username'], now, now, user['username']))
        db().commit()
        return {'status': 'requested'}

    allowance, used = monthly_allowance(user['id'])
    if used < allowance:
        ll_add_and_search(book_id)
        db().execute("""INSERT INTO requests (book_id,title,author,cover_url,user_id,username,status,created_at,decided_at,decided_by)
                        VALUES (?,?,?,?,?,?, 'approved', ?, ?, ?)""",
                     (book_id, title, author, cover_url, user['id'], user['username'], now, now, ALLOWANCE_DECIDER))
        db().commit()
        notify(f'{user["username"]} requested a book ({used + 1} of {allowance} this month)',
               f'{title}' + (f' by {author}' if author else '') + ' - no approval needed, it is downloading.', 'books')
        return {'status': 'requested'}

    pending = db().execute("SELECT id FROM requests WHERE book_id=? AND user_id=? AND status='pending'", (book_id, user['id'])).fetchone()
    if not pending:
        admin_key = secrets.token_urlsafe(24)
        cur = db().execute("""INSERT INTO requests (book_id,title,author,cover_url,user_id,username,status,created_at,admin_hash)
                              VALUES (?,?,?,?,?,?, 'pending', ?, ?)""",
                           (book_id, title, author, cover_url, user['id'], user['username'], now, hash_token(admin_key)))
        db().commit()
        what = f'{title}' + (f' by {author}' if author else '')
        notify(f'Book request from {user["username"]}', what, 'books')
        push_admins(f'Book request from {user["username"]}', what,
                    {'kind': 'request', 'id': cur.lastrowid, 'key': admin_key}, 'requests')
    return {'status': 'pending'}


@route('GET', '/api/requests')
def list_requests(ctx):
    user = ctx.require_user()
    expire_signups()
    books_raw = ll_books()
    raw = ll_raw_statuses(books_raw)
    downloads = ll_downloads() if 'downloading' in raw.values() else []
    active = {d['BookID'] for d in downloads}
    progress = {d['BookID']: max(0, min(100, int(float(d.get('progress') or 0)))) for d in downloads}
    statuses = {book_id: effective_status(status, book_id, active) for book_id, status in raw.items()}

    if not user['isAdmin']:
        rows = db().execute('SELECT * FROM requests WHERE user_id=? ORDER BY created_at DESC LIMIT 200', (user['id'],)).fetchall()
        items = []
        for row in rows:
            item = request_row_json(row)
            if row['status'] == 'approved':
                item['state'] = statuses.get(row['book_id'], 'requested')
            else:
                item['state'] = row['status']
            if item['state'] == 'downloading':
                item['progress'] = progress.get(row['book_id'], 0)
            items.append(item)
        return {'isAdmin': False, 'requests': items}

    pending = [request_row_json(r) for r in db().execute("SELECT * FROM requests WHERE status='pending' ORDER BY created_at")]
    signups = [{
        'id': r['id'], 'username': r['username'], 'displayName': r['display_name'], 'note': r['note'],
        'createdAt': int(r['created_at'] * 1000)
    } for r in db().execute("SELECT * FROM signups WHERE status='pending' ORDER BY created_at")]

    requested_by = {}
    for r in db().execute("SELECT book_id, username FROM requests WHERE status='approved' ORDER BY created_at"):
        requested_by[r['book_id']] = r['username']
    books = []
    for b in books_raw:
        status = statuses.get(b.get('BookID'))
        if not status:
            continue
        books.append({
            'id': b['BookID'],
            'title': b.get('BookName') or '',
            'author': b.get('AuthorName') or '',
            'coverUrl': ll_cover_url(b.get('BookImg')),
            'status': status,
            'libraryDate': b.get('AudioLibrary') or None,
            'progress': progress.get(b['BookID']),
            'requestedBy': requested_by.get(b['BookID'])
        })
    return {'isAdmin': True, 'pending': pending, 'signups': signups, 'books': books}


def get_request_row(request_id):
    row = db().execute('SELECT * FROM requests WHERE id=?', (request_id,)).fetchone()
    if not row:
        raise ApiError(404, 'Request not found')
    return row


def admin_or_key(ctx, row):
    """Name of who decides: an Audiobookshelf admin, or the one-off key from an admin's push notification."""
    key = ctx.query.get('key', [''])[0]
    if key and row['admin_hash'] and secrets.compare_digest(row['admin_hash'], hash_token(key)):
        return 'notification'
    return ctx.require_admin()['username']


@route('POST', '/api/requests/{id}/approve')
def approve_request(ctx, id):
    row = get_request_row(id)
    admin = {'username': admin_or_key(ctx, row)}
    if row['status'] != 'pending':
        raise ApiError(409, f"Request is already {row['status']}")
    ll_add_and_search(row['book_id'])
    now = time.time()
    # Approving one approves every pending request for the same book
    db().execute("UPDATE requests SET status='approved', decided_at=?, decided_by=? WHERE book_id=? AND status='pending'", (now, admin['username'], row['book_id']))
    db().commit()
    return {'status': 'approved'}


@route('POST', '/api/requests/{id}/deny')
def deny_request(ctx, id):
    row = get_request_row(id)
    admin = {'username': admin_or_key(ctx, row)}
    if row['status'] != 'pending':
        raise ApiError(409, f"Request is already {row['status']}")
    db().execute("UPDATE requests SET status='denied', decided_at=?, decided_by=? WHERE id=?", (time.time(), admin['username'], row['id']))
    db().commit()
    return {'status': 'denied'}


@route('POST', '/api/requests/{id}/cancel')
def cancel_request(ctx, id):
    user = ctx.require_user()
    row = get_request_row(id)
    if row['user_id'] != user['id'] and not user['isAdmin']:
        raise ApiError(403, 'Not your request')
    if row['status'] != 'pending':
        raise ApiError(409, f"Request is already {row['status']}")
    db().execute("UPDATE requests SET status='cancelled', decided_at=? WHERE id=?", (time.time(), row['id']))
    db().commit()
    return {'status': 'cancelled'}


def valid_book_id(book_id):
    if not re.match(r'^OL\d+W$', book_id):
        raise ApiError(400, 'Invalid book id')
    return book_id


@route('POST', '/api/books/{book_id}/search')
def search_again(ctx, book_id):
    ctx.require_admin()
    book_id = valid_book_id(book_id)
    # Back to Wanted first: books stuck as Snatched with no download wouldn't be picked up otherwise
    ll_command('queueBook', {'id': book_id, 'type': 'AudioBook'})
    # The search can take a minute; the app picks up the result on its next refresh
    threading.Thread(target=ll_search_and_clear, args=(book_id,), daemon=True).start()
    return {'ok': True}


@route('POST', '/api/books/{book_id}/try-another-release')
def try_another_release(ctx, book_id):
    ctx.require_admin()
    return {'outcome': ll_try_another_release(valid_book_id(book_id))}


@route('POST', '/api/books/{book_id}/cancel')
def cancel_book(ctx, book_id):
    ctx.require_admin()
    ll_command('unqueueBook', {'id': valid_book_id(book_id), 'type': 'AudioBook'})
    return {'ok': True}


@route('POST', '/api/signup')
def signup(ctx):
    if not CONFIG['signup_enabled']:
        raise ApiError(403, 'Account requests are turned off')
    expire_signups()
    body = ctx.json()
    username = str(body.get('username') or '').strip()
    display_name = str(body.get('displayName') or '').strip()[:60]
    note = str(body.get('note') or '').strip()[:300]
    if not USERNAME_RE.match(username):
        raise ApiError(400, 'Usernames are 3-32 letters, numbers, dots, dashes or underscores')

    day_ago = time.time() - 86400
    recent = db().execute('SELECT COUNT(*) FROM signups WHERE client_ip=? AND created_at > ?', (ctx.client_ip, day_ago)).fetchone()[0]
    if recent >= CONFIG['signup_per_ip_per_day']:
        raise ApiError(429, 'Too many account requests from this device today, try again tomorrow')
    waiting = db().execute("SELECT COUNT(*) FROM signups WHERE status='pending'").fetchone()[0]
    if waiting >= CONFIG['signup_max_pending']:
        raise ApiError(429, 'Too many account requests are waiting for approval right now')
    taken = db().execute("SELECT 1 FROM signups WHERE lower(username)=lower(?) AND status IN ('pending','approved')", (username,)).fetchone() \
        or db().execute("SELECT 1 FROM invites WHERE lower(username)=lower(?) AND status='open'", (username,)).fetchone()
    if taken or abs_username_taken(username):
        raise ApiError(409, 'That username is already taken')

    token = secrets.token_urlsafe(24)
    admin_key = secrets.token_urlsafe(24)
    cur = db().execute("""INSERT INTO signups (username, display_name, note, token_hash, admin_hash, client_ip, status, created_at)
                          VALUES (?,?,?,?,?,?, 'pending', ?)""",
                       (username, display_name, note, hash_token(token), hash_token(admin_key), ctx.client_ip, time.time()))
    db().commit()
    about = (display_name + (f' - {note}' if note else '')) or 'No note'
    notify(f'Account request: {username}', about, 'bust_in_silhouette')
    push_admins(f'Account request: {username}', about, {'kind': 'signup', 'id': cur.lastrowid, 'key': admin_key}, 'signups')
    return {'id': cur.lastrowid, 'token': token, 'status': 'pending'}


def get_signup_for_requester(signup_id, token):
    row = db().execute('SELECT * FROM signups WHERE id=?', (signup_id,)).fetchone()
    if not row or not token or not secrets.compare_digest(row['token_hash'], hash_token(token)):
        raise ApiError(404, 'Account request not found')
    return row


@route('GET', '/api/signup/{id}')
def signup_status(ctx, id):
    expire_signups()
    row = get_signup_for_requester(id, ctx.query.get('token', [''])[0])
    return {'status': row['status'], 'username': row['username']}


@route('POST', '/api/signup/{id}/complete')
def signup_complete(ctx, id):
    body = ctx.json()
    row = get_signup_for_requester(id, str(body.get('token') or ''))
    if row['status'] != 'approved':
        raise ApiError(409, f"Account request is {row['status']}")
    password = str(body.get('password') or '')
    if len(password) < 8:
        raise ApiError(400, 'Passwords need at least 8 characters')
    # The password goes straight to Audiobookshelf and is never stored here
    abs_create_user(row['username'], password)
    db().execute("UPDATE signups SET status='completed' WHERE id=?", (row['id'],))
    db().commit()
    notify(f'New account ready: {row["username"]}', f'{row["username"]} set their password and can sign in now.', 'white_check_mark')
    return {'status': 'completed', 'username': row['username']}


def decide_signup(ctx, signup_id, status):
    row = db().execute('SELECT * FROM signups WHERE id=?', (signup_id,)).fetchone()
    if not row:
        raise ApiError(404, 'Account request not found')
    admin = {'username': admin_or_key(ctx, row)}
    if row['status'] != 'pending':
        raise ApiError(409, f"Account request is already {row['status']}")
    db().execute('UPDATE signups SET status=?, decided_at=?, decided_by=? WHERE id=?', (status, time.time(), admin['username'], row['id']))
    db().commit()
    return {'status': status}


@route('POST', '/api/signups/{id}/approve')
def approve_signup(ctx, id):
    return decide_signup(ctx, id, 'approved')


@route('POST', '/api/signups/{id}/deny')
def deny_signup(ctx, id):
    return decide_signup(ctx, id, 'denied')


# -- invites: an admin names the account, the invited person picks the password --

def invite_by_code(code):
    if not code or len(code) > 100:
        raise ApiError(404, 'Invite not found')
    row = db().execute('SELECT * FROM invites WHERE code_hash=?', (hash_token(code),)).fetchone()
    if not row:
        raise ApiError(404, 'Invite not found')
    if row['status'] == 'open' and row['created_at'] < time.time() - CONFIG['invite_expiry_days'] * 86400:
        raise ApiError(410, 'This invite has expired, ask for a new one')
    if row['status'] != 'open':
        raise ApiError(410, 'This invite was already used')
    return row


@route('POST', '/api/invites')
def create_invite(ctx):
    admin = ctx.require_admin()
    body = ctx.json()
    username = str(body.get('username') or '').strip()
    if not USERNAME_RE.match(username):
        raise ApiError(400, 'Usernames are 3-32 letters, numbers, dots, dashes or underscores')
    monthly = body.get('monthlyBooks', 0)
    if not isinstance(monthly, int) or not 0 <= monthly <= 100:
        raise ApiError(400, 'monthlyBooks must be a whole number from 0 to 100')
    taken = db().execute("SELECT 1 FROM signups WHERE lower(username)=lower(?) AND status IN ('pending','approved')", (username,)).fetchone()
    if taken or abs_username_taken(username):
        raise ApiError(409, 'That username is already taken')
    # A new invite for the same name replaces the old link
    db().execute("UPDATE invites SET status='revoked' WHERE lower(username)=lower(?) AND status='open'", (username,))
    code = secrets.token_urlsafe(18)
    db().execute("""INSERT INTO invites (username, code_hash, monthly_books, status, created_at, created_by)
                    VALUES (?,?,?, 'open', ?, ?)""", (username, hash_token(code), monthly, time.time(), admin['username']))
    db().commit()
    return {'username': username, 'code': code, 'path': f'{PATH_PREFIX}/invite/{code}', 'monthlyBooks': monthly}


@route('GET', '/api/invites/{code}')
def invite_info(ctx, code):
    row = invite_by_code(code)
    return {'username': row['username']}


@route('POST', '/api/invites/{code}/complete')
def complete_invite(ctx, code):
    row = invite_by_code(code)
    password = str(ctx.json().get('password') or '')
    if len(password) < 8:
        raise ApiError(400, 'Passwords need at least 8 characters')
    # Claim it first so two submissions can't both create the account
    cur = db().execute("UPDATE invites SET status='used', used_at=? WHERE id=? AND status='open'", (time.time(), row['id']))
    db().commit()
    if cur.rowcount != 1:
        raise ApiError(410, 'This invite was already used')
    try:
        user_id = abs_create_user(row['username'], password)
    except Exception:
        db().execute("UPDATE invites SET status='open', used_at=NULL WHERE id=?", (row['id'],))
        db().commit()
        raise
    db().execute('UPDATE invites SET user_id=? WHERE id=?', (user_id, row['id']))
    if user_id and row['monthly_books'] > 0:
        db().execute('INSERT OR REPLACE INTO allowances (user_id, username, monthly_books) VALUES (?,?,?)',
                     (user_id, row['username'], row['monthly_books']))
    db().commit()
    notify(f'New account ready: {row["username"]}', f'{row["username"]} used their invite and can sign in now.', 'white_check_mark')
    return {'status': 'completed', 'username': row['username']}


@route('POST', '/api/allowances')
def set_allowance(ctx):
    """Admins: change someone's monthly allowance by username (0 removes it)."""
    ctx.require_admin()
    body = ctx.json()
    username = str(body.get('username') or '').strip()
    monthly = body.get('monthlyBooks')
    if not isinstance(monthly, int) or not 0 <= monthly <= 100:
        raise ApiError(400, 'monthlyBooks must be a whole number from 0 to 100')
    status, text = abs_admin('GET', '/api/users')
    if status != 200:
        raise UpstreamError(f'Audiobookshelf returned HTTP {status} listing users')
    user = next((u for u in json.loads(text).get('users', []) if u.get('username', '').lower() == username.lower()), None)
    if not user:
        raise ApiError(404, 'No such user')
    if monthly == 0:
        db().execute('DELETE FROM allowances WHERE user_id=?', (user['id'],))
    else:
        db().execute('INSERT OR REPLACE INTO allowances (user_id, username, monthly_books) VALUES (?,?,?)',
                     (user['id'], user['username'], monthly))
    db().commit()
    return {'username': user['username'], 'monthlyBooks': monthly}


INVITE_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Frogshelf invite</title>
<style>
  body { margin: 0; font-family: system-ui, sans-serif; background: #111827; color: #f3f4f6; display: flex; min-height: 100vh;
         align-items: center; justify-content: center; }
  main { width: min(360px, 90vw); }
  h1 { font-size: 1.4rem; margin: 0 0 .25rem; } p { color: #9ca3af; line-height: 1.4; }
  label { display: block; margin: 1rem 0 .3rem; font-size: .9rem; }
  input { width: 100%; box-sizing: border-box; padding: .7rem; border-radius: .5rem; border: 1px solid #374151;
          background: #1f2937; color: inherit; font-size: 1rem; }
  button { margin-top: 1.25rem; width: 100%; padding: .8rem; border: 0; border-radius: .5rem; background: #16a34a;
           color: white; font-size: 1rem; font-weight: 600; }
  button:disabled { opacity: .5; } .error { color: #f87171; } .ok { color: #4ade80; }
</style></head><body><main>
<h1>Welcome to Frogshelf</h1>
<p id="intro">Checking your invite...</p>
<form id="form" hidden>
  <label>Username</label><input id="user" disabled>
  <label for="pw">Choose a password</label><input id="pw" type="password" minlength="8" autocomplete="new-password" required>
  <label for="pw2">Type it again</label><input id="pw2" type="password" minlength="8" autocomplete="new-password" required>
  <button id="go">Create my account</button>
</form>
<p id="msg"></p>
</main><script>
const code = location.pathname.split('/').pop()
const api = location.pathname.replace(/\\/invite\\/[^/]+$/, '') + '/api/invites/' + encodeURIComponent(code)
const $ = (id) => document.getElementById(id)
fetch(api).then(async (r) => {
  const d = await r.json()
  if (!r.ok) { $('intro').textContent = d.error || 'This invite does not work.'; $('intro').className = 'error'; return }
  $('intro').textContent = 'Pick a password for your account. You will use it to sign in to the Frogshelf app.'
  $('user').value = d.username
  $('form').hidden = false
})
$('form').addEventListener('submit', async (e) => {
  e.preventDefault()
  if ($('pw').value !== $('pw2').value) { $('msg').textContent = 'The two passwords are different.'; $('msg').className = 'error'; return }
  $('go').disabled = true
  const r = await fetch(api + '/complete', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password: $('pw').value }) })
  const d = await r.json()
  if (r.ok) {
    $('form').hidden = true
    $('intro').textContent = ''
    $('msg').className = 'ok'
    $('msg').textContent = 'All set! Open the Frogshelf app, connect to ' + location.host + ' and sign in as ' + d.username + ' with the password you just chose.'
  } else { $('msg').textContent = d.error || 'Something went wrong.'; $('msg').className = 'error'; $('go').disabled = false }
})
</script></body></html>
"""


PUSH_TOKEN_RE = re.compile(r'^[A-Za-z0-9_:.-]{20,4096}$')


@route('POST', '/api/push/devices')
def register_push_device(ctx):
    """A signed-in device asks for pushes: "your book is ready", and for admins, account and book requests."""
    user = ctx.require_user()
    token = str(ctx.json().get('token') or '')
    if not PUSH_TOKEN_RE.match(token):
        raise ApiError(400, 'Invalid push token')
    db().execute('INSERT OR REPLACE INTO push_devices (token, user_id, is_admin, updated_at) VALUES (?,?,?,?)',
                 (token, user['id'], 1 if user['isAdmin'] else 0, time.time()))
    db().commit()
    return {'registered': True, 'push': bool(fcm_account())}


@route('POST', '/api/push/devices/remove')
def remove_push_device(ctx):
    """No sign-in needed: a device that signs out forgets itself (knowing the token is enough)."""
    token = str(ctx.json().get('token') or '')
    db().execute('DELETE FROM push_devices WHERE token=?', (token,))
    db().commit()
    return {'registered': False}


def check_ready_books():
    """Requested books that reached the library: tell whoever asked for them, once."""
    rows = db().execute("SELECT * FROM requests WHERE status='approved' AND ready_notified=0").fetchall()
    if not rows:
        return
    statuses = ll_raw_statuses()
    for row in rows:
        if statuses.get(row['book_id']) != 'library':
            continue
        db().execute('UPDATE requests SET ready_notified=1 WHERE id=?', (row['id'],))
        db().commit()
        push_user(row['user_id'], 'Your book is ready', f"{row['title']}" + (f" by {row['author']}" if row['author'] else ''),
                  {'kind': 'ready', 'id': row['id']}, 'books')


def ready_watcher():
    while True:
        time.sleep(CONFIG['ready_check_seconds'])
        try:
            check_ready_books()
        except Exception as e:
            log.warning('Ready check failed: %s', e)


COVER_PATH_RE = re.compile(r'^cache/[\w./-]+\.(jpg|jpeg|png|webp)$', re.I)


class Handler(BaseHTTPRequestHandler):
    server_version = 'frogshelf-broker'
    protocol_version = 'HTTP/1.1'

    # -- request context helpers --
    @property
    def client_ip(self):
        return self.client_address[0]

    def json(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length > 64 * 1024:
            raise ApiError(413, 'Request too large')
        raw = self.rfile.read(length) if length else b''
        try:
            data = json.loads(raw or b'{}')
        except ValueError:
            raise ApiError(400, 'Invalid JSON')
        if not isinstance(data, dict):
            raise ApiError(400, 'Expected a JSON object')
        return data

    def require_user(self):
        auth = self.headers.get('Authorization', '')
        if not auth.startswith('Bearer ') or len(auth) < 15:
            raise ApiError(401, 'Sign in to Audiobookshelf first')
        user = abs_identify(auth[7:].strip())
        if not user:
            raise ApiError(401, 'Audiobookshelf session expired')
        return user

    def require_admin(self):
        user = self.require_user()
        if not user['isAdmin']:
            raise ApiError(403, 'Only admins can do that')
        return user

    # -- plumbing --
    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_cors()
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        self.wfile.write(body)

    def send_cors(self):
        # Requests carry a bearer token, never cookies, so allowing any origin is safe (used by the dev server)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def serve_cover(self, path):
        # No sign-in check: the app loads these in <img> tags, which can't send a token. Only image files from
        # LazyLibrarian's cover cache are served; LazyLibrarian itself stays unreachable for friends.
        cover = path[len('/api/covers/'):]
        if not COVER_PATH_RE.match(cover) or '..' in cover:
            raise ApiError(404, 'Not found')
        req = urllib.request.Request(f"{CONFIG['ll_url']}/{cover}")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read(5 * 1024 * 1024)
                content_type = resp.headers.get('Content-Type', 'image/jpeg')
        except (urllib.error.URLError, OSError):
            raise ApiError(404, 'Not found')
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'private, max-age=86400')
        self.send_cors()
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        self.query = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        if path == PATH_PREFIX or path.startswith(PATH_PREFIX + '/'):
            path = path[len(PATH_PREFIX):] or '/'
        try:
            if method == 'GET' and path.startswith('/api/covers/'):
                return self.serve_cover(path)
            if method == 'GET' and re.match(r'^/invite/[A-Za-z0-9_-]{10,100}$', path):
                return self.send_html(INVITE_PAGE)
            for route_method, regex, fn in ROUTES:
                match = regex.match(path)
                if match and route_method == method:
                    return self.send_json(200, fn(self, **match.groupdict()))
            raise ApiError(404, 'Not found')
        except ApiError as e:
            self.send_json(e.status, {'error': str(e)})
        except UpstreamError as e:
            log.warning('%s %s: %s', method, parsed.path, e)
            self.send_json(e.status, {'error': str(e)})
        except Exception:
            log.exception('%s %s failed', method, parsed.path)
            self.send_json(500, {'error': 'Something went wrong on the server'})

    def log_message(self, fmt, *args):
        # Paths only: query strings can hold signup tokens; invite codes in paths are hidden too
        line = re.sub(r'/invites?/[^/ ]+', lambda m: m.group(0).split('/')[1] and '/' + m.group(0).split('/')[1] + '/...', self.requestline.split('?')[0])
        log.info('%s "%s" %s', self.client_ip, line, args[1] if len(args) > 1 else '')


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    CONFIG.update(load_config())
    init_db()
    threading.Thread(target=ready_watcher, daemon=True).start()
    server = ThreadingHTTPServer(('0.0.0.0', int(CONFIG['port'])), Handler)
    log.info('frogshelf-broker v%s listening on port %s', VERSION, CONFIG['port'])
    server.serve_forever()


if __name__ == '__main__':
    main()
