# coding: utf-8
"""
Pure logic for the aaPanel MQTT Manager plugin.

Nothing in this module imports aaPanel's `public` module, so it can be unit
tested on any machine. The panel plugin class (mqtt_manager_main.py), the
background monitor (monitor.py), the rule engine (rules.py) and the EMQX
backend (emqx.py) all build on it.

Python 3.6+ compatible (aaPanel ships its own Python under /www/server/panel/pyenv).
"""
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------
PLUGIN_NAME = 'mqtt_manager'
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('MQTT_MANAGER_DATA', '/www/server/mqtt_manager')

CONFIG_FILE = os.path.join(DATA_DIR, 'config.json')
DB_FILE = os.path.join(DATA_DIR, 'mqtt.db')
STATS_FILE = os.path.join(DATA_DIR, 'stats.json')
PASSWD_FILE = os.path.join(DATA_DIR, 'passwd')
ACL_FILE = os.path.join(DATA_DIR, 'acl')
CERT_DIR = os.path.join(DATA_DIR, 'certs')
LOG_DIR = os.path.join(DATA_DIR, 'logs')
BROKER_LOG = os.path.join(LOG_DIR, 'mosquitto.log')
MONITOR_LOG = os.path.join(LOG_DIR, 'monitor.log')
EMQX_INSTALL_LOG = os.path.join(LOG_DIR, 'emqx_install.log')
PERSIST_DIR = os.path.join(DATA_DIR, 'data') + '/'

MOSQUITTO_CONF = '/etc/mosquitto/mosquitto.conf'
MOSQUITTO_CONF_BACKUP = os.path.join(DATA_DIR, 'mosquitto.conf.orig')

PANEL_DIR = '/www/server/panel'
PANEL_CERT_DIR = os.path.join(PANEL_DIR, 'vhost/cert')
PANEL_NGINX_VHOST_DIR = os.path.join(PANEL_DIR, 'vhost/nginx')
NGINX_BIN = '/www/server/nginx/sbin/nginx'

MONITOR_SERVICE = 'aapanel-mqtt-monitor'
BROKERS = ('mosquitto', 'emqx')

# Usernames starting with this prefix are reserved for the plugin itself.
RESERVED_PREFIX = '__'
MONITOR_USER = '__panel_monitor'   # monitor service + panel publisher (full access)
VIEWER_USER = '__panel_viewer'     # browser live viewer over WSS (MQTT.js)

WSS_MARK_START = '#MQTT-WSS-START'
WSS_MARK_END = '#MQTT-WSS-END'

DEFAULT_CONFIG = {
    'broker': 'mosquitto',
    # Encrypted MQTT (mqtts://) using a panel site's certificate
    'tls_enabled': False,
    'tls_site': '',
    'tls_port': 8883,
    # Plain MQTT on all interfaces. Off by default: 1883 is then bound to
    # 127.0.0.1 only (monitor service, same-server apps).
    'plain_public': False,
    'plain_port': 1883,
    # WebSocket listener (local only), published through Nginx as wss://site/path
    'ws_enabled': False,
    'ws_site': '',
    'ws_path': '/mqtt',
    'ws_port': 9001,         # Mosquitto
    'emqx_ws_port': 8083,    # EMQX
    # EMQX: local HTTP auth/ACL endpoint served by the monitor
    'auth_port': 18089,
    'auth_token': '',
    # Device offline alerts
    'offline_minutes': 10,
    'alert_panel_channels': [],      # e.g. ["mail", "telegram"] (aaPanel message channels)
    'alert_webhook': '',             # generic JSON POST
    'alert_telegram_token': '',      # direct Telegram bot fallback
    'alert_telegram_chat': '',
    # Live topic viewer
    'capture_messages': True,
    'message_buffer': 300,
    'payload_max_bytes': 2048,
    # Rule engine
    'mysql': {'host': '127.0.0.1', 'port': 3306, 'user': '', 'password': '', 'database': '', 'managed': False},
    'webhook_timeout': 5,
    # Internal credentials (generated on init)
    'monitor_password': '',
    'viewer_password': '',
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def now():
    return int(time.time())


def ensure_dirs():
    for d in (DATA_DIR, CERT_DIR, LOG_DIR, PERSIST_DIR):
        if not os.path.isdir(d):
            os.makedirs(d, 0o750)


def read_text(path, default=''):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except (IOError, OSError):
        return default


def write_text(path, content, mode=0o640):
    """Atomic write: temp file in the same dir + rename."""
    d = os.path.dirname(path) or '.'
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.tmp_')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


ALNUM = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'


def random_password(length=24):
    return ''.join(secrets.choice(ALNUM) for _ in range(length))


def file_digest(path):
    h = hashlib.sha256()
    try:
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                h.update(chunk)
    except (IOError, OSError):
        return ''
    return h.hexdigest()


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))   # deep copy
    raw = read_text(CONFIG_FILE)
    if raw:
        try:
            stored = json.loads(raw)
            mysql = dict(cfg['mysql'])
            mysql.update(stored.get('mysql') or {})
            cfg.update(stored)
            cfg['mysql'] = mysql
        except ValueError:
            pass
    if cfg.get('broker') not in BROKERS:
        cfg['broker'] = 'mosquitto'
    return cfg


