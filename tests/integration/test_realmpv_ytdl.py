"""mpv's yt-dlp fallback stays off against a REAL mpv, per backend -- even when
the user's mpv.conf asks for it (F57; docs/auth-headers.md section 2e).

mpv's ytdl_hook runs yt-dlp on any http(s) URL mpv fails to open, with the URL
-- which can carry ``ApiKey=`` -- on its command line. The player switches it
off with a runtime write (`PlayerManager._disable_ytdl_fallback`) rather than
a construction option, because on libmpv the user's mpv.conf overrides a
construction option. This drives that exact method against a real handle.

Headless (``vo=null``, ``ao=null``): no display, no window. Nothing leaves the
machine: the failing URL is a closed loopback port, and the hook's yt-dlp is
a stand-in script, named by the test's own mpv.conf, that only records
whether the token was among its arguments. The token is synthetic.
"""

import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import time
import unittest
import wave
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# ...and the repo root, for the same reason test_playback_start.py gives.
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
import _harness as h  # noqa: E402

TOKEN = "SYNTHETICytdlTOKEN0123456789abcdef"

_FAKE = """#!%s
import json, sys
with open(%r, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"token": any(%r in a for a in sys.argv[1:])}) + "\\n")
sys.exit(1)
"""

if h.BACKEND == "jsonipc":
    _AVAILABLE = h.HAVE_MPV_JSONIPC and h.HAVE_MPV_BIN
else:
    _AVAILABLE = h.HAVE_MPV_LIB


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _get(player, name):
    """A property, or None while mpv has none (jsonipc raises for that)."""
    try:
        return getattr(player, name)
    except Exception:
        return None


def _wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


@unittest.skipUnless(_AVAILABLE, "needs a real mpv for the %s backend"
                     % h.BACKEND)
class YtdlFallbackOnRealMpvTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jms-ytdl-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.record = os.path.join(self.tmp, "ran.jsonl")
        fake = os.path.join(self.tmp, "fake-yt-dlp")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(_FAKE % (sys.executable, self.record, TOKEN))
        os.chmod(fake, 0o700)
        # The user's own mpv.conf, asking for the fallback -- and pointing it
        # at the stand-in, so the real yt-dlp can never be the one that runs.
        with open(os.path.join(self.tmp, "mpv.conf"), "w",
                  encoding="utf-8") as fh:
            fh.write("ytdl=yes\nscript-opts-append=ytdl_hook-ytdl_path=%s\n"
                     % fake)
        self.failing = "http://127.0.0.1:%d/Videos/x/stream?ApiKey=%s" % (
            _closed_port(), TOKEN)

    def _mpv(self):
        """A headless handle constructed the way the player does it: with
        config on and a config directory holding the user's mpv.conf."""
        if h.BACKEND == "jsonipc":
            from python_mpv_jsonipc import MPV
            player = MPV(start_mpv=True,
                         ipc_socket=os.path.join(self.tmp, "ipc.sock"),
                         mpv_location=shutil.which("mpv"),
                         discard_output=True, vo="null", ao="null",
                         idle="yes", config="yes", config_dir=self.tmp,
                         keep_open="yes", pause="yes")
        else:
            import mpv
            player = mpv.MPV(vo="null", ao="null", idle="yes", config=True,
                             config_dir=self.tmp, keep_open="yes", pause=True)
        self.addCleanup(player.terminate)
        return player

    def _runs(self):
        if not os.path.exists(self.record):
            return []
        with open(self.record, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _fail_a_load(self, player):
        player.command("loadfile", self.failing, "replace")
        _wait(lambda: self._runs(), 5)
        time.sleep(0.5)            # a late run would still be counted
        return self._runs()

    def test_the_control_the_users_mpv_conf_does_turn_it_on(self):
        """Without the player's write the stand-in runs, token and all --
        so a pass below means the write stopped it, not that the hook could
        never have fired."""
        runs = self._fail_a_load(self._mpv())
        self.assertTrue(runs, "the hook never ran: the test proves nothing")
        self.assertTrue(runs[0]["token"])

    def test_the_players_write_keeps_it_off(self):
        from jellyfin_mpv_shim.player import PlayerManager

        player = self._mpv()
        PlayerManager._disable_ytdl_fallback(NS(_player=player))
        self.assertFalse(_get(player, "ytdl"))
        self.assertEqual(self._fail_a_load(player), [],
                         "yt-dlp ran with ytdl switched off")

    def test_a_local_file_still_plays_with_it_off(self):
        from jellyfin_mpv_shim.player import PlayerManager

        path = os.path.join(self.tmp, "a.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(struct.pack("<h", 0) * 8000)
        player = self._mpv()
        PlayerManager._disable_ytdl_fallback(NS(_player=player))
        player.command("loadfile", path, "replace")
        self.assertTrue(_wait(lambda: _get(player, "duration"), 5),
                        "a local file did not load with ytdl off")
        self.assertEqual(self._runs(), [])


if __name__ == "__main__":
    unittest.main()
