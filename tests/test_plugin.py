# coding: utf-8
"""Plugin class tests with the broker/service layer stubbed out."""
import os
import sys
import tempfile
import time
import unittest

os.environ.setdefault('MQTT_MANAGER_DATA', tempfile.mkdtemp(prefix='mqm_test_'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'mqtt_manager'))

import mqtt_core as core  # noqa: E402
import mqtt_manager_main as plugin  # noqa: E402


class Get(object):
    def __init__(self, **kw):
        self.__dict__.update(kw)


class PluginTests(unittest.TestCase):
    def setUp(self):
        conn = core.db_connect()
        conn.execute('DELETE FROM devices')
        conn.execute('DELETE FROM messages')
        conn.commit()
        conn.close()
        self.p = plugin.mqtt_manager_main()
        self.applied = 0

        def fake_apply(force_restart=False):
            self.applied += 1
            cfg = core.load_config()
            self.p._ensure_monitor_credentials(cfg)
            devices = self.p._devices()
            core.write_text(core.ACL_FILE, core.build_acl(devices))
            core.write_text(core.PASSWD_FILE, core.build_passwd(devices, cfg['monitor_pw_hash']))
            return True, 'ok'
        self.p._apply = fake_apply

    def test_device_lifecycle(self):
        r = self.p.add_device(Get(username='greenhouse-01', description='GH', topics=''))
        self.assertTrue(r['status'], r)
        creds = r['data']
        self.assertEqual(creds['username'], 'greenhouse-01')
        self.assertEqual(len(creds['password']), 24)
        self.assertIn('warning', creds)   # no external listener yet
        self.assertIn('user greenhouse-01\ntopic readwrite devices/greenhouse-01/#', core.read_text(core.ACL_FILE))
        passwd = core.read_text(core.PASSWD_FILE)
        self.assertIn('greenhouse-01:$', passwd)
        self.assertNotIn(creds['password'], passwd)

        self.assertFalse(self.p.add_device(Get(username='greenhouse-01'))['status'])  # duplicate

        dev = self.p.list_devices(Get())['data'][0]
        self.assertNotIn('pw_hash', dev)
        r = self.p.update_device(Get(id=dev['id'], description='x',
                                     topics='[{"topic":"cmd/#","access":"read"}]'))
        self.assertTrue(r['status'], r)
        self.assertIn('user greenhouse-01\ntopic read cmd/#', core.read_text(core.ACL_FILE))

        self.assertTrue(self.p.set_device_enabled(Get(id=dev['id'], enabled='0'))['status'])
        self.assertNotIn('greenhouse-01', core.read_text(core.PASSWD_FILE))

        r = self.p.reset_password(Get(id=dev['id']))
        self.assertNotEqual(r['data']['password'], creds['password'])

        self.assertTrue(self.p.delete_device(Get(id=dev['id']))['status'])
        self.assertEqual(self.p.list_devices(Get())['data'], [])

    def test_free_limit(self):
        for i in range(core.FREE_DEVICE_LIMIT):
            self.assertTrue(self.p.add_device(Get(username='dev%02d' % i))['status'])
        r = self.p.add_device(Get(username='one-too-many'))
        self.assertFalse(r['status'])
        self.assertIn('free edition', r['msg'])

    def test_rejects_acl_injection(self):
        r = self.p.add_device(Get(username='evil', topics='[{"topic":"a\\nuser x","access":"read"}]'))
        self.assertFalse(r['status'])
        r = self.p.add_device(Get(username='evil\nuser x'))
        self.assertFalse(r['status'])

    def test_messages_prefix_filter(self):
        conn = core.db_connect()
        t = time.time()
        conn.executemany('INSERT INTO messages(topic, payload, qos, retain, ts) VALUES (?,?,?,?,?)', [
            ('devices/a/temp', b'21', 0, 0, t), ('devices/ab/temp', b'22', 0, 0, t),
            ('devices/a', b'x', 0, 0, t), ('dev_ces/a/x', b'y', 0, 0, t)])
        conn.commit()
        conn.close()
        topics = sorted(m['topic'] for m in self.p.get_messages(Get(prefix='devices/a'))['data'])
        self.assertEqual(topics, ['devices/a', 'devices/a/temp'])
        self.assertEqual(len(self.p.get_messages(Get(prefix=''))['data']), 4)

    def test_publish_rejects_wildcards(self):
        for bad in ('a/#', 'a/+/b', '$SYS/x', ''):
            self.assertFalse(self.p.publish(Get(topic=bad, payload='x'))['status'], bad)


if __name__ == '__main__':
    unittest.main()
