"""When the access token is written into mpv, not just whether (F57, G2/G3).

The playing item relies on the header in force for it: a later ``sub-add``
for that item is fetched with it. ``play()`` used to *write* the global
``http-header-fields`` at the top of a start -- outside ``_lock``, before the
start had committed to anything -- so:

* **G2.** A start that then failed (PlaybackInfo raising) or was cancelled
  left the header installed under the item still playing. With hand-over
  semantics that item keeps playing, so picking its subtitle on another host
  sent our token there.
* **G3.** Two overlapping starts: the second installed the header while the
  first, whose subtitle is on another host, was still loading.

Now ``play()`` only *decides* (``_decide_auth_header``), and the header never
goes into the global option (whose only write is the empty list
``_clear_inherited_headers`` puts there when mpv is built, outside any
start): ``_play_media``, under ``_lock``, hands mpv
the header as the new file's own option (``_auth_header_for_load``,
``_load_file``), which mpv applies only once that file starts. These tests
pin both halves. The real ``_play_media`` is pinned by
``tests/integration/test_auth_header_at_load.py``. Synthetic token,
``.invalid`` hosts, no network. See docs/auth-headers.md section 2c. The real-mpv half -- that a per-file
header is never in force for a request queued before its file -- is measured
by tests/integration/test_realmpv_perfile_auth.py.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import threading
import unittest
from threading import RLock
from types import SimpleNamespace as NS
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from tests._perfile_mpv import PerFileHeaders, load_like_play_media  # noqa: E402

SERVER = "https://jellyfin.example.invalid"
TOKEN = "SYNTHETIC_LIFECYCLE_TOKEN"
FOREIGN = "https://subs.attacker.invalid/a.srt"
OURS = "/Videos/i1/src/Subtitles/4/0/Stream.srt"


def _foreign_sub(index=3):
    return {"Type": "Subtitle", "Index": index, "IsExternal": True,
            "DeliveryMethod": "External", "IsExternalUrl": True,
            "DeliveryUrl": FOREIGN, "Path": FOREIGN, "Codec": "srt"}


def _our_sub(index=4):
    return {"Type": "Subtitle", "Index": index, "IsExternal": True,
            "DeliveryMethod": "External", "IsExternalUrl": False,
            "DeliveryUrl": OURS, "Codec": "srt"}


def _source(streams, **over):
    src = {"Id": "src", "Protocol": "File", "Container": "mkv",
           "SupportsDirectPlay": False, "SupportsDirectStream": True,
           "SupportsTranscoding": False, "MediaStreams": streams}
    src.update(over)
    return src


def _video(item_id, streams, play_info=None):
    """A real Video. ``play_info`` raising stands for a failed PlaybackInfo."""
    from jellyfin_mpv_shim.media import Video

    item = {"Type": "Movie", "Name": item_id, "Id": item_id,
            "MediaSources": [_source(streams)]}

    def get_play_info(*a, **kw):
        if isinstance(play_info, BaseException):
            raise play_info
        return {"MediaSources": [_source(streams)], "PlaySessionId": "ps"}

    client = NS(
        config=NS(data={"auth.server": SERVER, "auth.token": TOKEN,
                        "auth.server-id": "sid"}),
        http=NS(_get_authenication_header=lambda:
                'MediaBrowser Token="%s"' % TOKEN),
        jellyfin=NS(get_item=lambda _id, **kw: item,
                    get_play_info=get_play_info),
    )
    v = Video(item_id, NS(client=client, is_local=True,
                          direct_path_trusted=True))
    v.item = item
    v.explicit_tracks = True
    return v


class _FakeMpv(PerFileHeaders):
    """Records every load (with its header and whether ``_lock`` was held),
    any write of the global option, and the header in force when each fetch
    starts."""

    def __init__(self, pm):
        self._perfile_init()
        self._pm = pm
        self.requests = []
        self.load_locked = []

    def _perfile_load(self, url, fields, no_redirects=False):
        self.load_locked.append(self._pm._lock._is_owned())
        PerFileHeaders._perfile_load(self, url, fields, no_redirects)

    def command_async(self, cmd, url, *a, **kw):
        self.requests.append((url, list(self.http_header_fields)))


def _pm():
    from jellyfin_mpv_shim.player import PlayerManager
    from jellyfin_mpv_shim.utils import synchronous

    pm = PlayerManager.__new__(PlayerManager)
    pm._lock = RLock()
    pm._player = _FakeMpv(pm)
    pm._mpv_alive = True
    pm.should_send_timeline = False
    pm.start_time = 0.0
    pm._load_cancelled = False
    pm._start_in_progress = False
    pm._track_memory = None
    pm.menu = None
    pm._pending_subs = {}
    pm._play_epoch = 0
    pm.external_subtitles = {}
    pm._video = None
    pm.put_task = lambda *a: None
    pm.loaded = []
    pm.hold_load = None          # an Event the load waits on, for G3

    @synchronous("_lock")
    def play_media(self, video, url, *a, **kw):
        # The real one's shape where it matters here: under `_lock`, the
        # file replaces what is playing, carrying its own header, then the
        # selected sidecar is added. The real one is pinned to this by
        # tests/integration/test_auth_header_at_load.py.
        url = load_like_play_media(self, video, url)
        self._play_epoch += 1
        self._video = video
        self._pending_subs = {}
        self.loaded.append(url)
        self._player.requests.append((url, list(self._player.http_header_fields)))
        if video.sid in (video.subtitle_url or {}):
            self._add_external_sub(video.sid)
        if self.hold_load is not None:
            assert self.hold_load.wait(5), "the test never released the load"

    pm._play_media = play_media.__get__(pm)
    return pm


def _leaks(pm):
    return [u for u, h in pm._player.requests
            if not u.startswith(SERVER) and any(TOKEN in x for x in h)]


class _Base(unittest.TestCase):

    def setUp(self):
        for target, value in (
                ("jellyfin_mpv_shim.media.get_profile", lambda *a, **k: {}),
                ("jellyfin_mpv_shim.media.answering_server", lambda c: {}),
                ("jellyfin_mpv_shim.media.conf.any_segment_wanted",
                 lambda: False),
                ("jellyfin_mpv_shim.media.Video.terminate_transcode",
                 lambda self: None),
                ("jellyfin_mpv_shim.media.settings.direct_paths", False),
                ("jellyfin_mpv_shim.player.settings.log_decisions", False)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def start_a(self, pm, foreign=True):
        """Item A playing. With a foreign subtitle the header is withheld;
        without one it is installed."""
        a = _video("A", [_foreign_sub()] if foreign else [_our_sub()])
        pm.play(a)
        self.assertIs(pm._video, a)
        self.assertEqual(a.auth_via_header, not foreign)
        return a

    def pick_a_subtitle(self, pm, a, sub_id=3):
        """The user picks A's subtitle later: a lazy `sub-add`."""
        self.assertIs(pm._video, a, "A is no longer the playing item")
        a.sid = sub_id
        pm._add_external_sub(sub_id)


