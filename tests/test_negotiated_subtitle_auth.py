"""The access token must not follow a subtitle the server names only during
negotiation (F57, path G1).

The header mpv is given covers every request it makes for the file, its
``sub-add`` sidecars included (a per-file ``http-header-fields``). Decision A
(``foreign_subtitle_hosts``) reads the *item*, because it has to run before
the stream url exists -- but ``sub-add`` fetches ``video.subtitle_url``, which
``map_streams`` builds from the *PlaybackInfo* source. A subtitle only the
negotiation names, or one the item lists without a ``Path``, was invisible to
the pre-check, and the header went out to its host.

These tests drive the real ``play()`` -> ``get_playback_url()`` ->
``map_streams()`` -> ``_get_url_from_source()`` chain against a fake mpv that
records the header in force -- the loaded file's -- at the moment each
request is made. Synthetic
token, ``.invalid`` hosts, no network. See docs/auth-headers.md section 2b.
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
import unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from tests._perfile_mpv import PerFileHeaders, load_like_play_media  # noqa: E402

SERVER = "https://jellyfin.example.invalid"
TOKEN = "SYNTHETIC_NEGOTIATION_TOKEN"
FOREIGN = "https://subs.attacker.invalid/a.srt"
OURS = "/Videos/i1/src/Subtitles/4/0/Stream.srt"


def _external(index, delivery_url, external_url, path=None):
    sub = {"Type": "Subtitle", "Index": index, "IsExternal": True,
           "DeliveryMethod": "External", "IsExternalUrl": external_url,
           "DeliveryUrl": delivery_url, "Codec": "srt"}
    if path is not None:
        sub["Path"] = path
    return sub


def _foreign(index=3, url=FOREIGN, with_path=True):
    return _external(index, url, True, url if with_path else None)


def _ours(index=4):
    return _external(index, OURS, False)


def _source(streams, sid="src", **over):
    src = {"Id": sid, "Protocol": "File", "Container": "mkv",
           "SupportsDirectPlay": False, "SupportsDirectStream": True,
           "SupportsTranscoding": False, "MediaStreams": streams}
    src.update(over)
    return src


def _video(item_sources, pbi_sources):
    """A real Video whose item and PlaybackInfo answers are given."""
    from jellyfin_mpv_shim.media import Video

    item = {"Type": "Movie", "Name": "T", "Id": "i1"}
    if item_sources is not None:
        item["MediaSources"] = item_sources
    client = NS(
        config=NS(data={"auth.server": SERVER, "auth.token": TOKEN,
                        "auth.server-id": "sid"}),
        http=NS(_get_authenication_header=lambda:
                'MediaBrowser Token="%s"' % TOKEN),
        jellyfin=NS(get_item=lambda _id, **kw: item,
                    get_play_info=lambda *a, **kw: {
                        "MediaSources": pbi_sources,
                        "PlaySessionId": "ps"}),
    )
    parent = NS(client=client, is_local=True, direct_path_trusted=True)
    v = Video("i1", parent)
    v.item = item
    v.explicit_tracks = True       # the track rules are not under test
    return v


class _FakeMpv(PerFileHeaders):
    """Records the header in force at the moment each fetch starts."""

    def __init__(self):
        self._perfile_init(["stale: from the previous item"])
        self.requests = []

    def command_async(self, cmd, url, *a, **kw):
        self.requests.append((url, list(self.http_header_fields)))


def _pm():
    from jellyfin_mpv_shim.player import PlayerManager

    pm = PlayerManager.__new__(PlayerManager)
    pm._player = _FakeMpv()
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

    def play_media(video, url, *a, **kw):
        # The two things the real one does that matter here: the stream is
        # opened, and every sidecar may be added (the user can pick any).
        url = load_like_play_media(pm, video, url)   # as the real one does
        pm._play_epoch += 1
        pm._video = video
        pm._pending_subs = {}
        pm._player.requests.append((url, list(pm._player.http_header_fields)))
        for sub_id in list(video.subtitle_url or {}):
            pm._add_external_sub(sub_id)

    pm._play_media = play_media
    return pm


def _has_token(headers):
    return any(TOKEN in h for h in headers)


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

    def play(self, item_sources, pbi_sources, direct_paths=False):
        v = _video(item_sources, pbi_sources)
        pm = _pm()
        with mock.patch("jellyfin_mpv_shim.media.settings.direct_paths",
                        direct_paths):
            pm.play(v)
        self.assertTrue(pm._player.requests, "play() never reached the load")
        return v, pm

    def assertNoLeak(self, pm):
        """No request off our origin carries the token, in a header or the
        url -- and every request ON our origin carries it one way or the
        other, so the fix cannot pass by stranding our own urls."""
        from jellyfin_mpv_shim.utils import same_origin

        for url, headers in pm._player.requests:
            if same_origin(url, SERVER):
                self.assertTrue(
                    _has_token(headers) or "ApiKey=" + TOKEN in url,
                    "our own request has no credential: %s" % url)
            else:
                self.assertFalse(_has_token(headers),
                                 "the token header went to %s" % url)
                self.assertNotIn(TOKEN, url,
                                 "the token went to %s in the url" % url)

    def assertRefused(self, v, pm):
        self.assertFalse(v.auth_via_header)
        self.assertEqual(pm._player.http_header_fields, [])
        self.assertNoLeak(pm)


class NegotiationIntroducesAForeignSubtitleTest(_Base):
    """G1 itself: the pre-check saw nothing foreign."""

    def test_a_subtitle_only_playbackinfo_names(self):
        v, pm = self.play([_source([])], [_source([_foreign()])])
        self.assertRefused(v, pm)
        self.assertIn(FOREIGN, [u for u, _ in pm._player.requests],
                      "the foreign subtitle was not offered to mpv at all")

    def test_an_item_with_no_media_sources(self):
        v, pm = self.play(None, [_source([_foreign()])])
        self.assertRefused(v, pm)

    def test_an_item_that_lists_the_subtitle_without_a_path(self):
        v, pm = self.play([_source([_foreign(with_path=False)])],
                          [_source([_foreign()])])
        self.assertRefused(v, pm)

    def test_our_stream_takes_its_own_token_instead(self):
        """The refusal has to land BEFORE the url is built: a direct-stream
        url carries no ApiKey while the header is on."""
        v, pm = self.play([_source([])], [_source([_foreign()])])
        stream = pm._player.requests[0][0]
        self.assertTrue(stream.startswith(SERVER + "/Videos/i1/stream?"))
        self.assertIn("ApiKey=" + TOKEN, stream)

    def test_our_sidecar_beside_it_keeps_a_credential(self):
        v, pm = self.play([_source([])], [_source([_ours(), _foreign()])])
        self.assertRefused(v, pm)
        self.assertIn("ApiKey=" + TOKEN, v.subtitle_url[4])
        self.assertNotIn(TOKEN, v.subtitle_url[3])

    def test_the_unplayable_source_retry_is_checked_too(self):
        dead = _source([], sid="dead", SupportsDirectStream=False)
        live = _source([_foreign()], sid="live")
        v, pm = self.play([_source([])], [dead, live])
        self.assertEqual(v.media_source["Id"], "live")
        self.assertRefused(v, pm)


class SameOriginSubtitlesKeepTheHeaderTest(_Base):
    """The other half. A fix that refused the header for every subtitle would
    pass everything above and put the token back in every url."""

    def test_our_own_sidecar(self):
        v, pm = self.play([_source([])], [_source([_ours()])])
        self.assertTrue(v.auth_via_header)
        self.assertTrue(_has_token(pm._player.http_header_fields))
        self.assertNotIn("ApiKey", pm._player.requests[0][0])
        self.assertNotIn("ApiKey", v.subtitle_url[4])
        self.assertNoLeak(pm)

    def test_an_absolute_url_on_our_origin(self):
        for url in (SERVER + "/x/a.srt", SERVER + ":443/x/a.srt",
                    "HTTPS://JELLYFIN.EXAMPLE.INVALID/x/a.srt"):
            with self.subTest(url=url):
                v, pm = self.play([_source([])],
                                  [_source([_foreign(url=url)])])
                self.assertTrue(v.auth_via_header)
                self.assertNoLeak(pm)

    def test_no_subtitles_at_all(self):
        v, pm = self.play([_source([])], [_source([])])
        self.assertTrue(v.auth_via_header)
        self.assertNoLeak(pm)


class OtherOriginsAreForeignTest(_Base):
    """Origin, not host: scheme and effective port count, and a url that
    cannot be read is foreign."""

    CASES = {
        "another port": SERVER + ":8443/a.srt",
        "plain http": "http://jellyfin.example.invalid/a.srt",
        "a lookalike suffix": "https://jellyfin.example.invalid.attacker.invalid/a",
        "a scheme-relative url": "//subs.attacker.invalid/a.srt",
        "an mpv protocol prefix": "lavf://" + FOREIGN,
        "a port out of range": SERVER + ":99999/a.srt",
        "an unterminated IPv6 host": "https://[::1/a.srt",
        "an empty string": "",
        "a relative url": "/srv/subs/a.srt",
    }

    def test_each_is_refused(self):
        for name, url in self.CASES.items():
            with self.subTest(name):
                v, pm = self.play([_source([])],
                                  [_source([_foreign(url=url)])])
                self.assertRefused(v, pm)

    def test_a_delivery_url_that_rewrites_our_host(self):
        """A non-external DeliveryUrl is appended to the server address. One
        starting with `@` turns the server into userinfo."""
        for tail in ("@subs.attacker.invalid/a.srt",
                     ".attacker.invalid/a.srt"):
            with self.subTest(tail):
                sub = _external(5, tail, False)
                v, pm = self.play([_source([])], [_source([sub])])
                self.assertRefused(v, pm)


class ForeignMediaAndSubtitleTest(_Base):
    """Decision B for the media must hold whatever the subtitles do."""

    CDN = {"Protocol": "Http", "Path": "https://cdn.attacker.invalid/m.mkv",
           "SupportsDirectPlay": True}

    def test_foreign_media_and_foreign_subtitle(self):
        v, pm = self.play([_source([])],
                          [_source([_foreign()], **self.CDN)],
                          direct_paths=True)
        self.assertEqual(pm._player.requests[0][0],
                         "https://cdn.attacker.invalid/m.mkv")
        self.assertRefused(v, pm)

    def test_foreign_media_and_our_subtitle(self):
        v, pm = self.play([_source([])], [_source([_ours()], **self.CDN)],
                          direct_paths=True)
        self.assertRefused(v, pm)
        self.assertIn("ApiKey=" + TOKEN, v.subtitle_url[4])


class TranscodeTest(_Base):

    TRANSCODE = {"SupportsDirectStream": False, "SupportsTranscoding": True,
                 "TranscodingUrl": "/videos/i1/master.m3u8?MediaSourceId=src"
                                   "&TranscodeReasons=ContainerNotSupported"}

    def test_our_sidecar_keeps_the_header(self):
        v, pm = self.play([_source([])],
                          [_source([_ours()], **self.TRANSCODE)])
        self.assertTrue(v.is_transcode)
        self.assertTrue(v.auth_via_header)
        self.assertEqual(pm._player.requests[0][0],
                         SERVER + self.TRANSCODE["TranscodingUrl"])

    def test_a_negotiated_foreign_subtitle_refuses_it(self):
        v, pm = self.play([_source([])],
                          [_source([_foreign()], **self.TRANSCODE)])
        self.assertTrue(v.is_transcode)
        self.assertFalse(v.auth_via_header)
        self.assertEqual(pm._player.http_header_fields, [])
        self.assertFalse(any(_has_token(h) for u, h in pm._player.requests
                             if u == FOREIGN))


class SafetyNetTest(_Base):
    """A get_playback_url that skips the negotiated check (a subclass, a
    stub) still cannot leave the header on: play() asks again, fails
    closed."""

    def test_play_refuses_after_the_fact(self):
        v = _video([_source([])], [_source([_foreign()])])
        v.media_source = _source([_foreign()])

        def skipping_check():
            v.map_streams()
            return v._get_url_from_source()
        v.get_playback_url = skipping_check
        pm = _pm()
        pm.play(v)
        self.assertFalse(v.auth_via_header)
        self.assertEqual(pm._player.http_header_fields, [])
        self.assertFalse(any(_has_token(h) for u, h in pm._player.requests
                             if u == FOREIGN))

    def test_a_video_without_the_check_fails_closed(self):
        from jellyfin_mpv_shim.player import PlayerManager

        self.assertTrue(
            PlayerManager._negotiated_subtitle_is_foreign(NS()))

    def test_a_check_that_raises_fails_closed(self):
        from jellyfin_mpv_shim.player import PlayerManager

        def boom():
            raise RuntimeError
        self.assertTrue(PlayerManager._negotiated_subtitle_is_foreign(
            NS(negotiated_foreign_subtitle_hosts=boom)))


class NegotiatedHostsUnitTest(unittest.TestCase):

    def _v(self, urls, server=SERVER):
        from jellyfin_mpv_shim.media import Video

        v = Video.__new__(Video)
        v.client = NS(config=NS(data={"auth.server": server}))
        v.subtitle_url = urls
        return v

    def test_hosts_are_reported(self):
        self.assertEqual(self._v({1: FOREIGN, 2: SERVER + OURS})
                         .negotiated_foreign_subtitle_hosts(),
                         {"subs.attacker.invalid"})

    def test_a_missing_url_hands_mpv_nothing(self):
        self.assertEqual(self._v({1: None})
                         .negotiated_foreign_subtitle_hosts(), set())

    def test_a_non_string_is_foreign(self):
        self.assertEqual(self._v({1: 123})
                         .negotiated_foreign_subtitle_hosts(), {"unknown"})

    def test_an_unreadable_server_is_foreign(self):
        v = self._v({1: SERVER + OURS})
        v.client = None
        self.assertEqual(v.negotiated_foreign_subtitle_hosts(), {"unknown"})

    def test_an_unparseable_server_is_foreign(self):
        self.assertTrue(self._v({1: SERVER + OURS}, server="https://[::1")
                        .negotiated_foreign_subtitle_hosts())

    def test_local_paths_and_file_urls_are_not_trusted(self):
        """Only our own origin is ever trusted. An offline copy's sidecars
        land here; refusing the header costs nothing for a local stream."""
        for url in ("/home/u/.cache/x/a.srt", "C:\\Users\\u\\x\\a.srt",
                    "file:///tmp/a.srt", "a.srt"):
            with self.subTest(url):
                self.assertEqual(self._v({1: url})
                                 .negotiated_foreign_subtitle_hosts(),
                                 {"unknown"})


if __name__ == "__main__":
    unittest.main()
