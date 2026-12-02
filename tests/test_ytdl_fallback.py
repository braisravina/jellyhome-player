"""`PlayerManager._disable_ytdl_fallback`: the write, and what it says when it
cannot make the protection true (F57; docs/auth-headers.md section 2e).

mpv's ytdl_hook runs yt-dlp on any http(s) URL mpv fails to open, with the
URL -- which can carry ``ApiKey=`` -- on its command line. The player switches
it off on every new handle. The real-mpv half, including a user ``mpv.conf``
that asks for it back, is tests/integration/test_realmpv_ytdl.py; the
"every new handle, before anything loads" half is
tests/integration/test_ytdl_fallback_off.py.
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

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()


def _disable(player):
    from jellyfin_mpv_shim.player import PlayerManager

    PlayerManager._disable_ytdl_fallback(NS(_player=player))


class DisableYtdlFallbackTest(unittest.TestCase):

    def test_it_writes_ytdl_off(self):
        player = NS(ytdl=True)
        with self.assertNoLogs("player", level="WARNING"):
            _disable(player)
        self.assertIs(player.ytdl, False)

    def test_a_handle_that_still_reports_it_on_is_not_claimed_safe(self):
        class Sticky:
            @property
            def ytdl(self):
                return True

            @ytdl.setter
            def ytdl(self, value):
                pass                      # accepted, and ignored
        with self.assertLogs("player", level="WARNING") as logs:
            _disable(Sticky())
        self.assertTrue(any("still reports ytdl" in m for m in logs.output))

    def test_a_refused_write_is_reported_and_never_raises(self):
        class Refusing:
            def __setattr__(self, name, value):
                raise RuntimeError("no such property")
        with self.assertLogs("player", level="WARNING") as logs:
            _disable(Refusing())         # a start must not fail over this
        self.assertTrue(any("ytdl fallback" in m for m in logs.output))


if __name__ == "__main__":
    unittest.main()