def save_config(cfg):
    ensure_dirs()
    write_text(CONFIG_FILE, json.dumps(cfg, indent=2, ensure_ascii=False), 0o600)


def ensure_internal_credentials(cfg):
    """Generate monitor / viewer passwords and the EMQX auth token once. Returns True if changed."""
    changed = False
    if not cfg.get('monitor_password'):
        cfg['monitor_password'] = random_password(32)
        changed = True
    if not hash_ok_for_mosquitto(cfg.get('monitor_pw_hash')) or \
            not verify_password(cfg['monitor_password'], cfg['monitor_pw_hash']):
        cfg['monitor_pw_hash'] = hash_password(cfg['monitor_password'])
        changed = True
    if not cfg.get('viewer_password'):
        cfg['viewer_password'] = random_password(32)
        changed = True
    if not hash_ok_for_mosquitto(cfg.get('viewer_pw_hash')) or \
            not verify_password(cfg['viewer_password'], cfg['viewer_pw_hash']):
        cfg['viewer_pw_hash'] = hash_password(cfg['viewer_password'])
        changed = True
    if not cfg.get('auth_token'):
        cfg['auth_token'] = random_password(40)
        changed = True
    return changed


def ws_backend_port(cfg):
    """Local WebSocket port Nginx proxies to, depending on the active broker."""
    if cfg.get('broker') == 'emqx':
        return int(cfg.get('emqx_ws_port') or 8083)
    return int(cfg.get('ws_port') or 9001)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------
USERNAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.\-]{2,63}$')
ACCESS_VALUES = ('read', 'write', 'readwrite')


def validate_username(name):
    if not name or not USERNAME_RE.match(name):
        return 'Device name must be 3-64 characters: letters, digits, "_", "-", "." and start with a letter or digit.'
    if name.startswith(RESERVED_PREFIX):
        return 'Names starting with "__" are reserved.'
    return None


def validate_topic_filter(topic):
    """Validate an MQTT topic filter (wildcards allowed)."""
    if not topic or len(topic) > 512:
        return 'Topic must be 1-512 characters.'
    if any(ord(c) < 32 or ord(c) == 127 for c in topic):
        return 'Topic must not contain control characters.'
    if topic != topic.strip():
        return 'Topic must not start or end with whitespace.'
    levels = topic.split('/')
    for i, level in enumerate(levels):
        if '#' in level and (level != '#' or i != len(levels) - 1):
            return '"#" is only allowed as the last level on its own (e.g. sensors/#).'
        if '+' in level and level != '+':
            return '"+" must occupy a whole level (e.g. sensors/+/temp).'
    return None


def validate_topic_name(topic):
    """Validate a concrete topic for publishing (no wildcards, not $SYS)."""
    err = validate_topic_filter(topic)
    if err:
        return err
    if '#' in topic or '+' in topic:
        return 'A publish topic cannot contain wildcards.'
    if topic.startswith('$'):
        return 'Topics starting with "$" are reserved.'
    return None


def default_device_topics(username):
    return [{'topic': 'devices/%s/#' % username, 'access': 'readwrite'}]


