"""The per-file auth contract: the header goes to mpv only inside the loaded
file's own ``loadfile`` options, and the global ``http-header-fields`` is
never written (F57; docs/auth-headers.md section 2c).

What real mpv does with the option -- in force for that file's stream and
sidecars only, never for a ``sub-add`` queued before it -- is measured by
tests/integration/test_realmpv_perfile_auth.py. These pin the player's half:
the encoding through mpv's two layers of list parsing, the exact command, the
fall-backs, and that nothing in the package writes the global option.
Synthetic token, ``.invalid`` hosts, no network.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import ast
import os
import sys
import types
import unittest
from types import SimpleNamespace as NS

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from tests._perfile_mpv import PerFileHeaders, decode_option  # noqa: E402

SERVER = "https://jellyfin.example.invalid"
TOKEN = "SYNTHETIC_PER_FILE_TOKEN"
REAL_SHAPE = ('Authorization: MediaBrowser Client="JellyHome Player", '
              'Device="Living room, TV", DeviceId="abc", Version="1.0.0", '
              'Token="%s"' % TOKEN)
PACKAGE = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "jellyfin_mpv_shim")


class EncodingTest(unittest.TestCase):
    """`per_file_header_option` against mpv's parsing rules: the key-value
    list takes ``%<bytes>%`` verbatim, then the string list splits on any
    comma not directly preceded by a backslash and drops that backslash."""

    def _round_trip(self, fields):
        from jellyfin_mpv_shim.player import per_file_header_option

        option = per_file_header_option(fields)
        self.assertEqual(decode_option(option), fields)
        return option

    def test_the_real_header_survives_its_commas(self):
        option = self._round_trip([REAL_SHAPE])
        self.assertTrue(option.startswith("http-header-fields=%"))

    def test_hostile_device_names(self):
        for device in ('a,b', 'a\\b', 'a\\,b', 'a\\\\,b', 'trailing\\',
                       '%5%', 'quote"s', 'ñ \U0001F4A1', ',', ''):
            with self.subTest(device=device):
                self._round_trip(['Authorization: MediaBrowser Device="%s", '
                                  'Token="%s"' % (device, TOKEN)])

    def test_the_length_is_bytes_not_characters(self):
        from jellyfin_mpv_shim.player import per_file_header_option

        value = "Authorization: Device=ñ"
        option = per_file_header_option([value])
        self.assertEqual(option, "http-header-fields=%%%d%%%s"
                         % (len(value.encode("utf-8")), value))
        self.assertNotEqual(len(value), len(value.encode("utf-8")))

    def test_no_comma_reaches_mpv_unescaped(self):
        from jellyfin_mpv_shim.player import per_file_header_option

        value = per_file_header_option([REAL_SHAPE]).split("%", 2)[2]
        for i, ch in enumerate(value):
            if ch == ",":
                self.assertEqual(value[i - 1], "\\", "a bare comma at %d "
                                 "would split the header in two" % i)


class _Mpv(PerFileHeaders):
    def __init__(self):
        self._perfile_init(["previous file's header"])
        self.commands = []

    def command(self, *args):
        self.commands.append(args)
        self._perfile_command(args)


def _pm(player=None):
    from threading import Event
    from jellyfin_mpv_shim.player import PlayerManager

    pm = PlayerManager.__new__(PlayerManager)
    pm._player = player or _Mpv()
    pm._mpv_alive = True
    pm._load_failed = Event()
    pm._load_error_detail = None
    return pm


def _video(header=True):
    from jellyfin_mpv_shim.media import Video

    v = NS(auth_via_header=header, subtitle_url={}, reauthorized=[],
           client=NS(http=NS(_get_authenication_header=lambda: REAL_SHAPE[
               len("Authorization: "):]),
                     config=NS(data={"auth.server": SERVER,
                                     "auth.token": TOKEN})))
    v.authorize_url = types.MethodType(Video.authorize_url, v)
    v.reauthorize_sidecars = lambda: v.reauthorized.append(True)
    return v


class LoadFileTest(unittest.TestCase):

    URL = SERVER + "/Videos/i1/stream?static=true"

    def test_the_header_is_this_files_option(self):
        from jellyfin_mpv_shim.player import (NO_REDIRECTS_OPTION,
                                              per_file_header_option)

        pm = _pm()
        url = pm._load_file(_video(), self.URL, REAL_SHAPE)
        self.assertEqual(url, self.URL)
        self.assertEqual(pm._player.commands, [(
            "loadfile", self.URL, "replace", -1,
            per_file_header_option([REAL_SHAPE]) + "," + NO_REDIRECTS_OPTION)])
        self.assertEqual(pm._player.load_refuses_redirects, [True])
        self.assertEqual(pm._player.http_header_fields, [REAL_SHAPE])
        self.assertEqual(pm._player.global_writes, [])

    def test_no_header_on_our_server_still_refuses_redirects(self):
        """Our own URL without the header carries ApiKey, which a redirect
        can echo to another host (a login portal's rd=)."""
        from jellyfin_mpv_shim.player import NO_REDIRECTS_OPTION

        pm = _pm()
        url = self.URL + "&ApiKey=" + TOKEN
        pm._load_file(_video(False), url, None)
        self.assertEqual(pm._player.commands, [(
            "loadfile", url, "replace", -1, NO_REDIRECTS_OPTION)])
        self.assertEqual(pm._player.loads, [(url, [])])
        self.assertEqual(pm._player.load_refuses_redirects, [True])
        self.assertEqual(pm._player.global_writes, [])

    def test_a_credential_free_foreign_file_is_a_plain_load(self):
        """Nothing of ours in it: redirects are followed as before."""
        pm = _pm()
        pm._load_file(_video(False), "https://cdn.example.invalid/m.mkv",
                      None)
        self.assertEqual(pm._player.commands, [])
        self.assertEqual(pm._player.loads,
                         [("https://cdn.example.invalid/m.mkv", [])])
        self.assertEqual(pm._player.load_refuses_redirects, [False])

    def test_a_foreign_file_with_our_sidecar_refuses_redirects(self):
        """A sidecar of ours carries ApiKey and is opened during the file,
        under the file's options."""
        pm = _pm()
        video = _video(False)
        video.subtitle_url = {3: SERVER + "/Videos/i1/Subtitles/3/Stream.srt"
                                     "?ApiKey=" + TOKEN}
        pm._load_file(video, "https://cdn.example.invalid/m.mkv", None)
        self.assertEqual(pm._player.load_refuses_redirects, [True])

    def test_an_unanswerable_video_counts_as_carrying_a_credential(self):
        from jellyfin_mpv_shim.player import PlayerManager

        self.assertTrue(PlayerManager._carries_credential(
            NS(), "https://cdn.example.invalid/m.mkv", None))

    def test_a_rejected_load_falls_back_to_a_url_token(self):
        pm = _pm()
        pm._player.refuse_per_file = True
        video = _video()
        with self.assertLogs("player", "WARNING") as logs:
            url = pm._load_file(video, self.URL, REAL_SHAPE)
        self.assertIn("ApiKey=" + TOKEN, url)
        self.assertFalse(video.auth_via_header)
        self.assertEqual(video.reauthorized, [True])
        self.assertEqual(pm._player.loads, [(url, [])])
        self.assertEqual(pm._player.global_writes, [],
                         "the fall-back must never be the global option")
        # ...and redirects are refused for that whole mpv instead
        self.assertEqual(pm._player.stream_lavf_o, {"max_redirects": "0"})
        self.assertEqual(pm._player.load_refuses_redirects, [True])
        self.assertIs(pm._redirects_refused_on, pm._player)
        self.assertNotIn(TOKEN, "\n".join(logs.output))

    def test_the_global_refusal_is_made_once_per_mpv(self):
        pm = _pm()
        pm._player.refuse_per_file = True
        pm._load_file(_video(), self.URL, REAL_SHAPE)
        pm._load_file(_video(), self.URL, REAL_SHAPE)
        appends = [c for c in pm._player.commands if c[0] == "change-list"]
        self.assertEqual(len(appends), 1)
        self.assertEqual(pm._player.load_refuses_redirects, [True, True])

    def test_no_way_to_refuse_redirects_loads_nothing(self):
        """Neither per-file options nor the global append take: the start
        fails rather than load a credential that would follow a redirect."""
        class Stubborn(_Mpv):
            def command(self, *args):
                self.commands.append(args)
                if args[0] == "change-list":
                    return            # accepted, and nothing changes
                self._perfile_command(args)

        pm = _pm(Stubborn())
        pm._player.refuse_per_file = True
        video = _video()
        with self.assertLogs("player", "WARNING") as logs:
            pm._load_file(video, self.URL, REAL_SHAPE)
        self.assertEqual(pm._player.loads, [])
        self.assertTrue(pm._load_failed.is_set())
        self.assertIsNotNone(pm._load_error_detail)
        self.assertIsNone(pm._redirects_refused_on)
        self.assertNotIn(TOKEN, "\n".join(logs.output))

    def test_the_error_text_is_not_logged(self):
        """libmpv and jsonipc can quote the command back in the error."""
        class Echoing(_Mpv):
            def command(self, *args):
                raise ValueError("bad command: %r" % (args,))

        pm = _pm(Echoing())
        with self.assertLogs("player", "DEBUG") as logs:
            pm._load_file(_video(), self.URL, REAL_SHAPE)
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertEqual(pm._player.loads, [])     # failed closed

    def test_a_foreign_url_gains_nothing_in_the_fall_back(self):
        pm = _pm()
        pm._player.refuse_per_file = True
        url = pm._load_file(_video(), "https://cdn.attacker.invalid/m.mkv",
                            REAL_SHAPE)
        self.assertEqual(url, "https://cdn.attacker.invalid/m.mkv")

    def test_a_lost_connection_is_raised_not_retried(self):
        from jellyfin_mpv_shim import player as player_mod

        class Gone(_Mpv):
            def command(self, *args):
                raise player_mod._mpv_errors[0]("gone")

        pm = _pm(Gone())
        video = _video()
        with self.assertRaises(player_mod._mpv_errors):
            pm._load_file(video, self.URL, REAL_SHAPE)
        self.assertEqual(pm._player.loads, [])
        self.assertTrue(video.auth_via_header)


class OpenFailureTest(unittest.TestCase):
    """`_end_file_open_failed`: only "the file could not be opened" -- the
    way a refused redirect, a 401 or a 404 end -- earns the redirect hint."""

    def test_the_shapes(self):
        from jellyfin_mpv_shim.player import _end_file_open_failed as f

        self.assertTrue(f({"reason": "error", "file_error": "loading failed"}))
        self.assertTrue(f({"event": {"reason": 4, "error": -13}}))
        self.assertTrue(f(NS(data=NS(reason=4, error=-13))))
        self.assertFalse(f({"reason": "error",
                            "file_error": "unrecognized file format"}))
        self.assertFalse(f(NS(data=NS(reason=4, error=-17))))
        self.assertFalse(f(None))
        self.assertFalse(f({"reason": "eof"}))


class AuthForLoadTest(unittest.TestCase):

    URL = SERVER + "/Videos/i1/stream?static=true"

    def test_it_returns_the_line_and_touches_nothing(self):
        pm = _pm()
        url, header = pm._auth_header_for_load(_video(), self.URL)
        self.assertEqual((url, header), (self.URL, REAL_SHAPE))
        self.assertEqual(pm._player.loads, [])
        self.assertEqual(pm._player.global_writes, [])

    def test_no_header_decided_is_none(self):
        self.assertEqual(_pm()._auth_header_for_load(_video(False), self.URL),
                         (self.URL, None))


class NothingWritesTheGlobalOptionTest(unittest.TestCase):
    """The regression guard: the credential must not go back into the
    global, persistent option, where a sidecar the previous item queued
    picks it up. Read from the source, so a write anywhere in the package
    fails here, not only one on a path a test happens to drive.

    One write is allowed: the startup clear, an empty list literal, in
    ``_clear_inherited_headers`` and nowhere else."""

    def test_no_attribute_write(self):
        offenders = []
        clears = []
        for root, _dirs, files in os.walk(PACKAGE):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), path)
                for fn in ast.walk(tree):
                    if (isinstance(fn, ast.FunctionDef)
                            and fn.name == "_clear_inherited_headers"):
                        for node in ast.walk(fn):
                            if (isinstance(node, ast.Assign)
                                    and isinstance(node.value, ast.List)
                                    and not node.value.elts):
                                clears.append(id(node))
                for node in ast.walk(tree):
                    targets = []
                    if isinstance(node, ast.Assign):
                        targets = node.targets
                    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                        targets = [node.target]
                    for t in targets:
                        if (isinstance(t, ast.Attribute)
                                and t.attr == "http_header_fields"
                                and id(node) not in clears):
                            offenders.append("%s:%d" % (path, node.lineno))
                    if (isinstance(node, ast.Call) and node.args
                            and isinstance(node.args[0], ast.Constant)
                            and node.args[0].value in (
                                "set", "set_property", "change-list")
                            and len(node.args) > 1
                            and isinstance(node.args[1], ast.Constant)
                            and node.args[1].value == "http-header-fields"):
                        offenders.append("%s:%d" % (path, node.lineno))
        self.assertEqual(offenders, [])
        self.assertEqual(len(clears), 1, "the startup clear is missing")

    def test_every_new_mpv_is_cleared_before_it_is_published(self):
        """`_configure_new_mpv` is the one path every build, re-creation and
        reconnection takes; the clear must come before the handle goes live
        and so before anything can be loaded into it."""
        import inspect
        from jellyfin_mpv_shim.player import PlayerManager

        src = inspect.getsource(PlayerManager._configure_new_mpv)
        self.assertIn("self._clear_inherited_headers()", src)
        self.assertLess(src.index("self._clear_inherited_headers()"),
                        src.index("self._publish_mpv(self._player)"))


