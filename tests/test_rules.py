# coding: utf-8
"""Rule engine: validation, conditions, templates, SQL generation, engine dispatch."""
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest

os.environ.setdefault('MQTT_MANAGER_DATA', tempfile.mkdtemp(prefix='mqm_test_'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mqtt_manager'))

import rules  # noqa: E402


class NullLog(object):
    def info(self, *a): pass
    def warning(self, *a): pass


def msg(payload, topic='devices/gh1/telemetry'):
    return rules.Message(topic, payload.encode('utf-8') if isinstance(payload, str) else payload, 1, False, 1700000000.5)


class ConditionTests(unittest.TestCase):
    def check(self, payload, path, op, value, expected):
        self.assertEqual(rules.eval_condition({'path': path, 'op': op, 'value': value}, msg(payload)), expected,
                         (payload, path, op, value))

    def test_numeric(self):
        p = '{"temperature": 31.5, "data": {"hum": 40}, "list": [1, 2]}'
        self.check(p, 'temperature', '>', '30', True)
        self.check(p, 'temperature', '<=', '30', False)
        self.check(p, 'data.hum', '==', '40', True)
        self.check(p, 'data.hum', '==', '40.0', True)
        self.check(p, 'list.1', '>=', '2', True)
        self.check(p, 'temperature', '>', 'abc', False)

    def test_strings_bools_exists(self):
        p = '{"state": "open", "ok": true, "n": null}'
        self.check(p, 'state', '==', 'open', True)
        self.check(p, 'state', '!=', 'open', False)
        self.check(p, 'ok', '==', 'true', True)
        self.check(p, 'ok', '>', '0', False)
        self.check(p, 'n', 'exists', '', True)
        self.check(p, 'missing', 'exists', '', False)
        self.check(p, 'missing', 'not_exists', '', True)
        self.check(p, 'missing', '!=', 'x', False)   # missing field never matches comparisons

    def test_raw_payload_topic_device(self):
        self.check('ALARM fire', '', 'contains', 'fire', True)
        self.check('21.5', 'payload', '>', '20', True)
        self.check('not json', 'temperature', 'exists', '', False)
        self.check('x', 'device', '==', 'gh1', True)
        self.check('x', 'topic', 'contains', 'telemetry', True)


class TemplateTests(unittest.TestCase):
    def test_render(self):
        m = msg('{"temperature": 31.0, "data": {"s": "on"}}')
        self.assertEqual(rules.render('{device}: {json.temperature}C {json.data.s} {json.none}|', m), 'gh1: 31C on |')
        self.assertEqual(rules.render('{topic} {ts}', m), 'devices/gh1/telemetry 1700000000')
        self.assertEqual(rules.render('{payload}', m), m.text)
        self.assertEqual(rules.render('{unknown} {json}', m), '{unknown} {json}')


class ValidationTests(unittest.TestCase):
    base = {'name': 'r', 'topic': 'devices/+/telemetry', 'actions': [{'type': 'webhook', 'url': 'http://127.0.0.1/h'}]}

    def norm(self, **kw):
        d = dict(self.base)
        d.update(kw)
        return rules.normalize_rule(json.dumps(d))

    def test_valid(self):
        rule, err = self.norm(conditions=[{'path': 'a.b', 'op': '>', 'value': '1'}])
        self.assertIsNone(err)
        self.assertTrue(rule['enabled'])

    def test_errors(self):
        bad = [
            dict(name=''), dict(topic='a/#/b'), dict(actions=[]),
            dict(conditions=[{'path': 'a', 'op': '=~', 'value': ''}]),
            dict(conditions=[{'path': 'a b', 'op': '>', 'value': '1'}]),
            dict(actions=[{'type': 'mysql', 'table': 'bad-name'}]),
            dict(actions=[{'type': 'mysql', 'table': 't', 'columns': [{'name': 'id', 'path': 'x', 'type': 'text'}]}]),
            dict(actions=[{'type': 'mysql', 'table': 't', 'columns': [{'name': 'c', 'path': 'x;drop', 'type': 'text'}]}]),
            dict(actions=[{'type': 'webhook', 'url': 'ftp://x'}]),
            dict(actions=[{'type': 'republish', 'topic': 'devices/x/telemetry'}]),   # loop
            dict(actions=[{'type': 'republish', 'topic': 'a/#'}]),
            dict(actions=[{'type': 'shell', 'cmd': 'rm'}]),
        ]
        for b in bad:
            self.assertIsNotNone(self.norm(**b)[1], b)

    def test_alert_defaults(self):
        rule, err = self.norm(actions=[{'type': 'alert'}])
        self.assertEqual(rule['actions'][0]['cooldown'], 300)


class SqlTests(unittest.TestCase):
    cols = [{'name': 'temperature', 'path': 'temperature', 'type': 'number'},
            {'name': 'state', 'path': 'data.s', 'type': 'text'}]

    def test_create_and_insert(self):
        sql = rules.create_table_sql('telemetry', self.cols)
        self.assertIn('CREATE TABLE IF NOT EXISTS `telemetry`', sql)
        self.assertIn('`temperature` DOUBLE NULL', sql)
        self.assertIn('`state` VARCHAR(255) NULL', sql)
        self.assertIn('utf8mb4', sql)
        ins = rules.insert_sql('telemetry', self.cols)
        self.assertEqual(ins.count('%s'), 8)
        self.assertIn('`retained`, `temperature`, `state`', ins)

    def test_row_values(self):
        vals = rules.row_values(msg('{"temperature": "31.5", "data": {"s": true}}'), self.cols)
        self.assertEqual(vals[1:], ['devices/gh1/telemetry', 'gh1', '{"temperature": "31.5", "data": {"s": true}}',
                                    1, 0, 31.5, 'true'])
        vals = rules.row_values(msg('nope'), self.cols)
        self.assertEqual(vals[-2:], [None, None])


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.published, self.rows, self.jobs = [], [], []
        sink = type('Sink', (), {'add': lambda s, *a: self.rows.append(a)})()
        workers = type('W', (), {'submit': lambda s, fn: self.jobs.append(fn) or True})()
        self.engine = rules.RuleEngine(lambda *a: self.published.append(a), lambda *a: None, sink, workers,
                                       lambda: {}, NullLog())

    def load(self, conditions, actions, topic='devices/+/telemetry'):
        self.engine.load([{'id': 1, 'name': 'r', 'enabled': 1, 'topic': topic,
                           'conditions': json.dumps(conditions), 'actions': json.dumps(actions)}])

    def test_dispatch(self):
        self.load([{'path': 'temperature', 'op': '>', 'value': '30'}],
                  [{'type': 'mysql', 'table': 't', 'columns': []},
                   {'type': 'republish', 'topic': 'alerts/{device}', 'payload': '{json.temperature}', 'qos': 1, 'retain': False},
                   {'type': 'webhook', 'url': 'http://127.0.0.1:1/x', 'secret': ''},
                   {'type': 'alert', 'message': 'hot', 'cooldown': 300}])
        self.engine.process('devices/gh1/telemetry', b'{"temperature": 35}')
        self.engine.process('devices/gh1/telemetry', b'{"temperature": 36}')
        self.engine.process('devices/gh1/telemetry', b'{"temperature": 10}')
        self.engine.process('other/topic', b'{"temperature": 99}')
        self.assertEqual(len(self.rows), 2)
        self.assertEqual(self.published[0], ('alerts/gh1', b'35', 1, False))
        # 2 webhooks + 1 alert (second alert suppressed by cooldown)
        self.assertEqual(len(self.jobs), 3)
        self.assertEqual(self.engine.snapshot_stats()[1]['matched'], 2)

    def test_runtime_loop_guard(self):
        self.load([], [{'type': 'republish', 'topic': 'devices/{device}/telemetry', 'payload': 'x', 'qos': 0, 'retain': False}])
        self.engine.process('devices/gh1/telemetry', b'1')
        self.assertEqual(self.published, [])
        self.assertIn('loop', self.engine.snapshot_stats()[1]['last_error'])

    def test_rate_limit(self):
        self.load([], [{'type': 'mysql', 'table': 't', 'columns': []}])
        for _ in range(rules.MAX_ACTIONS_PER_SECOND + 50):
            self.engine.process('devices/gh1/telemetry', b'1')
        self.assertLessEqual(len(self.rows), rules.MAX_ACTIONS_PER_SECOND + 1)
        self.assertGreater(self.engine.snapshot_stats()[1]['dropped'], 0)

    def test_sys_topics_ignored(self):
        self.load([], [{'type': 'mysql', 'table': 't', 'columns': []}], topic='#')
        self.engine.process('$SYS/broker/uptime', b'1')
        self.assertEqual(self.rows, [])


class WebhookTests(unittest.TestCase):
    def test_signature(self):
        import http.server
        import threading
        received = {}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                received['body'] = self.rfile.read(int(self.headers['Content-Length']))
                received['sig'] = self.headers.get('X-MQTT-Signature')
                self.send_response(204)
                self.end_headers()
        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.handle_request, daemon=True).start()
        body = b'{"a":1}'
        status = rules.webhook_request('http://127.0.0.1:%d/h' % srv.server_port, body, 'k3y')
        srv.server_close()
        self.assertEqual(status, 204)
        self.assertEqual(received['body'], body)
        self.assertEqual(received['sig'], 'sha256=' + hmac.new(b'k3y', body, hashlib.sha256).hexdigest())


if __name__ == '__main__':
    unittest.main()
