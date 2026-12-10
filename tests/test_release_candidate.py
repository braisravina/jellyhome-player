"""JellyHome's own version line, as it stands at the first release candidate.

The numbering restarted at 1.0.0, independent of upstream Jellyfin MPV Shim's 3.x line. These pin what every
platform derives from the release candidate, check that the AppStream data lists only JellyHome's own releases (and
no entry for a pre-release), that CI's artifact names follow, and that moving off 3.3.0 changes nothing a user has
saved. The per-platform mapping itself is tests/test_version_forms.py; this is the current value going through it.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.argv = ["test"]

from jellyfin_mpv_shim import constants  # noqa: E402
from jellyfin_mpv_shim.conf import CONFIG_VERSION, Settings  # noqa: E402
from jellyfin_mpv_shim.version import parse  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "version_forms.py")
APPDATA = os.path.join(ROOT, "jellyfin_mpv_shim", "integration", constants.DESKTOP_ID + ".appdata.xml")

_spec = importlib.util.spec_from_file_location("version_forms", TOOL)
assert _spec is not None and _spec.loader is not None, TOOL
vf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vf)


def releases():
    return [r.get("version") for r in ET.parse(APPDATA).getroot().iter("release")]


class DerivedValuesTest(unittest.TestCase):
    def test_every_platform_form_of_the_release_candidate(self):
        v = constants.CLIENT_VERSION
        self.assertEqual(v, "1.0.0rc1")
        self.assertEqual(vf.form(v, "deb"), "1.0.0~rc1")
        self.assertEqual(vf.form(v, "windows"), "1.0.0.1")
        self.assertEqual(vf.form(v, "mac-short"), "1.0.0")
        self.assertEqual(vf.form(v, "mac-bundle"), "1000000001")
        self.assertIn('#define MyAppVersion "1.0.0rc1"\n', vf.iss_defines(v))
        self.assertIn('#define MyAppNumericVersion "1.0.0.1"\n', vf.iss_defines(v))
        self.assertEqual(constants.USER_AGENT, "JellyHome-Player/1.0.0rc1")

    def test_it_sorts_below_its_own_release_and_below_upstreams_line(self):
        """Below 1.0.0, so the final release upgrades it. Below 3.3.0 too: that is why the move from a 3.3.0 test
        install is a one-time downgrade (docs/installation.md), and why there is no epoch."""
        self.assertLess(parse(constants.CLIENT_VERSION), parse("1.0.0"))
        self.assertLess(parse(constants.CLIENT_VERSION), parse("3.3.0"))

    @unittest.skipUnless(shutil.which("dpkg"), "dpkg is not installed (Debian tooling)")
    def test_debian_ordering_and_no_epoch(self):
        deb = vf.form(constants.CLIENT_VERSION, "deb") + "-1"
        self.assertNotIn(":", deb)
        for args in ((deb, "lt", "1.0.0-1"), (deb, "lt", "3.3.0-1"), (deb + "~dirty", "lt", deb),
                     ("1.0.0~rc1-1", "lt", "1.0.0~rc2-1")):
            with self.subTest(args=args):
                self.assertEqual(subprocess.run(["dpkg", "--compare-versions", *args], timeout=30).returncode, 0)

    def test_the_python_package_metadata_is_the_constant(self):
        """setuptools resolves the version from constants.CLIENT_VERSION; where it is installed, ask it."""
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as fh:
            self.assertIn('version = { attr = "jellyfin_mpv_shim.constants.CLIENT_VERSION" }', fh.read())
        if importlib.util.find_spec("setuptools") is None:
            return
        from setuptools.config.pyprojecttoml import read_configuration

        cwd = os.getcwd()
        os.chdir(ROOT)
        try:
            project = read_configuration("pyproject.toml", expand=True)["project"]
        finally:
            os.chdir(cwd)
        self.assertEqual(project["name"], "jellyhome-player")
        self.assertEqual(project["version"], constants.CLIENT_VERSION)


class AppStreamTest(unittest.TestCase):
    def test_no_upstream_release_is_listed_as_ours(self):
        versions = releases()
        for v in versions:
            with self.subTest(v=v):
                # Every entry is a version this project packages, and none is ahead of the source.
                vf.form(v, "check")
                self.assertLessEqual(parse(v), parse(constants.CLIENT_VERSION))
        with open(APPDATA, encoding="utf-8") as fh:
            text = fh.read()
        for upstream in ("3.3.0", "2.10.0", "1.5.7", "eMudhra", "#828"):
            self.assertNotIn(upstream, text)

    def test_a_pre_release_gets_no_entry_and_a_release_leads_the_list(self):
        versions = releases()
        if parse(constants.CLIENT_VERSION)[2] != (3, 0):  # a pre-release
            self.assertNotIn(constants.CLIENT_VERSION, versions)
        else:
            self.assertEqual(versions[:1], [constants.CLIENT_VERSION])

    def test_the_comment_is_well_formed_xml(self):
        # "--" inside an XML comment is a markup error; appstreamcli rejects the whole file for it.
        with open(APPDATA, encoding="utf-8") as fh:
            text = fh.read()
        for body in re.findall(r"<!--(.*?)-->", text, re.S):
            self.assertNotIn("--", body)


class ArtifactNamesTest(unittest.TestCase):
    """artifacts.sh run against the real constants.py, in a scratch directory."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jh-rc-artifacts-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for rel in ("artifacts.sh", "tools/version_forms.py", "jellyfin_mpv_shim/constants.py"):
            os.makedirs(os.path.dirname(os.path.join(self.tmp, rel)), exist_ok=True)
            shutil.copy(os.path.join(ROOT, rel), os.path.join(self.tmp, rel))

    def touch(self, rel):
        os.makedirs(os.path.dirname(os.path.join(self.tmp, rel)), exist_ok=True)
        with open(os.path.join(self.tmp, rel), "w", encoding="utf-8"):
            pass

    def run_script(self, *args):
        return subprocess.run(["bash", "artifacts.sh", *args], cwd=self.tmp, capture_output=True, text=True,
                              timeout=60)

    def test_installer_dmg_and_deb_names(self):
        self.touch("dist/jellyhome-player_version_installer.exe")
        self.assertEqual(self.run_script("standard").returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(
            self.tmp, "publish/Installer/jellyhome-player_1.0.0rc1_installer.exe")))
        self.touch("dist/jellyhome-player_version.dmg")
        self.assertEqual(self.run_script("macos", "arm64").returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "publish/macOS/jellyhome-player_1.0.0rc1_macOS_arm64.dmg")))
        for f in ("jellyhome-player_1.0.0~rc1-1_amd64.deb", "jellyhome-player_1.0.0~rc1-1_amd64.deb.sha256"):
            self.touch("publish/Linux/" + f)
        self.assertEqual(self.run_script("deb", "amd64").returncode, 0)


class ExistingInstallTest(unittest.TestCase):
    """Moving from 3.3.0 changes no saved setting: the config schema has its own number, not the app's."""

    def test_a_config_written_by_3_3_0_loads_unchanged(self):
        tmp = tempfile.mkdtemp(prefix="jh-rc-config-")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "conf.json")
        saved = {"config_version": CONFIG_VERSION, "client_uuid": "6f1c2e58-0000-4000-8000-00000000abcd",
                 "player_name": "Living room", "check_updates": True, "notify_updates": "disabled",
                 "update_skip_version": "3.4.0"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(saved, fh)
        s = Settings()
        s.load(path)
        for key, value in saved.items():
            with self.subTest(key=key):
                self.assertEqual(getattr(s, key), value)

    def test_the_update_check_is_still_off_by_default_and_the_forks_own(self):
        self.assertIs(Settings().check_updates, False)
        self.assertTrue(constants.RELEASE_REPO.startswith("braisravina/"))


if __name__ == "__main__":
    unittest.main()
