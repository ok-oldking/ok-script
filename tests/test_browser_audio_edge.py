import unittest

from ok.device.browser_audio import SET_MEDIA_MUTED
from tests.browser_edge_helpers import EdgeTestCase, skip_without_edge


@skip_without_edge
class TestBrowserAudioInEdge(EdgeTestCase):
    async def test_sdk_startup_unmute_and_new_media_restore_their_volume(self):
        page = await self.open('<audio id="game" muted></audio><video id="video" muted></video>')
        game = "document.querySelector('#game')"
        await page.evaluate(f'{game}.volume = 0.4')
        await page.evaluate(SET_MEDIA_MUTED, True)
        # The cloud SDK unmutes its stream after connecting. Background silence
        # must survive that transition without changing the SDK's mute flag.
        await page.evaluate(f'{game}.muted = false')
        self.assertTrue(await page.evaluate(f'{game}.volume === 0 && !{game}.muted'))
        await page.evaluate("const audio = new Audio(); audio.id = 'late'; document.body.append(audio)")
        await self.wait_for("document.querySelector('#late').volume === 0")
        await page.evaluate(f'{game}.volume = 0.6')
        await self.wait_for(f'{game}.volume === 0')
        await page.evaluate(SET_MEDIA_MUTED, False)
        states = await page.evaluate(
            "[...document.querySelectorAll('audio,video')].map(e => ({muted: e.muted, volume: e.volume}))")
        self.assertEqual([False, True, False], [state['muted'] for state in states])
        self.assertEqual([0.6, 1, 1], [state['volume'] for state in states])


if __name__ == '__main__':
    unittest.main()
