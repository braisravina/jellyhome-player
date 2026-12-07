"""The auth header is the loaded file's own, against a REAL mpv, per backend
(F57; docs/auth-headers.md section 2c).

The player hands mpv the Authorization header inside ``loadfile``'s per-file
options (`PlayerManager._load_file`) and never puts it in the global
``http-header-fields``, which it only empties when mpv is built
(`_clear_inherited_headers`; the last class below). The property this rests on is mpv's, not ours: a
per-file value is in force only once its file starts, so a ``sub-add`` the
previous item queued -- which mpv's worker opens *after* ``command_async``
returned -- cannot pick it up. With the global option it did, nearly every
time (the control below). These run the player's own loading code against a
real handle and look at what two local HTTP servers actually received.

Headless (``vo=null``, ``ao=null``), no display, no config but the synthetic
``mpv.conf`` the inherited-header class writes to a temp dir. Nothing leaves the
machine: both "origins" are servers on 127.0.0.1 ports, and the token is
synthetic. A request is reduced to booleans on arrival; the token is never
stored.
"""

import http.server
import io
import os
import shutil
import socketserver
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
import wave
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# ...and the repo root, for the same reason test_playback_start.py gives.
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
import _harness as h  # noqa: E402

TOKEN = "SYNTHETICperfileTOKEN0123456789abcd"
# The apiclient's real shape, with mpv's list separator, a backslash, one
# directly before a comma (mpv's escape) and non-ASCII in the values: the
# encoding has to survive all of them.
HEADER = ('MediaBrowser Client="JellyHome Player", '
          'Device="Living room, \\"TV\\" \\\\ ñ", DeviceId="d\\, 1", '
          'Version="1.0.0", Token="%s"' % TOKEN)
#: A credential the USER put in mpv.conf or a startup option (synthetic).
USER_TOKEN = "SYNTHETICuserTOKENfedcba9876543210"
USER_FIELDS = ["X-User-Proxy: p1",
               'Authorization: MediaBrowser Token="%s"' % USER_TOKEN]
SRT = b"1\n00:00:00,000 --> 00:00:05,000\nsynthetic\n\n"

if h.BACKEND == "jsonipc":
    _AVAILABLE = h.HAVE_MPV_JSONIPC and h.HAVE_MPV_BIN
else:
    _AVAILABLE = h.HAVE_MPV_LIB


def _wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(struct.pack("<h", 0) * 16000)
    return buf.getvalue()


WAV = _wav()


class _Origin:
    """One HTTP origin on loopback, recording per request only: the tag in
    its query, whether any Authorization came, whether it was exactly ours,
    and whether the token was in the query."""

    def __init__(self):
        self.seen = []
        self.lock = threading.Lock()
        origin = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                raw = self.headers.get("Authorization")
                got = None
                if raw is not None:
                    try:   # http.server decodes header bytes as latin-1
                        got = raw.encode("latin-1").decode("utf-8")
                    except UnicodeError:
                        got = raw
                with origin.lock:
                    origin.seen.append(dict(
                        tag=urllib.parse.parse_qs(parsed.query).get(
                            "tag", [""])[0],
                        auth=raw is not None, exact=got == HEADER,
                        user=USER_TOKEN in (got or ""),
                        query_token=TOKEN in urllib.parse.unquote(
                            parsed.query)))
                q = urllib.parse.parse_qs(parsed.query)
                status, extra = 200, []
                if parsed.path == "/redir":
                    # a redirect, to `to`, with status `code` (302 default)
                    status = int(q.get("code", ["302"])[0])
                    extra = [("Location", q["to"][0])]
                    body = b""
                elif parsed.path == "/master.m3u8":
                    body = ("#EXTM3U\n#EXT-X-VERSION:3\n"
                            "#EXT-X-TARGETDURATION:2\n"
                            "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:2.0,\n%s\n"
                            "#EXT-X-ENDLIST\n" % q["seg"][0]).encode()
                else:
                    body = SRT if parsed.path.endswith(".srt") else WAV
                try:
                    self.send_response(status)
                    for k, v in extra:
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def url(self, path, tag, **query):
        return "%s%s?%s" % (self.base, path, urllib.parse.urlencode(
            dict(tag=tag, **query)))

    def hits(self, tag):
        with self.lock:
            return [e for e in self.seen if e["tag"] == tag]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


class _OldShape:
    """mpv < 0.38's answer to the per-file loadfile, from a real mpv: the
    arguments are moved to the pre-0.38 positions, which a 0.38+ mpv rejects
    synchronously just as an older one rejects the index."""

    def __init__(self, player):
        self._player = player

    def command(self, *args):
        if args[:1] == ("loadfile",) and len(args) == 5:
            args = args[:3] + (args[4],)
        return self._player.command(*args)

    def __getattr__(self, name):
        return getattr(self._player, name)


