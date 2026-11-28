# coding: utf-8
"""Render tools/cover/cover.html to docs/images/social-preview.png (1280x640).

    python tools/cover/render.py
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'ui-preview'))
from screenshots import ROOT, Quiet, find_browser  # noqa: E402

OUT = os.path.join(ROOT, 'docs', 'images', 'social-preview.png')


def main():
    browser = find_browser()
    if not browser:
        sys.exit('Chrome or Edge not found')
    httpd = socketserver.TCPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=ROOT))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    profile = tempfile.mkdtemp(prefix='mqm-cover-')
    url = 'http://127.0.0.1:%d/tools/cover/cover.html' % httpd.server_address[1]
    subprocess.run([browser, '--headless=new', '--disable-gpu', '--hide-scrollbars', '--force-device-scale-factor=1',
                    '--user-data-dir=%s' % profile, '--window-size=1280,640', '--virtual-time-budget=8000',
                    '--screenshot=%s' % OUT, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    httpd.shutdown()
    shutil.rmtree(profile, ignore_errors=True)
    print(OUT if os.path.exists(OUT) else 'FAILED')


if __name__ == '__main__':
    main()
