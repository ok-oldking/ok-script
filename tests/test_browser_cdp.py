import asyncio
import http.server
import importlib.util
import os
import shutil
import tempfile
import threading
import unittest

from ok.device import browser_cdp
from ok.device.browser_audio import SET_MEDIA_MUTED
from ok.device.capture_methods.browser import FAKE_POINTER_LOCK_JS
from ok.device.capture_methods.browser_webrtc import PEER_CONNECTION_REGISTRY_JS


class TestLaunchArguments(unittest.TestCase):
    def test_feature_lists_are_merged_into_one_switch(self):
        args = browser_cdp.build_args(['--disable-features=CalculateNativeWinOcclusion', '--mute-audio'], False)
        disable = [a for a in args if a.startswith('--disable-features=')]
        self.assertEqual(1, len(disable))
        self.assertIn('CalculateNativeWinOcclusion', disable[0])
        self.assertIn('msForceBrowserSignIn', disable[0])
        self.assertIn('--mute-audio', args)
        self.assertIn('--disable-sync', args)
        self.assertIn('--edge-skip-compat-layer-relaunch', args)
        self.assertNotIn('--no-sandbox', args)

    def test_repeated_disabled_blink_features_are_merged(self):
        args = browser_cdp.build_args(['--disable-blink-features=FeatureA,FeatureB',
                                       '--disable-blink-features=FeatureB,FeatureC'], False)
        disabled = [a for a in args if a.startswith('--disable-blink-features=')]
        self.assertEqual(['--disable-blink-features=FeatureA,FeatureB,FeatureC'], disabled)

    def test_no_disabled_blink_features_by_default(self):
        for headless in (False, True):
            with self.subTest(headless=headless):
                args = browser_cdp.build_args([], headless)
                self.assertFalse(any(arg.startswith('--disable-blink-features') for arg in args))

    def test_headless_switches_only_when_headless(self):
        self.assertNotIn('--headless', browser_cdp.build_args([], False))
        self.assertIn('--headless', browser_cdp.build_args([], True))

    def test_function_expressions_are_told_from_scripts(self):
        for source in ('() => 1', 'async ({wsUrl}) => {}', 'muted => {}', 'function () {}', 'async function f() {}'):
            self.assertTrue(browser_cdp.FUNCTION_RE.match(source), source)
        for source in ('document.title', '(1 + 2)', 'const a = 1; a', 'window.x.length'):
            self.assertFalse(browser_cdp.FUNCTION_RE.match(source), source)


# 127.0.0.1 and localhost are different sites, so with --site-per-process each iframe below
# runs in its own renderer process, like a cloud game embedded from another domain.
def page_html(port):
    return (f'<title>top</title><body style="margin:0">'
            f'<iframe src="http://localhost:{port}/child" '
            f'style="position:absolute;left:30px;top:40px;width:300px;height:200px;border:0"></iframe></body>')


def child_html(port):
    return (f'<title>child</title><body style="margin:0"><audio id="a"></audio>'
            f'<script>window.pc = new RTCPeerConnection();</script>'
            f'<iframe src="http://127.0.0.1:{port}/grandchild" '
            f'style="position:absolute;left:10px;top:5px;width:100px;height:50px;border:0"></iframe></body>')


GRANDCHILD = '<title>grandchild</title><body></body>'
SLOW_SECONDS = 3


