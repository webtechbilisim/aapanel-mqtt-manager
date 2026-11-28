# coding: utf-8
"""
MQTT Manager self-test. Run on the aaPanel server as root:

    /www/server/panel/pyenv/bin/python /www/server/panel/plugin/mqtt_manager/selftest.py

It creates a temporary device and rule, checks authentication, ACLs, the
monitor service, rules, TLS, WSS and MySQL, removes everything it created and
prints a Markdown summary you can paste into a compatibility report:
https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new?template=compatibility_report.yml

Options:
    --keep         keep the temporary device and rule (for debugging)
    --send-alert   also send a test notification through the configured channels
"""
import json
import os
import platform
import re
import socket
import ssl
import subprocess
import sys
import threading
import time

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PLUGIN_DIR)

import mqtt_core as core  # noqa: E402

RESULTS = []          # (name, status, detail)
ICON = {'ok': '✅', 'warn': '⚠️', 'fail': '❌', 'skip': '➖'}
RUN_ID = core.random_password(6).lower()


class Get(object):
    def __init__(self, **kw):
        self.__dict__.update(kw)


def record(name, status, detail=''):
    RESULTS.append((name, status, detail))
    print('%s %-34s %s' % (ICON[status], name, detail))


def run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        return r.returncode, r.stdout.decode('utf-8', 'replace').strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


# --------------------------------------------------------------------------
# environment
# --------------------------------------------------------------------------
def aapanel_version():
    try:
        import public  # noqa
        if hasattr(public, 'version'):
            return str(public.version())
    except Exception:
        pass
    m = re.search(r"g\.version\s*=\s*['\"]([^'\"]+)", core.read_text('/www/server/panel/class/common.py'))
    return m.group(1) if m else 'unknown'


def os_name():
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)', core.read_text('/etc/os-release'), re.M)
    return m.group(1) if m else platform.platform()


def broker_version(broker):
    if broker == 'emqx':
        code, out = run(['emqx', 'ctl', 'broker'])
        m = re.search(r'version\s*:\s*(\S+)', out)
        return 'EMQX ' + (m.group(1) if m else '?')
    code, out = run(['mosquitto', '-h'])
    m = re.search(r'mosquitto version (\S+)', out)
    return 'mosquitto ' + (m.group(1) if m else '?')


# --------------------------------------------------------------------------
# MQTT helpers
# --------------------------------------------------------------------------
def make_client(client_id):
    import paho.mqtt.client as mqtt
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id, clean_session=True)
    except AttributeError:
        return mqtt.Client(client_id=client_id, clean_session=True)