def normalize_topics(topics):
    """Validate a list of {topic, access}; returns (list, error)."""
    if isinstance(topics, str):
        try:
            topics = json.loads(topics) if topics.strip() else []
        except ValueError:
            return None, 'Topic list is not valid JSON.'
    if not isinstance(topics, list):
        return None, 'Topic list must be a list.'
    out, seen = [], set()
    for t in topics:
        if not isinstance(t, dict):
            return None, 'Each topic entry must be an object.'
        topic = str(t.get('topic', '')).strip()
        access = str(t.get('access', 'readwrite')).strip()
        err = validate_topic_filter(topic)
        if err:
            return None, '%s (%s)' % (err, topic)
        if access not in ACCESS_VALUES:
            return None, 'Access must be read, write or readwrite.'
        key = (topic, access)
        if key not in seen:
            seen.add(key)
            out.append({'topic': topic, 'access': access})
    return out, None


# --------------------------------------------------------------------------
# Topic matching
# --------------------------------------------------------------------------
def topic_matches(filt, topic):
    """MQTT topic filter match. `$`-topics only match filters that start with `$`."""
    if topic.startswith('$') and not filt.startswith('$'):
        return False
    f, t = filt.split('/'), topic.split('/')
    for i, level in enumerate(f):
        if level == '#':
            return True
        if i >= len(t):
            return False
        if level != '+' and level != t[i]:
            return False
    return len(f) == len(t)


def filter_covers(rule, sub):
    """True if every topic matched by filter `sub` is also matched by filter `rule`.
    Used to authorise SUBSCRIBE requests (EMQX HTTP ACL)."""
    if sub.startswith('$') and not rule.startswith('$'):
        return False
    r, s = rule.split('/'), sub.split('/')
    for i, level in enumerate(r):
        if level == '#':
            return True
        if i >= len(s):
            return False
        if s[i] == '#':
            return False
        if level == '+':
            continue
        if s[i] == '+' or level != s[i]:
            return False
    return len(r) == len(s)


def device_access(topics, topic, action):
    """Does a device's topic rule list allow `action` ('read'|'write') on `topic`?
    For 'read' the topic may be a subscription filter."""
    for t in topics:
        if action not in t['access'] and t['access'] != 'readwrite':
            continue
        if action == 'read':
            if filter_covers(t['topic'], topic):
                return True
        elif topic_matches(t['topic'], topic):
            return True
    return False


