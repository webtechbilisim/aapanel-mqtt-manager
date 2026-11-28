# coding: utf-8
"""
aaPanel plugin: MQTT Manager (Mosquitto)

The panel calls methods of `mqtt_manager_main` through
    POST /plugin?action=a&name=mqtt_manager&s=<method>
and passes request fields as attributes of `get`.

CLI (used by install.sh):
    python mqtt_manager_main.py init       # first-time setup
    python mqtt_manager_main.py apply      # regenerate broker files and restart
    python mqtt_manager_main.py cleanup    # undo Nginx/Mosquitto changes on uninstall
"""
import json
import os
import shutil
import subprocess
import sys
import time

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

if os.path.isdir('/www/server/panel'):
    os.chdir('/www/server/panel')
    if 'class/' not in sys.path:
        sys.path.insert(0, 'class/')

try:
    import public  # aaPanel helper module
except ImportError:  # running outside the panel (tests)
    public = None

import mqtt_core as core
import notifier


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _msg(status, msg):
    if public:
        return public.returnMsg(status, msg)
    return {'status': status, 'msg': msg}


def _arg(get, name, default=None):
    if get is None:
        return default
    if hasattr(get, name):
        return getattr(get, name)
    if isinstance(get, dict):
        return get.get(name, default)
    try:
        return get.get(name, default)
    except Exception:
        return default


def _bool(v):
    return str(v).lower() in ('1', 'true', 'on', 'yes')