class PlayWritesNothingTest(_Base):
    """The property G2 and G3 both rest on: no path through `play()` gives
    mpv a header. Only the load does, with the file, under `_lock` -- and
    no start writes the global option at all."""

    def _writes_outside_the_load(self, pm):
        return (pm._player.global_writes
                + [w for w in pm._player.load_locked if not w])

    def test_on_every_path(self):
        cases = {
            "an ordinary start": lambda: _video("B", [_our_sub()]),
            "a foreign subtitle": lambda: _video("B", [_foreign_sub()]),
            "PlaybackInfo raising": lambda: _video(
                "B", [], play_info=RuntimeError("PlaybackInfo 500")),
        }
        for name, make in cases.items():
            with self.subTest(name):
                pm = _pm()
                try:
                    pm.play(make())
                except RuntimeError:
                    pass
                self.assertEqual(self._writes_outside_the_load(pm), [])

    def test_a_start_with_no_url_writes_nothing_at_all(self):
        pm = _pm()
        b = _video("B", [])
        b.get_playback_url = lambda: None
        pm.play(b)
        self.assertEqual(pm._player.global_writes, [])
        self.assertEqual(pm._player.loads, [])
        self.assertEqual(pm.loaded, [])

    def test_a_cancelled_start_writes_nothing_at_all(self):
        pm = _pm()
        pm._warm_shader_scope = lambda video: setattr(
            pm, "_load_cancelled", True)
        pm.play(_video("B", []))
        self.assertEqual(pm._player.global_writes, [])
        self.assertEqual(pm._player.loads, [])
        self.assertEqual(pm.loaded, [])