class _RealMpvCase(unittest.TestCase):
    """Two loopback origins, a real mpv, and the player's own loading code.
    No tests of its own."""

    def setUp(self):
        from jellyfin_mpv_shim.media import Video
        from jellyfin_mpv_shim.player import PlayerManager

        self.PM, self.Video = PlayerManager, Video
        self.tmp = tempfile.mkdtemp(prefix="jms-perfile-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ours, self.theirs = _Origin(), _Origin()
        self.addCleanup(self.ours.close)
        self.addCleanup(self.theirs.close)
        self.player = self._mpv()
        self.pm = self._manager(self.player)

    def _manager(self, player):
        """What `_load_file` and `_clear_inherited_headers` need of the
        player manager, around a real mpv handle."""
        from threading import Event

        PM = self.PM
        pm = NS(_player=player, _mpv_alive=True, _headers_cleared_on=None,
                _redirects_refused_on=None, _load_failed=Event(),
                _load_error_detail=None,
                _fall_back_to_url_token=PM._fall_back_to_url_token,
                _carries_credential=PM._carries_credential)
        pm._refuse_redirects_globally = types.MethodType(
            PM._refuse_redirects_globally, pm)
        return pm

    def _mpv(self):
        if h.BACKEND == "jsonipc":
            from python_mpv_jsonipc import MPV
            player = MPV(start_mpv=True,
                         ipc_socket=os.path.join(self.tmp, "ipc.sock"),
                         mpv_location=shutil.which("mpv"),
                         discard_output=True, vo="null", ao="null",
                         idle="yes", config="no", keep_open="yes",
                         pause="yes", ytdl="no", network_timeout="5")
        else:
            import mpv
            player = mpv.MPV(vo="null", ao="null", idle="yes", config=False,
                             keep_open="yes", pause=True, ytdl=False,
                             network_timeout=5)
        self.addCleanup(player.terminate)
        return player

    def _get(self, name):
        try:
            return getattr(self.player, name)
        except Exception:
            return None

    def _video(self, header):
        v = NS(auth_via_header=header, subtitle_url={},
               client=NS(http=NS(_get_authenication_header=lambda: HEADER),
                         config=NS(data={"auth.server": self.ours.base,
                                         "auth.token": TOKEN})))
        v.authorize_url = types.MethodType(self.Video.authorize_url, v)
        v.reauthorize_sidecars = lambda: None
        return v

    def _load(self, tag, header, pm=None):
        """The player's own load, as `_play_media` makes it. Waits until mpv
        has the file open."""
        pm = pm or self.pm
        video = self._video(header)
        url, auth = self.PM._auth_header_for_load(
            pm, video, self.ours.url("/media.wav", tag))
        url = self.PM._load_file(pm, video, url, auth)
        self.assertTrue(_wait(lambda: self._get("path") == url, 5)
                        and _wait(lambda: self._get("duration"), 5),
                        "mpv never opened %s" % tag)
        return video

    def _sub_add(self, origin, tag, wait=True):
        done = threading.Event()
        self.player.command_async("sub-add", origin.url("/s.srt", tag),
                                  "auto", callback=lambda e, r: done.set())
        if wait:
            done.wait(5)
            _wait(lambda: origin.hits(tag), 1)



@unittest.skipUnless(_AVAILABLE, "needs a real mpv for the %s backend"
                     % h.BACKEND)
class PerFileAuthOnRealMpvTest(_RealMpvCase):

    def test_our_stream_and_sidecar_carry_exactly_our_header(self):
        self._load("media", header=True)
        self._sub_add(self.ours, "sub")
        for tag in ("media", "sub"):
            hits = self.ours.hits(tag)
            self.assertTrue(hits, "no request for %s" % tag)
            self.assertTrue(all(e["exact"] for e in hits),
                            "%s did not carry the header byte for byte"
                            % tag)
            self.assertFalse(any(e["query_token"] for e in hits))

    def test_the_global_option_is_never_set(self):
        self._load("a", header=True)
        self._load("b", header=False)
        self.assertEqual(self._get("http_header_fields"), [])
        self.assertFalse(any(e["auth"] for e in self.ours.hits("b")))

    def test_a_foreign_sidecar_on_a_header_less_file_gets_nothing(self):
        self._load("plain", header=False)
        self._sub_add(self.theirs, "foreign")
        hits = self.theirs.hits("foreign")
        self.assertTrue(hits, "the foreign sidecar was never requested")
        self.assertFalse(any(e["auth"] or e["query_token"] for e in hits))

    def test_a_queued_foreign_sidecar_never_gets_the_next_files_header(self):
        """F57's interleaving: a foreign sub-add for the playing item, then
        at once the next item's header-bearing load. Bounded rounds; every
        foreign request that went out is counted."""
        self._load("base", header=False)
        sent = leaked = 0
        for i in range(25):
            tag = "q%d" % i
            self._sub_add(self.theirs, tag, wait=False)
            self._load("next%d" % i, header=True)
            _wait(lambda: self.theirs.hits(tag), 1)
            for e in self.theirs.hits(tag):
                sent += 1
                leaked += e["auth"]
            self._load("reset%d" % i, header=False)
        self.assertEqual(leaked, 0, "%d of %d queued foreign requests "
                         "carried the next file's header" % (leaked, sent))
        nxt = [e for i in range(25) for e in self.ours.hits("next%d" % i)]
        self.assertTrue(nxt and all(e["exact"] for e in nxt))

    def test_the_control_the_global_option_does_leak_this_way(self):
        """The same interleaving with the old global write. A pass above
        means the per-file scope stopped it, not that the race never ran."""
        self._load("cbase", header=False)
        for i in range(30):
            tag = "c%d" % i
            self.player.http_header_fields = []
            self._sub_add(self.theirs, tag, wait=False)
            self.player.http_header_fields = ["Authorization: " + HEADER]
            self.player.command("loadfile", self.ours.url("/media.wav",
                                                          "cnext"), "replace")
            _wait(lambda: self.theirs.hits(tag), 1)
            if any(e["auth"] for e in self.theirs.hits(tag)):
                return
        self.fail("the global option never leaked in 30 rounds: this race "
                  "no longer reproduces, so the test above proves nothing")

    def test_a_refused_shape_falls_back_to_a_url_token_not_the_global(self):
        pm = self._manager(_OldShape(self.player))
        with self.assertLogs("player", "WARNING") as logs:
            video = self._load("old", header=True, pm=pm)
        self.assertFalse(video.auth_via_header)
        hits = self.ours.hits("old")
        self.assertTrue(hits and all(e["query_token"] and not e["auth"]
                                     for e in hits))
        self.assertEqual(self._get("http_header_fields"), [])
        # redirects are refused for the whole of that mpv instead (2h)
        self.assertEqual((self._get("stream_lavf_o") or {}).get(
            "max_redirects"), "0")
        self.assertNotIn(TOKEN, "\n".join(logs.output))

    def test_a_retry_and_a_change_of_item_each_get_their_own_answer(self):
        for tag, header in (("r1", True), ("r2", True), ("r3", False),
                            ("r4", True)):
            self._load(tag, header=header)
            hits = self.ours.hits(tag)
            self.assertTrue(hits, tag)
            self.assertTrue(all(e["exact"] == header and e["auth"] == header
                                for e in hits), tag)


@unittest.skipUnless(_AVAILABLE, "needs a real mpv for the %s backend"
                     % h.BACKEND)
class RedirectsOnRealMpvTest(_RealMpvCase):
    """No credential follows a redirect (F57; docs/auth-headers.md section
    2h). mpv re-sends a file's headers to wherever a redirect points, and a
    redirect can echo a URL holding ApiKey to another host; the player's
    credential-bearing loads carry a per-file ``max_redirects=0``."""

    def _redirect_load(self, tag, header, to, code="302", apikey=False,
                       pm=None):
        """The player's own load of our URL that redirects to ``to``.
        Returns whether mpv opened anything."""
        pm = pm or self.pm
        video = self._video(header)
        query = dict(to=to, code=code)
        if apikey:
            query["ApiKey"] = TOKEN
        url, auth = self.PM._auth_header_for_load(
            pm, video, self.ours.url("/redir", tag, **query))
        self.PM._load_file(pm, video, url, auth)
        return _wait(lambda: self._get("duration"), 3)

    def _nothing_reached_them(self, tag):
        time.sleep(0.3)
        leaked = [e for e in self.theirs.hits(tag)
                  if e["auth"] or e["query_token"]]
        self.assertEqual(leaked, [], "a credential followed the redirect")

    def test_a_header_load_does_not_follow_it(self):
        for code in ("301", "302", "307", "308"):
            tag = "hdr" + code
            opened = self._redirect_load(
                tag, True, self.theirs.url("/media.wav", tag), code=code)
            self.assertFalse(opened)
            self.assertEqual(self.theirs.hits(tag), [])
            self.assertTrue(all(e["exact"] for e in self.ours.hits(tag)))

    def test_an_apikey_load_does_not_follow_an_echoing_portal(self):
        """A login portal that puts the original URL -- ApiKey and all --
        in its own query (rd=)."""
        src = self.ours.url("/media.wav", "echo", ApiKey=TOKEN)
        self._redirect_load("echo", False,
                            self.theirs.url("/login", "echo", rd=src),
                            apikey=True)
        self._nothing_reached_them("echo")
        self.assertEqual(self.theirs.hits("echo"), [])

    def test_the_files_own_subtitle_does_not_follow_it(self):
        self._load("base", header=True)
        done = threading.Event()
        self.player.command_async(
            "sub-add", self.ours.url("/redir", "subr",
                                     to=self.theirs.url("/s.srt", "subr")),
            "auto", callback=lambda e, r: done.set())
        done.wait(5)
        self._nothing_reached_them("subr")
        self.assertEqual(self.theirs.hits("subr"), [])

    def test_an_hls_segment_redirect_carries_no_credential(self):
        """The demuxer's segment retry opens without the file's options --
        and without its header -- so whatever reaches them has nothing."""
        seg = self.ours.url("/redir", "hls",
                            to=self.theirs.url("/seg.wav", "hls"))
        video = self._video(True)
        url, auth = self.PM._auth_header_for_load(
            self.pm, video, self.ours.url("/master.m3u8", "hls", seg=seg))
        self.PM._load_file(self.pm, video, url, auth)
        _wait(lambda: self.theirs.hits("hls"), 3)
        self._nothing_reached_them("hls")

    def test_the_control_without_it_the_header_follows(self):
        """The previous code's load, header only: what this prevents."""
        from jellyfin_mpv_shim.player import per_file_header_option

        self.player.command("loadfile", self.ours.url(
            "/redir", "ctl", to=self.theirs.url("/media.wav", "ctl")),
            "replace", -1, per_file_header_option(["Authorization: " + HEADER]))
        _wait(lambda: self.theirs.hits("ctl"), 3)
        self.assertTrue([e for e in self.theirs.hits("ctl") if e["auth"]])

    def test_the_cost_a_same_origin_redirect_fails_too(self):
        opened = self._redirect_load("same", True,
                                     self.ours.url("/media.wav", "same2"))
        self.assertFalse(opened)
        self.assertEqual(self.ours.hits("same2"), [])

    def test_a_credential_free_foreign_load_still_follows_it(self):
        video = self._video(False)
        url = self.theirs.url("/redir", "free",
                              to=self.theirs.url("/media.wav", "free2"))
        self.PM._load_file(self.pm, video, url, None)
        self.assertTrue(_wait(lambda: self._get("duration"), 3))
        self.assertTrue(self.theirs.hits("free2"))

    def test_an_mpv_without_per_file_options_refuses_them_all(self):
        pm = self._manager(_OldShape(self.player))
        with self.assertLogs("player", "WARNING"):
            self._redirect_load("old", True,
                                self.theirs.url("/media.wav", "old"), pm=pm)
        self._nothing_reached_them("old")
        self.assertEqual(self.theirs.hits("old"), [])
        self.assertIs(pm._redirects_refused_on, pm._player)


def _conf_value(fields):
    """mpv.conf / command-line spelling: ``%<bytes>%`` then the list."""
    value = ",".join(f.replace(",", "\\,") for f in fields)
    return "%%%d%%%s" % (len(value.encode("utf-8")), value)


@unittest.skipUnless(_AVAILABLE, "needs a real mpv for the %s backend"
                     % h.BACKEND)
class InheritedHeadersOnRealMpvTest(_RealMpvCase):
    """A global http-header-fields the user configured -- in mpv.conf, or as
    a startup option -- next to the player's per-file header (F57;
    docs/auth-headers.md section 2g). Without the startup clear it goes to
    every origin, foreign subtitles included, on any file loaded without our
    header; with it, nothing but our own header ever leaves."""

    def _mpv(self, source=None):
        if source is None:
            return super()._mpv()
        conf = os.path.join(self.tmp, "conf-%s-%d"
                            % (source.replace(".", ""), time.monotonic_ns()))
        os.makedirs(conf)
        with open(os.path.join(conf, "mpv.conf"), "w", encoding="utf-8") as fh:
            if source == "mpv.conf":
                fh.write("http-header-fields=%s\n" % _conf_value(USER_FIELDS))
        extra = {}
        if h.BACKEND == "jsonipc":
            from python_mpv_jsonipc import MPV
            if source == "startup":
                extra["http_header_fields"] = _conf_value(USER_FIELDS)
            player = MPV(start_mpv=True,
                         ipc_socket=os.path.join(conf, "ipc.sock"),
                         mpv_location=shutil.which("mpv"),
                         discard_output=True, vo="null", ao="null",
                         idle="yes", config="yes", config_dir=conf,
                         keep_open="yes", pause="yes", ytdl="no",
                         network_timeout="5", **extra)
        else:
            import mpv
            if source == "startup":
                # the option-string path: no field holds a comma
                extra["http_header_fields"] = ",".join(USER_FIELDS)
            player = mpv.MPV(vo="null", ao="null", idle="yes", config=True,
                             config_dir=conf, keep_open="yes", pause=True,
                             ytdl=False, network_timeout=5, **extra)
        self.addCleanup(player.terminate)
        return player

    def _use(self, source, clear=True):
        self.player = self._mpv(source)
        self.pm = self._manager(self.player)
        self.assertTrue(any(USER_TOKEN in f
                            for f in self._get("http_header_fields") or []),
                        "the %s header never reached mpv" % source)
        if clear:
            self.PM._clear_inherited_headers(self.pm)

    def _nothing_inherited(self, source):
        self._use(source)
        self.assertIs(self.pm._headers_cleared_on, self.player)
        self.assertEqual(self._get("http_header_fields"), [])
        # a file of ours without our header, and its foreign subtitle
        self._load("plain", header=False)
        self._sub_add(self.theirs, "foreign")
        # a file with our header, and our own subtitle
        self._load("ours", header=True)
        self._sub_add(self.ours, "oursub")
        # back to a header-less file: nothing comes back
        self._load("plain2", header=False)
        self._sub_add(self.theirs, "foreign2")
        seen = self.ours.seen + self.theirs.seen
        self.assertTrue(seen)
        self.assertFalse([e for e in seen if e["user"]],
                         "the %s credential left mpv" % source)
        for tag in ("plain", "plain2"):
            self.assertFalse([e for e in self.ours.hits(tag) if e["auth"]])
        for tag in ("foreign", "foreign2"):
            hits = self.theirs.hits(tag)
            self.assertTrue(hits, "mpv never fetched %s" % tag)
            self.assertFalse([e for e in hits if e["auth"]])
        for tag in ("ours", "oursub"):
            hits = self.ours.hits(tag)
            self.assertTrue(hits and all(e["exact"] for e in hits), tag)

    def test_an_mpv_conf_header_is_cleared(self):
        self._nothing_inherited("mpv.conf")

    def test_a_startup_option_header_is_cleared(self):
        self._nothing_inherited("startup")

    def test_the_control_uncleared_it_reaches_a_foreign_subtitle(self):
        """What the clear prevents, so a pass above means something."""
        self._use("mpv.conf", clear=False)
        self._load("plain", header=False)
        self._sub_add(self.theirs, "foreign")
        self.assertTrue([e for e in self.theirs.hits("foreign") if e["user"]])

    def test_a_queued_old_subtitle_gets_neither_header(self):
        """The F57 race on a cleared handle: the previous item's foreign
        sub-add, then at once the next file's header load. Whatever went out
        carries neither the user's header nor ours. mpv may drop a queued
        sub-add when the file is replaced, so, as in the test above, every
        request that went out is counted rather than a number required."""
        self._use("mpv.conf")
        sent = leaked = 0
        for i in range(25):
            self._load("prev%d" % i, header=False)
            self._sub_add(self.theirs, "q%d" % i, wait=False)
            self._load("next%d" % i, header=True)
            _wait(lambda: self.theirs.hits("q%d" % i), 1)
            for e in self.theirs.hits("q%d" % i):
                sent += 1
                leaked += e["auth"]
        self.assertEqual(leaked, 0, "%d of %d queued foreign requests "
                         "carried a header" % (leaked, sent))
        nxt = [e for i in range(25) for e in self.ours.hits("next%d" % i)]
        self.assertTrue(nxt and all(e["exact"] for e in nxt))

    def test_a_new_mpv_is_cleared_on_its_own(self):
        """Re-creation and reconnection build a new mpv, which reads mpv.conf
        afresh: the previous handle's clear does not cover it."""
        self._use("mpv.conf")
        first = self.player
        second = self._mpv("mpv.conf")
        self.pm._player = second
        self.assertIsNot(self.pm._headers_cleared_on, second)
        self.assertTrue(any(USER_TOKEN in f
                            for f in second.http_header_fields))
        self.PM._clear_inherited_headers(self.pm)
        self.assertIs(self.pm._headers_cleared_on, second)
        self.assertEqual(second.http_header_fields, [])
        self.assertIsNot(first, second)


if __name__ == "__main__":
    unittest.main()
