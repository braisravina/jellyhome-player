"""Every platform's version comes from constants.CLIENT_VERSION through tools/version_forms.py.

The helper is the one mapping from the version as written to what Debian, Windows and macOS each need. These tests
pin the mapping, check that all its numeric forms order releases exactly as the app's own update check does (and as
dpkg does, where it is installed), and check that no build script or packaging file keeps a copy of its own.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from jellyfin_mpv_shim import constants
from jellyfin_mpv_shim.version import parse

sys.argv = [sys.argv[0]]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "version_forms.py")
ISS = os.path.join(ROOT, "JellyHome Player.iss")

_spec = importlib.util.spec_from_file_location("version_forms", TOOL)
assert _spec is not None and _spec.loader is not None, TOOL
vf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vf)


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


#: In release order. Every form's ordering must agree with this one.
ORDERED = [
    "0.9.0", "1.0.0pre1", "1.0.0rc2", "1.0.0rc9", "1.0.0rc10", "1.0.0", "1.0.1rc1", "1.0.1", "1.1.0", "2.0.0rc1",
    "2.0.0", "3.0.0pre14", "3.0.0", "3.3.0", "10.0.0", "999.999.998rc998", "999.999.999",
]


class MappingTest(unittest.TestCase):
    CASES = {
        # version: (deb, windows, mac-short, mac-bundle)
        "3.3.0": ("3.3.0", "3.3.0.999", "3.3.0", "3003000999"),
        "3.3.0rc1": ("3.3.0~rc1", "3.3.0.1", "3.3.0", "3003000001"),
        "3.0.0pre14": ("3.0.0~pre14", "3.0.0.14", "3.0.0", "3000000014"),
        "1.0.0": ("1.0.0", "1.0.0.999", "1.0.0", "1000000999"),
        "1.0.0rc10": ("1.0.0~rc10", "1.0.0.10", "1.0.0", "1000000010"),
        "0.9.12": ("0.9.12", "0.9.12.999", "0.9.12", "9012999"),
    }

    def test_each_form(self):
        for version, (deb, win, short, bundle) in self.CASES.items():
            with self.subTest(version=version):
                self.assertEqual(vf.form(version, "app"), version)
                self.assertEqual(vf.form(version, "deb"), deb)
                self.assertEqual(vf.form(version, "windows"), win)
                self.assertEqual(vf.form(version, "mac-short"), short)
                self.assertEqual(vf.form(version, "mac-bundle"), bundle)

    def test_platform_limits(self):
        for version in ORDERED:
            with self.subTest(version=version):
                # Windows VERSIONINFO: four 16-bit numbers.
                win = vf.form(version, "windows").split(".")
                self.assertEqual(len(win), 4)
                self.assertTrue(all(0 <= int(n) <= 65535 for n in win))
                # Apple: the short version is exactly three integers; the bundle version one, digits only.
                self.assertRegex(vf.form(version, "mac-short"), r"^\d+\.\d+\.\d+$")
                self.assertRegex(vf.form(version, "mac-bundle"), r"^[1-9]\d*$|^0$")
                # Debian: an upstream version that starts with a digit and holds only the allowed characters.
                self.assertRegex(vf.form(version, "deb"), r"^\d[A-Za-z0-9.+~]*$")

    def test_boundaries(self):
        """The largest accepted values still map to distinct, in-range numbers; one more is refused."""
        self.assertEqual(vf.form("3.3.0rc998", "windows"), "3.3.0.998")
        self.assertEqual(vf.form("3.3.0", "windows"), "3.3.0.999")
        self.assertEqual(vf.form("999.999.999", "windows"), "999.999.999.999")
        self.assertEqual(vf.form("999.999.999", "mac-bundle"), "999999999999")
        self.assertEqual(vf.form("0.0.0rc1", "mac-bundle"), "1")
        for bad in ("3.3.0rc999", "3.3.0pre999", "1000.0.0", "0.1000.0", "0.0.1000"):
            with self.subTest(bad=bad):
                with self.assertRaises(vf.VersionError):
                    vf.form(bad, "check")

    def test_refused_versions(self):
        for bad in ("3.3", "3.3.0.1", "v3.3.0", "3.3.0-rc.1", "3.3.0-rc1", "3.3.0a1", "3.3.0b1", "3.3.0.dev1",
                    "3.3.0.post1", "3.3.0+local", "3.3.0rc0", "3.3.0rc", "3.3.0rc999", "03.3.0", "3.03.0",
                    "1000.0.0", "3.1000.0", "3.3.1000", "", " 3.3.0", "3.3.0 ", "3.3.0\n", "3.3.0rc1\n",
                    "3.3.0RC1", "3.3.0rc01", "3.1\uff13.0", "3.3.\u0660", "3.3.0rc1\u0661",
                    "3.3.0rc99999999999999999999"):
            with self.subTest(bad=bad):
                with self.assertRaises(vf.VersionError):
                    vf.form(bad, "check")


class OrderingTest(unittest.TestCase):
    """A pre-release sorts below its own release, and every form agrees with the update check's ordering."""

    def test_the_list_is_in_update_check_order(self):
        keys = [parse(v) for v in ORDERED]
        self.assertNotIn(None, keys)
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(set(keys)), len(keys))

    def test_windows_numbers_order_like_the_update_check(self):
        nums = [tuple(int(n) for n in vf.form(v, "windows").split(".")) for v in ORDERED]
        self.assertEqual(nums, sorted(nums))
        self.assertEqual(len(set(nums)), len(nums))

    def test_mac_bundle_versions_order_like_the_update_check(self):
        nums = [int(vf.form(v, "mac-bundle")) for v in ORDERED]
        self.assertEqual(nums, sorted(nums))
        self.assertEqual(len(set(nums)), len(nums))

    @unittest.skipUnless(shutil.which("dpkg"), "dpkg is not installed (Debian tooling)")
    def test_debian_versions_order_like_the_update_check(self):
        debs = [vf.form(v, "deb") + "-1" for v in ORDERED]
        for lower, higher in zip(debs, debs[1:]):
            with self.subTest(lower=lower, higher=higher):
                r = subprocess.run(["dpkg", "--compare-versions", lower, "lt", higher], timeout=30)
                self.assertEqual(r.returncode, 0)
        # A developer build of a release still sorts below the release, and above its pre-releases.
        for args in (("1.0.0-1~dirty", "lt", "1.0.0-1"), ("1.0.0~rc2-1", "lt", "1.0.0-1~dirty")):
            with self.subTest(args=args):
                self.assertEqual(subprocess.run(["dpkg", "--compare-versions", *args], timeout=30).returncode, 0)

    @unittest.skipUnless(shutil.which("dpkg"), "dpkg is not installed (Debian tooling)")
    def test_the_old_rule_put_rc_above_the_release(self):
        """Why the tilde matters: "pre" -> "~pre" alone left 3.3.0rc1-1 sorting above 3.3.0-1."""
        r = subprocess.run(["dpkg", "--compare-versions", "3.3.0rc1-1", "gt", "3.3.0-1"], timeout=30)
        self.assertEqual(r.returncode, 0)


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jh-version-forms-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def constants_file(self, text):
        path = os.path.join(self.tmp, "constants.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-I", TOOL, *args], capture_output=True, text=True, timeout=60)

    def test_reads_the_repository_constants_by_default(self):
        r = self.run_tool("app")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, constants.CLIENT_VERSION + "\n")

    def test_each_form_prints_one_line(self):
        path = self.constants_file('X = 1\nCLIENT_VERSION = "3.4.0rc2"\nUSER_AGENT = "a/" + CLIENT_VERSION\n')
        for name, value in (("app", "3.4.0rc2"), ("deb", "3.4.0~rc2"), ("windows", "3.4.0.2"),
                            ("mac-short", "3.4.0"), ("mac-bundle", "3004000002")):
            with self.subTest(form=name):
                r = self.run_tool("--constants", path, name)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, value + "\n", ""))

    def test_check_is_silent_and_refuses_with_a_reason(self):
        r = self.run_tool("--constants", self.constants_file('CLIENT_VERSION = "3.4.0"\n'), "check")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        for text in ('CLIENT_VERSION = "1.0.0-rc.1"\n', "", 'CLIENT_VERSION = "1.0.0"\nCLIENT_VERSION = "1.0.1"\n',
                     "CLIENT_VERSION = '1.0.0'\n"):
            with self.subTest(text=text):
                r = self.run_tool("--constants", self.constants_file(text), "check")
                self.assertEqual(r.returncode, 1)
                self.assertEqual(r.stdout, "")
                self.assertIn("version_forms.py: error:", r.stderr)

    def test_a_missing_constants_file_fails(self):
        r = self.run_tool("--constants", os.path.join(self.tmp, "absent.py"), "app")
        self.assertEqual(r.returncode, 1)
        self.assertIn("version_forms.py: error:", r.stderr)

    def test_write_iss(self):
        out = os.path.join(self.tmp, "build", "version.iss")
        path = self.constants_file('CLIENT_VERSION = "3.4.0rc2"\n')
        r = self.run_tool("--constants", path, "--write-iss", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(out, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('#define MyAppVersion "3.4.0rc2"\n', text)
        self.assertIn('#define MyAppNumericVersion "3.4.0.2"\n', text)

    def test_write_iss_refused_writes_nothing(self):
        out = os.path.join(self.tmp, "version.iss")
        r = self.run_tool("--constants", self.constants_file('CLIENT_VERSION = "3.4"\n'), "--write-iss", out)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(out))

    def test_needs_exactly_one_of_form_and_write_iss(self):
        self.assertNotEqual(self.run_tool().returncode, 0)
        self.assertNotEqual(self.run_tool("app", "--write-iss", os.path.join(self.tmp, "x.iss")).returncode, 0)
        self.assertNotEqual(self.run_tool("rpm").returncode, 0)


class SingleSourceTest(unittest.TestCase):
    """No build input carries a version of its own; each asks the helper."""

    def test_the_repository_version_is_packageable(self):
        vf.form(constants.CLIENT_VERSION, "check")
        self.assertEqual(vf.read_client_version(), constants.CLIENT_VERSION)

    def test_pyproject_reads_the_constant(self):
        text = read("pyproject.toml")
        self.assertIn('dynamic = ["version"]', text)
        self.assertIn('version = { attr = "jellyfin_mpv_shim.constants.CLIENT_VERSION" }', text)
        self.assertNotRegex(text, r'(?m)^version\s*=\s*"')

    def test_no_build_file_spells_out_the_version(self):
        """Comments may use example versions; no directive or command may hold one."""
        literal = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?:(?:rc|pre)\d+)?(?![\d.])")
        comment = re.compile(r"^\s*(#(?!define|include|ifdef|endif)|;|rem\b|::)", re.I)
        for rel in ("JellyHome Player.iss", "build-win.bat", "build-win-arm64.bat", "macos/build.sh",
                    "linux/build-deb.sh", "artifacts.sh"):
            with self.subTest(rel=rel):
                # Pins of other things (build-deb.sh's shader pack tag) are not the app's version.
                code = [line.split(" # ")[0] for line in read(rel).splitlines()
                        if not comment.match(line) and not line.startswith("PINNED_")]
                found = [m.group(0) for line in code for m in literal.finditer(line)]
                self.assertEqual(found, [], rel)

    def test_no_build_script_parses_constants_itself(self):
        """gen_pkg.sh still reads it for the appdata comparison; nothing that writes package metadata does."""
        for rel in ("macos/build.sh", "linux/build-deb.sh"):
            with self.subTest(rel=rel):
                self.assertNotIn("^CLIENT_VERSION", read(rel))
        self.assertNotIn("/pre/~pre", read("artifacts.sh"))
        self.assertNotIn("s/pre/~pre/", read("linux/build-deb.sh"))

    def test_debian_build_and_artifact_check_agree(self):
        self.assertIn('debver="$(python3 -I tools/version_forms.py deb)" || exit 1', read("linux", "build-deb.sh"))
        self.assertIn('debver="${debver}-1"', read("linux", "build-deb.sh"))
        artifacts = read("artifacts.sh")
        self.assertIn("debver=$(python3 -I tools/version_forms.py deb) || exit 1", artifacts)
        self.assertIn('deb="publish/Linux/jellyhome-player_${debver}-1_${2}.deb"', artifacts)

    def test_gen_pkg_refuses_an_unpackageable_version(self):
        text = read("gen_pkg.sh")
        self.assertIn('"$PYTHON" -I tools/version_forms.py check || exit 1', text)
        self.assertNotIn("MyAppVersion", text)
        # rc pre-releases are exempt from the appdata match, as pre ones always were.
        self.assertIn('if [[ "$constants_version" == *pre* || "$constants_version" == *rc* ]]', text)


