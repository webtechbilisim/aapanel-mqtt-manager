# coding: utf-8
"""Monitor state machine: log lines -> device status -> offline / recovery alerts."""
import os
import sys
import tempfile
import types
import unittest

os.environ.setdefault('MQTT_MANAGER_DATA', tempfile.mkdtemp(prefix='mqm_test_'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mqtt_manager'))

try:
    import paho.mqtt.client  # noqa: F401
except ImportError:  # stub so monitor.py imports without paho installed
    paho = types.ModuleType('paho')
    paho.mqtt = types.ModuleType('paho.mqtt')
    paho.mqtt.client = types.ModuleType('paho.mqtt.client')
    sys.modules.update({'paho': paho, 'paho.mqtt': paho.mqtt, 'paho.mqtt.client': paho.mqtt.client})

import mqtt_core as core  # noqa: E402
import monitor  # noqa: E402


class MonitorTests(unittest.TestCase):
    def setUp(self):
        conn = core.db_connect()
        conn.execute('DELETE FROM devices')
        conn.execute("INSERT INTO devices(username, pw_hash, topics, created_at) VALUES ('dev1','h','[]',0)")
        conn.commit()
        conn.close()
        self.m = monitor.Monitor(start_workers=False)
        self.m.cfg['offline_minutes'] = 10
        self.sent = []
        monitor.notifier.notify = lambda cfg, title, body, extra=None: self.sent.append(title) or []
        self.m.conn.execute('DELETE FROM rules')
        self.m.conn.commit()

    def dev(self):
        return dict(self.m.conn.execute("SELECT * FROM devices WHERE username='dev1'").fetchone())

    def feed(self, *lines):
        names = self.m._device_names()
        for l in lines:
            self.m.handle_log_line(l, names)
        self.m.conn.commit()

    def test_connect_disconnect_and_alerts(self):
        t = core.now()
        self.feed("%d: New client connected from 9.9.9.9:1000 as c-1 (p2, c1, k60, u'dev1')." % (t - 1200))
        d = self.dev()
        self.assertEqual((d['status'], d['last_ip'], d['client_id']), ('online', '9.9.9.9', 'c-1'))

        self.m.check_alerts()
        self.assertEqual(self.sent, [])          # online: no alert

        self.feed('%d: Client c-1 has exceeded timeout, disconnecting.' % (t - 900))
        self.assertEqual(self.dev()['status'], 'offline')
        self.m.check_alerts()
        self.assertEqual(self.sent, ['[MQTT] dev1 is offline'])
        self.m.check_alerts()
        self.assertEqual(len(self.sent), 1)      # alert only once

        self.feed("%d: New client connected from 9.9.9.9:1001 as c-1 (p2, c1, k60, u'dev1')." % t)
        self.m.check_alerts()
        self.assertEqual(self.sent[-1], '[MQTT] dev1 is back online')
        self.assertEqual(self.dev()['alerted'], 0)

    def test_short_outage_no_alert(self):
        t = core.now()
        self.feed("%d: New client connected from 1.1.1.1:1 as dev1 (p2, c1, k60, u'dev1')." % (t - 100),
                  '%d: Client dev1 disconnected.' % (t - 60))
        self.m.check_alerts()
        self.assertEqual(self.sent, [])

    def test_broker_restart_marks_offline(self):
        t = core.now()
        self.feed("%d: New client connected from 1.1.1.1:1 as dev1 (p2, c1, k60, u'dev1')." % (t - 100),
                  '%d: mosquitto version 2.0.18 terminating' % (t - 50))
        self.assertEqual(self.dev()['status'], 'offline')

    def test_lwt_message(self):
        class Msg(object):
            topic, payload, qos, retain = 'devices/dev1/status', b'offline', 1, True
        self.feed("%d: New client connected from 1.1.1.1:1 as dev1 (p2, c1, k60, u'dev1')." % core.now())
        self.m.on_message(None, None, Msg())
        self.m.flush()
        self.assertEqual(self.dev()['status'], 'offline')
        rows = self.m.conn.execute('SELECT topic FROM messages').fetchall()
        self.assertIn('devices/dev1/status', [r[0] for r in rows])

    def test_emqx_events_update_status(self):
        t = core.now()
        self.m.broker = 'emqx'
        self.m._on_sys('$SYS/brokers/emqx@127.0.0.1/clients/c9/connected',
                       ('{"clientid":"c9","username":"dev1","ipaddress":"5.5.5.5","ts":%d}' % (t * 1000)).encode())
        self.m.flush()
        self.assertEqual((self.dev()['status'], self.dev()['last_ip']), ('online', '5.5.5.5'))
        self.m._on_sys('$SYS/brokers/emqx@127.0.0.1/clients/c9/disconnected',
                       ('{"clientid":"c9","username":"dev1","ts":%d}' % (t * 1000)).encode())
        self.m.flush()
        self.assertEqual(self.dev()['status'], 'offline')

    def test_rules_reload_and_republish(self):
        import json
        published = []
        self.m.engine.publish = lambda topic, payload, qos=0, retain=False: published.append((topic, payload))
        self.m.conn.execute(
            'INSERT INTO rules(name, enabled, topic, conditions, actions, created_at, updated_at) VALUES (?,?,?,?,?,?,?)',
            ('r', 1, 'devices/+/t', json.dumps([{'path': 'v', 'op': '>=', 'value': '5'}]),
             json.dumps([{'type': 'republish', 'topic': 'out/{device}', 'payload': '{json.v}', 'qos': 0,
                          'retain': False}]), 1, 1))
        self.m.conn.commit()
        self.m.reload_rules_if_changed()

        class M(object):
            qos, retain, topic = 0, False, 'devices/dev1/t'

            def __init__(self, payload):
                self.payload = payload
        self.m.on_message(None, None, M(b'{"v": 7}'))
        self.m.on_message(None, None, M(b'{"v": 1}'))
        self.assertEqual(published, [('out/dev1', b'7')])
        self.m.write_rule_stats()
        stats = json.loads(self.m.conn.execute('SELECT stats FROM rules').fetchone()[0])
        self.assertEqual(stats['matched'], 1)


if __name__ == '__main__':
    unittest.main()
