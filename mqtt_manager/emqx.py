# coding: utf-8
"""
EMQX 5 backend for the MQTT Manager.

The plugin keeps devices in its own SQLite database for both brokers. With
EMQX, authentication and authorisation are delegated to a small HTTP endpoint
served by the monitor on 127.0.0.1 (EMQX `http` authn/authz backends), so
there is nothing to synchronise and passwords never leave the server in
plain text.

Listeners, auth and system-event settings are written to /etc/emqx/emqx.conf
(settings in emqx.conf take precedence over changes made in the dashboard).
The dashboard is bound to 127.0.0.1:18083 (reach it with an SSH tunnel).
"""
import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import mqtt_core as core

EMQX_CONF = '/etc/emqx/emqx.conf'
EMQX_CONF_BACKUP = os.path.join(core.DATA_DIR, 'emqx.conf.orig')
DASHBOARD_BIND = '127.0.0.1:18083'


def _s(v):
    """HOCON string literal (JSON strings are valid HOCON; ${..} inside quotes stays literal)."""
    return json.dumps(str(v))


def build_emqx_conf(cfg, tls_ready=False):
    plain = int(cfg.get('plain_port') or 1883)
    tls_port = int(cfg.get('tls_port') or 8883)
    ws_port = int(cfg.get('emqx_ws_port') or 8083)
    auth = 'http://127.0.0.1:%d' % int(cfg.get('auth_port') or 18089)
    headers = 'headers { "content-type" = "application/json", "x-auth-token" = %s }' % _s(cfg.get('auth_token', ''))
    certfile, keyfile = core.cert_paths()

    out = [
        '## Managed by aaPanel MQTT Manager (%s). Manual edits will be overwritten.' % core.PLUGIN_NAME,
        '## Original config backed up to %s' % EMQX_CONF_BACKUP,
        '',
        'node {',
        '  name = "emqx@127.0.0.1"',
        '  cookie = %s' % _s(cfg.get('emqx_cookie') or 'emqxsecretcookie'),
        '  data_dir = "/var/lib/emqx"',
        '}',
        '',
        'cluster { name = emqxcl, discovery_strategy = manual }',
        '',
        'dashboard { listeners.http { bind = %s } }' % _s(DASHBOARD_BIND),
        '',
        'listeners.tcp.default { bind = %s }' % _s(('0.0.0.0:%d' if cfg.get('plain_public') else '127.0.0.1:%d') % plain),
    ]
    if cfg.get('tls_enabled') and tls_ready:
        out += [
            'listeners.ssl.default {',
            '  enable = true',
            '  bind = %s' % _s('0.0.0.0:%d' % tls_port),
            '  ssl_options { certfile = %s, keyfile = %s }' % (_s(certfile), _s(keyfile)),
            '}',
        ]
    else:
        out.append('listeners.ssl.default { enable = false }')
    if cfg.get('ws_enabled'):
        out.append('listeners.ws.default { enable = true, bind = %s, websocket.mqtt_path = %s }' % (
            _s('127.0.0.1:%d' % ws_port), _s(cfg.get('ws_path') or '/mqtt')))
    else:
        out.append('listeners.ws.default { enable = false }')
    out += [
        'listeners.wss.default { enable = false }',
        '',
        'authentication = [',
        '  {',
        '    mechanism = password_based',
        '    backend = http',
        '    enable = true',
        '    method = post',
        '    url = %s' % _s(auth + '/auth'),
        '    body { username = "${username}", password = "${password}", clientid = "${clientid}", peerhost = "${peerhost}" }',
        '    ' + headers,
        '  }',
        ']',
        '',
        'authorization {',
        '  no_match = deny',
        '  deny_action = ignore',
        '  cache { enable = true, max_size = 32, ttl = 1m }',
        '  sources = [',
        '    {',
        '      type = http',
        '      enable = true',
        '      method = post',
        '      url = %s' % _s(auth + '/acl'),
        '      body { username = "${username}", clientid = "${clientid}", topic = "${topic}", action = "${action}" }',
        '      ' + headers,
        '    }',
        '  ]',
        '}',
        '',
        'sys_topics {',
        '  sys_msg_interval = 1m',
        '  sys_event_messages { client_connected = true, client_disconnected = true }',
        '}',
        '',
        'log { file { enable = true, level = warning } }',
    ]
    return '\n'.join(out) + '\n'


