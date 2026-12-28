import asyncio
import unittest

from ok.device.capture_methods.browser import FAKE_POINTER_LOCK_JS, POINTER_LOCK_OFF_JS
from browser_edge_helpers import EdgeTestCase, skip_without_edge

# Mimics the cloud game SDK: caches requestPointerLock on the element, locks on mouse down and
# sends Esc (records 'esc') when the lock is lost or refused.
SDK_PAGE = '''<video id="game" style="width:400px;height:300px;display:block"></video><script>
  window.events = [];
  const v = document.getElementById('game');
  v.requestPointerLock = v.requestPointerLock || v.webkitRequestPointerLock;
  v.onmousedown = e => { events.push('down' + e.button);
    if (document.pointerLockElement !== v) v.requestPointerLock().catch(() => events.push('rejected')); };
  document.onpointerlockchange = () => events.push(document.pointerLockElement === v ? 'locked' : 'esc');
  document.onpointerlockerror = () => events.push('esc');
</script>'''

# Chromium refuses pointer lock when the browser window is not the OS foreground window, which is
# the normal case for automation. Headless grants it, so reproduce the refusal explicitly.
REFUSE_LOCK = '''Element.prototype.requestPointerLock = function () {
  setTimeout(() => document.dispatchEvent(new Event('pointerlockerror')));
  return Promise.reject(new DOMException('not focused', 'WrongDocumentError'));
};'''


@skip_without_edge
class TestFakePointerLockInEdge(EdgeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.context.add_init_script(script=REFUSE_LOCK)

    async def middle_click_events(self):
        await self.click(200, 150, button='middle')
        await asyncio.sleep(0.1)
        return await self.page.evaluate('window.events')

    async def test_background_window_refuses_lock_without_fake(self):
        await self.open(SDK_PAGE)
        self.assertEqual(['down1', 'esc', 'rejected'], sorted(await self.middle_click_events()))

    async def test_init_script_grants_lock_on_click(self):
        await self.context.add_init_script(script=f'({FAKE_POINTER_LOCK_JS})()')
        await self.open(SDK_PAGE)
        self.assertEqual(['down1', 'locked'], await self.middle_click_events())
        await self.page.evaluate('document.exitPointerLock()')
        self.assertIsNone(await self.page.evaluate('document.pointerLockElement'))

    async def test_patching_already_loaded_page_replaces_cached_function(self):
        await self.open(SDK_PAGE)
        self.assertTrue(await self.page.evaluate(FAKE_POINTER_LOCK_JS))
        self.assertTrue(await self.page.evaluate(FAKE_POINTER_LOCK_JS))  # idempotent
        self.assertEqual(['down1', 'locked'], await self.middle_click_events())

    async def test_off_script_keeps_the_page_in_cursor_mode(self):
        # 'off' rejects the request instead of faking a grant: the page stays unlocked, so the
        # SDK keeps using absolute coordinates and never switches to its locked-mouse branch.
        await self.context.add_init_script(script=f'({POINTER_LOCK_OFF_JS})()')
        await self.open(SDK_PAGE)
        self.assertEqual(['down1', 'rejected'], sorted(await self.middle_click_events()))
        self.assertIsNone(await self.page.evaluate('document.pointerLockElement'))
        self.assertTrue(await self.page.evaluate(POINTER_LOCK_OFF_JS))  # idempotent
        await self.page.evaluate('window.events = []')
        self.assertEqual(['down1', 'rejected'], sorted(await self.middle_click_events()))


if __name__ == '__main__':
    unittest.main()