class Server:
    def __init__(self):
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith('/slow'):
                    threading.Event().wait(SLOW_SECONDS)
                    body = '<title>slow</title>'
                elif self.path.startswith('/grandchild'):
                    body = GRANDCHILD
                elif self.path.startswith('/child'):
                    body = child_html(server.port)
                else:
                    body = page_html(server.port)
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.end_headers()
                    self.wfile.write(body.encode())
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(('0.0.0.0', 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f'http://127.0.0.1:{self.port}/'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@unittest.skipUnless(importlib.util.find_spec('websockets'), 'websockets is not installed')
@unittest.skipUnless(browser_cdp.find_executable('msedge'), 'Edge is not installed')
class TestBrowserCdpInEdge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = Server()
        self.addCleanup(self.server.close)
        self.profile = tempfile.mkdtemp(prefix='ok-cdp-test-')
        self.addCleanup(shutil.rmtree, self.profile, True)
        self.context = await browser_cdp.launch_persistent_context(
            self.profile, channel='msedge', headless=True, args=['--site-per-process'],
            viewport={'width': 640, 'height': 360})
        self.addAsyncCleanup(self.context.close)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()

    async def child_frames(self, count):
        for _ in range(100):
            frames = [f for f in self.page.frames if f is not self.page.main_frame and f.url]
            if len(frames) >= count:
                return frames
            await asyncio.sleep(0.05)
        self.fail(f'expected {count} child frames, got {[f.url for f in self.page.frames]}')

    async def test_init_scripts_and_evaluate_reach_every_cross_site_frame(self):
        await self.context.add_init_script(script=f'({PEER_CONNECTION_REGISTRY_JS})()')
        await self.context.add_init_script(script=f'({FAKE_POINTER_LOCK_JS})()')
        await self.page.goto(self.server.url)
        child, grandchild = sorted(await self.child_frames(2), key=lambda f: len(f.url))
        self.assertEqual(f'http://localhost:{self.server.port}/child', child.url)
        self.assertEqual('child', await child.evaluate('document.title'))
        self.assertEqual('grandchild', await grandchild.evaluate('document.title'))
        # Registered before the iframe's own script created its connection.
        self.assertEqual(1, await child.evaluate('window.__okPeerConnections.length'))
        self.assertTrue(await grandchild.evaluate('typeof window.__okRequestPointerLock === "function"'))
        self.assertEqual(42, await child.evaluate('async ({x}) => x * 2', {'x': 21}))
        for frame in self.page.frames:
            await frame.evaluate(SET_MEDIA_MUTED, True)
        self.assertEqual(0, await child.evaluate('document.getElementById("a").volume'))

    async def test_iframe_positions_add_up_across_processes(self):
        await self.page.goto(self.server.url)
        child, grandchild = sorted(await self.child_frames(2), key=lambda f: len(f.url))
        self.assertEqual({'x': 30, 'y': 40, 'width': 300, 'height': 200},
                         await (await child.frame_element()).bounding_box())
        self.assertEqual({'x': 40, 'y': 45, 'width': 100, 'height': 50},
                         await (await grandchild.frame_element()).bounding_box())
        with self.assertRaises(browser_cdp.Error):
            await self.page.main_frame.frame_element()

    async def test_navigation_replaces_the_old_documents_frames(self):
        loads = []
        self.page.on('load', loads.append)
        await self.page.goto(self.server.url)
        await self.child_frames(2)
        self.assertEqual([self.page], loads)
        await self.page.goto(self.server.url + 'grandchild')
        self.assertEqual([self.page, self.page], loads)
        self.assertEqual([self.page.main_frame], self.page.frames)
        self.assertEqual('grandchild', await self.page.title())

    async def test_scripts_statements_and_errors(self):
        await self.page.goto(self.server.url)
        self.assertEqual(3, await self.page.evaluate('const a = 1; a + 2'))
        self.assertIsNone(await self.page.evaluate('undefined'))
        with self.assertRaisesRegex(browser_cdp.Error, 'boom'):
            await self.page.evaluate('() => { throw new Error("boom"); }')

    async def test_navigation_timeout(self):
        with self.assertRaises(TimeoutError):
            await self.page.goto(self.server.url + 'slow', timeout=500)

    async def test_viewport_screenshot_and_pages(self):
        await self.page.goto(self.server.url)
        self.assertEqual([640, 360], await self.page.evaluate('[innerWidth, innerHeight]'))
        await self.page.set_viewport_size({'width': 500, 'height': 300})
        self.assertEqual([500, 300], await self.page.evaluate('[innerWidth, innerHeight]'))
        self.assertEqual(b'\x89PNG', (await self.page.screenshot(type='png'))[:4])
        other = await self.context.new_page()
        self.assertEqual(2, len(self.context.pages))
        await other.close()
        self.assertTrue(other.is_closed())
        self.assertEqual([self.page], self.context.pages)

    async def test_local_network_access_can_be_granted(self):
        await self.context.grant_permissions(['local-network-access'], origin=self.server.url.rstrip('/'))
        with self.assertRaises(browser_cdp.Error):
            await self.context.grant_permissions(['no-such-permission'])

    async def test_browser_exit_closes_pages_and_close_leaves_no_process(self):
        tree = browser_cdp._process_tree(self.context._process.pid)
        self.assertTrue(tree)
        browser_cdp._kill_tree(self.context._process.pid)  # as when the user closes the window
        for _ in range(100):
            if self.page.is_closed():
                break
            await asyncio.sleep(0.05)
        self.assertTrue(self.page.is_closed())
        with self.assertRaises(browser_cdp.TargetClosedError):
            await self.page.evaluate('1')
        await self.context.close()
        self.assertFalse([p for p in tree if p.is_running()])


LAUNCH_AND_WAIT = '''
import asyncio, sys
from ok.device import browser_cdp

async def main():
    context = await browser_cdp.launch_persistent_context(sys.argv[1], channel='msedge', headless=True)
    print('PID', context._process.pid, flush=True)
    await asyncio.sleep(60)

asyncio.run(main())
'''


@unittest.skipUnless(importlib.util.find_spec('websockets'), 'websockets is not installed')
@unittest.skipUnless(browser_cdp.find_executable('msedge'), 'Edge is not installed')
class TestBrowserEndsWithApp(unittest.TestCase):
    def test_browser_and_helpers_end_when_the_app_is_killed(self):
        import subprocess
        import sys
        import psutil
        profile = tempfile.mkdtemp(prefix='ok-cdp-test-')
        self.addCleanup(shutil.rmtree, profile, True)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        app = subprocess.Popen([sys.executable, '-c', LAUNCH_AND_WAIT, profile], cwd=root,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(app.kill)
        pid = next(int(line.split()[1]) for line in app.stdout if line.startswith('PID '))
        tree = browser_cdp._process_tree(pid)
        self.assertGreater(len(tree), 1)
        app.kill()  # no cleanup code runs, as in a crash
        gone, alive = psutil.wait_procs(tree, timeout=10)
        self.assertEqual([], alive)


@unittest.skipUnless(browser_cdp.find_executable('msedge'), 'Edge is not installed')
class TestLaunchFailures(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_channel(self):
        with self.assertRaises(browser_cdp.Error):
            await browser_cdp.launch_persistent_context(tempfile.gettempdir(), channel='netscape')

    async def test_missing_executable(self):
        with self.assertRaises(browser_cdp.Error):
            await browser_cdp.launch_persistent_context(
                tempfile.gettempdir(), executable_path=os.path.join(tempfile.gettempdir(), 'missing.exe'))
