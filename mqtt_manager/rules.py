# coding: utf-8
"""
Rule engine for the MQTT Manager.

A rule = topic filter + optional conditions (AND) + one or more actions:

    mysql      store the message in a MySQL table (table and columns are created automatically)
    webhook    HTTP POST the message as JSON (e.g. to a PHP / Node app on the same server)
    republish  publish a (templated) message to another topic
    alert      send a notification through the configured alert channels (with cooldown)

The panel validates rules with `normalize_rule`; the monitor runs them with
`RuleEngine`. Validation, conditions, templates and SQL generation are pure
functions and unit tested.
"""
import datetime
import hashlib
import hmac
import json
import queue
import re
import threading
import time
import urllib.request

import mqtt_core as core

ACTION_TYPES = ('mysql', 'webhook', 'republish', 'alert')
OPS = ('>', '>=', '<', '<=', '==', '!=', 'contains', 'exists', 'not_exists')
SPECIAL_PATHS = ('', 'payload', 'topic', 'device')
TABLE_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
COLUMN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
PATH_RE = re.compile(r'^[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)*$')
RESERVED_COLUMNS = ('id', 'received_at', 'topic', 'device', 'payload', 'qos', 'retained')
MAX_ACTIONS_PER_SECOND = 200


class _Missing(object):
    def __repr__(self):
        return 'MISSING'


MISSING = _Missing()


# --------------------------------------------------------------------------
# Message context
# --------------------------------------------------------------------------
class Message(object):
    __slots__ = ('topic', 'payload', 'qos', 'retain', 'ts', '_text', '_json')

    def __init__(self, topic, payload, qos=0, retain=False, ts=None):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else str(payload).encode('utf-8')
        self.qos = int(qos)
        self.retain = bool(retain)
        self.ts = ts if ts is not None else time.time()
        self._text = None
        self._json = MISSING

    @property
    def text(self):
        if self._text is None:
            self._text = self.payload.decode('utf-8', 'replace')
        return self._text

    @property
    def json(self):
        if self._json is MISSING:
            try:
                self._json = json.loads(self.text)
            except ValueError:
                self._json = None
        return self._json

    @property
    def device(self):
        return core.device_from_topic(self.topic) or ''

    def as_dict(self):
        return {'topic': self.topic, 'payload': self.text, 'json': self.json, 'qos': self.qos,
                'retain': self.retain, 'device': self.device, 'ts': round(self.ts, 3)}


def get_path(data, path):
    """'a.b.0.c' lookup in parsed JSON; MISSING if absent."""
    cur = data
    for part in path.split('.'):
        if isinstance(cur, dict):
            if part not in cur:
                return MISSING
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return MISSING
        else:
            return MISSING
    return cur


def resolve(msg, path):
    if path in ('', 'payload'):
        return msg.text
    if path == 'topic':
        return msg.topic
    if path == 'device':
        return msg.device
    data = msg.json
    if data is None:
        return MISSING
    return get_path(data, path)


def to_str(v):
    if v is True:
        return 'true'
    if v is False:
        return 'false'
    if v is None:
        return 'null'
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(',', ':'))
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _num(v):
    if isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def eval_condition(cond, msg):
    actual = resolve(msg, cond['path'])
    op, value = cond['op'], cond.get('value', '')
    if op == 'exists':
        return actual is not MISSING
    if op == 'not_exists':
        return actual is MISSING
    if actual is MISSING:
        return False
    if op in ('>', '>=', '<', '<='):
        a, b = _num(actual), _num(value)
        if a is None or b is None:
            return False
        return {'>': a > b, '>=': a >= b, '<': a < b, '<=': a <= b}[op]
    if op in ('==', '!='):
        a, b = _num(actual), _num(value)
        equal = (a == b) if (a is not None and b is not None) else (to_str(actual) == value)
        return equal if op == '==' else not equal
    if op == 'contains':
        return value in to_str(actual)
    return False


TEMPLATE_RE = re.compile(r'\{(payload|topic|device|ts|json(?:\.[A-Za-z0-9_\-]+)+)\}')


