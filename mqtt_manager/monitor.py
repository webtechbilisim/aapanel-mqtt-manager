# coding: utf-8
"""
Background monitor for the aaPanel MQTT Manager (systemd: aapanel-mqtt-monitor).

- Subscribes to `#` and `$SYS/#` on the local listener as the internal
  monitor user: feeds the live topic viewer, broker statistics and the rule engine.
- Device online state: Mosquitto log (connect / disconnect lines) or EMQX
  client event messages ($SYS/brokers/+/clients/+/connected|disconnected).
- EMQX only: serves the HTTP auth / ACL endpoint on 127.0.0.1.
- Raises "device X has been offline for N minutes" alerts and recovery notices.
- Runs rules: MySQL storage, webhooks, republish, alerts.
- Watches the panel's certificate for the TLS site and re-applies it after renewal.
"""
import json
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PLUGIN_DIR)

import mqtt_core as core  # noqa: E402
import notifier  # noqa: E402
import rules as rules_mod  # noqa: E402
import emqx  # noqa: E402

import paho.mqtt.client as mqtt  # noqa: E402

FLUSH_INTERVAL = 2
ALERT_INTERVAL = 30
STATS_INTERVAL = 10
RULES_INTERVAL = 3
CERT_INTERVAL = 3600
MAX_TOPICS = 5000
MAX_LOG_BYTES = 20 * 1024 * 1024
LOG_STATE_FILE = os.path.join(core.DATA_DIR, 'logpos.json')

SYS_KEYS = (
    'version', 'uptime', 'clients/connected', 'clients/total', 'clients/maximum',
    'messages/received', 'messages/sent', 'messages/stored', 'subscriptions/count',
    'retained messages/count', 'bytes/received', 'bytes/sent',
    'load/messages/received/1min', 'load/messages/sent/1min',
    'load/bytes/received/1min', 'load/bytes/sent/1min', 'heap/current',
)

log = logging.getLogger('mqtt_monitor')


def setup_logging():
    core.ensure_dirs()
    handler = logging.handlers.RotatingFileHandler(core.MONITOR_LOG, maxBytes=2 * 1024 * 1024, backupCount=2)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(handler)
    log.addHandler(logging.StreamHandler(sys.stdout))
    log.setLevel(logging.INFO)


def make_client(client_id):
    try:  # paho-mqtt >= 2.0
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id, clean_session=True)
    except AttributeError:  # paho-mqtt 1.x
        return mqtt.Client(client_id=client_id, clean_session=True)