class Session(object):
    """Connect, remember the CONNACK code and collect messages."""

    def __init__(self, username, password, host='127.0.0.1', port=1883, tls=False, client_id=None, timeout=8):
        self.rc = None
        self.messages = []
        self.connected = threading.Event()
        self.c = make_client(client_id or '%s-st-%s' % (username, RUN_ID))
        self.c.username_pw_set(username, password)
        if tls:
            self.c.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        self.c.on_connect = self._on_connect
        self.c.on_message = lambda c, u, m: self.messages.append((m.topic, bytes(m.payload)))
        self.c.reconnect_delay_set(30, 60)   # do not hammer the broker after a refused login
        self.c.connect(host, port, 30)
        self.c.loop_start()
        self.connected.wait(timeout)

    def _on_connect(self, client, userdata, flags, rc):
        self.rc = int(rc)
        self.connected.set()

    def wait_for(self, topic, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            for t, p in self.messages:
                if t == topic:
                    return p
            time.sleep(0.2)
        return None

    def close(self):
        try:
            self.c.disconnect()
            self.c.loop_stop()
        except Exception:
            pass


def device_status(username):
    conn = core.db_connect()
    try:
        row = conn.execute('SELECT status FROM devices WHERE username=?', (username,)).fetchone()
        return row['status'] if row else None
    finally:
        conn.close()


def wait_status(username, wanted, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if device_status(username) == wanted:
            return True
        time.sleep(1)
    return False


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
def main():
    keep = '--keep' in sys.argv
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        print('Run as root.')
        return 2
    try:
        import paho.mqtt.client  # noqa
    except ImportError:
        print('paho-mqtt is missing in this Python. Use /www/server/panel/pyenv/bin/python or reinstall the plugin.')
        return 2

    import mqtt_manager_main as plugin
    p = plugin.mqtt_manager_main()
    cfg = core.load_config()
    broker = cfg.get('broker', 'mosquitto')
    env = {'plugin': plugin.VERSION, 'aapanel': aapanel_version(), 'os': os_name(),
           'broker': broker_version(broker), 'python': platform.python_version()}
    print('MQTT Manager self-test  plugin %(plugin)s · aaPanel %(aapanel)s · %(os)s · %(broker)s\n' % env)

    # services ------------------------------------------------------------
    for svc in (broker, core.MONITOR_SERVICE):
        code, out = run(['systemctl', 'is-active', svc])
        record('service %s' % svc, 'ok' if out == 'active' else 'fail', out)
    try:
        stats = json.loads(core.read_text(core.STATS_FILE) or '{}')
        age = core.now() - int(stats.get('updated', 0))
        if age < 60 and stats.get('mqtt_connected'):
            record('monitor connected to broker', 'ok', 'stats %ds old' % age)
        else:
            record('monitor connected to broker', 'fail',
                   'stats %ds old, mqtt_connected=%s (see Logs > Monitor log)' % (age, stats.get('mqtt_connected')))
    except ValueError:
        record('monitor connected to broker', 'fail', 'stats.json unreadable')

    code, out = run([core.NGINX_BIN, '-t'])
    record('nginx -t', 'ok' if code == 0 else 'warn', '' if code == 0 else (out.splitlines() or [''])[-1])

    # temporary device ----------------------------------------------------
    dev = 'selftest-%s' % RUN_ID
    created = p.add_device(Get(username=dev, description='temporary, created by selftest.py', topics=''))
    if not created.get('status'):
        record('create device', 'fail', created.get('msg'))
        return summary(env)
    record('create device', 'ok', dev)
    password = created['data']['password']
    rule_id = None
    port = int(cfg.get('plain_port') or 1883)
    time.sleep(2)   # Mosquitto reload

    watcher = None
    try:
        s = Session(dev, 'wrong-password', port=port, client_id=dev + '-bad')
        record('wrong password rejected', 'ok' if s.rc not in (None, 0) else 'fail', 'CONNACK rc=%s' % s.rc)
        s.close()

        watcher = Session(core.MONITOR_USER, cfg['monitor_password'], port=port)
        watcher.c.subscribe([('selftest/#', 0), ('devices/%s/#' % dev, 0)])

        s = Session(dev, password, port=port, client_id=dev)
        if s.rc != 0:
            record('device login', 'fail', 'CONNACK rc=%s' % s.rc)
            return summary(env)
        record('device login', 'ok')

        # own topic round trip
        s.c.subscribe('devices/%s/echo' % dev, 1)
        time.sleep(1)
        s.c.publish('devices/%s/echo' % dev, b'ping', 1)
        record('publish/subscribe own topic', 'ok' if s.wait_for('devices/%s/echo' % dev) == b'ping' else 'fail')

        # ACL: write outside the allowed area must not arrive
        s.c.publish('selftest/foreign/%s' % RUN_ID, b'should-be-denied', 1)
        leaked = watcher.wait_for('selftest/foreign/%s' % RUN_ID, timeout=3)
        record('ACL blocks foreign topics', 'fail' if leaked else 'ok', 'message leaked!' if leaked else '')

        # monitor status tracking
        record('monitor sees device online', 'ok' if wait_status(dev, 'online') else 'fail',
               'status=%s' % device_status(dev))

        # rule engine
        rule = {'name': 'selftest %s' % RUN_ID, 'topic': 'devices/%s/rule-in' % dev,
                'conditions': [{'path': 'v', 'op': '>', 'value': '5'}],
                'actions': [{'type': 'republish', 'topic': 'selftest/rule-out/%s' % RUN_ID,
                             'payload': 'got {json.v}', 'qos': 0, 'retain': False}]}
        r = p.save_rule(Get(rule=json.dumps(rule)))
        conn = core.db_connect()
        row = conn.execute('SELECT id FROM rules WHERE name=?', (rule['name'],)).fetchone()
        conn.close()
        rule_id = row['id'] if row else None
        if not r.get('status') or not rule_id:
            record('rule engine (republish)', 'fail', r.get('msg'))
        else:
            time.sleep(5)   # monitor reloads rules every 3 s
            s.c.publish('devices/%s/rule-in' % dev, b'{"v": 3}', 1)
            s.c.publish('devices/%s/rule-in' % dev, b'{"v": 7}', 1)
            out = watcher.wait_for('selftest/rule-out/%s' % RUN_ID, timeout=8)
            record('rule engine (republish)', 'ok' if out == b'got 7' else 'fail', 'received %r' % out)

        s.close()
        record('monitor sees device offline', 'ok' if wait_status(dev, 'offline') else 'fail',
               'status=%s' % device_status(dev))

        # TLS -----------------------------------------------------------------
        if cfg.get('tls_enabled'):
            cert = core.cert_paths()[0]
            try:
                not_after = ssl._ssl._test_decode_cert(cert)['notAfter']
                days = int((ssl.cert_time_to_seconds(not_after) - time.time()) / 86400)
                record('TLS certificate', 'ok' if days > 7 else 'warn', '%s, expires in %d days' % (cfg['tls_site'], days))
            except Exception as e:
                record('TLS certificate', 'warn', str(e))
            try:
                t = Session(dev, password, host=cfg['tls_site'], port=int(cfg['tls_port']), tls=True,
                            client_id=dev + '-tls', timeout=10)
                record('mqtts:// login via %s:%s' % (cfg['tls_site'], cfg['tls_port']),
                       'ok' if t.rc == 0 else 'fail', 'CONNACK rc=%s' % t.rc)
                t.close()
            except Exception as e:
                record('mqtts:// login', 'fail', '%s (DNS / firewall / hairpin NAT?)' % e)
        else:
            record('mqtts://', 'skip', 'not enabled (TLS & WSS tab)')

        # WSS -----------------------------------------------------------------
        if cfg.get('ws_enabled'):
            record('wss:// handshake', *wss_check(cfg['ws_site'], cfg['ws_path']))
        else:
            record('wss://', 'skip', 'not enabled')

        # MySQL ---------------------------------------------------------------
        if cfg['mysql'].get('user') and cfg['mysql'].get('database'):
            r = p.test_mysql(Get())
            record('MySQL connection', 'ok' if r.get('status') else 'fail', r.get('msg'))
        else:
            record('MySQL', 'skip', 'not configured (Database tab)')

        # alerts --------------------------------------------------------------
        import notifier
        channels = cfg.get('alert_panel_channels') or []
        extra = [n for n, k in (('webhook', 'alert_webhook'), ('telegram', 'alert_telegram_token')) if cfg.get(k)]
        if '--send-alert' in sys.argv:
            res = notifier.notify(cfg, '[MQTT Manager] self-test', 'Test notification from selftest.py')
            for ch, ok, detail in res:
                record('alert via %s' % ch, 'ok' if ok else 'fail', detail)
            if not res:
                record('alerts', 'warn', 'no channel configured')
        else:
            record('alert channels', 'ok' if channels or extra else 'warn',
                   'configured: %s; available in panel: %s (add --send-alert to test delivery)' % (
                       ', '.join(channels + extra) or 'none', ', '.join(notifier.available_panel_channels()) or 'none'))
    finally:
        if watcher:
            watcher.close()
        if not keep:
            if rule_id:
                p.delete_rule(Get(id=rule_id))
            conn = core.db_connect()
            row = conn.execute('SELECT id FROM devices WHERE username=?', (dev,)).fetchone()
            conn.close()
            if row:
                p.delete_device(Get(id=row['id']))
            print('\nTemporary device and rule removed.')
    return summary(env)


def wss_check(site, path):
    key = 'c2VsZnRlc3QtbXF0dC1tZ3I='
    req = ('GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
           'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: mqtt\r\n\r\n') % (path, site, key)
    try:
        raw = socket.create_connection((site, 443), timeout=8)
        tls = ssl.create_default_context().wrap_socket(raw, server_hostname=site)
        tls.sendall(req.encode())
        status = tls.recv(4096).decode('latin-1').split('\r\n', 1)[0]
        tls.close()
        return ('ok' if ' 101 ' in status else 'fail'), 'wss://%s%s → %s' % (site, path, status)
    except Exception as e:
        return 'fail', 'wss://%s%s: %s' % (site, path, e)


def summary(env):
    fails = [r for r in RESULTS if r[1] == 'fail']
    warns = [r for r in RESULTS if r[1] == 'warn']
    verdict = '❌ broken' if fails else ('⚠️ works with issues' if warns else '✅ works')
    print('\n' + '=' * 70)
    print('Paste the block below into a compatibility report:')
    print('https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new?template=compatibility_report.yml')
    print('=' * 70 + '\n')
    print('**Self-test:** %s  ' % verdict)
    print('Plugin %(plugin)s · aaPanel %(aapanel)s · %(os)s · %(broker)s · Python %(python)s\n' % env)
    print('| Check | Result | Detail |')
    print('|---|---|---|')
    for name, status, detail in RESULTS:
        print('| %s | %s | %s |' % (name, ICON[status], str(detail).replace('|', '/')))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