def _run(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return r.returncode, r.stdout.decode('utf-8', 'replace'), r.stderr.decode('utf-8', 'replace')
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, '', str(e)


def _chown_mosquitto(path, mode=None):
    try:
        import pwd
        import grp
        uid = pwd.getpwnam('mosquitto').pw_uid
        gid = grp.getgrnam('mosquitto').gr_gid
        os.chown(path, uid, gid)
    except (KeyError, ImportError, OSError):
        pass
    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _write_log(text):
    if public and hasattr(public, 'WriteLog'):
        try:
            public.WriteLog('MQTT Manager', text)
        except Exception:
            pass


class mqtt_manager_main:

    # ======================================================================
    # broker files / service
    # ======================================================================
    def _devices(self, conn=None):
        own = conn is None
        conn = conn or core.db_connect()
        try:
            return [dict(r) for r in conn.execute('SELECT * FROM devices ORDER BY username')]
        finally:
            if own:
                conn.close()

    def _ensure_monitor_credentials(self, cfg):
        if not cfg.get('monitor_password') or not cfg.get('monitor_pw_hash'):
            cfg['monitor_password'] = core.random_password(32)
            cfg['monitor_pw_hash'] = core.hash_password(core.MONITOR_USER, cfg['monitor_password'])
            core.save_config(cfg)
        return cfg

    def _sync_certs(self, cfg):
        """Copy the panel site's certificate for Mosquitto. Returns (ready, changed, error)."""
        site = cfg.get('tls_site')
        if not site:
            return False, False, 'No site selected'
        src_cert, src_key = core.panel_cert_paths(site)
        if not (os.path.isfile(src_cert) and os.path.isfile(src_key)):
            return False, False, 'Site %s has no SSL certificate in the panel. Issue one under Website > SSL first.' % site
        dst_cert, dst_key = core.cert_paths(site)
        changed = False
        for src, dst in ((src_cert, dst_cert), (src_key, dst_key)):
            if core.file_digest(src) != core.file_digest(dst):
                shutil.copyfile(src, dst)
                changed = True
            _chown_mosquitto(dst, 0o640)
        return True, changed, None

    def _write_broker_files(self, cfg):
        core.ensure_dirs()
        cfg = self._ensure_monitor_credentials(cfg)
        devices = self._devices()

        core.write_text(core.PASSWD_FILE, core.build_passwd(devices, cfg['monitor_pw_hash']), 0o640)
        core.write_text(core.ACL_FILE, core.build_acl(devices), 0o640)
        for p in (core.PASSWD_FILE, core.ACL_FILE):
            _chown_mosquitto(p, 0o640)
        for d in (core.LOG_DIR, core.PERSIST_DIR.rstrip('/')):
            _chown_mosquitto(d, 0o750)
        _chown_mosquitto(core.DATA_DIR, 0o750)
        if os.path.exists(core.BROKER_LOG):
            _chown_mosquitto(core.BROKER_LOG, 0o640)

        tls_ready = False
        if cfg.get('tls_enabled'):
            tls_ready, _, _ = self._sync_certs(cfg)

        conf = core.build_mosquitto_conf(cfg, tls_ready=tls_ready)
        if os.path.isfile(core.MOSQUITTO_CONF) and not os.path.isfile(core.MOSQUITTO_CONF_BACKUP):
            old = core.read_text(core.MOSQUITTO_CONF)
            if core.PLUGIN_NAME not in old:
                core.write_text(core.MOSQUITTO_CONF_BACKUP, old, 0o640)
        if core.read_text(core.MOSQUITTO_CONF) != conf:
            core.write_text(core.MOSQUITTO_CONF, conf, 0o644)
            return True   # listeners changed -> restart required
        return False

    def _service(self, name, action):
        code, out, err = _run(['systemctl', action, name], timeout=60)
        return code == 0, (err or out).strip()

    def _service_active(self, name):
        code, out, _ = _run(['systemctl', 'is-active', name], timeout=10)
        return out.strip() == 'active'

    def _apply(self, force_restart=False):
        """Write files; restart if listeners changed, otherwise reload (SIGHUP)."""
        cfg = core.load_config()
        conf_changed = self._write_broker_files(cfg)
        if conf_changed or force_restart or not self._service_active('mosquitto'):
            ok, detail = self._service('mosquitto', 'restart')
        else:
            ok, detail = self._service('mosquitto', 'reload')
        if not ok:
            tail = self._tail(core.BROKER_LOG, 15)
            return False, 'Mosquitto failed to (re)start: %s\n%s' % (detail, tail)
        return True, 'ok'

    def _broker_version(self):
        code, out, err = _run(['mosquitto', '-h'], timeout=10)
        for line in (out + err).splitlines():
            if 'version' in line:
                return line.strip()
        return ''

    def _tail(self, path, lines=200):
        if not os.path.isfile(path):
            return ''
        with open(path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode('utf-8', 'replace')
        return '\n'.join(data.splitlines()[-int(lines):])

    def _server_host(self, cfg):
        if cfg.get('tls_enabled') and cfg.get('tls_site'):
            return cfg['tls_site']
        if public:
            for fn in ('GetLocalIp', 'get_server_ip'):
                if hasattr(public, fn):
                    try:
                        return getattr(public, fn)()
                    except Exception:
                        pass
        return ''

    def _open_port(self, port, ps):
        """Best effort: open a port in aaPanel's firewall. Returns (ok, detail)."""
        try:
            import firewalls
            g = public.dict_obj()
            g.port = str(port)
            g.ps = ps
            g.type = 'port'
            res = firewalls.firewalls().AddAcceptPort(g)
            if isinstance(res, dict) and res.get('status') is False and 'exist' not in str(res.get('msg', '')).lower():
                return False, str(res.get('msg'))
            return True, 'ok'
        except Exception as e:
            return False, str(e)

    # ======================================================================
    # Overview
    # ======================================================================
    def get_overview(self, get):
        cfg = core.load_config()
        conn = core.db_connect()
        try:
            counts = dict(conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status='online' THEN 1 ELSE 0 END) AS online "
                "FROM devices").fetchone())
            events = [dict(r) for r in conn.execute('SELECT * FROM events ORDER BY id DESC LIMIT 15')]
        finally:
            conn.close()
        stats = {}
        try:
            stats = json.loads(core.read_text(core.STATS_FILE) or '{}')
        except ValueError:
            pass
        host = self._server_host(cfg)
        endpoints = []
        if cfg.get('tls_enabled'):
            endpoints.append('mqtts://%s:%s' % (host, cfg['tls_port']))
        if cfg.get('ws_enabled'):
            endpoints.append('wss://%s%s' % (cfg['ws_site'], cfg['ws_path']))
        if cfg.get('plain_public'):
            endpoints.append('mqtt://%s:%s (unencrypted)' % (host, cfg['plain_port']))
        return {
            'status': True,
            'broker_running': self._service_active('mosquitto'),
            'monitor_running': self._service_active(core.MONITOR_SERVICE),
            'version': self._broker_version(),
            'devices_total': counts.get('total') or 0,
            'devices_online': counts.get('online') or 0,
            'device_limit': None if cfg.get('edition') == 'pro' else core.FREE_DEVICE_LIMIT,
            'endpoints': endpoints,
            'stats': stats,
            'events': events,
            'tls_enabled': cfg.get('tls_enabled'),
            'ws_enabled': cfg.get('ws_enabled'),
            'plain_public': cfg.get('plain_public'),
        }

    def service_action(self, get):
        name = _arg(get, 'service', 'mosquitto')
        action = _arg(get, 'action_type', 'restart')
        if name not in ('mosquitto', core.MONITOR_SERVICE) or action not in ('start', 'stop', 'restart'):
            return _msg(False, 'Invalid service or action')
        if name == 'mosquitto' and action != 'stop':
            ok, detail = self._apply(force_restart=True)
        else:
            ok, detail = self._service(name, action)
        _write_log('%s %s: %s' % (action, name, 'ok' if ok else detail))
        return _msg(ok, 'Done' if ok else detail)

    def get_logs(self, get):
        which = _arg(get, 'log', 'broker')
        path = core.MONITOR_LOG if which == 'monitor' else core.BROKER_LOG
        return {'status': True, 'msg': self._tail(path, int(_arg(get, 'lines', 300)))}

    # ======================================================================
    # Settings
    # ======================================================================
    def get_settings(self, get):
        cfg = core.load_config()
        safe = {k: v for k, v in cfg.items() if k not in ('monitor_password', 'monitor_pw_hash')}
        safe['available_panel_channels'] = notifier.available_panel_channels()
        safe['sites'] = self._sites()
        return {'status': True, 'data': safe}

    def save_settings(self, get):
        cfg = core.load_config()
        try:
            minutes = int(_arg(get, 'offline_minutes', cfg['offline_minutes']))
        except ValueError:
            return _msg(False, 'Offline minutes must be a number')
        if not 1 <= minutes <= 1440:
            return _msg(False, 'Offline minutes must be between 1 and 1440')
        webhook = (_arg(get, 'alert_webhook', '') or '').strip()
        if webhook and not webhook.startswith(('http://', 'https://')):
            return _msg(False, 'Webhook URL must start with http:// or https://')
        channels = _arg(get, 'alert_panel_channels', '[]')
        try:
            channels = json.loads(channels) if isinstance(channels, str) else list(channels)
        except ValueError:
            channels = []
        allowed = set(notifier.available_panel_channels())
        channels = [c for c in channels if c in allowed]

        old_plain = cfg.get('plain_public')
        cfg.update({
            'offline_minutes': minutes,
            'alert_panel_channels': channels,
            'alert_webhook': webhook,
            'alert_telegram_token': (_arg(get, 'alert_telegram_token', '') or '').strip(),
            'alert_telegram_chat': (_arg(get, 'alert_telegram_chat', '') or '').strip(),
            'capture_messages': _bool(_arg(get, 'capture_messages', cfg['capture_messages'])),
            'plain_public': _bool(_arg(get, 'plain_public', cfg['plain_public'])),
        })
        core.save_config(cfg)
        if cfg['plain_public'] != old_plain:
            ok, detail = self._apply(force_restart=True)
            if not ok:
                return _msg(False, detail)
            if cfg['plain_public']:
                self._open_port(cfg['plain_port'], 'MQTT (plain)')
        self._service(core.MONITOR_SERVICE, 'restart')
        return _msg(True, 'Settings saved')

    def test_alert(self, get):
        cfg = core.load_config()
        results = notifier.notify(cfg, '[MQTT Manager] Test alert',
                                  'This is a test notification from the aaPanel MQTT Manager.')
        if not results:
            return _msg(False, 'No alert channel configured')
        lines = ['%s: %s (%s)' % (ch, 'OK' if ok else 'FAILED', detail) for ch, ok, detail in results]
        return _msg(all(ok for _, ok, _ in results), '<br>'.join(lines))

    # ======================================================================
    # TLS (mqtts://) and WSS
    # ======================================================================
    def _sites(self):
        sites = []
        if public:
            try:
                rows = public.M('sites').field('id,name').order('id desc').select()
                for r in rows if isinstance(rows, list) else []:
                    cert, key = core.panel_cert_paths(r['name'])
                    sites.append({'name': r['name'], 'ssl': os.path.isfile(cert) and os.path.isfile(key),
                                  'nginx': os.path.isfile(os.path.join(core.PANEL_NGINX_VHOST_DIR, r['name'] + '.conf'))})
            except Exception:
                pass
        return sites

    def set_tls(self, get):
        cfg = core.load_config()
        enable = _bool(_arg(get, 'enable', '1'))
        if enable:
            site = (_arg(get, 'site', '') or '').strip()
            try:
                port = int(_arg(get, 'port', cfg['tls_port']))
            except ValueError:
                return _msg(False, 'Invalid port')
            if not 1 <= port <= 65535:
                return _msg(False, 'Invalid port')
            if site not in [s['name'] for s in self._sites()]:
                return _msg(False, 'Unknown site')
            cfg.update({'tls_enabled': True, 'tls_site': site, 'tls_port': port})
            ready, _, err = self._sync_certs(cfg)
            if not ready:
                return _msg(False, err)
        else:
            cfg['tls_enabled'] = False
        core.save_config(cfg)
        ok, detail = self._apply(force_restart=True)
        if not ok:
            return _msg(False, detail)
        note = ''
        if enable:
            fw_ok, fw_detail = self._open_port(cfg['tls_port'], 'MQTT over TLS')
            if not fw_ok:
                note = ' Could not open port %s in the panel firewall automatically (%s); open it manually.' % (
                    cfg['tls_port'], fw_detail)
            note += ' Also allow TCP %s in your cloud provider\'s security group.' % cfg['tls_port']
        _write_log('TLS listener %s' % ('enabled on %s:%s' % (cfg['tls_site'], cfg['tls_port']) if enable else 'disabled'))
        return _msg(True, ('mqtts:// enabled.' if enable else 'mqtts:// disabled.') + note)

    def _nginx_reload(self):
        code, out, err = _run([core.NGINX_BIN, '-t'], timeout=30)
        if code != 0:
            return False, (err or out).strip()
        code, out, err = _run([core.NGINX_BIN, '-s', 'reload'], timeout=30)
        return code == 0, (err or out).strip()

    def _vhost_path(self, site):
        return os.path.join(core.PANEL_NGINX_VHOST_DIR, site + '.conf')

    def set_wss(self, get):
        cfg = core.load_config()
        enable = _bool(_arg(get, 'enable', '1'))
        old_site = cfg.get('ws_site')

        if enable:
            site = (_arg(get, 'site', '') or '').strip()
            path = (_arg(get, 'path', cfg['ws_path']) or '/mqtt').strip()
            if not core.WS_PATH_RE.match(path):
                return _msg(False, 'Path must look like /mqtt (letters, digits, -, _, /)')
            sites = {s['name']: s for s in self._sites()}
            if site not in sites:
                return _msg(False, 'Unknown site')
            if not sites[site]['nginx']:
                return _msg(False, 'This site has no Nginx config. WSS requires Nginx.')
            if not sites[site]['ssl']:
                return _msg(False, 'Enable SSL for %s first, browsers need wss:// on HTTPS pages.' % site)
        # remove old block (site change or disable)
        if old_site and (not enable or old_site != site):
            vp = self._vhost_path(old_site)
            if os.path.isfile(vp):
                core.write_text(vp, core.remove_wss_block(core.read_text(vp)), 0o644)

        if enable:
            vp = self._vhost_path(site)
            original = core.read_text(vp)
            new_conf = core.insert_wss_block(original, path, cfg['ws_port'])
            if new_conf is None:
                return _msg(False, 'Could not find where to insert the proxy block in %s' % vp)
            core.write_text(vp, new_conf, 0o644)
            ok, detail = self._nginx_reload()
            if not ok:
                core.write_text(vp, original, 0o644)   # roll back
                self._nginx_reload()
                return _msg(False, 'Nginx rejected the config, changes rolled back: %s' % detail)
            cfg.update({'ws_enabled': True, 'ws_site': site, 'ws_path': path})
        else:
            cfg['ws_enabled'] = False
            self._nginx_reload()

        core.save_config(cfg)
        ok, detail = self._apply(force_restart=True)
        if not ok:
            return _msg(False, detail)
        _write_log('WSS %s' % ('enabled on wss://%s%s' % (cfg['ws_site'], cfg['ws_path']) if enable else 'disabled'))
        return _msg(True, 'wss://%s%s is ready.' % (cfg['ws_site'], cfg['ws_path']) if enable else 'WSS disabled.')

    # ======================================================================
    # Devices
    # ======================================================================
    def _device_row(self, d):
        d = dict(d)
        d.pop('pw_hash', None)
        d['topics'] = json.loads(d['topics'])
        return d

    def list_devices(self, get):
        cfg = core.load_config()
        devices = [self._device_row(d) for d in self._devices()]
        return {'status': True, 'data': devices, 'offline_minutes': cfg['offline_minutes'],
                'limit': None if cfg.get('edition') == 'pro' else core.FREE_DEVICE_LIMIT, 'now': core.now()}

    def _connect_info(self, cfg, username, password):
        host = self._server_host(cfg)
        info = {
            'username': username,
            'password': password,
            'client_id': username,
            'host': host,
            'base_topic': 'devices/%s' % username,
            'status_topic': 'devices/%s/status' % username,
            'lwt': {'topic': 'devices/%s/status' % username, 'payload': 'offline', 'retain': True},
        }
        if cfg.get('tls_enabled'):
            info.update({'port': cfg['tls_port'], 'tls': True,
                         'url': 'mqtts://%s:%s' % (host, cfg['tls_port'])})
        elif cfg.get('plain_public'):
            info.update({'port': cfg['plain_port'], 'tls': False,
                         'url': 'mqtt://%s:%s' % (host, cfg['plain_port'])})
        else:
            info.update({'port': None, 'tls': None, 'url': '',
                         'warning': 'No external listener is enabled yet. Enable mqtts:// under TLS & WSS.'})
        if cfg.get('ws_enabled'):
            info['ws_url'] = 'wss://%s%s' % (cfg['ws_site'], cfg['ws_path'])
        return info

    def add_device(self, get):
        cfg = core.load_config()
        username = (_arg(get, 'username', '') or '').strip()
        err = core.validate_username(username)
        if err:
            return _msg(False, err)
        topics_raw = _arg(get, 'topics', '')
        if topics_raw in (None, '', '[]'):
            topics = core.default_device_topics(username)
        else:
            topics, err = core.normalize_topics(topics_raw)
            if err:
                return _msg(False, err)
        description = (_arg(get, 'description', '') or '').strip()[:200]

        conn = core.db_connect()
        try:
            if cfg.get('edition') != 'pro':
                total = conn.execute('SELECT COUNT(*) FROM devices').fetchone()[0]
                if total >= core.FREE_DEVICE_LIMIT:
                    return _msg(False, 'The free edition supports up to %d devices.' % core.FREE_DEVICE_LIMIT)
            if conn.execute('SELECT 1 FROM devices WHERE username=?', (username,)).fetchone():
                return _msg(False, 'A device with this name already exists')
            password = core.random_password(24)
            conn.execute('INSERT INTO devices(username, description, pw_hash, topics, created_at, client_id) '
                         'VALUES (?,?,?,?,?,?)',
                         (username, description, core.hash_password(username, password),
                          json.dumps(topics), core.now(), username))
            core.add_event(conn, 'device_added', username)
            conn.commit()
        finally:
            conn.close()

        ok, detail = self._apply()
        if not ok:
            return _msg(False, detail)
        _write_log('Device added: %s' % username)
        return {'status': True, 'msg': 'Device created', 'data': self._connect_info(cfg, username, password)}

    def update_device(self, get):
        try:
            dev_id = int(_arg(get, 'id', 0))
        except ValueError:
            return _msg(False, 'Invalid id')
        topics, err = core.normalize_topics(_arg(get, 'topics', '[]'))
        if err:
            return _msg(False, err)
        if not topics:
            return _msg(False, 'A device needs at least one topic rule')
        description = (_arg(get, 'description', '') or '').strip()[:200]
        conn = core.db_connect()
        try:
            row = conn.execute('SELECT username FROM devices WHERE id=?', (dev_id,)).fetchone()
            if not row:
                return _msg(False, 'Device not found')
            conn.execute('UPDATE devices SET topics=?, description=? WHERE id=?',
                         (json.dumps(topics), description, dev_id))
            core.add_event(conn, 'device_updated', row['username'])
            conn.commit()
        finally:
            conn.close()
        ok, detail = self._apply()
        return _msg(ok, 'Saved' if ok else detail)

    def set_device_enabled(self, get):
        try:
            dev_id = int(_arg(get, 'id', 0))
        except ValueError:
            return _msg(False, 'Invalid id')
        enabled = 1 if _bool(_arg(get, 'enabled', '1')) else 0
        conn = core.db_connect()
        try:
            row = conn.execute('SELECT username FROM devices WHERE id=?', (dev_id,)).fetchone()
            if not row:
                return _msg(False, 'Device not found')
            conn.execute('UPDATE devices SET enabled=?, alerted=0 WHERE id=?', (enabled, dev_id))
            core.add_event(conn, 'device_enabled' if enabled else 'device_disabled', row['username'])
            conn.commit()
        finally:
            conn.close()
        ok, detail = self._apply()
        return _msg(ok, ('Enabled' if enabled else 'Disabled') if ok else detail)

    def reset_password(self, get):
        cfg = core.load_config()
        try:
            dev_id = int(_arg(get, 'id', 0))
        except ValueError:
            return _msg(False, 'Invalid id')
        conn = core.db_connect()
        try:
            row = conn.execute('SELECT username FROM devices WHERE id=?', (dev_id,)).fetchone()
            if not row:
                return _msg(False, 'Device not found')
            username = row['username']
            password = core.random_password(24)
            conn.execute('UPDATE devices SET pw_hash=? WHERE id=?', (core.hash_password(username, password), dev_id))
            core.add_event(conn, 'password_reset', username)
            conn.commit()
        finally:
            conn.close()
        ok, detail = self._apply()
        if not ok:
            return _msg(False, detail)
        return {'status': True, 'msg': 'Password reset', 'data': self._connect_info(cfg, username, password)}

    def delete_device(self, get):
        try:
            dev_id = int(_arg(get, 'id', 0))
        except ValueError:
            return _msg(False, 'Invalid id')
        conn = core.db_connect()
        try:
            row = conn.execute('SELECT username FROM devices WHERE id=?', (dev_id,)).fetchone()
            if not row:
                return _msg(False, 'Device not found')
            conn.execute('DELETE FROM devices WHERE id=?', (dev_id,))
            core.add_event(conn, 'device_deleted', row['username'])
            conn.commit()
        finally:
            conn.close()
        # Reload re-reads passwd/acl: the removed user loses all topic access
        # immediately; its socket closes on the next reconnect.
        ok, detail = self._apply()
        _write_log('Device deleted: %s' % row['username'])
        return _msg(ok, 'Deleted' if ok else detail)

    # ======================================================================
    # Live topic viewer
    # ======================================================================
    def get_topics(self, get):
        conn = core.db_connect()
        try:
            rows = []
            for r in conn.execute('SELECT * FROM topics ORDER BY topic LIMIT 3000'):
                text, binary = core.payload_preview(r['payload'], 256)
                rows.append({'topic': r['topic'], 'payload': text, 'binary': binary, 'qos': r['qos'],
                             'retain': r['retain'], 'count': r['count'], 'updated_at': r['updated_at']})
        finally:
            conn.close()
        return {'status': True, 'data': core.build_topic_tree(rows), 'total': len(rows), 'now': core.now()}

    def get_messages(self, get):
        try:
            after = int(_arg(get, 'after', 0) or 0)
        except ValueError:
            after = 0
        prefix = (_arg(get, 'prefix', '') or '').strip()
        cfg = core.load_config()
        conn = core.db_connect()
        try:
            if prefix:
                cur = conn.execute("SELECT * FROM messages WHERE id>? AND (topic=? OR topic LIKE ? ESCAPE '\\') "
                                   "ORDER BY id DESC LIMIT 200",
                                   (after, prefix, prefix.rstrip('/').replace('%', r'\%').replace('_', r'\_') + '/%'))
            else:
                cur = conn.execute('SELECT * FROM messages WHERE id>? ORDER BY id DESC LIMIT 200', (after,))
            out = []
            for r in cur:
                text, binary = core.payload_preview(r['payload'], cfg.get('payload_max_bytes', 2048))
                out.append({'id': r['id'], 'topic': r['topic'], 'payload': text, 'binary': binary,
                            'qos': r['qos'], 'retain': r['retain'], 'ts': r['ts']})
        finally:
            conn.close()
        return {'status': True, 'data': out, 'capture': cfg.get('capture_messages')}

    def clear_messages(self, get):
        conn = core.db_connect()
        try:
            conn.execute('DELETE FROM messages')
            conn.execute('DELETE FROM topics')
            conn.commit()
        finally:
            conn.close()
        return _msg(True, 'Cleared')

    def publish(self, get):
        cfg = core.load_config()
        topic = (_arg(get, 'topic', '') or '').strip()
        if not topic or '#' in topic or '+' in topic or topic.startswith('$'):
            return _msg(False, 'Enter a concrete topic (no wildcards, not $SYS)')
        payload = _arg(get, 'payload', '') or ''
        try:
            qos = int(_arg(get, 'qos', 0))
        except ValueError:
            qos = 0
        if qos not in (0, 1, 2):
            qos = 0
        retain = _bool(_arg(get, 'retain', '0'))
        try:
            import paho.mqtt.publish as mqtt_publish
        except ImportError:
            return _msg(False, 'paho-mqtt is not installed in the panel Python. Reinstall the plugin.')
        try:
            mqtt_publish.single(topic, payload=payload, qos=qos, retain=retain,
                                hostname='127.0.0.1', port=int(cfg['plain_port']),
                                client_id='aapanel-publisher-%d' % int(time.time()),
                                auth={'username': core.MONITOR_USER, 'password': cfg['monitor_password']})
        except Exception as e:
            return _msg(False, 'Publish failed: %s' % e)
        return _msg(True, 'Published to %s' % topic)


