"""What the update check answers in each state the JellyHome repository can be in.

- No stable release yet: GitHub redirects ``/releases/latest`` to the releases index. That is an answer ("nothing
  published"), not a malformed response, and nothing is followed to get it.
- A stable release: compared with the running version, pre-releases included.
- Everything still goes only to the fork's own repository, and only with consent: the automatic check needs
  ``check_updates``, the manual one is the click.

Also the wording the user sees (no upstream "MPV Shim" left in the update strings) and the upstream settings
importer, which must not carry upstream's skipped version into JellyHome.

No network: ``requests`` is replaced by a table of canned answers that records every URL asked for.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.argv = ["test"]

import jellyfin_mpv_shim.update_check as uc  # noqa: E402
from jellyfin_mpv_shim import conf, upstream_import  # noqa: E402
from jellyfin_mpv_shim.constants import RELEASE_REPO  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GH = "https://github.com/"
INDEX = GH + RELEASE_REPO + "/releases"  # what GitHub sends when nothing is published (no trailing slash)
LATEST = uc.release_url + "latest"
UPSTREAM = GH + "jellyfin/jellyfin-mpv-shim/releases"


class _Redirect:
    def __init__(self, location, status=302):
        self.status_code = status
        self.headers = {"location": location}


class _Requests:
    """Answers from a table; anything else is a test failure, so an unexpected request cannot pass unnoticed."""

    def __init__(self, table):
        self.table = table
        self.asked = []
        self.kwargs = []

    def get(self, url, **kw):
        self.asked.append(url)
        self.kwargs.append(kw)
        if url not in self.table:
            raise AssertionError("unexpected request to " + url)
        return self.table[url]


class _Player:
    def __init__(self):
        self.osd = []
        self.ui = []
        self.notify_update = lambda version, url: self.ui.append((version, url))

    def show_text(self, text, *args):
        self.osd.append(text)


class _Base(unittest.TestCase):
    client_version = "3.3.0"

    def checker(self, table, check_updates=False, notify="enabled", skip=None):
        net = _Requests(table)
        player = _Player()
        for patch in (mock.patch.object(uc, "requests", net),
                      mock.patch.object(uc, "CLIENT_VERSION", self.client_version),
                      mock.patch.object(uc.settings, "check_updates", check_updates),
                      mock.patch.object(uc.settings, "notify_updates", notify),
                      mock.patch.object(uc.settings, "update_skip_version", skip)):
            patch.start()
            self.addCleanup(patch.stop)
        return uc.UpdateChecker(player), net, player


class NoPublishedReleaseTest(_Base):
    def test_the_index_redirect_parses_as_the_index(self):
        base = uc.release_url
        self.assertEqual(uc.parse_release_url(INDEX), (base, ""))
        self.assertEqual(uc.parse_release_url(INDEX + "/"), (base, ""))
        # Not anyone else's index.
        self.assertIsNone(uc.parse_release_url(UPSTREAM))
        self.assertIsNone(uc.parse_release_url("https://evil.invalid/" + RELEASE_REPO + "/releases"))
        self.assertIsNone(uc.parse_release_url(GH + RELEASE_REPO + "/releasesX"))

    def test_manual_check_says_none_published_not_error(self):
        for location in (INDEX, INDEX + "/", "/" + RELEASE_REPO + "/releases"):
            with self.subTest(location=location):
                chk, net, player = self.checker({LATEST: _Redirect(location)})
                self.assertEqual(chk.check_now(), ("none", None))
                # Recognised, not followed: the one request is the lookup itself.
                self.assertEqual(net.asked, [LATEST])
                self.assertIsNone(chk.new_version)
                self.assertEqual((player.osd, player.ui), ([], []))

    def test_automatic_check_announces_nothing(self):
        chk, net, player = self.checker({LATEST: _Redirect(INDEX)}, check_updates=True)
        chk.check()
        self.assertEqual(net.asked, [LATEST])
        self.assertIsNone(chk.new_version)
        self.assertFalse(chk.has_notified)
        self.assertEqual((player.osd, player.ui), ([], []))
        # Still at most once a day.
        chk.check()
        self.assertEqual(net.asked, [LATEST])

    def test_a_moved_repository_with_no_release_is_none_and_adopts_the_new_home(self):
        moved = GH + RELEASE_REPO.split("/")[0] + "/jellyhome-renamed/releases/"
        chk, net, _player = self.checker({LATEST: _Redirect(moved + "latest", 301),
                                          moved + "latest": _Redirect(moved.rstrip("/"))})
        self.assertEqual(chk.check_now(), ("none", None))
        self.assertEqual(chk.release_url, moved)
        self.assertEqual(net.asked, [LATEST, moved + "latest"])

    def test_upstreams_or_another_hosts_index_is_an_error_and_not_contacted(self):
        for location in (UPSTREAM, UPSTREAM + "/", "https://evil.invalid/" + RELEASE_REPO + "/releases",
                         "http://github.com/" + RELEASE_REPO + "/releases"):
            with self.subTest(location=location):
                chk, net, _player = self.checker({LATEST: _Redirect(location)})
                self.assertEqual(chk.check_now(), ("error", None))
                self.assertEqual(net.asked, [LATEST])

    def test_a_200_releases_page_is_still_an_error(self):
        class _Ok:
            status_code = 200
            headers = {"location": INDEX}
        chk, _net, _player = self.checker({LATEST: _Ok()})
        self.assertEqual(chk.check_now(), ("error", None))

    def test_after_a_release_appears_the_next_check_finds_it(self):
        chk, net, _player = self.checker({LATEST: _Redirect(INDEX)})
        self.assertEqual(chk.check_now(), ("none", None))
        net.table[LATEST] = _Redirect(uc.release_url + "tag/v3.4.0")
        self.assertEqual(chk.check_now(), ("newer", "3.4.0"))
        net.table[LATEST] = _Redirect(INDEX)
        self.assertEqual(chk.check_now(), ("none", None))


class StableAndPreReleaseTest(_Base):
    def tag(self, version):
        return {LATEST: _Redirect(uc.release_url + "tag/v" + version)}

    def test_a_newer_stable_release(self):
        chk, _net, _player = self.checker(self.tag("3.4.0"))
        self.assertEqual(chk.check_now(), ("newer", "3.4.0"))

    def test_the_same_or_an_older_release_is_current(self):
        for version in ("3.3.0", "3.2.0", "3.3.0rc1", "3.3.0pre2"):
            with self.subTest(version=version):
                chk, _net, _player = self.checker(self.tag(version))
                self.assertEqual(chk.check_now(), ("current", None))

    def test_a_pre_release_build_is_offered_its_release(self):
        self.client_version = "1.0.0rc1"
        for version, status in (("1.0.0", "newer"), ("1.0.0rc1", "current"), ("0.9.0", "current")):
            with self.subTest(version=version):
                chk, _net, _player = self.checker(self.tag(version))
                self.assertEqual(chk.check_now()[0], status)

    def test_a_release_is_not_offered_its_own_pre_release(self):
        self.client_version = "1.0.0"
        chk, _net, _player = self.checker(self.tag("1.0.0rc2"))
        self.assertEqual(chk.check_now(), ("current", None))

    def test_the_notice_names_jellyhome_player(self):
        chk, _net, player = self.checker(self.tag("3.4.0"), check_updates=True)
        del player.notify_update  # no UI: the OSD fallback carries the text
        with mock.patch("jellyfin_mpv_shim.hostinfo.flatpak_managed", return_value=False):
            chk.check()
        self.assertEqual(len(player.osd), 1)
        self.assertTrue(player.osd[0].startswith("JellyHome Player 3.4.0 Update Available\n"), player.osd[0])
        self.assertNotIn("MPV Shim", player.osd[0])


class ConsentTest(_Base):
    def test_disabled_automatic_check_makes_no_request(self):
        chk, net, _player = self.checker({}, check_updates=False)
        chk.check()
        self.assertEqual(net.asked, [])

    def test_the_manual_check_ignores_the_switch_and_the_throttle_but_not_the_repository(self):
        chk, net, _player = self.checker({LATEST: _Redirect(INDEX)}, check_updates=False)
        chk.check_now()
        chk.check_now()
        self.assertEqual(net.asked, [LATEST, LATEST])
        with mock.patch.object(uc, "release_urls", []):
            self.assertEqual(chk.check_now(), ("unconfigured", None))
        self.assertEqual(len(net.asked), 2)

    def test_every_request_is_the_forks_and_carries_nothing_identifying(self):
        chk, net, _player = self.checker({LATEST: _Redirect(INDEX)})
        chk.check_now()
        for url, kw in zip(net.asked, net.kwargs):
            self.assertTrue(url.startswith(GH + RELEASE_REPO + "/"), url)
            self.assertIs(kw.get("allow_redirects"), False)
            self.assertIn("timeout", kw)
            for key in ("headers", "params", "data", "json", "auth", "cookies"):
                self.assertNotIn(key, kw)

    def test_a_skipped_version_still_suppresses_only_that_version(self):
        chk, _net, player = self.checker({LATEST: _Redirect(uc.release_url + "tag/v3.4.0")},
                                         check_updates=True, skip="3.4.0")
        chk.check()
        self.assertEqual((player.osd, player.ui), ([], []))


class ManualCheckStatusLineTest(unittest.TestCase):
    """What "Check for Updates Now" prints for each answer."""

    def status_for(self, answer):
        from jellyfin_mpv_shim.mpvtk_browser.settings.general import GeneralTabMixin

        class Page:
            def __init__(self):
                self.lines = []
                self.controller = mock.Mock()
                self.controller.check_updates_now.return_value = answer

            def set_status(self, text):
                self.lines.append(text)

            def invalidate(self):
                pass

            def _run_long(self, work, name):
                work()
                return True

        page = Page()
        GeneralTabMixin._check_updates_now(page)
        return page.lines[-1]

    def test_each_answer_has_its_own_line(self):
        lines = {status: self.status_for((status, "3.4.0" if status == "newer" else None))
                 for status in ("newer", "current", "none", "unconfigured", "error")}
        self.assertEqual(lines["none"], "No stable release of JellyHome Player has been published yet.")
        self.assertEqual(lines["error"], "Could not check for updates.")
        self.assertIn("3.4.0", lines["newer"])
        self.assertEqual(len(set(lines.values())), 5, lines)


class WordingTest(unittest.TestCase):
    def test_no_update_string_names_the_upstream_app(self):
        for rel in ("jellyfin_mpv_shim/update_check.py", "jellyfin_mpv_shim/menu.py",
                    "jellyfin_mpv_shim/mpvtk_browser/settings/general.py"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
                text = fh.read()
            with self.subTest(rel=rel):
                # Every _("...") literal, adjacent pieces joined.
                calls = re.findall(r'_\(\s*((?:"(?:[^"\\]|\\.)*"\s*)+)\)', text)
                literals = ["".join(re.findall(r'"((?:[^"\\]|\\.)*)"', c)) for c in calls]
                self.assertTrue(literals)
                self.assertEqual([s for s in literals if "MPV Shim" in s], [])

    def test_the_template_has_the_new_strings_with_context_and_not_the_old(self):
        with open(os.path.join(ROOT, "jellyfin_mpv_shim", "messages", "base.pot"), encoding="utf-8") as fh:
            pot = fh.read()
        self.assertFalse("MPV Shim v{0}" in pot, "the old update strings are still in base.pot")
        for msgid in ('"JellyHome Player {0} Release Info/Download"',
                      '"JellyHome Player {0} Update Available\\n"',
                      '"No stable release of JellyHome Player has been published yet."'):
            with self.subTest(msgid=msgid):
                at = pot.index(msgid)
                entry = pot[pot.rindex("\n\n", 0, at):at]
                self.assertIn("\n#. ", entry, "no translator comment")


class UpstreamImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jh-import-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = os.path.join(self.tmp, "upstream")
        self.dst = os.path.join(self.tmp, "jellyhome")
        os.makedirs(self.src)

    def write(self, d, data):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "conf.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def read(self):
        with open(os.path.join(self.dst, "conf.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_upstreams_skipped_version_is_not_imported(self):
        self.write(self.src, {"update_skip_version": "3.4.0", "check_updates": True,
                              "notify_updates": "enabled", "ui_scale": 1.25})
        report = upstream_import.run(self.src, self.dst)
        got = self.read()
        self.assertNotIn("update_skip_version", got)
        self.assertIs(got["check_updates"], False)  # never silently enabled
        self.assertEqual(got["ui_scale"], 1.25)
        self.assertIn("skipped update dropped", " ".join(report))
        # Loaded, the setting is simply unset.
        s = conf.Settings()
        with mock.patch.object(conf.Settings, "save", lambda self: None):
            s.load(os.path.join(self.dst, "conf.json"))
        self.assertIsNone(s.update_skip_version)
        self.assertIs(s.check_updates, False)

    def test_a_jellyhome_users_own_preferences_are_left_alone(self):
        mine = {"update_skip_version": "3.5.0", "check_updates": True, "notify_updates": "disabled",
                "config_version": conf.CONFIG_VERSION}
        self.write(self.dst, mine)
        self.write(self.src, {"update_skip_version": "3.4.0", "check_updates": False})
        upstream_import.run(self.src, self.dst)
        self.assertEqual(self.read(), mine)

    def test_a_saved_jellyhome_config_keeps_its_update_settings_across_a_load(self):
        mine = {"update_skip_version": "3.5.0", "check_updates": True, "notify_updates": "disabled",
                "config_version": conf.CONFIG_VERSION}
        self.write(self.dst, mine)
        s = conf.Settings()
        with mock.patch.object(conf.Settings, "save", lambda self: None):
            s.load(os.path.join(self.dst, "conf.json"))
        self.assertEqual((s.update_skip_version, s.check_updates, s.notify_updates), ("3.5.0", True, "disabled"))


if __name__ == "__main__":
    unittest.main()