class AFailedStartLeavesThePlayingItemAloneTest(_Base):
    """G2. A plays on (hand-over semantics); what it relies on must not
    change under it."""

    def test_playbackinfo_raising(self):
        pm = _pm()
        a = self.start_a(pm)
        with self.assertRaises(RuntimeError):
            pm.play(_video("B", [], play_info=RuntimeError("500")))
        self.assertEqual(pm._player.http_header_fields, [])
        self.pick_a_subtitle(pm, a)
        self.assertEqual(_leaks(pm), [])
        self.assertIn(FOREIGN, [u for u, _ in pm._player.requests])

    def test_a_cancelled_start(self):
        pm = _pm()
        a = self.start_a(pm)
        pm._warm_shader_scope = lambda video: setattr(
            pm, "_load_cancelled", True)
        pm.play(_video("B", []))
        self.assertIs(pm._video, a)
        self.pick_a_subtitle(pm, a)
        self.assertEqual(_leaks(pm), [])

    def test_a_start_with_no_url(self):
        pm = _pm()
        a = self.start_a(pm)
        b = _video("B", [])
        b.get_playback_url = lambda: None
        pm.play(b)
        self.pick_a_subtitle(pm, a)
        self.assertEqual(_leaks(pm), [])

    def test_and_a_playing_item_that_HAD_the_header_keeps_it(self):
        """The other direction. Clearing on a failed start would be "safe"
        and would strand A's own sidecar picked afterwards with no
        credential at all -- its url was built without a token."""
        pm = _pm()
        a = self.start_a(pm, foreign=False)
        with self.assertRaises(RuntimeError):
            pm.play(_video("B", [], play_info=RuntimeError("500")))
        self.pick_a_subtitle(pm, a, sub_id=4)
        url, headers = pm._player.requests[-1]
        self.assertTrue(url.startswith(SERVER))
        self.assertTrue(any(TOKEN in h for h in headers),
                        "A's own sidecar lost its credential")


class OverlappingStartsTest(_Base):
    """G3, driven deterministically: B's whole decision runs while A is
    still loading. B's header must not be in force for A's fetches."""

    def test_the_second_start_cannot_install_while_the_first_loads(self):
        pm = _pm()
        pm.hold_load = threading.Event()
        a = _video("A", [_foreign_sub()])
        a.sid = 3
        b = _video("B", [_our_sub()])
        b_decided = threading.Event()
        real_decide = pm._decide_auth_header

        def decide(video):
            answer = real_decide(video)
            if video is b:
                b_decided.set()
            return answer
        pm._decide_auth_header = decide

        ta = threading.Thread(target=pm.play, args=(a,), daemon=True)
        ta.start()
        for _ in range(500):          # A is inside its load, holding _lock
            if pm.loaded:
                break
            threading.Event().wait(0.01)
        self.assertEqual(len(pm.loaded), 1)
        tb = threading.Thread(target=pm.play, args=(b,), daemon=True)
        tb.start()
        self.assertTrue(b_decided.wait(5), "B never reached its decision")
        # B has decided "header" and is now parked on _lock behind A's load.
        self.assertTrue(b.auth_via_header)
        self.assertNotIn(TOKEN, " ".join(pm._player.http_header_fields))
        # A fetch for A now -- a late sub-add, or mpv opening the one
        # queued at load -- still sees A's answer.
        pm._player.command_async("sub-add", FOREIGN)
        pm.hold_load.set()
        ta.join(5)
        tb.join(5)
        self.assertFalse(ta.is_alive() or tb.is_alive())
        self.assertEqual(_leaks(pm), [])
        # ...and B, once it loads, does get the header.
        self.assertIs(pm._video, b)
        self.assertIn(TOKEN, " ".join(pm._player.http_header_fields))


