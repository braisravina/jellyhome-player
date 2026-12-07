"""The real ``_play_media`` gives mpv the auth header with the file itself --
the file's own ``http-header-fields``, never the global option -- under
``_lock``, and a second start's load waits for the first (F57, G2/G3).

``tests/test_auth_header_lifecycle.py`` pins that ``play()`` itself gives mpv
nothing and drives the failure and overlap paths against a stand-in load.
What a stand-in cannot prove is that the real load does its half: these run
the real ``_play_media`` against the journaled fake mpv. What real mpv does
with a per-file header is measured by
``tests/integration/test_realmpv_perfile_auth.py``. Synthetic token,
``.invalid`` hosts, no network. See docs/auth-headers.md section 2c.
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
GLOBAL = "mpv.set:http_header_fields"
#: The one global write allowed: `_clear_inherited_headers` emptying it.
CLEAR = GLOBAL + "=[]"
FILE_HEADER = "mpv.file-header"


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
    pm.lock_held_at_auth = []
    real = pm._auth_header_for_load

    def auth(video, url):
        pm.lock_held_at_auth.append(pm._lock._is_owned())
        return real(video, url)
    pm._auth_header_for_load = auth
    return pm


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _credential_writes(pm):
    """Global http-header-fields writes other than the startup clear."""
    return [e for e in pm.journal.entries(GLOBAL) if e != CLEAR]


def _carried(pm):
    return " ".join(pm._player.file_header_fields())


class TheLoadCarriesTheHeaderTest(unittest.TestCase):

    def _start(self, pm, video, url=None):
        timer = threading.Timer(
            0.05, lambda: pm._player.fire_property("duration", 100.0))
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(player_module.settings, "playback_timeout", 2):
            pm._play_media(video, url or SERVER + "/Videos/%s/stream"
                           % video.item_id, is_initial_play=True)
        return pm

    def test_it_goes_with_the_file_and_nowhere_else(self):
        pm = self._start(_build(self), _video("A", with_header=True))
        pm.journal.order(FILE_HEADER, "mpv.play")
        self.assertIn(TOKEN, pm.journal.entries(FILE_HEADER)[-1])
        self.assertIn(TOKEN, _carried(pm))
        self.assertEqual(_credential_writes(pm), [],
                         "the global http-header-fields was written")
        self.assertNotIn(TOKEN, " ".join(pm._player.http_header_fields))
        self.assertNotIn("ApiKey", pm.journal.entries("mpv.play")[-1])
        self.assertEqual(pm.lock_held_at_auth, [True])

    def test_a_refusal_loads_the_file_without_one(self):
        """No header for this item: the file is loaded with none of its own,
        so the previous file's is not in force for it -- and nothing has to
        be cleared, because nothing global was ever set."""
        pm = _build(self)
        self._start(pm, _video("A", with_header=True))
        self.assertIn(TOKEN, _carried(pm))
        pm.journal.reset()
        self._start(pm, _video("B", with_header=False),
                    SERVER + "/Videos/B/stream?ApiKey=x")
        self.assertEqual(pm.journal.count(FILE_HEADER), 0)
        self.assertEqual(pm._player.file_header_fields(), [])
        self.assertEqual(_credential_writes(pm), [])

    def test_mpv_refusing_it_hands_over_a_url_with_its_own_token(self):
        pm = _build(self)
        pm._player._refuse_per_file = True
        video = _video("A", with_header=True)
        self._start(pm, video, SERVER + "/Videos/A/stream?static=true")
        self.assertFalse(video.auth_via_header)
        played = pm.journal.entries("mpv.play")[-1]
        self.assertIn("ApiKey=" + TOKEN, played)
        self.assertEqual(pm._player.file_header_fields(), [])
        self.assertEqual(_credential_writes(pm), [],
                         "a refused per-file header fell back to the global")

    def test_a_dropped_connection_is_not_mistaken_for_a_refusal(self):
        """mpv gone mid-command is the disconnect path's to handle; retrying
        the load with a token in the url would only hide it."""
        pm = _build(self)
        video = _video("A", with_header=True)
        dead = player_module._mpv_errors[0]("gone")
        with mock.patch.object(pm._player, "_load_with_file_header",
                               side_effect=dead):
            with self.assertRaises(player_module._mpv_errors):
                pm._load_file(video, SERVER + "/Videos/A/stream",
                              "Authorization: " + 'MediaBrowser Token="%s"'
                              % TOKEN)
        self.assertTrue(video.auth_via_header)
        self.assertEqual(pm.journal.count("mpv.play"), 0)


class InheritedGlobalHeadersTest(unittest.TestCase):
    """A global http-header-fields the user configured (mpv.conf, a startup
    option) is emptied when the mpv is built, and a handle where that could
    not be verified loads nothing (F57; docs/auth-headers.md section 2g)."""

    USERS = 'Authorization: MediaBrowser Token="SYNTHETIC_USER_TOKEN"'

    def _start(self, pm, video):
        timer = threading.Timer(0.2, pm._player.fire_property,
                                ("duration", 100.0))
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(player_module.settings, "playback_timeout", 2):
            pm._play_media(video, SERVER + "/Videos/%s/stream"
                           % video.item_id, is_initial_play=True)

    def test_the_build_clears_it_before_anything_loads(self):
        pm = _build(self)
        self.assertEqual(pm.journal.entries(GLOBAL), [CLEAR])
        self.assertIs(pm._headers_cleared_on, pm._player)
        self._start(pm, _video("A", with_header=False))
        pm.journal.order(CLEAR, "mpv.play")

    def test_an_inherited_value_is_gone(self):
        pm = _build(self)
        object.__setattr__(pm._player, "http_header_fields", [self.USERS])
        pm._headers_cleared_on = None
        pm._clear_inherited_headers()
        self.assertEqual(pm._player.http_header_fields, [])
        self.assertIs(pm._headers_cleared_on, pm._player)

    def _refused(self, pm):
        video = _video("A", with_header=True)
        with self.assertLogs(player_module.log, "ERROR") as logs:
            self._start(pm, video)
        self.assertEqual(pm.journal.count("mpv.play"), 0, "a file was loaded")
        self.assertEqual(pm.journal.count(FILE_HEADER), 0)
        self.assertEqual(pm._failed_playback[0], video)
        self.assertNotIn("SYNTHETIC", " ".join(logs.output))
        return logs

    def test_an_mpv_that_keeps_it_loads_nothing(self):
        """The write is accepted but the value stays (a script putting it
        back, say): nothing is loaded and the start fails as a failed load."""
        pm = _build(self)
        with mock.patch.object(type(pm._player), "http_header_fields",
                               new_callable=mock.PropertyMock,
                               return_value=[self.USERS], create=True):
            pm._clear_inherited_headers()
            self.assertIsNone(pm._headers_cleared_on)
            self._refused(pm)

    def test_an_mpv_that_rejects_the_write_loads_nothing(self):
        pm = _build(self)
        pm._headers_cleared_on = None
        with mock.patch.object(type(pm._player), "http_header_fields",
                               new_callable=mock.PropertyMock,
                               side_effect=RuntimeError("rejected"),
                               create=True):
            pm._clear_inherited_headers()
        self.assertIsNone(pm._headers_cleared_on)
        self._refused(pm)

    def test_a_new_mpv_is_not_covered_by_the_old_ones_clear(self):
        """Verification is per handle: a re-created or reconnected mpv must
        be cleared itself, which `_configure_new_mpv` does for every build."""
        pm = _build(self)
        old = pm._player
        pm._player = type(old)(journal=pm.journal)
        self.assertIsNot(pm._headers_cleared_on, pm._player)
        self.addCleanup(setattr, pm, "_player", old)
        pm._clear_inherited_headers()
        self.assertIs(pm._headers_cleared_on, pm._player)


NO_REDIRECTS = "mpv.file-no-redirects"


class RedirectRefusalTest(unittest.TestCase):
    """Every load that carries a credential refuses HTTP redirects for that
    file, through the real `_play_media`; a failed one says a redirect may
    be why (F57; docs/auth-headers.md section 2h)."""

    def _start(self, pm, video, url, end_file=None):
        """`end_file`: an end-file event mpv reports for the load, instead
        of the file opening."""
        errors = []
        pm.on_load_error = errors.append

        def respond():
            if end_file is not None:
                pm._on_end_file(end_file)
            else:
                pm._player.fire_property("duration", 100.0)
        timer = threading.Timer(0.2, respond)
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(player_module.settings, "playback_timeout", 2):
            pm._play_media(video, url, is_initial_play=True)
        return errors

    def test_a_header_load_refuses_redirects(self):
        pm = _build(self)
        self._start(pm, _video("A", with_header=True),
                    SERVER + "/Videos/A/stream")
        pm.journal.order(FILE_HEADER, NO_REDIRECTS, "mpv.play")

    def test_an_apikey_load_refuses_redirects(self):
        pm = _build(self)
        self._start(pm, _video("B", with_header=False),
                    SERVER + "/Videos/B/stream?ApiKey=" + TOKEN)
        self.assertEqual(pm.journal.count(FILE_HEADER), 0)
        pm.journal.order(NO_REDIRECTS, "mpv.play")

    def test_a_credential_free_foreign_load_still_follows_them(self):
        pm = _build(self)
        self._start(pm, _video("C", with_header=False),
                    "https://cdn.example.invalid/c.mkv")
        self.assertEqual(pm.journal.count(NO_REDIRECTS), 0)
        self.assertEqual(pm.journal.count("mpv.play"), 1)

    def test_an_mpv_without_per_file_options_refuses_them_globally(self):
        pm = _build(self)
        pm._player._refuse_per_file = True
        video = _video("A", with_header=True)
        self._start(pm, video, SERVER + "/Videos/A/stream")
        self.assertEqual(pm._player.stream_lavf_o, {"max_redirects": "0"})
        pm.journal.order("mpv.cmd:change-list", "mpv.play")
        self.assertIn("ApiKey=" + TOKEN, pm.journal.entries("mpv.play")[-1])
        self.assertEqual(_credential_writes(pm), [])

    def test_and_if_that_fails_too_nothing_loads(self):
        pm = _build(self)
        pm._player._refuse_per_file = True
        pm._player._refuse_lavf_append = True
        video = _video("A", with_header=True)
        with self.assertLogs(player_module.log, "ERROR") as logs:
            errors = self._start(pm, video, SERVER + "/Videos/A/stream")
        self.assertEqual(pm.journal.count("mpv.play"), 0)
        self.assertEqual(pm._failed_playback[0], video)
        self.assertEqual(len(errors), 1)
        self.assertNotIn(TOKEN, " ".join(logs.output))

    def _hint(self):
        return player_module._redirect_hint()

    def test_an_unopenable_credential_load_gets_the_hint(self):
        pm = _build(self)
        errors = self._start(
            pm, _video("A", with_header=True), SERVER + "/Videos/A/stream",
            end_file={"reason": "error", "file_error": "loading failed"})
        self.assertEqual(len(errors), 1)
        self.assertIn(self._hint(), errors[0]["detail"])
        self.assertTrue(errors[0]["detail"].startswith("loading failed"))
        self.assertNotIn(TOKEN, errors[0]["detail"])

    def test_an_unplayable_file_does_not(self):
        """Opened, then not playable: no redirect involved."""
        pm = _build(self)
        errors = self._start(
            pm, _video("A", with_header=True), SERVER + "/Videos/A/stream",
            end_file={"reason": "error",
                      "file_error": "unrecognized file format"})
        self.assertEqual(len(errors), 1)
        self.assertNotIn(self._hint(), errors[0]["detail"])

    def test_nor_does_a_credential_free_load(self):
        pm = _build(self)
        errors = self._start(
            pm, _video("C", with_header=False),
            "https://cdn.example.invalid/c.mkv",
            end_file={"reason": "error", "file_error": "loading failed"})
        self.assertEqual(len(errors), 1)
        self.assertNotIn(self._hint(), errors[0]["detail"] or "")


class OverlappingLoadsTest(unittest.TestCase):
    """G3 against the real lock: B's load cannot run while A's load holds
    `_lock`, so nothing A fetches during its load sees B's header."""

    def test_the_second_load_waits_for_the_first(self):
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
            self.assertEqual(pm.lock_held_at_auth, [True],
                             "B's load ran while A's load held _lock")
            self.assertNotIn(TOKEN, _carried(pm),
                             "B's header is in force while A is loading")
            pm._player.fire_property("duration", 100.0)   # A's file opens
            self.assertTrue(_wait_for(
                lambda: pm.journal.count("mpv.play") == 2),
                "B never loaded after A finished")
            pm._player.fire_property("duration", 101.0)   # B's file opens
            ta.join(5)
            tb.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(pm.lock_held_at_auth, [True, True])
        # A's plain load, then B's file with its header.
        pm.journal.order("mpv.play", FILE_HEADER, "mpv.play")
        self.assertIn(TOKEN, _carried(pm))
        self.assertEqual(_credential_writes(pm), [])


if __name__ == "__main__":
    unittest.main()
