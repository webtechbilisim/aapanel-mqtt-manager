# coding: utf-8
"""Unit tests for the pure plugin logic. Run: python -m unittest discover tests"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix='mqm_test_')
os.environ['MQTT_MANAGER_DATA'] = TMP
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mqtt_manager'))

import mqtt_core as core  # noqa: E402


class ValidationTests(unittest.TestCase):
    def test_usernames(self):
        self.assertIsNone(core.validate_username('greenhouse-01'))
        self.assertIsNone(core.validate_username('a.b_c'))
        for bad in ('', 'ab', '__panel', '-start', 'has space', 'x' * 65, 'ü-sensor', 'a:b'):
            self.assertIsNotNone(core.validate_username(bad), bad)

    def test_topic_filters(self):
        for ok in ('a', 'a/b', 'a/+/c', 'a/#', '#', '+', 'devices/x/#', '/leading'):
            self.assertIsNone(core.validate_topic_filter(ok), ok)
        for bad in ('', 'a/#/b', 'a#', 'a/b+', 'a\nb', ' a', 'a ', 'x' * 513):
            self.assertIsNotNone(core.validate_topic_filter(bad), bad)

    def test_normalize_topics(self):
        topics, err = core.normalize_topics('[{"topic":"a/#","access":"read"},{"topic":"a/#","access":"read"}]')
        self.assertIsNone(err)
        self.assertEqual(topics, [{'topic': 'a/#', 'access': 'read'}])
        self.assertIsNotNone(core.normalize_topics('[{"topic":"a/#","access":"all"}]')[1])
        self.assertIsNotNone(core.normalize_topics('not json')[1])
        self.assertIsNotNone(core.normalize_topics('[{"topic":"a\\nuser evil"}]')[1])


class PasswordTests(unittest.TestCase):
    def test_pbkdf2_format(self):
        salt = b'0123456789ab'
        h = core.hash_password('secret', 101, salt)
        parts = h.split('$')
        self.assertEqual(parts[1], '7')
        self.assertEqual(parts[2], '101')
        self.assertEqual(base64.b64decode(parts[3]), salt)
        expected = hashlib.pbkdf2_hmac('sha512', b'secret', salt, 101)
        self.assertEqual(base64.b64decode(parts[4]), expected)
        self.assertTrue(core.verify_password('secret', h))
        self.assertFalse(core.verify_password('wrong', h))
        self.assertFalse(core.verify_password('secret', 'garbage'))
        self.assertTrue(core.verify_password('pw', core.hash_password('pw')))

    def test_default_hash_loads_in_mosquitto(self):
        # Mosquitto drops $7$ entries whose salt is not exactly 12 bytes
        h = core.hash_password('pw')
        self.assertEqual(len(base64.b64decode(h.split('$')[3])), 12)
        self.assertTrue(core.hash_ok_for_mosquitto(h))
        bad = core.hash_password('pw', salt=b'0123456789abcdef')   # 0.2.0/0.2.1 format
        self.assertTrue(core.verify_password('pw', bad))
        self.assertFalse(core.hash_ok_for_mosquitto(bad))
        self.assertFalse(core.hash_ok_for_mosquitto(None))

    def test_internal_credentials_repair_old_salt(self):
        cfg = dict(core.DEFAULT_CONFIG, monitor_password='m', viewer_password='v', auth_token='t')
        cfg['monitor_pw_hash'] = core.hash_password('m', salt=b'0123456789abcdef')
        cfg['viewer_pw_hash'] = core.hash_password('v', salt=b'0123456789abcdef')
        self.assertTrue(core.ensure_internal_credentials(cfg))
        self.assertTrue(core.hash_ok_for_mosquitto(cfg['monitor_pw_hash']))
        self.assertTrue(core.verify_password('m', cfg['monitor_pw_hash']))
        self.assertTrue(core.hash_ok_for_mosquitto(cfg['viewer_pw_hash']))

    def test_random_password(self):
        p = core.random_password(24)
        self.assertEqual(len(p), 24)
        self.assertNotEqual(p, core.random_password(24))


class GenerationTests(unittest.TestCase):
    devices = [
        {'username': 'dev1', 'pw_hash': '$7$x', 'enabled': 1,
         'topics': json.dumps([{'topic': 'devices/dev1/#', 'access': 'readwrite'},
                               {'topic': 'broadcast/#', 'access': 'read'}])},
        {'username': 'dev2', 'pw_hash': '$7$y', 'enabled': 0, 'topics': '[]'},
    ]

    def test_acl(self):
        acl = core.build_acl(self.devices)
        self.assertIn('user __panel_monitor\ntopic readwrite #\ntopic read $SYS/#', acl)
        self.assertIn('user __panel_viewer\ntopic readwrite #', acl)
        self.assertIn('user dev1\ntopic readwrite devices/dev1/#\ntopic read broadcast/#', acl)
        self.assertNotIn('dev2', acl)

    def test_passwd(self):
        pw = core.build_passwd(self.devices, '$7$mon', '$7$view')
        self.assertEqual(pw, '__panel_monitor:$7$mon\n__panel_viewer:$7$view\ndev1:$7$x\n')

    def test_conf_defaults_are_locked_down(self):
        conf = core.build_mosquitto_conf(dict(core.DEFAULT_CONFIG))
        self.assertIn('allow_anonymous false', conf)
        self.assertIn('listener 1883 127.0.0.1', conf)
        self.assertNotIn('listener 8883', conf)
        self.assertNotIn('protocol websockets', conf)

    def test_conf_tls_and_ws(self):
        cfg = dict(core.DEFAULT_CONFIG, tls_enabled=True, tls_site='iot.example.com', ws_enabled=True,
                   ws_site='iot.example.com')
        conf = core.build_mosquitto_conf(cfg, tls_ready=True)
        self.assertIn('listener 8883\ncertfile ', conf)
        self.assertIn('listener 9001 127.0.0.1\nprotocol websockets', conf)
        # TLS requested but cert not ready -> no TLS listener
        self.assertNotIn('listener 8883', core.build_mosquitto_conf(cfg, tls_ready=False))

    def test_conf_plain_public(self):
        conf = core.build_mosquitto_conf(dict(core.DEFAULT_CONFIG, plain_public=True))
        self.assertIn('listener 1883\n', conf)
        self.assertNotIn('127.0.0.1\n', conf.split('listener 1883')[1].split('\n')[0] + '\n')


NGINX_CONF = """server
{
    listen 80;
    listen 443 ssl http2;
    server_name iot.example.com;
    index index.php index.html;
    root /www/wwwroot/iot.example.com;

    #SSL-START SSL related configuration
    ssl_certificate    /www/server/panel/vhost/cert/iot.example.com/fullchain.pem;
    #SSL-END

    location ~ .*\\.(gif|jpg)$
    {
        expires 30d;
    }
}
"""


class NginxTests(unittest.TestCase):
    def test_insert_after_ssl_end(self):
        out = core.insert_wss_block(NGINX_CONF, '/mqtt', 9001)
        self.assertIn('#SSL-END\n    #MQTT-WSS-START\n    location = /mqtt {', out)
        self.assertIn('proxy_pass http://127.0.0.1:9001;', out)
        self.assertEqual(out.count('#MQTT-WSS-START'), 1)

    def test_idempotent_and_removable(self):
        once = core.insert_wss_block(NGINX_CONF, '/mqtt', 9001)
        twice = core.insert_wss_block(once, '/ws', 9001)
        self.assertEqual(twice.count('#MQTT-WSS-START'), 1)
        self.assertIn('location = /ws {', twice)
        self.assertEqual(core.remove_wss_block(twice), NGINX_CONF)

    def test_fallback_anchor(self):
        conf = 'server {\n    listen 80;\n    server_name a.com;\n}\n'
        out = core.insert_wss_block(conf, '/mqtt', 9001)
        self.assertIn('server_name a.com;\n    #MQTT-WSS-START', out)
        self.assertIsNone(core.insert_wss_block('events {}\n', '/mqtt', 9001))

    def test_ws_path_validation(self):
        self.assertTrue(core.WS_PATH_RE.match('/mqtt'))
        for bad in ('mqtt', '/mq tt', '/mqtt;', '/a{b}', '/' + 'a' * 70):
            self.assertFalse(core.WS_PATH_RE.match(bad), bad)


class LogParserTests(unittest.TestCase):
    def test_connect(self):
        ev = core.parse_log_line("1700000000: New client connected from 1.2.3.4:51234 as dev1 (p2, c1, k60, u'dev1').")
        self.assertEqual(ev, {'type': 'connect', 'ts': 1700000000, 'ip': '1.2.3.4', 'client_id': 'dev1',
                              'username': 'dev1'})

    def test_connect_ipv6_and_no_user(self):
        ev = core.parse_log_line("1700000000: New client connected from ::1:5000 as abc (p2, c1, k60).")
        self.assertEqual((ev['ip'], ev['client_id'], ev['username']), ('::1', 'abc', ''))

    def test_disconnects(self):
        for line in ('1700000001: Client dev1 disconnected.',
                     '1700000001: Client dev1 closed its connection.',
                     '1700000001: Client dev1 has exceeded timeout, disconnecting.',
                     '1700000001: Socket error on client dev1, disconnecting.'):
            ev = core.parse_log_line(line)
            self.assertEqual((ev['type'], ev['client_id']), ('disconnect', 'dev1'), line)

    def test_auth_fail_and_broker(self):
        self.assertEqual(core.parse_log_line('1700000002: Client x disconnected, not authorised.')['type'], 'auth_fail')
        ev = core.parse_log_line('1700000003: mosquitto version 2.0.18 starting')
        self.assertEqual((ev['type'], ev['state']), ('broker', 'starting'))
        self.assertIsNone(core.parse_log_line('1700000004: Opening ipv4 listen socket on port 1883.'))

    def test_device_from_topic(self):
        self.assertEqual(core.device_from_topic('devices/dev1/temp'), 'dev1')
        self.assertEqual(core.device_from_topic('devices/dev1'), 'dev1')
        self.assertIsNone(core.device_from_topic('other/dev1'))
        self.assertIsNone(core.device_from_topic('devices//x'))
        self.assertTrue(core.is_offline_payload(b' Offline '))
        self.assertFalse(core.is_offline_payload(b'online'))


class MatchingTests(unittest.TestCase):
    def test_topic_matches(self):
        cases = [('a/b', 'a/b', True), ('a/+', 'a/b', True), ('a/+', 'a/b/c', False), ('a/#', 'a', True),
                 ('a/#', 'a/b/c', True), ('#', 'a/b', True), ('#', '$SYS/x', False), ('$SYS/#', '$SYS/x', True),
                 ('+/b', 'a/b', True), ('a/b', 'a/c', False), ('a/b/c', 'a/b', False)]
        for f, t, exp in cases:
            self.assertEqual(core.topic_matches(f, t), exp, (f, t))

    def test_filter_covers(self):
        cases = [('a/#', 'a/b/#', True), ('a/#', 'a/+', True), ('a/+', 'a/#', False), ('a/+', 'a/+', True),
                 ('a/b', 'a/+', False), ('a/+/c', 'a/x/c', True), ('#', '$SYS/#', False), ('a/b', 'a/b', True)]
        for r, sub, exp in cases:
            self.assertEqual(core.filter_covers(r, sub), exp, (r, sub))

    def test_device_access(self):
        topics = [{'topic': 'devices/d1/#', 'access': 'readwrite'}, {'topic': 'cmd/d1', 'access': 'read'},
                  {'topic': 'up/d1', 'access': 'write'}]
        self.assertTrue(core.device_access(topics, 'devices/d1/temp', 'write'))
        self.assertTrue(core.device_access(topics, 'devices/d1/#', 'read'))
        self.assertTrue(core.device_access(topics, 'cmd/d1', 'read'))
        self.assertFalse(core.device_access(topics, 'cmd/d1', 'write'))
        self.assertTrue(core.device_access(topics, 'up/d1', 'write'))
        self.assertFalse(core.device_access(topics, 'up/d1', 'read'))
        self.assertFalse(core.device_access(topics, 'devices/d2/x', 'write'))
        self.assertFalse(core.device_access(topics, '#', 'read'))

    def test_emqx_events(self):
        ev = core.parse_emqx_event('$SYS/brokers/emqx@127.0.0.1/clients/c1/connected',
                                   b'{"clientid":"c1","username":"dev1","ipaddress":"1.2.3.4","ts":1700000000123}')
        self.assertEqual(ev, {'type': 'connect', 'ts': 1700000000, 'ip': '1.2.3.4', 'client_id': 'c1',
                              'username': 'dev1'})
        ev = core.parse_emqx_event('$SYS/brokers/n/clients/c1/disconnected', b'{"username":"dev1","ts":1700000001000}')
        self.assertEqual((ev['type'], ev['client_id'], ev['username']), ('disconnect', 'c1', 'dev1'))
        self.assertIsNone(core.parse_emqx_event('$SYS/brokers/n/stats/connections/count', b'1'))

    def test_validate_topic_name(self):
        self.assertIsNone(core.validate_topic_name('a/b'))
        for bad in ('a/#', 'a/+', '$SYS/x', ''):
            self.assertIsNotNone(core.validate_topic_name(bad), bad)

    def test_internal_credentials(self):
        cfg = dict(core.DEFAULT_CONFIG)
        self.assertTrue(core.ensure_internal_credentials(cfg))
        self.assertTrue(core.verify_password(cfg['monitor_password'], cfg['monitor_pw_hash']))
        self.assertTrue(core.verify_password(cfg['viewer_password'], cfg['viewer_pw_hash']))
        self.assertFalse(core.ensure_internal_credentials(cfg))
        self.assertEqual(core.ws_backend_port(cfg), 9001)
        self.assertEqual(core.ws_backend_port(dict(cfg, broker='emqx')), 8083)


class TreeAndDbTests(unittest.TestCase):
    def test_tree(self):
        tree = core.build_topic_tree([{'topic': 'a/b/c'}, {'topic': 'a/b'}, {'topic': 'x'}])
        self.assertEqual([n['name'] for n in tree], ['a', 'x'])
        b = tree[0]['children'][0]
        self.assertEqual(b['data']['topic'], 'a/b')
        self.assertEqual(b['children'][0]['data']['topic'], 'a/b/c')

    def test_payload_preview(self):
        self.assertEqual(core.payload_preview(b'hello'), ('hello', False))
        self.assertEqual(core.payload_preview(b'\xff\x00'), ('ff00', True))
        text, _ = core.payload_preview(b'a' * 10, 4)
        self.assertTrue(text.startswith('aaaa') and '10 bytes' in text)

    def test_db_and_config_roundtrip(self):
        conn = core.db_connect()
        core.add_event(conn, 'test', 'dev1', 'x')
        conn.commit()
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], 1)
        conn.close()
        cfg = core.load_config()
        cfg['offline_minutes'] = 7
        core.save_config(cfg)
        self.assertEqual(core.load_config()['offline_minutes'], 7)


if __name__ == '__main__':
    unittest.main()