def render(template, msg):
    """Replace {payload} {topic} {device} {ts} {json.a.b} placeholders."""
    def repl(m):
        key = m.group(1)
        if key == 'payload':
            return msg.text
        if key == 'topic':
            return msg.topic
        if key == 'device':
            return msg.device
        if key == 'ts':
            return str(int(msg.ts))
        v = resolve(msg, key[5:])
        return '' if v is MISSING else to_str(v)
    return TEMPLATE_RE.sub(repl, template)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------
def _bool(v):
    return v is True or str(v).lower() in ('1', 'true', 'on', 'yes')


def normalize_rule(data):
    """Validate rule JSON from the panel. Returns (rule, error)."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None, 'Rule is not valid JSON.'
    if not isinstance(data, dict):
        return None, 'Rule must be an object.'
    name = str(data.get('name', '')).strip()[:100]
    if not name:
        return None, 'Give the rule a name.'
    topic = str(data.get('topic', '')).strip()
    err = core.validate_topic_filter(topic)
    if err:
        return None, 'Topic filter: %s' % err

    conditions = []
    for c in data.get('conditions') or []:
        path = str(c.get('path', '')).strip()
        op = str(c.get('op', '')).strip()
        value = str(c.get('value', ''))[:500]
        if op not in OPS:
            return None, 'Unknown condition operator "%s".' % op
        if path not in SPECIAL_PATHS and not PATH_RE.match(path):
            return None, 'Invalid field path "%s" (use e.g. temperature or data.temp).' % path
        conditions.append({'path': path, 'op': op, 'value': value})

    actions = []
    for a in data.get('actions') or []:
        t = a.get('type')
        if t == 'mysql':
            table = str(a.get('table', '')).strip()
            if not TABLE_RE.match(table):
                return None, 'MySQL table name must be letters, digits and "_" (max 64).'
            columns, names = [], set()
            for col in a.get('columns') or []:
                cname = str(col.get('name', '')).strip()
                cpath = str(col.get('path', '')).strip()
                ctype = col.get('type', 'text')
                if not COLUMN_RE.match(cname) or cname.lower() in RESERVED_COLUMNS:
                    return None, 'Invalid or reserved column name "%s".' % cname
                if cname.lower() in names:
                    return None, 'Duplicate column "%s".' % cname
                if not PATH_RE.match(cpath):
                    return None, 'Invalid JSON path "%s" for column %s.' % (cpath, cname)
                if ctype not in ('number', 'text'):
                    return None, 'Column type must be number or text.'
                names.add(cname.lower())
                columns.append({'name': cname, 'path': cpath, 'type': ctype})
            actions.append({'type': 'mysql', 'table': table, 'columns': columns})
        elif t == 'webhook':
            url = str(a.get('url', '')).strip()
            if not re.match(r'^https?://[^\s]+$', url):
                return None, 'Webhook URL must start with http:// or https://'
            actions.append({'type': 'webhook', 'url': url, 'secret': str(a.get('secret', '')).strip()[:200]})
        elif t == 'republish':
            target = str(a.get('topic', '')).strip()
            static = target.replace('{device}', 'x').replace('{topic}', 'x')
            err = core.validate_topic_name(static) if '{' not in static else None
            if err or not target:
                return None, 'Republish topic: %s' % (err or 'required')
            if '{' not in target and core.topic_matches(topic, target):
                return None, 'Republish topic matches the rule\'s own filter, which would create a loop.'
            qos = int(a.get('qos', 0) or 0)
            actions.append({'type': 'republish', 'topic': target,
                            'payload': str(a.get('payload', '{payload}') or '{payload}')[:4000],
                            'qos': qos if qos in (0, 1, 2) else 0, 'retain': _bool(a.get('retain'))})
        elif t == 'alert':
            try:
                cooldown = int(a.get('cooldown', 300))
            except (TypeError, ValueError):
                cooldown = 300
            actions.append({'type': 'alert',
                            'message': str(a.get('message', '') or 'Rule matched on {topic}: {payload}')[:1000],
                            'cooldown': max(0, min(cooldown, 86400))})
        else:
            return None, 'Unknown action type "%s".' % t
    if not actions:
        return None, 'Add at least one action.'
    return {'name': name, 'enabled': _bool(data.get('enabled', True)), 'topic': topic,
            'conditions': conditions, 'actions': actions}, None


# --------------------------------------------------------------------------
# MySQL helpers (pure SQL generation)
# --------------------------------------------------------------------------
def q(name):
    return '`%s`' % name.replace('`', '')


def create_table_sql(table, columns):
    cols = [
        '  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT',
        '  `received_at` DATETIME(3) NOT NULL',
        '  `topic` VARCHAR(512) NOT NULL',
        "  `device` VARCHAR(64) NOT NULL DEFAULT ''",
        '  `payload` MEDIUMTEXT',
        '  `qos` TINYINT NOT NULL DEFAULT 0',
        '  `retained` TINYINT NOT NULL DEFAULT 0',
    ]
    cols += ['  %s' % column_def(c) for c in columns]
    cols += ['  PRIMARY KEY (`id`)', '  KEY `idx_received_at` (`received_at`)',
             '  KEY `idx_device_time` (`device`, `received_at`)']
    return 'CREATE TABLE IF NOT EXISTS %s (\n%s\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' % (q(table), ',\n'.join(cols))


def column_def(col):
    return '%s %s NULL' % (q(col['name']), 'DOUBLE' if col['type'] == 'number' else 'VARCHAR(255)')


def insert_sql(table, columns):
    names = ['received_at', 'topic', 'device', 'payload', 'qos', 'retained'] + [c['name'] for c in columns]
    return 'INSERT INTO %s (%s) VALUES (%s)' % (q(table), ', '.join(q(n) for n in names),
                                                 ', '.join(['%s'] * len(names)))


def row_values(msg, columns):
    vals = [datetime.datetime.fromtimestamp(msg.ts), msg.topic[:512], msg.device[:64], msg.text,
            msg.qos, 1 if msg.retain else 0]
    for c in columns:
        v = resolve(msg, c['path'])
        if v is MISSING or v is None:
            vals.append(None)
        elif c['type'] == 'number':
            vals.append(_num(v))
        else:
            vals.append(to_str(v)[:255])
    return vals


def mysql_connect(mcfg, database=True):
    import pymysql
    kw = dict(host=mcfg.get('host') or '127.0.0.1', port=int(mcfg.get('port') or 3306),
              user=mcfg.get('user'), password=mcfg.get('password') or '', charset='utf8mb4',
              connect_timeout=5, read_timeout=30, write_timeout=30, autocommit=True)
    if database:
        kw['database'] = mcfg.get('database')
    return pymysql.connect(**kw)


class MySQLSink(threading.Thread):
    """Buffers rows and writes them in batches; creates tables/columns on demand."""

    def __init__(self, get_cfg, on_error, log):
        threading.Thread.__init__(self, name='mysql-sink', daemon=True)
        self.get_cfg = get_cfg
        self.on_error = on_error      # (rule_id, message)
        self.log = log
        self.lock = threading.Lock()
        self.buf = []                 # (rule_id, table, columns, values)
        self.conn = None
        self.conn_key = None
        self.ready = {}               # table -> set(column names)
        self.running = True
        self.dropped = 0

    def add(self, rule_id, table, columns, values):
        with self.lock:
            self.buf.append((rule_id, table, columns, values))
            if len(self.buf) > 20000:
                drop = len(self.buf) - 20000
                del self.buf[:drop]
                self.dropped += drop

    def _connection(self):
        mcfg = self.get_cfg().get('mysql') or {}
        key = json.dumps(mcfg, sort_keys=True)
        if self.conn is None or key != self.conn_key:
            self.close()
            if not (mcfg.get('user') and mcfg.get('database')):
                raise RuntimeError('MySQL is not configured (Rules > Database)')
            self.conn = mysql_connect(mcfg)
            self.conn_key, self.ready = key, {}
        return self.conn

    def _ensure_table(self, cur, table, columns):
        have = self.ready.get(table)
        if have is None:
            cur.execute(create_table_sql(table, columns))
            cur.execute('SELECT COLUMN_NAME FROM information_schema.COLUMNS '
                        'WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s', (table,))
            have = {r[0].lower() for r in cur.fetchall()}
            self.ready[table] = have
        for c in columns:
            if c['name'].lower() not in have:
                cur.execute('ALTER TABLE %s ADD COLUMN %s' % (q(table), column_def(c)))
                have.add(c['name'].lower())

    def flush(self):
        with self.lock:
            batch, self.buf = self.buf, []
        if not batch:
            return
        groups = {}
        for rule_id, table, columns, values in batch:
            key = (table, json.dumps(columns, sort_keys=True))
            groups.setdefault(key, {'rule': rule_id, 'columns': columns, 'rows': []})['rows'].append(values)
        try:
            conn = self._connection()
            with conn.cursor() as cur:
                for (table, _), g in groups.items():
                    try:
                        self._ensure_table(cur, table, g['columns'])
                        cur.executemany(insert_sql(table, g['columns']), g['rows'])
                    except Exception as e:
                        if self._is_connection_error(e):
                            raise
                        self.ready.pop(table, None)
                        self.on_error(g['rule'], 'MySQL: %s' % e)
        except Exception as e:
            self.close()
            # put rows back (oldest first) and retry next round
            with self.lock:
                self.buf[:0] = batch
            for g in groups.values():
                self.on_error(g['rule'], 'MySQL: %s' % e)
            time.sleep(3)

    @staticmethod
    def _is_connection_error(e):
        name = type(e).__name__
        return name in ('OperationalError', 'InterfaceError') and 'Unknown column' not in str(e)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None

    def run(self):
        while self.running:
            try:
                self.flush()
            except Exception as e:
                self.log.warning('mysql sink: %s', e)
            time.sleep(1)
        self.flush()


# --------------------------------------------------------------------------
# Webhooks / alerts (blocking work off the MQTT thread)
# --------------------------------------------------------------------------
def webhook_request(url, body, secret='', timeout=5):
    headers = {'Content-Type': 'application/json', 'User-Agent': 'aapanel-mqtt-manager'}
    if secret:
        sig = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
        headers['X-MQTT-Signature'] = 'sha256=' + sig
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


class Workers(object):
    def __init__(self, log, count=4, size=2000):
        self.q = queue.Queue(maxsize=size)
        self.log = log
        for i in range(count):
            threading.Thread(target=self._run, name='rule-worker-%d' % i, daemon=True).start()

    def submit(self, fn):
        try:
            self.q.put_nowait(fn)
            return True
        except queue.Full:
            return False

    def _run(self):
        while True:
            fn = self.q.get()
            try:
                fn()
            except Exception as e:
                self.log.warning('rule worker: %s', e)


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------
def evaluate(rule, msg):
    """Dry run used by the engine and by the panel's "Test rule": which conditions
    pass and what each action would do."""
    if not core.topic_matches(rule['topic'], msg.topic):
        return {'matched': False, 'reason': 'topic does not match filter', 'conditions': [], 'actions': []}
    cond_results = [{'cond': c, 'ok': eval_condition(c, msg)} for c in rule['conditions']]
    ok = all(c['ok'] for c in cond_results)
    previews = []
    if ok:
        for a in rule['actions']:
            if a['type'] == 'mysql':
                vals = row_values(msg, a['columns'])
                previews.append({'type': 'mysql', 'table': a['table'],
                                 'columns': {c['name']: vals[6 + i] for i, c in enumerate(a['columns'])}})
            elif a['type'] == 'webhook':
                previews.append({'type': 'webhook', 'url': a['url'], 'body': msg.as_dict()})
            elif a['type'] == 'republish':
                previews.append({'type': 'republish', 'topic': render(a['topic'], msg),
                                 'payload': render(a['payload'], msg)})
            elif a['type'] == 'alert':
                previews.append({'type': 'alert', 'message': render(a['message'], msg)})
    return {'matched': ok, 'reason': '' if ok else 'conditions not met', 'conditions': cond_results,
            'actions': previews}


class RuleEngine(object):
    def __init__(self, publish, notify, mysql_sink, workers, get_cfg, log):
        self.publish = publish          # (topic, payload, qos, retain)
        self.notify = notify            # (title, body, extra)
        self.mysql = mysql_sink
        self.workers = workers
        self.get_cfg = get_cfg
        self.log = log
        self.rules = []
        self.lock = threading.Lock()
        self.stats = {}                 # rule_id -> dict
        self.last_alert = {}            # rule_id -> ts
        self.rate = {}                  # rule_id -> [second, count]

    def load(self, rows):
        rules = []
        for r in rows:
            if not r['enabled']:
                continue
            rules.append({'id': r['id'], 'name': r['name'], 'topic': r['topic'],
                          'conditions': json.loads(r['conditions']), 'actions': json.loads(r['actions'])})
        with self.lock:
            self.rules = rules
        self.log.info('Loaded %d active rule(s)', len(rules))

    def _stat(self, rule_id):
        return self.stats.setdefault(rule_id, {'matched': 0, 'errors': 0, 'last_error': '', 'last_error_at': 0,
                                               'last_match': 0, 'dropped': 0})

    def error(self, rule_id, text):
        with self.lock:
            s = self._stat(rule_id)
            s['errors'] += 1
            s['last_error'] = text[:300]
            s['last_error_at'] = core.now()

    def _allow(self, rule_id):
        sec = int(time.time())
        r = self.rate.get(rule_id)
        if not r or r[0] != sec:
            self.rate[rule_id] = [sec, 1]
            return True
        r[1] += 1
        return r[1] <= MAX_ACTIONS_PER_SECOND

    def process(self, topic, payload, qos=0, retain=False, ts=None):
        if topic.startswith('$'):
            return
        with self.lock:
            rules = list(self.rules)
        if not rules:
            return
        msg = Message(topic, payload, qos, retain, ts)
        for rule in rules:
            if not core.topic_matches(rule['topic'], topic):
                continue
            if not all(eval_condition(c, msg) for c in rule['conditions']):
                continue
            rid = rule['id']
            with self.lock:
                s = self._stat(rid)
                s['matched'] += 1
                s['last_match'] = int(msg.ts)
                if not self._allow(rid):
                    s['dropped'] += 1
                    continue
            for action in rule['actions']:
                try:
                    self._run_action(rule, action, msg)
                except Exception as e:
                    self.error(rid, '%s: %s' % (action['type'], e))

    def _run_action(self, rule, a, msg):
        rid = rule['id']
        t = a['type']
        if t == 'mysql':
            self.mysql.add(rid, a['table'], a['columns'], row_values(msg, a['columns']))
        elif t == 'republish':
            target = render(a['topic'], msg)
            if core.topic_matches(rule['topic'], target):
                raise ValueError('republish target %s matches the rule filter (loop prevented)' % target)
            err = core.validate_topic_name(target)
            if err:
                raise ValueError('republish target %s: %s' % (target, err))
            self.publish(target, render(a['payload'], msg).encode('utf-8'), a['qos'], a['retain'])
        elif t == 'webhook':
            body = json.dumps(dict(msg.as_dict(), rule=rule['name']), ensure_ascii=False).encode('utf-8')
            timeout = int(self.get_cfg().get('webhook_timeout') or 5)

            def send(url=a['url'], secret=a.get('secret', '')):
                last = None
                for attempt in range(3):
                    try:
                        status = webhook_request(url, body, secret, timeout)
                        if 200 <= status < 300:
                            return
                        last = 'HTTP %d' % status
                    except Exception as e:
                        last = str(e)
                    time.sleep((1, 3, 0)[attempt])
                self.error(rid, 'webhook %s: %s' % (url, last))
            if not self.workers.submit(send):
                raise RuntimeError('webhook queue full, message dropped')
        elif t == 'alert':
            now = time.time()
            if now - self.last_alert.get(rid, 0) < a.get('cooldown', 300):
                return
            self.last_alert[rid] = now
            text = render(a['message'], msg)
            title = '[MQTT rule] %s' % rule['name']
            if not self.workers.submit(lambda: self.notify(title, text, {'rule': rule['name'], 'topic': msg.topic})):
                raise RuntimeError('alert queue full')

    def snapshot_stats(self):
        with self.lock:
            return {k: dict(v) for k, v in self.stats.items()}
