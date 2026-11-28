# coding: utf-8
"""EMQX backend: config generation, HTTP auth/ACL decisions and endpoint."""
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

os.environ.setdefault('MQTT_MANAGER_DATA', tempfile.mkdtemp(prefix='mqm_test_'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mqtt_manager'))

import mqtt_core as core  # noqa: E402
import emqx  # noqa: E402


class NullLog(object):
    def info(self, *a): pass
    def warning(self, *a): pass


class ConfTests(unittest.TestCase):
    def test_defaults_locked_down(self):
        conf = emqx.build_emqx_conf(dict(core.DEFAULT_CONFIG, auth_token='tok'))
        self.assertIn('listeners.tcp.default { bind = "127.0.0.1:1883" }', conf)
        self.assertIn('listeners.ssl.default { enable = false }', conf)
        self.assertIn('listeners.ws.default { enable = false }', conf)
        self.assertIn('dashboard { listeners.http { bind = "127.0.0.1:18083" } }', conf)
        self.assertIn('url = "http://127.0.0.1:18089/auth"', conf)
        self.assertIn('password = "${password}"', conf)
        self.assertIn('"x-auth-token" = "tok"', conf)
        self.assertIn('no_match = deny', conf)
        self.assertIn('client_connected = true', conf)

    def test_tls_ws_public(self):
        cfg = dict(core.DEFAULT_CONFIG, tls_enabled=True, tls_site='iot.example.com', ws_enabled=True,
                   ws_path='/ws', plain_public=True, auth_token='t')
        conf = emqx.build_emqx_conf(cfg, tls_ready=True)
        self.assertIn('bind = "0.0.0.0:8883"', conf)
        self.assertIn('certfile = "%s"' % core.cert_paths()[0].replace('\\', '\\\\'), conf)
        self.assertIn('bind = "127.0.0.1:8083", websocket.mqtt_path = "/ws"', conf)
        self.assertIn('listeners.tcp.default { bind = "0.0.0.0:1883" }', conf)

    def test_braces_balanced(self):
        conf = emqx.build_emqx_conf(dict(core.DEFAULT_CONFIG, tls_enabled=True, ws_enabled=True, auth_token='t'), True)
        self.assertEqual(conf.count('{') - conf.count('${'), conf.count('}') - conf.count('${'))
        self.assertEqual(conf.count('['), conf.count(']'))

    def test_stat_keys(self):
        self.assertEqual(emqx.emqx_stat_key('$SYS/brokers/emqx@127.0.0.1/version'), 'version')
        self.assertEqual(emqx.emqx_stat_key('$SYS/brokers/n/stats/connections/count'), 'clients/connected')
        self.assertIsNone(emqx.emqx_stat_key('$SYS/broker/uptime'))


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.conn = core.db_connect()
        self.conn.execute('DELETE FROM devices')
        self.conn.execute("INSERT INTO devices(username, pw_hash, topics, created_at, enabled) VALUES (?,?,?,?,?)",
                          ('dev1', core.hash_password('s3cret'), json.dumps(core.default_device_topics('dev1')), 0, 1))
        self.conn.execute("INSERT INTO devices(username, pw_hash, topics, created_at, enabled) VALUES (?,?,?,?,?)",
                          ('off1', core.hash_password('s3cret'), '[]', 0, 0))
        self.conn.commit()
        self.cfg = dict(core.DEFAULT_CONFIG, monitor_password='mon', viewer_password='view', auth_token='tok')

    def test_authenticate(self):
        a = lambda u, p: emqx.authenticate(self.conn, self.cfg, u, p)  # noqa: E731
        self.assertEqual(a('dev1', 's3cret'), (True, False))
        self.assertEqual(a('dev1', 'wrong')[0], False)
        self.assertEqual(a('off1', 's3cret')[0], False)
        self.assertEqual(a('nobody', 'x')[0], False)
        self.assertEqual(a(core.MONITOR_USER, 'mon'), (True, True))
        self.assertEqual(a(core.MONITOR_USER, 'nope')[0], False)
        self.assertEqual(a(core.VIEWER_USER, 'view'), (True, False))
        self.assertEqual(a('', '')[0], False)

    def test_authorize(self):
        z = lambda u, t, act: emqx.authorize(self.conn, u, t, act)  # noqa: E731
        self.assertTrue(z('dev1', 'devices/dev1/temp', 'publish'))
        self.assertTrue(z('dev1', 'devices/dev1/#', 'subscribe'))
        self.assertFalse(z('dev1', 'devices/dev2/temp', 'publish'))
        self.assertFalse(z('dev1', '#', 'subscribe'))
        self.assertFalse(z('off1', 'x', 'publish'))
        self.assertTrue(z(core.MONITOR_USER, '$SYS/#', 'subscribe'))
        self.assertTrue(z(core.VIEWER_USER, '#', 'subscribe'))
        self.assertFalse(z(core.VIEWER_USER, '$SYS/#', 'subscribe'))

    def test_http_endpoint(self):
        cfg = dict(self.cfg, auth_port=0)
        srv = emqx.AuthServer(lambda: cfg, NullLog())
        srv.start()
        port = srv.httpd.server_port
        try:
            def post(path, body, token='tok'):
                req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), data=json.dumps(body).encode(),
                                             headers={'Content-Type': 'application/json', 'x-auth-token': token})
                with urllib.request.urlopen(req, timeout=5) as r:
                    return json.loads(r.read())
            self.assertEqual(post('/auth', {'username': 'dev1', 'password': 's3cret'}),
                             {'result': 'allow', 'is_superuser': False})
            self.assertEqual(post('/auth', {'username': 'dev1', 'password': 'x'})['result'], 'deny')
            self.assertEqual(post('/acl', {'username': 'dev1', 'topic': 'devices/dev1/a', 'action': 'publish'}),
                             {'result': 'allow'})
            self.assertEqual(post('/acl', {'username': 'dev1', 'topic': 'other', 'action': 'publish'})['result'], 'deny')
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post('/auth', {'username': 'dev1', 'password': 's3cret'}, token='bad')
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.stop()


if __name__ == '__main__':
    unittest.main()