class Monitor(object):
    def __init__(self, start_workers=True):
        self.running = True
        self.exit_code = 0
        self.lock = threading.Lock()
        self.cfg = core.load_config()
        self.cfg_mtime = self._cfg_mtime()
        self.broker = self.cfg.get('broker', 'mosquitto')
        self.conn = core.db_connect()
        self.client = None
        self.client_users = {}      # client_id -> username (from connect events)
        self.topic_buf = {}         # topic -> [payload, qos, retain, count_delta, ts]
        self.msg_buf = []
        self.activity = {}          # username -> (ts, offline_payload)
        self.conn_events = []       # EMQX connect/disconnect events (from the MQTT thread)
        self.sys_stats = {}
        self.known_topics = None
        self.rules_sig = None
        self.log_inode, self.log_pos = self._load_log_state()
        self.auth_server = None

        get_cfg = lambda: self.cfg  # noqa: E731
        self.mysql = rules_mod.MySQLSink(get_cfg, lambda rid, text: self.engine.error(rid, text), log)
        self.workers = rules_mod.Workers(log) if start_workers else None
        self.engine = rules_mod.RuleEngine(self.publish, self.notify, self.mysql, self.workers, get_cfg, log)

    # ------------------------------------------------------------------ util
    def _cfg_mtime(self):
        try:
            return os.path.getmtime(core.CONFIG_FILE)
        except OSError:
            return 0

    def _device_names(self):
        return {r['username'] for r in self.conn.execute('SELECT username FROM devices')}

    def publish(self, topic, payload, qos=0, retain=False):
        if not (self.client and self.client.is_connected()):
            raise RuntimeError('monitor is not connected to the broker')
        self.client.publish(topic, payload, qos, retain)

    def notify(self, title, body, extra=None):
        results = notifier.notify(self.cfg, title, body, extra)
        for ch, ok, detail in results:
            (log.info if ok else log.warning)('alert %s via %s: %s', title, ch, detail)
        if not results:
            log.info('alert (no channel configured): %s', title)
        return results

    # ------------------------------------------------------------------ MQTT
    def start_mqtt(self):
        self.client = make_client('aapanel-monitor')
        self.client.username_pw_set(core.MONITOR_USER, self.cfg.get('monitor_password', ''))
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = lambda c, u, rc: log.warning('MQTT disconnected (rc=%s)', rc)
        self.client.reconnect_delay_set(1, 30)
        self.client.connect_async('127.0.0.1', int(self.cfg.get('plain_port') or 1883), keepalive=60)
        self.client.loop_start()

    def restart_mqtt(self):
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
        self.start_mqtt()

    def on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            log.error('MQTT connect refused (rc=%s). Monitor credentials out of sync? Run "apply".', rc)
            return
        log.info('Connected to broker (%s)', self.broker)
        client.subscribe([('#', 0), ('$SYS/#', 0)])

    def on_message(self, client, userdata, msg):
        topic = msg.topic
        ts = time.time()
        payload = bytes(msg.payload)
        if topic.startswith('$SYS/'):
            self._on_sys(topic, payload)
            return
        try:
            self.engine.process(topic, payload, msg.qos, msg.retain, ts)
        except Exception:
            log.exception('rule engine error')
        with self.lock:
            user = core.device_from_topic(topic)
            if user:
                offline = topic == 'devices/%s/status' % user and core.is_offline_payload(payload)
                self.activity[user] = (int(ts), offline)
            if not self.cfg.get('capture_messages', True):
                return
            stored = payload[:max(256, int(self.cfg.get('payload_max_bytes', 2048)))]
            entry = self.topic_buf.get(topic)
            if entry:
                entry[0], entry[1], entry[2], entry[4] = stored, msg.qos, int(msg.retain), int(ts)
                entry[3] += 1
            else:
                self.topic_buf[topic] = [stored, msg.qos, int(msg.retain), 1, int(ts)]
            self.msg_buf.append((topic, stored, msg.qos, int(msg.retain), ts))
            limit = int(self.cfg.get('message_buffer', 300))
            if len(self.msg_buf) > limit:
                del self.msg_buf[:-limit]

    def _on_sys(self, topic, payload):
        if self.broker == 'emqx':
            ev = core.parse_emqx_event(topic, payload)
            if ev:
                with self.lock:
                    self.conn_events.append(ev)
                return
            key = emqx.emqx_stat_key(topic)
        else:
            key = topic[len('$SYS/broker/'):] if topic.startswith('$SYS/broker/') else None
            key = key if key in SYS_KEYS else None
        if key:
            self.sys_stats[key] = payload.decode('utf-8', 'replace')

    # ------------------------------------------------------------------ DB flush
    def flush(self):
        with self.lock:
            topics, self.topic_buf = self.topic_buf, {}
            msgs, self.msg_buf = self.msg_buf, []
            activity, self.activity = self.activity, {}
            events, self.conn_events = self.conn_events, []
        if events:
            devices = self._device_names()
            for ev in events:
                self.handle_event(ev, devices)
        if not (topics or msgs or activity or events):
            return
        c = self.conn
        if self.known_topics is None:
            self.known_topics = {r[0] for r in c.execute('SELECT topic FROM topics')}
        for topic, (payload, qos, retain, delta, ts) in topics.items():
            if topic in self.known_topics:
                c.execute('UPDATE topics SET payload=?, qos=?, retain=?, count=count+?, updated_at=? WHERE topic=?',
                          (payload, qos, retain, delta, ts, topic))
            elif len(self.known_topics) < MAX_TOPICS:
                c.execute('INSERT INTO topics(topic, payload, qos, retain, count, updated_at) VALUES (?,?,?,?,?,?)',
                          (topic, payload, qos, retain, delta, ts))
                self.known_topics.add(topic)
        if msgs:
            c.executemany('INSERT INTO messages(topic, payload, qos, retain, ts) VALUES (?,?,?,?,?)', msgs)
            keep = int(self.cfg.get('message_buffer', 300))
            c.execute('DELETE FROM messages WHERE id <= (SELECT MAX(id) - ? FROM messages)', (keep,))
        for user, (ts, offline) in activity.items():
            if offline:
                self._set_status(user, 'offline', ts, reason='LWT')
            else:
                c.execute('UPDATE devices SET last_seen=MAX(last_seen, ?) WHERE username=?', (ts, user))
        c.commit()
        if self.known_topics is not None and not c.execute('SELECT 1 FROM topics LIMIT 1').fetchone():
            self.known_topics = set()   # cleared from the panel

    def _set_status(self, user, status, ts, ip=None, client_id=None, reason=''):
        row = self.conn.execute('SELECT status FROM devices WHERE username=?', (user,)).fetchone()
        if not row:
            return
        fields, args = ['status=?', 'last_seen=MAX(last_seen, ?)'], [status, ts]
        if ip is not None:
            fields.append('last_ip=?')
            args.append(ip)
        if client_id is not None:
            fields.append('client_id=?')
            args.append(client_id)
        args.append(user)
        self.conn.execute('UPDATE devices SET %s WHERE username=?' % ', '.join(fields), args)
        if row['status'] != status:
            core.add_event(self.conn, status, user, reason)

    # ------------------------------------------------------------------ connection events
    def handle_event(self, ev, devices):
        if ev['type'] == 'broker':
            # broker (re)started or stopped: every client is gone
            self.client_users.clear()
            self.conn.execute("UPDATE devices SET status='offline', last_seen=MAX(last_seen, ?) "
                              "WHERE status='online'", (ev['ts'],))
            core.add_event(self.conn, 'broker_' + ev['state'])
            return
        if ev['type'] == 'connect':
            user = ev['username']
            self.client_users[ev['client_id']] = user
            if user in devices:
                self._set_status(user, 'online', ev['ts'], ip=ev['ip'], client_id=ev['client_id'])
        elif ev['type'] == 'disconnect':
            user = self.client_users.pop(ev['client_id'], None) or ev.get('username')
            if not user and ev['client_id'] in devices:
                user = ev['client_id']   # recommended setup: client_id == username
            if user in devices:
                self._set_status(user, 'offline', ev['ts'])
        elif ev['type'] == 'auth_fail':
            core.add_event(self.conn, 'auth_failed', '', 'client_id=%s' % ev['client_id'])

    def handle_log_line(self, line, devices):
        ev = core.parse_log_line(line)
        if ev:
            self.handle_event(ev, devices)

    # ------------------------------------------------------------------ Mosquitto log
    def _load_log_state(self):
        try:
            st = json.loads(core.read_text(LOG_STATE_FILE) or '{}')
            return st.get('inode'), int(st.get('pos', 0))
        except ValueError:
            return None, 0

    def _save_log_state(self):
        core.write_text(LOG_STATE_FILE, json.dumps({'inode': self.log_inode, 'pos': self.log_pos}), 0o600)

    def tail_log(self):
        try:
            st = os.stat(core.BROKER_LOG)
        except OSError:
            return
        if st.st_ino != self.log_inode or st.st_size < self.log_pos:
            self.log_inode, self.log_pos = st.st_ino, 0   # rotated / truncated / first run
        if st.st_size == self.log_pos:
            return
        devices = self._device_names()
        with open(core.BROKER_LOG, 'rb') as f:
            f.seek(self.log_pos)
            data = f.read(4 * 1024 * 1024)
            last_nl = data.rfind(b'\n')
            if last_nl < 0:
                return
            data = data[:last_nl + 1]
            self.log_pos += len(data)
        for raw in data.decode('utf-8', 'replace').splitlines():
            self.handle_log_line(raw, devices)
        self.conn.commit()
        self._save_log_state()
        if self.log_pos > MAX_LOG_BYTES:
            self.truncate_log()

    def truncate_log(self):
        """Keep the last 1 MB in mosquitto.log.1 and empty the live log.
        Mosquitto opens the log in append mode, so truncating in place is safe."""
        try:
            with open(core.BROKER_LOG, 'rb') as f:
                f.seek(-1024 * 1024, 2)
                tail = f.read()
            with open(core.BROKER_LOG + '.1', 'wb') as f:
                f.write(tail)
            with open(core.BROKER_LOG, 'r+b') as f:
                f.truncate(0)
            self.log_pos = 0
            self._save_log_state()
            log.info('Broker log truncated')
        except OSError as e:
            log.warning('Log truncate failed: %s', e)

    # ------------------------------------------------------------------ rules
    def reload_rules_if_changed(self):
        sig = tuple(self.conn.execute('SELECT COUNT(*), COALESCE(MAX(updated_at), 0), '
                                      'COALESCE(SUM(enabled), 0) FROM rules').fetchone())
        if sig != self.rules_sig:
            self.rules_sig = sig
            self.engine.load(self.conn.execute('SELECT * FROM rules').fetchall())

    def write_rule_stats(self):
        stats = self.engine.snapshot_stats()
        for rid, s in stats.items():
            self.conn.execute('UPDATE rules SET stats=? WHERE id=?', (json.dumps(s), rid))
        if stats:
            self.conn.commit()

    # ------------------------------------------------------------------ alerts
    def check_alerts(self):
        threshold = int(self.cfg.get('offline_minutes', 10)) * 60
        t = core.now()
        rows = self.conn.execute('SELECT * FROM devices WHERE enabled=1').fetchall()
        for d in rows:
            user = d['username']
            if d['status'] != 'online' and d['last_seen'] and not d['alerted'] and t - d['last_seen'] >= threshold:
                minutes = (t - d['last_seen']) // 60
                title = '[MQTT] %s is offline' % user
                body = 'Device "%s" has been offline for %d minutes.\nLast seen: %s\nLast IP: %s' % (
                    user, minutes, time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(d['last_seen'])),
                    d['last_ip'] or '-')
                self.notify(title, body, {'device': user, 'state': 'offline'})
                self.conn.execute('UPDATE devices SET alerted=1 WHERE id=?', (d['id'],))
                core.add_event(self.conn, 'offline_alert', user, '%d min' % minutes)
            elif d['status'] == 'online' and d['alerted']:
                self.notify('[MQTT] %s is back online' % user, 'Device "%s" reconnected.' % user,
                            {'device': user, 'state': 'online'})
                self.conn.execute('UPDATE devices SET alerted=0 WHERE id=?', (d['id'],))
                core.add_event(self.conn, 'recovery_alert', user)
        self.conn.commit()

    # ------------------------------------------------------------------ misc
    def write_stats(self):
        online = self.conn.execute("SELECT COUNT(*) FROM devices WHERE status='online'").fetchone()[0]
        data = {'updated': core.now(), 'broker': self.broker, 'sys': dict(self.sys_stats),
                'devices_online': online, 'mqtt_connected': bool(self.client and self.client.is_connected()),
                'mysql_dropped': self.mysql.dropped}
        core.write_text(core.STATS_FILE, json.dumps(data), 0o640)

    def check_cert(self):
        cfg = self.cfg
        if not (cfg.get('tls_enabled') and cfg.get('tls_site')):
            return
        src_cert, src_key = core.panel_cert_paths(cfg['tls_site'])
        dst_cert, dst_key = core.cert_paths()
        if not os.path.isfile(src_cert):
            return
        if core.file_digest(src_cert) != core.file_digest(dst_cert) or \
                core.file_digest(src_key) != core.file_digest(dst_key):
            log.info('Certificate for %s changed (renewal), re-applying broker config', cfg['tls_site'])
            r = subprocess.run([sys.executable, os.path.join(PLUGIN_DIR, 'mqtt_manager_main.py'), 'apply'],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
            log.info('apply: %s', r.stdout.decode('utf-8', 'replace').strip())
            core.add_event(self.conn, 'cert_renewed', '', cfg['tls_site'])
            self.conn.commit()

    def reload_config_if_changed(self):
        m = self._cfg_mtime()
        if m == self.cfg_mtime:
            return
        old = self.cfg
        self.cfg, self.cfg_mtime = core.load_config(), m
        log.info('Config reloaded')
        if self.cfg.get('broker') != self.broker:
            log.info('Broker changed to %s, restarting monitor', self.cfg.get('broker'))
            self.exit_code = 3      # systemd Restart=always brings us back
            self.running = False
            return
        if old.get('monitor_password') != self.cfg.get('monitor_password') or \
                old.get('plain_port') != self.cfg.get('plain_port'):
            self.restart_mqtt()

    # ------------------------------------------------------------------ loop
    def run(self):
        log.info('Monitor starting (broker %s, data dir %s)', self.broker, core.DATA_DIR)
        if self.broker == 'emqx':
            self.auth_server = emqx.AuthServer(lambda: self.cfg, log)
            self.auth_server.start()
        self.mysql.start()
        self.start_mqtt()
        last = {'flush': 0, 'alert': 0, 'stats': 0, 'cert': 0, 'rules': 0}
        while self.running:
            t = time.time()
            try:
                self.reload_config_if_changed()
                if t - last['rules'] >= RULES_INTERVAL:
                    self.reload_rules_if_changed()
                    last['rules'] = t
                if self.broker == 'mosquitto':
                    self.tail_log()
                if t - last['flush'] >= FLUSH_INTERVAL:
                    self.flush()
                    last['flush'] = t
                if t - last['alert'] >= ALERT_INTERVAL:
                    self.check_alerts()
                    last['alert'] = t
                if t - last['stats'] >= STATS_INTERVAL:
                    self.write_stats()
                    self.write_rule_stats()
                    last['stats'] = t
                if t - last['cert'] >= CERT_INTERVAL:
                    self.check_cert()
                    last['cert'] = t
            except Exception:
                log.exception('monitor loop error')
                time.sleep(5)
            time.sleep(1)
        self.flush()
        self.mysql.running = False
        if self.client:
            self.client.loop_stop()
        if self.auth_server:
            self.auth_server.stop()
        log.info('Monitor stopped')

    def stop(self, *_):
        self.running = False


def main():
    setup_logging()
    m = Monitor()
    signal.signal(signal.SIGTERM, m.stop)
    signal.signal(signal.SIGINT, m.stop)
    m.run()
    sys.exit(m.exit_code)


if __name__ == '__main__':
    main()