class InnoSetupTest(unittest.TestCase):
    """The installer's versions, as ISCC would see them. ISCC itself only runs on Windows, in CI."""

    def iss_with(self, version):
        """The [Setup] directives with the generated include expanded the way ISPP would."""
        defines = dict(re.findall(r'(?m)^#define (\w+) "([^"]*)"', vf.iss_defines(version)))
        text = read("JellyHome Player.iss")
        out = {}
        in_setup = False
        for line in text.splitlines():
            if re.match(r"^\[\w+\]$", line):
                in_setup = line == "[Setup]"
            elif in_setup and "=" in line and not line.startswith((";", "#")):
                key, value = line.split("=", 1)
                out[key] = re.sub(r"\{#(\w+)\}", lambda m: defines.get(m.group(1), m.group(0)), value)
        return out

    def test_the_script_includes_the_generated_versions_first(self):
        text = read("JellyHome Player.iss")
        include = text.index('#include ".\\build\\version.iss"')
        self.assertLess(include, text.index("[Setup]"))

    def test_text_and_numeric_versions(self):
        for version, numeric in (("3.3.0", "3.3.0.999"), ("1.0.0rc1", "1.0.0.1")):
            with self.subTest(version=version):
                setup = self.iss_with(version)
                self.assertEqual(setup["AppVersion"], version)
                self.assertEqual(setup["VersionInfoVersion"], numeric)
                self.assertEqual(setup["VersionInfoProductVersion"], numeric)
                self.assertEqual(setup["VersionInfoTextVersion"], version)
                self.assertEqual(setup["VersionInfoProductTextVersion"], version)
                self.assertNotIn("{#", "".join(setup.values()).replace("{#MyApp", ""))

    def test_every_script_that_runs_iscc_writes_the_include_first(self):
        write = r"python -I tools\version_forms.py --write-iss build\version.iss"
        for rel in ("build-win.bat", "build-win-arm64.bat"):
            with self.subTest(rel=rel):
                text = read(rel)
                lines = text.splitlines()
                iscc = next(i for i, line in enumerate(lines) if "ISCC" in line and "JellyHome Player.iss" in line)
                gen = lines.index(write)
                self.assertLess(gen, iscc)
                # After the clean-up (which deletes build\) and the PyInstaller run, and its failure stops the build.
                self.assertGreater(gen, next(i for i, line in enumerate(lines) if line.startswith("pyinstaller ")))
                self.assertEqual(lines[gen + 1], "if %errorlevel% neq 0 exit /b %errorlevel%")
        self.assertNotIn("ISCC", read("build-win-dbg.bat"))

    def test_the_include_is_not_tracked_by_git(self):
        self.assertRegex(read(".gitignore"), r"(?m)^/?build/?$")


if __name__ == "__main__":
    unittest.main()