# --------------------------------------------------------------------------
# Database (shared by panel + monitor, WAL mode)
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    username     TEXT NOT NULL UNIQUE,
    description  TEXT NOT NULL DEFAULT '',
    pw_hash      TEXT NOT NULL,
    topics       TEXT NOT NULL DEFAULT '[]',
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'unknown',
    last_seen    INTEGER NOT NULL DEFAULT 0,
    last_ip      TEXT NOT NULL DEFAULT '',
    client_id    TEXT NOT NULL DEFAULT '',
    alerted      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS topics (
    topic        TEXT PRIMARY KEY,
    payload      BLOB,
    qos          INTEGER NOT NULL DEFAULT 0,
    retain       INTEGER NOT NULL DEFAULT 0,
    count        INTEGER NOT NULL DEFAULT 0,
    updated_at   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    topic        TEXT NOT NULL,
    payload      BLOB,
    qos          INTEGER NOT NULL DEFAULT 0,
    retain       INTEGER NOT NULL DEFAULT 0,
    ts           REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    username     TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 1,
    topic        TEXT NOT NULL,
    conditions   TEXT NOT NULL DEFAULT '[]',
    actions      TEXT NOT NULL DEFAULT '[]',
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    stats        TEXT NOT NULL DEFAULT '{}'
);
"""


def db_connect():
    ensure_dirs()
    conn = sqlite3.connect(DB_FILE, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=10000')
    conn.executescript(SCHEMA)
    return conn


def add_event(conn, kind, username='', detail=''):
    conn.execute('INSERT INTO events(ts, kind, username, detail) VALUES (?,?,?,?)',
                 (now(), kind, username, detail))
    conn.execute('DELETE FROM events WHERE id <= (SELECT MAX(id) - 2000 FROM events)')


# --------------------------------------------------------------------------
# Password hashing
# --------------------------------------------------------------------------
# One format for both brokers: Mosquitto 2.x `$7$` (PBKDF2-HMAC-SHA512).
# Mosquitto reads it from password_file; for EMQX the monitor's HTTP auth
# endpoint verifies it.
# Mosquitto only accepts a salt of exactly 12 bytes and drops the entry
# otherwise ("Unable to decode password salt"). The salt is printable ASCII so
# the hash can also be exported to systems that take the salt as a string.
PBKDF2_ITERATIONS = 1000
SALT_BYTES = 12


def hash_password(password, iterations=PBKDF2_ITERATIONS, salt=None):
    salt = salt if salt is not None else random_password(SALT_BYTES).encode('ascii')
    dk = hashlib.pbkdf2_hmac('sha512', password.encode('utf-8'), salt, iterations)
    return '$7$%d$%s$%s' % (iterations, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def hash_ok_for_mosquitto(pw_hash):
    """True if Mosquitto can load this hash ($7$ with a 12-byte salt)."""
    try:
        parts = pw_hash.split('$')
        return len(parts) == 5 and parts[1] == '7' and len(base64.b64decode(parts[3])) == SALT_BYTES
    except (ValueError, TypeError, AttributeError):
        return False


def verify_password(password, pw_hash):
    try:
        parts = pw_hash.split('$')
        if len(parts) != 5 or parts[1] != '7':
            return False
        iterations = int(parts[2])
        salt = base64.b64decode(parts[3])
    except (ValueError, TypeError, AttributeError):
        return False
    return secrets.compare_digest(hash_password(password or '', iterations, salt), pw_hash)


# --------------------------------------------------------------------------
# Mosquitto file generation
# --------------------------------------------------------------------------
def build_acl(devices, monitor_user=MONITOR_USER, viewer_user=VIEWER_USER):
    lines = [
        '# Managed by aaPanel MQTT Manager. Manual edits will be overwritten.',
        '',
        'user %s' % monitor_user,
        'topic readwrite #',
        'topic read $SYS/#',
        '',
        'user %s' % viewer_user,
        'topic readwrite #',
        '',
    ]
    for d in devices:
        if not d['enabled']:
            continue
        topics = json.loads(d['topics']) if isinstance(d['topics'], str) else d['topics']
        lines.append('user %s' % d['username'])
        lines.extend('topic %s %s' % (t['access'], t['topic']) for t in topics)
        lines.append('')
    return '\n'.join(lines) + '\n'


def build_passwd(devices, monitor_hash, viewer_hash, monitor_user=MONITOR_USER, viewer_user=VIEWER_USER):
    lines = ['%s:%s' % (monitor_user, monitor_hash), '%s:%s' % (viewer_user, viewer_hash)]
    for d in devices:
        if d['enabled']:
            lines.append('%s:%s' % (d['username'], d['pw_hash']))
    return '\n'.join(lines) + '\n'


def cert_paths(site=None):
    """Where the broker's copy of the TLS certificate lives."""
    return (os.path.join(CERT_DIR, 'fullchain.pem'), os.path.join(CERT_DIR, 'privkey.pem'))


def panel_cert_paths(site):
    base = os.path.join(PANEL_CERT_DIR, site)
    return (os.path.join(base, 'fullchain.pem'), os.path.join(base, 'privkey.pem'))


def build_mosquitto_conf(cfg, tls_ready=False):
    """Render mosquitto.conf (Mosquitto 2.x)."""
    out = [
        '# Managed by aaPanel MQTT Manager (%s). Manual edits will be overwritten.' % PLUGIN_NAME,
        '# Original config backed up to %s' % MOSQUITTO_CONF_BACKUP,
        '',
        'per_listener_settings false',
        'allow_anonymous false',
        'password_file %s' % PASSWD_FILE,
        'acl_file %s' % ACL_FILE,
        '',
        'persistence true',
        'persistence_location %s' % PERSIST_DIR,
        '',
        'log_dest file %s' % BROKER_LOG,
        'log_type error',
        'log_type warning',
        'log_type notice',
        'log_type information',
        'connection_messages true',
        'log_timestamp true',
        '',
    ]

    plain_port = int(cfg.get('plain_port') or 1883)
    if cfg.get('plain_public'):
        out += ['# Plain MQTT, reachable from outside (not encrypted!)',
                'listener %d' % plain_port, '']
    else:
        out += ['# Plain MQTT, local only (used by the panel monitor and same-server apps)',
                'listener %d 127.0.0.1' % plain_port, '']

    if cfg.get('tls_enabled') and tls_ready:
        certfile, keyfile = cert_paths()
        out += ['# MQTT over TLS (mqtts://) with the certificate of %s' % cfg.get('tls_site'),
                'listener %d' % int(cfg.get('tls_port') or 8883),
                'certfile %s' % certfile,
                'keyfile %s' % keyfile, '']

    if cfg.get('ws_enabled'):
        out += ['# WebSocket, local only; published by Nginx as wss://%s%s' % (cfg.get('ws_site'), cfg.get('ws_path')),
                'listener %d 127.0.0.1' % int(cfg.get('ws_port') or 9001),
                'protocol websockets', '']

    return '\n'.join(out) + '\n'


