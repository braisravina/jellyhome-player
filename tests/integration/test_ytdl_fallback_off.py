"""Every new mpv handle has ytdl switched off before anything is loaded into
it (F57; docs/auth-headers.md section 2e).

Driven through the real ``_ensure_mpv`` -> ``_init_mpv`` ->
``_configure_new_mpv`` re-open and the real ``_play_media``, against the
journaled fake mpv. ``tests/integration/test_realmpv_ytdl.py`` is the half a
fake cannot answer: that the write actually stops mpv running yt-dlp.
"""

import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# ...and the repo root, for the same reason test_playback_start.py gives.
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
import _harness as h  # noqa: E402

player_module = h.import_player_with_fake_mpv()

YTDL_OFF = "mpv.set:ytdl=False"


def _video():
    from tests.integration.test_player_state_machine import FakeVideo

    video = FakeVideo(item_id="v")
    video.item = {"MediaType": "Video"}
    video.get_proper_title = lambda: "v"
    video.get_current_streams = lambda: (None, None)
    return video


class EveryNewHandleTest(unittest.TestCase):

    def test_a_reopened_handle_gets_it_before_the_file_is_handed_over(self):
        """The re-open is the case that matters: idle-quit and crash
        recovery build a fresh mpv, which reads the user's mpv.conf again."""
        pm = h.build_player(player_module, test=self)
        pm.action_trigger = threading.Event()
        pm.timeline_trigger = threading.Event()
        old = pm._player
        pm._mpv_alive = False
        pm.journal.mark("reopen")
        timer = threading.Timer(
            0.3, lambda: pm._player.fire_property("duration", 100.0))
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(player_module.settings, "playback_timeout", 3):
            pm._play_media(_video(), "http://example.invalid/s.mkv",
                           is_initial_play=True)
        self.assertIsNot(pm._player, old, "the start did not re-open mpv")
        pm.journal.order("test:reopen", YTDL_OFF, "mpv.play")
        self.assertIs(pm._player.ytdl, False)

    def test_each_reopen_writes_it_again(self):
        pm = h.build_player(player_module, test=self)
        for n in range(2):
            pm._mpv_alive = False
            pm._ensure_mpv()
        self.assertEqual(pm.journal.count(YTDL_OFF), 2)


if __name__ == "__main__":
    unittest.main()
