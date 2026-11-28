# coding: utf-8
"""
Render the plugin UI with demo data and save screenshots for the docs.

    python tools/ui-preview/screenshots.py            # all shots, tr + en -> docs/images/ui/<lang>/
    python tools/ui-preview/screenshots.py overview   # only the named shots

Needs Google Chrome or Microsoft Edge (headless) and internet access for the
CDN scripts (jQuery, Bootstrap CSS, QR code library).
"""
import functools
import http.server
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
OUT = os.path.join(ROOT, 'docs', 'images', 'ui')
LANGS = ('tr', 'en')   # demo data language (device names, domain)

# name: (query string, window height)
SHOTS = {
    'overview':     ('tab=overview', 700),
    'tls-wss':      ('tab=secure', 700),
    'device-add':   ('tab=devices&modal=addDevice', 600),
    'device-creds': ('tab=devices&modal=creds', 640),
    'devices':      ('tab=devices', 560),
    'live-topics':  ('tab=topics', 620),
    'database':     ('tab=database', 640),
    'rule-mysql':   ('tab=rules&modal=ruleMysql', 760),
    'alerts':       ('tab=alerts', 560),
    'rule-alert':   ('tab=rules&modal=ruleAlert', 760),
    'rules':        ('tab=rules', 520),
}

BROWSERS = [
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
]


def find_browser():
    for b in BROWSERS:
        if os.path.exists(b):
            return b
    return shutil.which('msedge') or shutil.which('chrome') or shutil.which('chromium')


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def main():
    browser = find_browser()
    if not browser:
        sys.exit('Edge or Chrome not found')
    handler = functools.partial(Quiet, directory=ROOT)
    httpd = socketserver.TCPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    profile = tempfile.mkdtemp(prefix='mqm-shots-')   # separate profile: works while the browser is open
    names = sys.argv[1:] or list(SHOTS)
    jobs = [(lang, name) for lang in LANGS for name in names]
    for lang, name in jobs:
        os.makedirs(os.path.join(OUT, lang), exist_ok=True)
        query, height = SHOTS[name]
        path = os.path.join(OUT, lang, name + '.png')
        url = 'http://127.0.0.1:%d/tools/ui-preview/index.html?lang=%s&%s' % (port, lang, query)
        subprocess.run([browser, '--headless=new', '--disable-gpu', '--hide-scrollbars', '--force-device-scale-factor=1',
                        '--user-data-dir=%s' % profile,
                        '--window-size=1048,%d' % height, '--virtual-time-budget=8000', '--screenshot=%s' % path, url],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        print('%s/%-14s %s' % (lang, name, 'ok' if os.path.exists(path) else 'FAILED'))
    httpd.shutdown()
    shutil.rmtree(profile, ignore_errors=True)


if __name__ == '__main__':
    main()