# --------------------------------------------------------------------------
# CLI used by install.sh
# --------------------------------------------------------------------------
def _cli_init():
    core.ensure_dirs()
    cfg = core.load_config()
    if not os.path.isfile(core.CONFIG_FILE):
        core.save_config(cfg)
    core.db_connect().close()
    os.chmod(core.DB_FILE, 0o600)
    ok, detail = mqtt_manager_main()._apply(force_restart=True)
    print('Broker configured' if ok else detail)
    return 0 if ok else 1


def _cli_cleanup():
    cfg = core.load_config()
    if cfg.get('ws_enabled') and cfg.get('ws_site'):
        vp = os.path.join(core.PANEL_NGINX_VHOST_DIR, cfg['ws_site'] + '.conf')
        if os.path.isfile(vp):
            core.write_text(vp, core.remove_wss_block(core.read_text(vp)), 0o644)
            _run([core.NGINX_BIN, '-s', 'reload'])
    if os.path.isfile(core.MOSQUITTO_CONF_BACKUP):
        shutil.copyfile(core.MOSQUITTO_CONF_BACKUP, core.MOSQUITTO_CONF)
    print('Cleanup done')
    return 0


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'init':
        sys.exit(_cli_init())
    elif cmd == 'apply':
        ok, detail = mqtt_manager_main()._apply(force_restart=True)
        print(detail)
        sys.exit(0 if ok else 1)
    elif cmd == 'cleanup':
        sys.exit(_cli_cleanup())
    else:
        print(__doc__)
