# coding: utf-8
"""
aaPanel plugin: MQTT Manager (Mosquitto / EMQX)
Author: WebTech Bilişim (https://webtechbilisim.com.tr) · MIT License
Source: https://github.com/webtechbilisim/aapanel-mqtt-manager

The panel calls methods of `mqtt_manager_main` through
    POST /plugin?action=a&name=mqtt_manager&s=<method>
and passes request fields as attributes of `get`.

CLI (used by install.sh and the monitor):
    python mqtt_manager_main.py init       # first-time setup
    python mqtt_manager_main.py apply      # regenerate broker files and restart
    python mqtt_manager_main.py cleanup    # undo Nginx/broker changes on uninstall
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
import rules as rules_mod
import emqx

VERSION = '0.2.4'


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


def _int(get, name, default=0):
    try:
        return int(_arg(get, name, default))
    except (TypeError, ValueError):
        return default


def _bool(v):
    return str(v).lower() in ('1', 'true', 'on', 'yes')


def _run(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return r.returncode, r.stdout.decode('utf-8', 'replace'), r.stderr.decode('utf-8', 'replace')
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, '', str(e)


def _chown(path, user, mode=None):
    try:
        import pwd
        import grp
        os.chown(path, pwd.getpwnam(user).pw_uid, grp.getgrnam(user).gr_gid)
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


def _emqx_installed():
    return bool(shutil.which('emqx')) or os.path.exists('/usr/bin/emqx')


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

    def _credentials(self, cfg):
        changed = core.ensure_internal_credentials(cfg)
        if not cfg.get('emqx_cookie'):
            cfg['emqx_cookie'] = core.random_password(32)
            changed = True
        if changed:
            core.save_config(cfg)
        return cfg

    def _sync_certs(self, cfg):
        """Copy the panel site's certificate for the broker. Returns (ready, changed, error)."""
        site = cfg.get('tls_site')
        if not site:
            return False, False, 'No site selected'
        src_cert, src_key = core.panel_cert_paths(site)
        if not (os.path.isfile(src_cert) and os.path.isfile(src_key)):
            return False, False, 'Site %s has no SSL certificate in the panel. Issue one under Website > SSL first.' % site
        dst_cert, dst_key = core.cert_paths()
        changed = False
        for src, dst in ((src_cert, dst_cert), (src_key, dst_key)):
            if core.file_digest(src) != core.file_digest(dst):
                shutil.copyfile(src, dst)
                changed = True
            _chown(dst, cfg.get('broker', 'mosquitto'), 0o640)
        return True, changed, None

    def _write_if_changed(self, path, content, backup):
        if os.path.isfile(path) and not os.path.isfile(backup):
            old = core.read_text(path)
            if core.PLUGIN_NAME not in old:
                core.write_text(backup, old, 0o640)
        if core.read_text(path) != content:
            core.write_text(path, content, 0o644)
            return True
        return False

    def _write_broker_files(self, cfg):
        """Returns True if the broker's main config changed (restart required)."""
        core.ensure_dirs()
        cfg = self._credentials(cfg)
        broker = cfg.get('broker', 'mosquitto')
        _chown(core.DATA_DIR, broker, 0o750)
        tls_ready = cfg.get('tls_enabled') and self._sync_certs(cfg)[0]

        if broker == 'emqx':
            _chown(core.CERT_DIR, 'emqx', 0o750)
            return self._write_if_changed(emqx.EMQX_CONF, emqx.build_emqx_conf(cfg, tls_ready), emqx.EMQX_CONF_BACKUP)

        devices = self._devices()
        core.write_text(core.PASSWD_FILE, core.build_passwd(devices, cfg['monitor_pw_hash'], cfg['viewer_pw_hash']), 0o640)
        core.write_text(core.ACL_FILE, core.build_acl(devices), 0o640)
        for p in (core.PASSWD_FILE, core.ACL_FILE):
            _chown(p, 'mosquitto', 0o640)
        for d in (core.LOG_DIR, core.PERSIST_DIR.rstrip('/'), core.CERT_DIR):
            _chown(d, 'mosquitto', 0o750)
        if os.path.exists(core.BROKER_LOG):
            _chown(core.BROKER_LOG, 'mosquitto', 0o640)
        return self._write_if_changed(core.MOSQUITTO_CONF, core.build_mosquitto_conf(cfg, tls_ready),
                                      core.MOSQUITTO_CONF_BACKUP)

    def _service(self, name, action):
        code, out, err = _run(['systemctl', action, name], timeout=120)
        return code == 0, (err or out).strip()

    def _service_active(self, name):
        code, out, _ = _run(['systemctl', 'is-active', name], timeout=10)
        return out.strip() == 'active'

    def _apply(self, force_restart=False):
        """Write files; restart if the config changed. Mosquitto re-reads passwd/acl on
        reload (SIGHUP); EMQX asks the monitor's auth endpoint, so device changes need nothing."""
        cfg = core.load_config()
        broker = cfg.get('broker', 'mosquitto')
        conf_changed = self._write_broker_files(cfg)
        if conf_changed or force_restart or not self._service_active(broker):
            ok, detail = self._service(broker, 'restart')
        elif broker == 'mosquitto':
            ok, detail = self._service(broker, 'reload')
        else:
            ok, detail = True, ''
        if not ok:
            tail = self._tail(core.BROKER_LOG, 15) if broker == 'mosquitto' else \
                _run(['journalctl', '-u', 'emqx', '-n', '15', '--no-pager'])[1]
            return False, '%s failed to (re)start: %s\n%s' % (broker, detail, tail)
        return True, 'ok'

    def _broker_version(self, broker):
        if broker == 'emqx':
            try:
                return 'EMQX ' + json.loads(core.read_text(core.STATS_FILE) or '{}').get('sys', {}).get('version', '')
            except ValueError:
                return 'EMQX'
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
        broker = cfg.get('broker', 'mosquitto')
        conn = core.db_connect()
        try:
            counts = dict(conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status='online' THEN 1 ELSE 0 END) AS online "
                "FROM devices").fetchone())
            events = [dict(r) for r in conn.execute('SELECT * FROM events ORDER BY id DESC LIMIT 15')]
            rule_count = conn.execute('SELECT COUNT(*) FROM rules WHERE enabled=1').fetchone()[0]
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
            'plugin_version': VERSION,
            'broker': broker,
            'broker_running': self._service_active(broker),
            'monitor_running': self._service_active(core.MONITOR_SERVICE),
            'version': self._broker_version(broker),
            'devices_total': counts.get('total') or 0,
            'devices_online': counts.get('online') or 0,
            'rules_active': rule_count,
            'endpoints': endpoints,
            'stats': stats,
            'events': events,
            'tls_enabled': cfg.get('tls_enabled'),
            'ws_enabled': cfg.get('ws_enabled'),
            'plain_public': cfg.get('plain_public'),
        }

    def service_action(self, get):
        broker = core.load_config().get('broker', 'mosquitto')
        name = _arg(get, 'service', broker)
        action = _arg(get, 'action_type', 'restart')
        if name not in (broker, core.MONITOR_SERVICE) or action not in ('start', 'stop', 'restart'):
            return _msg(False, 'Invalid service or action')
        if name == broker and action != 'stop':
            ok, detail = self._apply(force_restart=True)
        else:
            ok, detail = self._service(name, action)
        _write_log('%s %s: %s' % (action, name, 'ok' if ok else detail))
        return _msg(ok, 'Done' if ok else detail)

    def get_logs(self, get):
        which = _arg(get, 'log', 'broker')
        lines = _int(get, 'lines', 300)
        broker = core.load_config().get('broker', 'mosquitto')
        if which == 'monitor':
            return {'status': True, 'msg': self._tail(core.MONITOR_LOG, lines)}
        if which == 'emqx_install':
            return {'status': True, 'msg': self._tail(core.EMQX_INSTALL_LOG, lines)}
        if broker == 'emqx':
            for path in ('/var/log/emqx/emqx.log.1', '/var/log/emqx/emqx.log'):
                if os.path.isfile(path):
                    return {'status': True, 'msg': self._tail(path, lines)}
            return {'status': True, 'msg': _run(['journalctl', '-u', 'emqx', '-n', str(lines), '--no-pager'])[1]}
        return {'status': True, 'msg': self._tail(core.BROKER_LOG, lines)}

    # ======================================================================
    # Settings
    # ======================================================================
    def get_settings(self, get):
        cfg = core.load_config()
        hidden = ('monitor_password', 'monitor_pw_hash', 'viewer_password', 'viewer_pw_hash', 'auth_token',
                  'emqx_cookie')
        safe = {k: v for k, v in cfg.items() if k not in hidden}
        safe['mysql'] = dict(cfg['mysql'], password='********' if cfg['mysql'].get('password') else '')
        safe['available_panel_channels'] = notifier.available_panel_channels()
        safe['sites'] = self._sites()
        return {'status': True, 'data': safe}

    def save_settings(self, get):
        cfg = core.load_config()
        minutes = _int(get, 'offline_minutes', cfg['offline_minutes'])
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
    # Broker choice (Mosquitto / EMQX)
    # ======================================================================
    def get_broker_status(self, get):
        cfg = core.load_config()
        pid_file = os.path.join(core.DATA_DIR, 'emqx_install.pid')
        installing = False
        if os.path.isfile(pid_file):
            try:
                os.kill(int(core.read_text(pid_file).strip()), 0)
                installing = True
            except (ValueError, OSError):
                installing = False
        return {'status': True, 'broker': cfg.get('broker'), 'emqx_installed': _emqx_installed(),
                'mosquitto_installed': bool(shutil.which('mosquitto')), 'emqx_installing': installing,
                'install_log': self._tail(core.EMQX_INSTALL_LOG, 40)}

    def install_emqx(self, get):
        if _emqx_installed():
            return _msg(True, 'EMQX is already installed')
        script = os.path.join(PLUGIN_DIR, 'emqx_install.sh')
        core.ensure_dirs()
        with open(core.EMQX_INSTALL_LOG, 'w') as logf:
            p = subprocess.Popen(['bash', script], stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        core.write_text(os.path.join(core.DATA_DIR, 'emqx_install.pid'), str(p.pid), 0o600)
        _write_log('EMQX installation started')
        return _msg(True, 'EMQX installation started. This takes a few minutes.')

    def switch_broker(self, get):
        target = _arg(get, 'broker', '')
        cfg = core.load_config()
        current = cfg.get('broker', 'mosquitto')
        if target not in core.BROKERS:
            return _msg(False, 'Unknown broker')
        if target == current:
            return _msg(True, 'Already using %s' % target)
        if target == 'emqx' and not _emqx_installed():
            return _msg(False, 'Install EMQX first')
        if target == 'mosquitto' and not shutil.which('mosquitto'):
            return _msg(False, 'Mosquitto is not installed. Reinstall the plugin.')

        # both brokers want port 1883: stop the old one first
        self._service(current, 'stop')
        self._service(current, 'disable')
        cfg['broker'] = target
        core.save_config(cfg)
        ok, detail = self._apply(force_restart=True)
        if not ok:
            cfg['broker'] = current
            core.save_config(cfg)
            self._apply(force_restart=True)
            self._service(current, 'enable')
            return _msg(False, 'Switch failed, reverted to %s. %s' % (current, detail))
        self._service(target, 'enable')
        if cfg.get('ws_enabled') and cfg.get('ws_site'):
            vp = self._vhost_path(cfg['ws_site'])
            original = core.read_text(vp)
            new_conf = core.insert_wss_block(original, cfg['ws_path'], core.ws_backend_port(cfg))
            if new_conf:
                core.write_text(vp, new_conf, 0o644)
                if not self._nginx_reload()[0]:
                    core.write_text(vp, original, 0o644)
                    self._nginx_reload()
        self._service(core.MONITOR_SERVICE, 'restart')
        conn = core.db_connect()
        try:
            core.add_event(conn, 'broker_switched', '', '%s -> %s' % (current, target))
            conn.commit()
        finally:
            conn.close()
        _write_log('Broker switched from %s to %s' % (current, target))
        return _msg(True, 'Now running %s. Devices keep their credentials.' % target)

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
            port = _int(get, 'port', cfg['tls_port'])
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
        site = path = None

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
        if old_site and (not enable or old_site != site):
            vp = self._vhost_path(old_site)
            if os.path.isfile(vp):
                core.write_text(vp, core.remove_wss_block(core.read_text(vp)), 0o644)

        if enable:
            vp = self._vhost_path(site)
            original = core.read_text(vp)
            new_conf = core.insert_wss_block(original, path, core.ws_backend_port(cfg))
            if new_conf is None:
                return _msg(False, 'Could not find where to insert the proxy block in %s' % vp)
            core.write_text(vp, new_conf, 0o644)
            ok, detail = self._nginx_reload()
            if not ok:
                core.write_text(vp, original, 0o644)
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
        # hashes from 0.2.0/0.2.1 used a 16-byte salt that Mosquitto rejects
        d['needs_password_reset'] = not core.hash_ok_for_mosquitto(d.pop('pw_hash', ''))
        d['topics'] = json.loads(d['topics'])
        return d

    def list_devices(self, get):
        cfg = core.load_config()
        devices = [self._device_row(d) for d in self._devices()]
        return {'status': True, 'data': devices, 'offline_minutes': cfg['offline_minutes'], 'now': core.now()}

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
            if conn.execute('SELECT 1 FROM devices WHERE username=?', (username,)).fetchone():
                return _msg(False, 'A device with this name already exists')
            password = core.random_password(24)
            conn.execute('INSERT INTO devices(username, description, pw_hash, topics, created_at, client_id) '
                         'VALUES (?,?,?,?,?,?)',
                         (username, description, core.hash_password(password), json.dumps(topics), core.now(), username))
            core.add_event(conn, 'device_added', username)
            conn.commit()
        finally:
            conn.close()

        ok, detail = self._apply()
        if not ok:
            return _msg(False, detail)
        _write_log('Device added: %s' % username)
        return {'status': True, 'msg': 'Device created', 'data': self._connect_info(cfg, username, password)}

    def _device_by_id(self, conn, get):
        dev_id = _int(get, 'id', 0)
        return conn.execute('SELECT id, username FROM devices WHERE id=?', (dev_id,)).fetchone()

    def update_device(self, get):
        topics, err = core.normalize_topics(_arg(get, 'topics', '[]'))
        if err:
            return _msg(False, err)
        if not topics:
            return _msg(False, 'A device needs at least one topic rule')
        description = (_arg(get, 'description', '') or '').strip()[:200]
        conn = core.db_connect()
        try:
            row = self._device_by_id(conn, get)
            if not row:
                return _msg(False, 'Device not found')
            conn.execute('UPDATE devices SET topics=?, description=? WHERE id=?',
                         (json.dumps(topics), description, row['id']))
            core.add_event(conn, 'device_updated', row['username'])
            conn.commit()
        finally:
            conn.close()
        ok, detail = self._apply()
        return _msg(ok, 'Saved' if ok else detail)

    def set_device_enabled(self, get):
        enabled = 1 if _bool(_arg(get, 'enabled', '1')) else 0
        conn = core.db_connect()
        try:
            row = self._device_by_id(conn, get)
            if not row:
                return _msg(False, 'Device not found')
            conn.execute('UPDATE devices SET enabled=?, alerted=0 WHERE id=?', (enabled, row['id']))
            core.add_event(conn, 'device_enabled' if enabled else 'device_disabled', row['username'])
            conn.commit()
        finally:
            conn.close()
        ok, detail = self._apply()
        return _msg(ok, ('Enabled' if enabled else 'Disabled') if ok else detail)

    def reset_password(self, get):
        cfg = core.load_config()
        conn = core.db_connect()
        try:
            row = self._device_by_id(conn, get)
            if not row:
                return _msg(False, 'Device not found')
            username = row['username']
            password = core.random_password(24)
            conn.execute('UPDATE devices SET pw_hash=? WHERE id=?', (core.hash_password(password), row['id']))
            core.add_event(conn, 'password_reset', username)
            conn.commit()
        finally:
            conn.close()
        ok, detail = self._apply()
        if not ok:
            return _msg(False, detail)
        return {'status': True, 'msg': 'Password reset', 'data': self._connect_info(cfg, username, password)}

    def delete_device(self, get):
        conn = core.db_connect()
        try:
            row = self._device_by_id(conn, get)
            if not row:
                return _msg(False, 'Device not found')
            conn.execute('DELETE FROM devices WHERE id=?', (row['id'],))
            core.add_event(conn, 'device_deleted', row['username'])
            conn.commit()
        finally:
            conn.close()
        # The removed user loses all topic access immediately (Mosquitto reload /
        # EMQX auth endpoint); its socket closes on the next reconnect.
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
        after = _int(get, 'after', 0)
        prefix = (_arg(get, 'prefix', '') or '').strip()
        cfg = core.load_config()
        conn = core.db_connect()
        try:
            if prefix:
                like = prefix.rstrip('/').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%'
                cur = conn.execute("SELECT * FROM messages WHERE id>? AND (topic=? OR topic LIKE ? ESCAPE '\\') "
                                   "ORDER BY id DESC LIMIT 200", (after, prefix, like))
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
        err = core.validate_topic_name(topic)
        if err:
            return _msg(False, err)
        payload = _arg(get, 'payload', '') or ''
        qos = _int(get, 'qos', 0)
        qos = qos if qos in (0, 1, 2) else 0
        retain = _bool(_arg(get, 'retain', '0'))
        try:
            import paho.mqtt.publish as mqtt_publish
        except ImportError:
            return _msg(False, 'paho-mqtt is not installed in the panel Python. Reinstall the plugin.')
        try:
            mqtt_publish.single(topic, payload=payload, qos=qos, retain=retain,
                                hostname='127.0.0.1', port=int(cfg['plain_port']),
                                client_id='aapanel-publisher-%d' % int(time.time() * 1000),
                                auth={'username': core.MONITOR_USER, 'password': cfg['monitor_password']})
        except Exception as e:
            return _msg(False, 'Publish failed: %s' % e)
        return _msg(True, 'Published to %s' % topic)

    def get_viewer_credentials(self, get):
        """Credentials for the optional in-browser MQTT.js viewer (needs WSS)."""
        cfg = self._credentials(core.load_config())
        if not cfg.get('ws_enabled'):
            return _msg(False, 'Enable wss:// under TLS & WSS to use the direct (MQTT.js) viewer.')
        return {'status': True, 'url': 'wss://%s%s' % (cfg['ws_site'], cfg['ws_path']),
                'username': core.VIEWER_USER, 'password': cfg['viewer_password']}

    # ======================================================================
    # Rules
    # ======================================================================
    def _rule_row(self, r):
        d = dict(r)
        for k in ('conditions', 'actions', 'stats'):
            d[k] = json.loads(d[k] or ('{}' if k == 'stats' else '[]'))
        return d

    def list_rules(self, get):
        conn = core.db_connect()
        try:
            rows = [self._rule_row(r) for r in conn.execute('SELECT * FROM rules ORDER BY id')]
        finally:
            conn.close()
        mcfg = core.load_config()['mysql']
        return {'status': True, 'data': rows, 'mysql_ready': bool(mcfg.get('user') and mcfg.get('database')),
                'now': core.now()}

    def save_rule(self, get):
        rule, err = rules_mod.normalize_rule(_arg(get, 'rule', ''))
        if err:
            return _msg(False, err)
        rule_id = _int(get, 'id', 0)
        t = core.now()
        conn = core.db_connect()
        try:
            values = (rule['name'], 1 if rule['enabled'] else 0, rule['topic'],
                      json.dumps(rule['conditions']), json.dumps(rule['actions']), t)
            if rule_id:
                cur = conn.execute('UPDATE rules SET name=?, enabled=?, topic=?, conditions=?, actions=?, '
                                   "updated_at=?, stats='{}' WHERE id=?", values + (rule_id,))
                if not cur.rowcount:
                    return _msg(False, 'Rule not found')
            else:
                conn.execute('INSERT INTO rules(name, enabled, topic, conditions, actions, updated_at, created_at) '
                             'VALUES (?,?,?,?,?,?,?)', values + (t,))
            core.add_event(conn, 'rule_saved', '', rule['name'])
            conn.commit()
        finally:
            conn.close()
        return _msg(True, 'Rule saved. The monitor picks it up within a few seconds.')

    def set_rule_enabled(self, get):
        conn = core.db_connect()
        try:
            cur = conn.execute('UPDATE rules SET enabled=?, updated_at=? WHERE id=?',
                               (1 if _bool(_arg(get, 'enabled', '1')) else 0, core.now(), _int(get, 'id')))
            conn.commit()
        finally:
            conn.close()
        return _msg(bool(cur.rowcount), 'Saved' if cur.rowcount else 'Rule not found')

    def delete_rule(self, get):
        conn = core.db_connect()
        try:
            row = conn.execute('SELECT name FROM rules WHERE id=?', (_int(get, 'id'),)).fetchone()
            if not row:
                return _msg(False, 'Rule not found')
            conn.execute('DELETE FROM rules WHERE id=?', (_int(get, 'id'),))
            core.add_event(conn, 'rule_deleted', '', row['name'])
            conn.commit()
        finally:
            conn.close()
        return _msg(True, 'Rule deleted')

    def test_rule(self, get):
        """Dry run: does a sample message match, and what would each action do?"""
        rule, err = rules_mod.normalize_rule(_arg(get, 'rule', ''))
        if err:
            return _msg(False, err)
        topic = (_arg(get, 'topic', '') or '').strip()
        if core.validate_topic_name(topic):
            return _msg(False, 'Sample topic: %s' % core.validate_topic_name(topic))
        result = rules_mod.evaluate(rule, rules_mod.Message(topic, (_arg(get, 'payload', '') or '').encode('utf-8')))
        for c in result['conditions']:
            c['label'] = '%s %s %s' % (c['cond']['path'] or 'payload', c['cond']['op'], c['cond'].get('value', ''))
        return {'status': True, 'data': json.loads(json.dumps(result, default=str))}

    # ======================================================================
    # MySQL (rule storage)
    # ======================================================================
    def _panel_mysql_root(self):
        if not public:
            return None, None
        try:
            pw = public.M('config').where('id=?', (1,)).getField('mysql_root')
        except Exception:
            pw = None
        port = 3306
        for line in core.read_text('/etc/my.cnf').splitlines():
            line = line.strip()
            if line.startswith('port') and '=' in line:
                try:
                    port = int(line.split('=', 1)[1].strip())
                    break
                except ValueError:
                    pass
        return pw, port

    def setup_panel_mysql(self, get):
        """Create a dedicated database + user on the panel's MySQL server."""
        name = (_arg(get, 'database', 'mqtt_data') or 'mqtt_data').strip()
        if not rules_mod.TABLE_RE.match(name) or len(name) > 32:
            return _msg(False, 'Database name: letters, digits and "_" (max 32)')
        if not os.path.exists('/www/server/mysql/bin/mysql'):
            return _msg(False, 'MySQL is not installed in the panel (App Store > MySQL).')
        root_pw, port = self._panel_mysql_root()
        if not root_pw:
            return _msg(False, 'Could not read the panel\'s MySQL root password.')
        password = core.random_password(24)
        try:
            conn = rules_mod.mysql_connect({'host': '127.0.0.1', 'port': port, 'user': 'root', 'password': root_pw},
                                           database=False)
        except ImportError:
            return _msg(False, 'PyMySQL is not installed in the panel Python. Reinstall the plugin.')
        except Exception as e:
            return _msg(False, 'Cannot connect to MySQL as root: %s' % e)
        try:
            with conn.cursor() as cur:
                cur.execute('CREATE DATABASE IF NOT EXISTS %s DEFAULT CHARACTER SET utf8mb4' % rules_mod.q(name))
                for host in ('localhost', '127.0.0.1'):
                    try:
                        cur.execute('CREATE USER %s@%s IDENTIFIED BY %s', (name, host, password))
                    except Exception:
                        cur.execute('ALTER USER %s@%s IDENTIFIED BY %s', (name, host, password))
                    cur.execute('GRANT ALL PRIVILEGES ON %s.* TO %%s@%%s' % rules_mod.q(name), (name, host))
                cur.execute('FLUSH PRIVILEGES')
        except Exception as e:
            return _msg(False, 'MySQL error: %s' % e)
        finally:
            conn.close()
        cfg = core.load_config()
        cfg['mysql'] = {'host': '127.0.0.1', 'port': port, 'user': name, 'password': password,
                        'database': name, 'managed': True}
        core.save_config(cfg)
        self._register_panel_database(name, password)
        _write_log('MySQL database %s created for MQTT rules' % name)
        return _msg(True, 'Database %s created and connected.' % name)

    def _register_panel_database(self, name, password):
        """Best effort: show the database under the panel's Databases page."""
        try:
            if not public.M('databases').where('name=?', (name,)).count():
                public.M('databases').add('name,username,password,accept,ps,addtime',
                                          (name, name, password, '127.0.0.1', 'MQTT Manager',
                                           time.strftime('%Y-%m-%d %H:%M:%S')))
        except Exception:
            pass

    def save_mysql(self, get):
        cfg = core.load_config()
        password = _arg(get, 'password', '')
        mcfg = {
            'host': (_arg(get, 'host', '127.0.0.1') or '127.0.0.1').strip(),
            'port': _int(get, 'port', 3306),
            'user': (_arg(get, 'user', '') or '').strip(),
            'password': cfg['mysql'].get('password', '') if password == '********' else password,
            'database': (_arg(get, 'database', '') or '').strip(),
            'managed': False,
        }
        if not (mcfg['user'] and mcfg['database']):
            return _msg(False, 'User and database are required')
        ok, detail = self._mysql_check(mcfg)
        if not ok:
            return _msg(False, detail)
        cfg['mysql'] = mcfg
        core.save_config(cfg)
        return _msg(True, 'MySQL connection saved (%s)' % detail)

    def _mysql_check(self, mcfg):
        try:
            conn = rules_mod.mysql_connect(mcfg)
        except ImportError:
            return False, 'PyMySQL is not installed in the panel Python. Reinstall the plugin.'
        except Exception as e:
            return False, 'Connection failed: %s' % e
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT VERSION()')
                return True, 'MySQL %s' % cur.fetchone()[0]
        finally:
            conn.close()

    def test_mysql(self, get):
        mcfg = core.load_config()['mysql']
        if not (mcfg.get('user') and mcfg.get('database')):
            return _msg(False, 'MySQL is not configured')
        ok, detail = self._mysql_check(mcfg)
        return _msg(ok, detail)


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
    for backup, target in ((core.MOSQUITTO_CONF_BACKUP, core.MOSQUITTO_CONF), (emqx.EMQX_CONF_BACKUP, emqx.EMQX_CONF)):
        if os.path.isfile(backup) and os.path.isdir(os.path.dirname(target)):
            shutil.copyfile(backup, target)
    print('Cleanup done (broker: %s)' % cfg.get('broker'))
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
    elif cmd == 'broker':
        print(core.load_config().get('broker'))
    else:
        print(__doc__)
