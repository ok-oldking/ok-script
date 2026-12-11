import unittest

from ok.device.interaction_methods.browser import BrowserInteraction
from tests.browser_edge_helpers import EdgeTestCase, skip_without_edge

# Records the DOM events a cloud game SDK reads.
RECORDER = '''<body style="margin:0"><input id="t" style="position:absolute;left:300px;top:300px">
<script>
window.log = [];
const rec = (e) => log.push(e instanceof KeyboardEvent
  ? [e.type, e.key, e.code, e.keyCode, e.repeat, e.shiftKey, e.ctrlKey]
  : e instanceof WheelEvent ? [e.type, e.deltaY]
  : [e.type, e.clientX, e.clientY, e.button, e.buttons, e.detail]);
for (const t of ['keydown', 'keyup', 'mousedown', 'mouseup', 'click', 'auxclick', 'wheel']) addEventListener(t, rec, true);
addEventListener('contextmenu', e => e.preventDefault());
</script></body>'''


@skip_without_edge
class TestBrowserInputInEdge(EdgeTestCase):
    def key(self, name):
        interaction = BrowserInteraction.__new__(BrowserInteraction)
        BrowserInteraction.__init__(interaction, None)
        return interaction._map_key(name)

    async def test_keys_use_playwright_names_and_codes(self):
        page = await self.open(RECORDER)
        await page.keyboard.press(self.key('esc'))
        await page.keyboard.press(self.key('space'))
        await page.keyboard.down(self.key('lshift'))
        await page.keyboard.press(self.key('f1'))
        await page.keyboard.up(self.key('lshift'))
        await page.keyboard.down('w')
        await page.keyboard.down('w')
        await page.keyboard.up('w')
        self.assertEqual([
            ['keydown', 'Escape', 'Escape', 27, False, False, False],
            ['keyup', 'Escape', 'Escape', 27, False, False, False],
            ['keydown', ' ', 'Space', 32, False, False, False],
            ['keyup', ' ', 'Space', 32, False, False, False],
            ['keydown', 'Shift', 'ShiftLeft', 16, False, True, False],
            ['keydown', 'F1', 'F1', 112, False, True, False],
            ['keyup', 'F1', 'F1', 112, False, True, False],
            ['keyup', 'Shift', 'ShiftLeft', 16, False, False, False],
            ['keydown', 'w', 'KeyW', 87, False, False, False],
            ['keydown', 'w', 'KeyW', 87, True, False, False],
            ['keyup', 'w', 'KeyW', 87, False, False, False],
        ], await page.evaluate('window.log'))

    async def test_typed_text_and_shortcuts(self):
        page = await self.open(RECORDER)
        await page.mouse.click(310, 310)
        await page.keyboard.type('Hi, 世界!')
        await page.keyboard.press('Control+a')
        await page.keyboard.press('Backspace')
        await page.keyboard.type('ok')
        self.assertEqual('ok', await page.evaluate('document.getElementById("t").value'))

    async def test_mouse_buttons_drag_and_wheel(self):
        page = await self.open(RECORDER)
        await page.mouse.click(10, 20, button='right')
        await page.mouse.click(30, 40, button='middle', delay=10)
        await page.mouse.move(50, 60)
        await page.mouse.down()
        await page.mouse.move(70, 80, steps=4)
        await page.mouse.up()
        await page.mouse.wheel(0, -300)
        await self.wait_for('window.log.some(e => e[0] === "wheel")')
        self.assertEqual([
            ['mousedown', 10, 20, 2, 2, 1], ['mouseup', 10, 20, 2, 0, 1], ['auxclick', 10, 20, 2, 0, 1],
            ['mousedown', 30, 40, 1, 4, 1], ['mouseup', 30, 40, 1, 0, 1], ['auxclick', 30, 40, 1, 0, 1],
            ['mousedown', 50, 60, 0, 1, 1], ['mouseup', 70, 80, 0, 0, 1], ['click', 70, 80, 0, 0, 1],
            ['wheel', -300],
        ], await page.evaluate('window.log'))

    async def test_unknown_key_is_refused(self):
        from ok.device.browser_cdp import Error
        with self.assertRaises(Error):
            await self.page.keyboard.press('NoSuchKey')


if __name__ == '__main__':
    unittest.main()
