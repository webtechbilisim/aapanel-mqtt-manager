# coding: utf-8
"""
Alert delivery for the MQTT Manager.

1. aaPanel's own message channels (class/msg/<name>_msg.py: mail, telegram,
   dingding, feishu, weixin ...). Their Python API differs a little between
   panel versions, so every call is defensive and the result is reported back.
2. A generic JSON webhook.
3. A direct Telegram bot (fallback when the panel channel is not configured).
"""
import glob
import json
import os
import sys
import urllib.parse
import urllib.request

PANEL_DIR = '/www/server/panel'
MSG_DIR = os.path.join(PANEL_DIR, 'class/msg')


def available_panel_channels():
    """Names of the message modules the installed panel ships, e.g. ['mail', 'telegram']."""
    names = []
    for path in glob.glob(os.path.join(MSG_DIR, '*_msg.py')):
        name = os.path.basename(path)[:-len('_msg.py')]
        if name and not name.startswith('_'):
            names.append(name)
    return sorted(names)


def _panel_channel(name):
    class_dir = os.path.join(PANEL_DIR, 'class')
    if class_dir not in sys.path:
        sys.path.insert(0, class_dir)
    try:
        import public  # noqa: aaPanel module
        if hasattr(public, 'init_msg'):
            obj = public.init_msg(name)
            if obj:
                return obj
    except Exception:
        pass
    # Fallback: import the module directly
    if MSG_DIR not in sys.path:
        sys.path.insert(0, MSG_DIR)
    mod = __import__('%s_msg' % name)
    return getattr(mod, '%s_msg' % name)()


def send_panel(name, title, body):
    obj = _panel_channel(name)
    text = '%s\n\n%s' % (title, body)
    errors = []
    # Different panel versions expose different signatures; try the common ones.
    attempts = []
    if hasattr(obj, 'push_data'):
        attempts.append(lambda: obj.push_data({'msg': text, 'title': title}))
    if hasattr(obj, 'send_msg'):
        attempts.append(lambda: obj.send_msg(text, title=title))
        attempts.append(lambda: obj.send_msg(text))
    for attempt in attempts:
        try:
            res = attempt()
            if isinstance(res, dict) and res.get('status') is False:
                errors.append(str(res.get('msg')))
                continue
            return True, 'sent'
        except TypeError as e:
            errors.append(str(e))
        except Exception as e:
            errors.append(str(e))
            break
    return False, '; '.join(errors) or 'channel has no send method'


def _post(url, data, headers=None, timeout=10):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def send_webhook(url, title, body, extra=None):
    payload = {'title': title, 'text': body, 'source': 'aapanel-mqtt-manager'}
    payload.update(extra or {})
    status = _post(url, json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})
    return 200 <= status < 300, 'HTTP %d' % status


def send_telegram(token, chat_id, title, body):
    url = 'https://api.telegram.org/bot%s/sendMessage' % token
    data = urllib.parse.urlencode({'chat_id': chat_id, 'text': '%s\n\n%s' % (title, body)}).encode()
    status = _post(url, data)
    return 200 <= status < 300, 'HTTP %d' % status


def notify(cfg, title, body, extra=None):
    """Send through every configured channel. Returns [(channel, ok, detail)]."""
    results = []
    for name in cfg.get('alert_panel_channels') or []:
        try:
            ok, detail = send_panel(name, title, body)
        except Exception as e:
            ok, detail = False, str(e)
        results.append(('panel:' + name, ok, detail))
    if cfg.get('alert_webhook'):
        try:
            ok, detail = send_webhook(cfg['alert_webhook'], title, body, extra)
        except Exception as e:
            ok, detail = False, str(e)
        results.append(('webhook', ok, detail))
    if cfg.get('alert_telegram_token') and cfg.get('alert_telegram_chat'):
        try:
            ok, detail = send_telegram(cfg['alert_telegram_token'], cfg['alert_telegram_chat'], title, body)
        except Exception as e:
            ok, detail = False, str(e)
        results.append(('telegram', ok, detail))
    return results