class ClearInheritedHeadersTest(unittest.TestCase):
    """The startup clear, against a fake that behaves each way mpv can."""

    USERS = 'Authorization: MediaBrowser Token="SYNTH_USER_TOKEN"'

    def _pm(self, player):
        from jellyfin_mpv_shim.player import PlayerManager

        pm = PlayerManager.__new__(PlayerManager)
        pm._player = player
        pm._headers_cleared_on = None
        return pm

    def test_an_inherited_value_is_emptied_and_verified(self):
        player = NS(http_header_fields=[self.USERS])
        pm = self._pm(player)
        pm._clear_inherited_headers()
        self.assertEqual(player.http_header_fields, [])
        self.assertIs(pm._headers_cleared_on, player)

    def _unverified(self, player_class):
        pm = self._pm(player_class())
        pm._headers_cleared_on = pm._player       # an earlier verification
        with self.assertLogs("player", "ERROR") as logs:
            pm._clear_inherited_headers()
        self.assertIsNone(pm._headers_cleared_on)
        self.assertNotIn("SYNTH", " ".join(logs.output))

    def test_a_value_that_stays_is_not_verified(self):
        users = self.USERS

        class Keeps:
            http_header_fields = property(lambda self: [users],
                                          lambda self, v: None)
        self._unverified(Keeps)

    def test_a_rejected_write_is_not_verified(self):
        users = self.USERS

        class Rejects:
            def _set(self, v):
                raise RuntimeError("rejected " + users)
            http_header_fields = property(lambda self: [users], _set)
        self._unverified(Rejects)

    def test_an_unreadable_value_is_not_verified(self):
        class Unreadable:
            def _get(self):
                raise RuntimeError("cannot read")
            http_header_fields = property(_get, lambda self, v: None)
        self._unverified(Unreadable)


if __name__ == "__main__":
    unittest.main()