# --------------------------------------------------------------------------
# Nginx WSS reverse proxy block
# --------------------------------------------------------------------------
WS_PATH_RE = re.compile(r'^/[A-Za-z0-9_\-/]{1,63}$')


def build_wss_block(ws_path, ws_port, indent='    '):
    body = [
        WSS_MARK_START,
        'location = %s {' % ws_path,
        '    proxy_pass http://127.0.0.1:%d;' % int(ws_port),
        '    proxy_http_version 1.1;',
        '    proxy_set_header Upgrade $http_upgrade;',
        '    proxy_set_header Connection "upgrade";',
        '    proxy_set_header Host $host;',
        '    proxy_set_header X-Real-IP $remote_addr;',
        '    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;',
        '    proxy_read_timeout 3600s;',
        '    proxy_send_timeout 3600s;',
        '    proxy_buffering off;',
        '}',
        WSS_MARK_END,
    ]
    return '\n'.join(indent + l for l in body) + '\n'


def remove_wss_block(conf):
    pattern = re.compile(r'[ \t]*' + re.escape(WSS_MARK_START) + r'.*?' + re.escape(WSS_MARK_END) + r'[ \t]*\n?',
                         re.S)
    return pattern.sub('', conf)


def insert_wss_block(conf, ws_path, ws_port):
    """Insert (or replace) the proxy block inside the site's server{} block.

    Preferred anchor is aaPanel's `#SSL-END` marker; falls back to the first
    `server_name` line. Returns None if no anchor is found.
    """
    conf = remove_wss_block(conf)
    block = build_wss_block(ws_path, ws_port)
    for anchor in (r'^[ \t]*#SSL-END[^\n]*\n', r'^[ \t]*server_name[^\n]*\n'):
        m = re.search(anchor, conf, re.M)
        if m:
            return conf[:m.end()] + block + conf[m.end():]
    return None


# --------------------------------------------------------------------------
# Connection events: Mosquitto log lines
# --------------------------------------------------------------------------
# 1700000000: New client connected from 1.2.3.4:51234 as dev1 (p2, c1, k60, u'dev1').
RE_CONNECT = re.compile(
    r"^(?P<ts>\d+): New client connected from (?P<ip>\S+?)(?::\d+)? as (?P<cid>\S+) \(.*?u'(?P<user>[^']*)'\)")
RE_CONNECT_NOUSER = re.compile(r"^(?P<ts>\d+): New client connected from (?P<ip>\S+?)(?::\d+)? as (?P<cid>\S+) \(")
# Client dev1 disconnected. / closed its connection. / has exceeded timeout, disconnecting.
# Socket error on client dev1, disconnecting.
RE_DISCONNECT = re.compile(
    r"^(?P<ts>\d+): (?:Client (?P<cid>\S+?)(?: \[[^\]]*\])? (?:disconnected|closed its connection|has exceeded timeout|"
    r"already connected, closing old connection)|Socket error on client (?P<cid2>\S+?),)")
RE_AUTH_FAIL = re.compile(r"^(?P<ts>\d+): Client (?P<cid>\S+) disconnected, not authori[sz]ed\.")
# 1700000000: mosquitto version 2.0.18 starting / terminating
RE_BROKER = re.compile(r"^(?P<ts>\d+): mosquitto version \S+ (?P<state>starting|terminating)")


