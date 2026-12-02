"""The real ``_play_media`` writes the auth header, under ``_lock``, before the
file is handed over -- and a second start's write waits for the first load
(F57, G2/G3).

``tests/test_auth_header_lifecycle.py`` pins that ``play()`` itself never
writes ``http-header-fields`` and drives the failure and overlap paths
against a stand-in load. What a stand-in cannot prove is that the real load
does its half: these run the real ``_play_media`` against the journaled
fake mpv. Synthetic token, ``.invalid`` hosts, no network. See
docs/auth-headers.md section 2c.
"""

import os
import sys
import threading
import time
import types
import unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# ...and the repo root, for the same reason test_playback_start.py gives.
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
import _harness as h  # noqa: E402

player_module = h.import_player_with_fake_mpv()

SERVER = "https://jellyfin.example.invalid"
TOKEN = "SYNTHETIC_AT_LOAD_TOKEN"
HEADER = "mpv.set:http_header_fields"


def _client():
    return NS(
        http=NS(_get_authenication_header=lambda:
                'MediaBrowser Token="%s"' % TOKEN),
        config=NS(data={"auth.server": SERVER, "auth.token": TOKEN}))


def _video(item_id, with_header):
    from tests.integration.test_player_state_machine import FakeVideo

    video = FakeVideo(item_id=item_id, client=_client())
    video.item = {"MediaType": "Video"}
    video.get_proper_title = lambda: item_id
    video.get_current_streams = lambda: (None, None)
    video.subtitle_url = {}
    video.auth_via_header = with_header
    # The real fallback, so a refused header is answered the way a real
    # Video answers it (a FakeVideo has neither).
    from jellyfin_mpv_shim.media import Video
    video.authorize_url = types.MethodType(Video.authorize_url, video)
    video.reauthorize_sidecars = types.MethodType(
        Video.reauthorize_sidecars, video)
    return video


def _build(test):
    pm = h.build_player(player_module, test=test)
    pm.action_trigger = threading.Event()
    pm.timeline_trigger = threading.Event()
    pm.lock_held_at_install = []
    real = pm._install_auth_header

    def install(video, url):
        pm.lock_held_at_install.append(pm._lock._is_owned())
        return real(video, url)
    pm._install_auth_header = install
    return pm


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TheLoadWritesTheHeaderTest(unittest.TestCase):

    def _start(self, video):
        pm = _build(self)
        timer = threading.Timer(
            0.05, lambda: pm._player.fire_property("duration", 100.0))
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(player_module.settings, "playback_timeout", 2):
            pm._play_media(video, SERVER + "/Videos/%s/stream" % video.item_id,
                           is_initial_play=True)
        return pm

    def test_it_is_written_before_the_file_is_handed_over(self):
        pm = self._start(_video("A", with_header=True))
        pm.journal.order(HEADER, "mpv.play")
        self.assertIn(TOKEN, pm.journal.entries(HEADER)[-1])
        self.assertEqual(pm.lock_held_at_install, [True])

    def test_a_refusal_is_written_too_clearing_the_previous_one(self):
        """The option is global: "no header" for this item has to clear what
        the last one left, at this item's load."""
        pm = _build(self)
        pm._player.http_header_fields = ["Authorization: stale"]
        pm.journal.reset()
        timer = threading.Timer(
            0.05, lambda: pm._player.fire_property("duration", 100.0))
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(player_module.settings, "playback_timeout", 2):
            pm._play_media(_video("A", with_header=False),
                           SERVER + "/Videos/A/stream?ApiKey=x",
                           is_initial_play=True)
        pm.journal.order(HEADER + "=[]", "mpv.play")
        self.assertEqual(pm._player.http_header_fields, [])

    def test_mpv_refusing_it_hands_over_a_url_with_its_own_token(self):
        pm = _build(self)
        real_set = type(pm._player).__setattr__

        def refusing(obj, name, value):
            if name == "http_header_fields" and value:
                raise RuntimeError("no such option")
            real_set(obj, name, value)
        timer = threading.Timer(
            0.05, lambda: pm._player.fire_property("duration", 100.0))
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)
        video = _video("A", with_header=True)
        with mock.patch.object(type(pm._player), "__setattr__", refusing), \
                mock.patch.object(player_module.settings,
                                  "playback_timeout", 2):
            pm._play_media(video, SERVER + "/Videos/A/stream?static=true",
                           is_initial_play=True)
        self.assertFalse(video.auth_via_header)
        played = pm.journal.entries("mpv.play")[-1]
        self.assertIn("ApiKey=" + TOKEN, played)


class OverlappingLoadsTest(unittest.TestCase):
    """G3 against the real lock: B's install cannot run while A's load holds
    `_lock`, so nothing A fetches during its load sees B's header."""

    def test_the_second_write_waits_for_the_first_load(self):
        pm = _build(self)
        a = _video("A", with_header=False)   # A's subtitle is elsewhere
        b = _video("B", with_header=True)
        errors = []

        def run(video):
            try:
                pm._play_media(video,
                               SERVER + "/Videos/%s/stream" % video.item_id,
                               is_initial_play=True)
            except Exception as exc:          # pragma: no cover - reported
                errors.append(exc)

        with mock.patch.object(player_module.settings, "playback_timeout", 5):
            ta = threading.Thread(target=run, args=(a,), daemon=True)
            ta.start()
            # A is inside its load wait, holding _lock: no duration yet.
            self.assertTrue(_wait_for(
                lambda: pm.journal.count("mpv.play") == 1))
            tb = threading.Thread(target=run, args=(b,), daemon=True)
            tb.start()
            time.sleep(0.3)                    # B parks on _lock
            self.assertEqual(pm.lock_held_at_install, [True],
                             "B's install ran while A's load held _lock")
            self.assertNotIn(TOKEN, " ".join(pm._player.http_header_fields),
                             "B's header is in force while A is loading")
            pm._player.fire_property("duration", 100.0)   # A's file opens
            self.assertTrue(_wait_for(
                lambda: pm.journal.count("mpv.play") == 2),
                "B never loaded after A finished")
            pm._player.fire_property("duration", 101.0)   # B's file opens
            ta.join(5)
            tb.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(pm.lock_held_at_install, [True, True])
        # A's clear, A's play, then B's install, B's play.
        pm.journal.order(HEADER + "=[]", "mpv.play", HEADER, "mpv.play")
        self.assertIn(TOKEN, " ".join(pm._player.http_header_fields))


if __name__ == "__main__":
    unittest.main()
