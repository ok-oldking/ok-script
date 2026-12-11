"""Run a page in a headless Edge driven by ok.device.browser_cdp, for real-browser tests."""
import asyncio
import http.server
import importlib.util
import shutil
import tempfile
import threading
import time
import unittest

from ok.device import browser_cdp

EDGE_AVAILABLE = bool(importlib.util.find_spec('websockets')) and bool(browser_cdp.find_executable('msedge'))
skip_without_edge = unittest.skipUnless(EDGE_AVAILABLE, 'Edge or websockets is not installed')


class PageServer:
    """Serves test pages over HTTP: production loads pages by URL, so init scripts run as they do there."""

    def __init__(self):
        self.pages = {}
        pages = self.pages

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = pages.get(self.path.split('?')[0], '').encode()
                self.send_response(200 if self.path.split('?')[0] in pages else 404)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.origin = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def add(self, html):
        path = f'/page{len(self.pages)}'
        self.pages[path] = html
        return self.origin + path

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class EdgeTestCase(unittest.IsolatedAsyncioTestCase):
    viewport = {'width': 640, 'height': 360}

    async def asyncSetUp(self):
        self.server = PageServer()
        self.addCleanup(self.server.close)
        profile = tempfile.mkdtemp(prefix='ok-edge-test-')
        self.addCleanup(shutil.rmtree, profile, True)
        self.context = await browser_cdp.launch_persistent_context(
            profile, channel='msedge', headless=True, viewport=self.viewport)
        self.addAsyncCleanup(self.context.close)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()

    async def open(self, html, page=None):
        page = page or self.page
        await page.goto(self.server.add(html))
        return page

    async def click(self, x, y, button='left', page=None):
        session = (page or self.page)._session
        buttons = {'left': 1, 'right': 2, 'middle': 4}
        for kind in ('mousePressed', 'mouseReleased'):
            await session.send('Input.dispatchMouseEvent', {
                'type': kind, 'x': x, 'y': y, 'button': button, 'clickCount': 1,
                'buttons': buttons[button] if kind == 'mousePressed' else 0})

    async def wait_for(self, expression, timeout=5, page=None):
        page = page or self.page
        deadline = time.monotonic() + timeout
        while not await page.evaluate(expression):
            if time.monotonic() > deadline:
                self.fail(f'timed out waiting for {expression}')
            await asyncio.sleep(0.05)