def parse_log_line(line):
    """Return a dict event or None.

    {'type': 'connect', 'ts', 'ip', 'client_id', 'username'}
    {'type': 'disconnect', 'ts', 'client_id'}
    {'type': 'auth_fail', 'ts', 'client_id'}
    {'type': 'broker', 'ts', 'state': 'starting'|'terminating'}
    """
    line = line.strip()
    m = RE_BROKER.match(line)
    if m:
        return {'type': 'broker', 'ts': int(m.group('ts')), 'state': m.group('state')}
    m = RE_AUTH_FAIL.match(line)
    if m:
        return {'type': 'auth_fail', 'ts': int(m.group('ts')), 'client_id': m.group('cid')}
    m = RE_CONNECT.match(line)
    if m:
        return {'type': 'connect', 'ts': int(m.group('ts')), 'ip': m.group('ip'),
                'client_id': m.group('cid'), 'username': m.group('user')}
    m = RE_CONNECT_NOUSER.match(line)
    if m:
        return {'type': 'connect', 'ts': int(m.group('ts')), 'ip': m.group('ip'),
                'client_id': m.group('cid'), 'username': ''}
    m = RE_DISCONNECT.match(line)
    if m:
        return {'type': 'disconnect', 'ts': int(m.group('ts')),
                'client_id': m.group('cid') or m.group('cid2')}
    return None


# --------------------------------------------------------------------------
# Connection events: EMQX $SYS event messages
# --------------------------------------------------------------------------
# $SYS/brokers/emqx@127.0.0.1/clients/<clientid>/connected   {"username":..,"ipaddress":..,"ts":ms,...}
RE_EMQX_EVENT = re.compile(r'^\$SYS/brokers/[^/]+/clients/(?P<cid>.+)/(?P<ev>connected|disconnected)$')


def parse_emqx_event(topic, payload):
    """Same event dicts as parse_log_line, from an EMQX client event message."""
    m = RE_EMQX_EVENT.match(topic)
    if not m:
        return None
    try:
        data = json.loads(payload.decode('utf-8') if isinstance(payload, bytes) else payload)
    except (ValueError, UnicodeDecodeError):
        data = {}
    ts_ms = data.get('ts') or data.get('connected_at') or data.get('disconnected_at') or now() * 1000
    ts = int(int(ts_ms) / 1000) if int(ts_ms) > 10 ** 11 else int(ts_ms)
    cid = data.get('clientid') or m.group('cid')
    if m.group('ev') == 'connected':
        return {'type': 'connect', 'ts': ts, 'ip': data.get('ipaddress', ''),
                'client_id': cid, 'username': data.get('username') or ''}
    return {'type': 'disconnect', 'ts': ts, 'client_id': cid, 'username': data.get('username') or ''}


def device_from_topic(topic):
    """devices/<username>/... -> username (the ACL guarantees only that user writes there)."""
    if topic.startswith('devices/'):
        parts = topic.split('/', 2)
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    return None


OFFLINE_PAYLOADS = (b'offline', b'0', b'false', b'disconnected', b'lost')


def is_offline_payload(payload):
    return payload.strip().lower() in OFFLINE_PAYLOADS


# --------------------------------------------------------------------------
# Topic tree for the UI
# --------------------------------------------------------------------------
def build_topic_tree(rows):
    """rows: iterable of dicts with 'topic' -> nested {name, children, data}."""
    root = {'name': '', 'children': {}}
    for r in rows:
        node = root
        parts = r['topic'].split('/')
        for i, p in enumerate(parts):
            node = node['children'].setdefault(p, {'name': p, 'children': {}})
            if i == len(parts) - 1:
                node['data'] = r

    def finish(node):
        kids = [finish(c) for _, c in sorted(node['children'].items())]
        out = {'name': node['name'], 'children': kids}
        if 'data' in node:
            out['data'] = node['data']
        return out

    return finish(root)['children']


def payload_preview(payload, limit=2048):
    """bytes -> (text, is_binary) for display."""
    if payload is None:
        return '', False
    data = bytes(payload[:limit])
    try:
        text = data.decode('utf-8')
        binary = False
    except UnicodeDecodeError:
        text = data.hex()
        binary = True
    if len(payload) > limit:
        text += ' …(%d bytes)' % len(payload)
    return text, binary