class TheHeaderTravelsWithTheFileTest(_Base):
    """`_auth_header_for_load` and `_load_file`: the header is only ever the
    loaded file's own, and the refusals only learnt at the load fall back the
    way decision A would have -- never to the global option."""

    def test_a_refusal_clears_the_previous_items_header(self):
        pm = _pm()
        self.start_a(pm, foreign=False)
        self.assertIn(TOKEN, " ".join(pm._player.http_header_fields))
        pm.play(_video("B", [_foreign_sub()]))
        self.assertEqual(pm._player.http_header_fields, [])

    def test_mpv_refusing_the_option_puts_the_token_in_our_urls(self):
        pm = _pm()
        pm._player.refuse_per_file = True
        b = _video("B", [_our_sub()])
        pm.play(b)
        # Decision A said yes; only the load learnt mpv would not take it.
        self.assertFalse(b.auth_via_header)
        self.assertEqual(pm._player.http_header_fields, [])
        self.assertEqual(pm._player.global_writes, [])
        self.assertIn("ApiKey=" + TOKEN, pm.loaded[0])
        self.assertIn("ApiKey=" + TOKEN, b.subtitle_url[4])

    def test_with_a_foreign_sidecar_beside_ours_only_ours_gains_one(self):
        pm = _pm()
        pm._player.refuse_per_file = True
        b = _video("B", [_our_sub(), _foreign_sub()])
        pm.play(b)
        self.assertFalse(b.auth_via_header)
        self.assertEqual(pm._player.global_writes, [])
        self.assertIn("ApiKey=" + TOKEN, pm.loaded[0])
        self.assertIn("ApiKey=" + TOKEN, b.subtitle_url[4])
        self.assertNotIn(TOKEN, b.subtitle_url[3])

    def test_a_token_that_vanished_since_the_decision_falls_back(self):
        pm = _pm()
        b = _video("B", [_our_sub()])
        b.auth_via_header = True
        b.client.http = NS(_get_authenication_header=lambda:
                           'MediaBrowser Client="x"')
        url, header = pm._auth_header_for_load(
            b, SERVER + "/Videos/B/stream?static=true")
        self.assertIsNone(header)
        self.assertFalse(b.auth_via_header)
        self.assertIn("ApiKey=" + TOKEN, url)

    def test_a_foreign_url_never_gains_a_token(self):
        pm = _pm()
        pm._player.refuse_per_file = True
        b = _video("B", [])
        b.auth_via_header = True
        url = load_like_play_media(pm, b, "https://cdn.attacker.invalid/m.mkv")
        self.assertEqual(url, "https://cdn.attacker.invalid/m.mkv")
        self.assertEqual(pm._player.loads,
                         [("https://cdn.attacker.invalid/m.mkv", [])])

    def test_a_dead_handle_is_not_written(self):
        pm = _pm()
        pm._mpv_alive = False
        b = _video("B", [])
        b.auth_via_header = True
        url, header = pm._auth_header_for_load(
            b, SERVER + "/Videos/B/stream?static=true")
        self.assertIsNone(header)
        self.assertEqual(pm._player.global_writes, [])
        self.assertIn("ApiKey=" + TOKEN, url)


if __name__ == "__main__":
    unittest.main()