# --------------------------------------------------------------------------
# Auth decisions (pure, unit tested)
# --------------------------------------------------------------------------
def authenticate(conn, cfg, username, password):
    """Returns (allowed, is_superuser)."""
    if not username:
        return False, False
    if username == core.MONITOR_USER:
        return hmac.compare_digest(password or '', cfg.get('monitor_password') or '\0'), True
    if username == core.VIEWER_USER:
        return hmac.compare_digest(password or '', cfg.get('viewer_password') or '\0'), False
    row = conn.execute('SELECT pw_hash, enabled FROM devices WHERE username=?', (username,)).fetchone()
    if not row or not row['enabled']:
        return False, False
    return core.verify_password(password or '', row['pw_hash']), False


def authorize(conn, username, topic, action):
    """action: 'publish' | 'subscribe' (EMQX ${action}); returns True to allow."""
    if username == core.MONITOR_USER:
        return True
    if username == core.VIEWER_USER:
        return not topic.startswith('$')
    row = conn.execute('SELECT topics, enabled FROM devices WHERE username=?', (username,)).fetchone()
    if not row or not row['enabled']:
        return False
    return core.device_access(json.loads(row['topics']), topic, 'write' if action == 'publish' else 'read')


# --------------------------------------------------------------------------
# HTTP endpoint (runs inside the monitor when broker == emqx)
# --------------------------------------------------------------------------
class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class AuthServer(object):
    def __init__(self, get_cfg, log):
        self.get_cfg = get_cfg
        self.log = log
        self.local = threading.local()
        self.httpd = None

    def _conn(self):
        c = getattr(self.local, 'conn', None)
        if c is None:
            c = self.local.conn = core.db_connect()
        return c

    def start(self):
        cfg = self.get_cfg()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                cfg = server.get_cfg()
                if not hmac.compare_digest(self.headers.get('x-auth-token', ''), cfg.get('auth_token') or '\0'):
                    self.send_response(403)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    data = json.loads(self.rfile.read(min(length, 65536)) or b'{}')
                except ValueError:
                    data = {}
                try:
                    if self.path == '/auth':
                        ok, su = authenticate(server._conn(), cfg, data.get('username'), data.get('password'))
                        self._reply({'result': 'allow' if ok else 'deny', 'is_superuser': bool(ok and su)})
                    elif self.path == '/acl':
                        ok = authorize(server._conn(), data.get('username') or '', data.get('topic') or '',
                                       data.get('action') or '')
                        self._reply({'result': 'allow' if ok else 'deny'})
                    else:
                        self.send_response(404)
                        self.end_headers()
                except Exception as e:
                    server.log.warning('auth endpoint error: %s', e)
                    self._reply({'result': 'deny'})

        self.httpd = _Server(('127.0.0.1', int(cfg.get('auth_port') or 18089)), Handler)
        threading.Thread(target=self.httpd.serve_forever, name='emqx-auth', daemon=True).start()
        self.log.info('EMQX auth endpoint listening on 127.0.0.1:%s', cfg.get('auth_port'))

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


# $SYS stat topics -> keys the UI already understands
def emqx_stat_key(topic):
    """$SYS/brokers/<node>/<rest> -> UI stat key or None."""
    parts = topic.split('/', 3)
    if len(parts) < 4 or parts[0] != '$SYS' or parts[1] != 'brokers':
        return None
    rest = parts[3].replace('.', '/')
    mapping = {
        'version': 'version', 'uptime': 'uptime',
        'stats/connections/count': 'clients/connected',
        'stats/subscriptions/count': 'subscriptions/count',
        'stats/retained/count': 'retained messages/count',
        'metrics/messages/received': 'messages/received',
        'metrics/messages/sent': 'messages/sent',
        'metrics/bytes/received': 'bytes/received',
        'metrics/bytes/sent': 'bytes/sent',
    }
    return mapping.get(rest)
