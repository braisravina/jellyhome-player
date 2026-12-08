"""No build compiles a translation catalog the format check did not pass.

`tools/po_lint.py --filter` is what keeps a translation that raises when the
app formats it out of every package: it marks the entry fuzzy in a throwaway
copy, both compilers skip fuzzy, and gettext falls back to the English for
that one string (docs/i18n.md section 8). That is only a guarantee if the
copy is what gets compiled. Each build script used to compile the
*unchecked* catalog whenever the check itself failed -- gen_pkg.sh with a
warning, linux/build-deb.sh silently, and macos/build.sh never ran it at
all -- and `--filter` copied a catalog it could not parse straight through
with exit 0.

So, for each of the three scripts' real translation section, run in a
scratch tree:

- a catalog with a crashing entry still compiles, with that one entry left
  out (the English fallback) and the rest of the locale intact;
- a check that exits non-zero, raises, dies on a signal, or exits 0 with no,
  empty or truncated output stops the build, and nothing is compiled;
- no temporary file is left behind either way.

And for `--filter` itself: what it cannot read or cannot write is a failure,
never a copy-through, and its output appears whole or not at all.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import gettext
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import msgfmt, po_lint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASH = shutil.which("bash")

HEADER = '''msgid ""
msgstr ""
"MIME-Version: 1.0\\n"
"Content-Type: text/plain; charset=UTF-8\\n"
"Content-Transfer-Encoding: 8bit\\n"
'''

GOOD = "Plain words"
BAD = "Page %(page)d of %(total)d"

CLEAN = HEADER + '''
#: a.py
msgid "Plain words"
msgstr "Paraules planes"

#: a.py
#, python-format
msgid "Page %(page)d of %(total)d"
msgstr "Pàgina %(page)d de %(total)d"
'''

# The shape of the ar entry on 2026-12-07: a conversion letter replaced.
CRASHING = HEADER + '''
#: a.py
msgid "Plain words"
msgstr "Paraules planes"

#: a.py
#, python-format
msgid "Page %(page)d of %(total)d"
msgstr "صفحة %(page)ات of %(total)d"
'''

#: A string the parser rejects: an unterminated quote.
UNREADABLE = HEADER + '''
msgid "Plain words
msgstr "Paraules planes"
'''

# Stand-ins for tools/po_lint.py, each one a way the check can go wrong.
# Each is called as `po_lint.py --filter IN -o OUT`.
_ARGS = ("import sys\n"
         "a = sys.argv[1:]\n"
         "src, out = a[a.index('--filter') + 1], a[a.index('-o') + 1]\n")
STUBS = {
    "exits non-zero": _ARGS + "sys.exit(3)\n",
    "raises": _ARGS + "raise RuntimeError('validator bug')\n",
    "is killed": _ARGS + ("import os, signal\n"
                          "os.kill(os.getpid(), signal.SIGKILL)\n"),
    "writes nothing": _ARGS + "sys.exit(0)\n",
    "writes an empty file": _ARGS + "open(out, 'w').close()\n",
    "writes a truncated copy": _ARGS + (
        "text = open(src, encoding='utf-8').read()\n"
        "open(out, 'w', encoding='utf-8').write("
        "text[:text.index('#: a.py')])\n"),
}


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _between(text, start, end):
    return text[text.index(start):text.index(end)]


def _mo_says(path, msgid):
    with open(path, "rb") as fh:
        return gettext.GNUTranslations(fh).gettext(msgid)


# -- the filter itself --------------------------------------------------------

class FilterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jh-po-filter-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out_dir = os.path.join(self.tmp, "out")
        os.makedirs(self.out_dir)
        self.out = os.path.join(self.out_dir, "checked.po")

    def catalog(self, text, name="in.po"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def run_filter(self, src):
        """``main()`` in-process: its return value, and what it printed."""
        err = io.StringIO()
        with mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", err):
            rc = po_lint.main(["--filter", src, "-o", self.out])
        return rc, err.getvalue()

    def leftovers(self):
        return sorted(set(os.listdir(self.out_dir)) - {"checked.po"})

    def test_a_clean_catalog_is_passed_through_unflagged(self):
        rc, _ = self.run_filter(self.catalog(CLEAN))
        self.assertEqual(rc, 0)
        with open(self.out, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), CLEAN)
        self.assertEqual(self.leftovers(), [])

    def test_a_crashing_entry_is_flagged_and_falls_back_to_english(self):
        rc, _ = self.run_filter(self.catalog(CRASHING))
        self.assertEqual(rc, 0, "a bad translation is not a failed check")
        with open(self.out, encoding="utf-8") as fh:
            data = msgfmt.compile_po(fh.read())
        mo = os.path.join(self.tmp, "x.mo")
        with open(mo, "wb") as fh:
            fh.write(data)
        self.assertEqual(_mo_says(mo, BAD), BAD)
        self.assertEqual(_mo_says(mo, BAD) % {"page": 1, "total": 2},
                         "Page 1 of 2")
        self.assertEqual(_mo_says(mo, GOOD), "Paraules planes")

    def test_an_unreadable_catalog_fails_and_is_not_copied_through(self):
        rc, err = self.run_filter(self.catalog(UNREADABLE))
        self.assertNotEqual(rc, 0)
        self.assertIn("could not read", err)
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.leftovers(), [])

    def test_a_missing_catalog_fails(self):
        rc, _ = self.run_filter(os.path.join(self.tmp, "absent.po"))
        self.assertNotEqual(rc, 0)
        self.assertFalse(os.path.exists(self.out))

    def test_a_failed_check_leaves_an_existing_output_untouched(self):
        # The build scripts hand it a file mktemp has already created.
        open(self.out, "w", encoding="utf-8").close()
        rc, _ = self.run_filter(self.catalog(UNREADABLE))
        self.assertNotEqual(rc, 0)
        self.assertEqual(os.path.getsize(self.out), 0)

    def test_an_unwritable_destination_fails_and_leaves_no_temp_file(self):
        os.chmod(self.out_dir, 0o500)
        self.addCleanup(os.chmod, self.out_dir, 0o700)
        if os.access(self.out_dir, os.W_OK):
            self.skipTest("running with permission to write anywhere")
        rc, err = self.run_filter(self.catalog(CLEAN))
        self.assertNotEqual(rc, 0)
        self.assertIn("could not write", err)
        self.assertEqual(os.listdir(self.out_dir), [])

    def test_output_that_does_not_match_its_input_is_not_kept(self):
        """The filter re-reads what it wrote: a copy that lost an entry,
        or still holds a crashing one, is refused rather than compiled."""
        src = self.catalog(CRASHING)
        for name, broken in [
                ("lost an entry", lambda lines, bad: lines[:-4]),
                ("flagged nothing", lambda lines, bad: list(lines))]:
            with self.subTest(name):
                with mock.patch.object(po_lint, "rewrite", broken):
                    rc, err = self.run_filter(src)
                self.assertNotEqual(rc, 0)
                self.assertIn("could not write", err)
                self.assertFalse(os.path.exists(self.out))
                self.assertEqual(self.leftovers(), [])

    def test_check_mode_is_unchanged(self):
        self.assertEqual(po_lint.main([self.catalog(CLEAN)]), 0)
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(po_lint.main([self.catalog(CRASHING)]), 1)


# -- the three build scripts --------------------------------------------------

class _ScriptSection:
    """One build script's translation step, run for real in a scratch tree.

    Subclasses say how to cut the step out of the script and how to run it.
    The tree has two locales, `aa` (clean) and `bb` (one crashing entry),
    the real tools/msgfmt.py and either the real tools/po_lint.py or one of
    the STUBS. TMPDIR is private, so a leftover temporary file is visible.
    """

    SCRIPT = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jh-po-build-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        self.tmpdir = os.path.join(self.tmp, "t")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.tmpdir, self.bin, os.path.join(self.repo, "tools")):
            os.makedirs(d)
        shutil.copy(os.path.join(ROOT, "tools", "msgfmt.py"),
                    os.path.join(self.repo, "tools", "msgfmt.py"))
        self.use_real_check()
        for loc, text in (("aa", CLEAN), ("bb", CRASHING)):
            d = os.path.join(self.repo, "jellyfin_mpv_shim", "messages", loc,
                             "LC_MESSAGES")
            os.makedirs(d)
            with open(os.path.join(d, "base.po"), "w",
                      encoding="utf-8") as fh:
                fh.write(text)
        self.link_python()
        with open(os.path.join(self.repo, "section.sh"), "w",
                  encoding="utf-8") as fh:
            fh.write(self.section(_read(*self.SCRIPT)) + "echo SECTION-DONE\n")

    def link_python(self):
        py = os.path.join(self.bin, "python3")
        with open(py, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec %s \"$@\"\n" % sys.executable)
        os.chmod(py, 0o755)

    def use_real_check(self):
        shutil.copy(os.path.join(ROOT, "tools", "po_lint.py"),
                    os.path.join(self.repo, "tools", "po_lint.py"))

    def use_stub_check(self, body):
        with open(os.path.join(self.repo, "tools", "po_lint.py"), "w",
                  encoding="utf-8") as fh:
            fh.write(body)

    def run_section(self, path=None):
        env = {"PATH": path or (self.bin + os.pathsep + "/usr/bin:/bin"),
               "HOME": self.tmp, "LC_ALL": "C.UTF-8", "TMPDIR": self.tmpdir}
        return subprocess.run([BASH, os.path.join(self.repo, "section.sh")],
                              cwd=self.repo, env=env, capture_output=True,
                              text=True, timeout=120)

    def mo(self, loc):
        return os.path.join(self.repo, "jellyfin_mpv_shim", "messages", loc,
                            "LC_MESSAGES", "base.mo")

    def compiled(self):
        return [loc for loc in ("aa", "bb") if os.path.exists(self.mo(loc))]

    def test_crashing_entries_fall_back_to_english_and_the_rest_ships(self):
        r = self.run_section()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SECTION-DONE", r.stdout)
        self.assertEqual(self.compiled(), ["aa", "bb"])
        self.assertEqual(_mo_says(self.mo("aa"), BAD),
                         "Pàgina %(page)d de %(total)d")
        self.assertEqual(_mo_says(self.mo("bb"), BAD), BAD)
        self.assertEqual(_mo_says(self.mo("bb"), GOOD), "Paraules planes")
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_a_failed_check_stops_the_build_and_compiles_nothing(self):
        for name, body in STUBS.items():
            with self.subTest(name):
                for loc in ("aa", "bb"):
                    if os.path.exists(self.mo(loc)):
                        os.unlink(self.mo(loc))
                self.use_stub_check(body)
                r = self.run_section()
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("SECTION-DONE", r.stdout)
                self.assertIn("could not check", r.stderr.lower())
                self.assertEqual(self.compiled(), [],
                                 "compiled a catalog the check did not pass")
                self.assertEqual(os.listdir(self.tmpdir), [])

    def test_an_unreadable_catalog_stops_the_build(self):
        with open(os.path.join(self.repo, "jellyfin_mpv_shim", "messages",
                               "bb", "LC_MESSAGES", "base.po"), "w",
                  encoding="utf-8") as fh:
            fh.write(UNREADABLE)
        r = self.run_section()
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("SECTION-DONE", r.stdout)
        self.assertNotIn("bb", self.compiled())
        self.assertEqual(os.listdir(self.tmpdir), [])


@unittest.skipUnless(BASH, "needs bash")
class GenPkgTest(_ScriptSection, unittest.TestCase):
    """gen_pkg.sh, the Windows, Flatpak and macOS-CI path. GNU msgfmt is
    a stub that records which file it was handed and compiles it with
    tools/msgfmt.py, so both of compile_po's compiler branches run."""

    SCRIPT = ("gen_pkg.sh",)

    def section(self, text):
        return ("cd \"$(dirname \"$0\")\" || exit 1\n"
                + _between(text, 'PYTHON=""\nfunction find_python {',
                           "function extract_zip {")
                + _between(text, "function compile_po {",
                           'if [[ "$1" == "--get-pyinstaller" ]]')
                + _between(text, "# Generate translations.",
                           "# The language picker's list"))

    def add_gnu_msgfmt(self):
        self.log = os.path.join(self.tmp, "msgfmt.log")
        stub = os.path.join(self.bin, "msgfmt")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "echo \"$1\" >> %s\n"
                     "exec %s %s \"$1\" -o \"$3\"\n"
                     % (self.log, sys.executable,
                        os.path.join(self.repo, "tools", "msgfmt.py")))
        os.chmod(stub, 0o755)

    def test_gnu_msgfmt_is_handed_the_checked_copy(self):
        self.add_gnu_msgfmt()
        r = self.run_section()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.log, encoding="utf-8") as fh:
            handed = fh.read().split()
        self.assertEqual(len(handed), 2)
        for path in handed:
            self.assertTrue(path.startswith(self.tmpdir), path)
        self.assertEqual(_mo_says(self.mo("bb"), BAD), BAD)
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_a_failed_check_stops_gnu_msgfmt_too(self):
        self.add_gnu_msgfmt()
        self.use_stub_check(STUBS["raises"])
        r = self.run_section()
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.log), "msgfmt ran anyway")
        self.assertEqual(self.compiled(), [])

    def test_no_python_means_no_unchecked_catalogs(self):
        """GNU msgfmt needs no Python, so without one the old code compiled
        every catalog unchecked."""
        self.add_gnu_msgfmt()
        os.unlink(os.path.join(self.bin, "python3"))
        tools = os.path.join(self.tmp, "nopy")
        os.makedirs(tools)
        for name in ("mktemp", "rm", "grep", "find", "dirname", "cat",
                     "head", "sed"):
            found = shutil.which(name)
            if found:
                os.symlink(found, os.path.join(tools, name))
        r = self.run_section(path=self.bin + os.pathsep + tools)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.log), "msgfmt ran anyway")
        self.assertEqual(self.compiled(), [])


@unittest.skipUnless(BASH, "needs bash")
class BuildDebTest(_ScriptSection, unittest.TestCase):
    """linux/build-deb.sh step 2/6, under the script's own shell options."""

    SCRIPT = ("linux", "build-deb.sh")

    def section(self, text):
        return ("set -euo pipefail\nsrc=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
                + _between(text, 'echo "== 2/6 compile translations',
                           'shader_tag="none"'))


@unittest.skipUnless(BASH, "needs bash")
class MacosBuildTest(_ScriptSection, unittest.TestCase):
    """macos/build.sh, which compiles again after gen_pkg.sh in CI, so what
    it writes is what the DMG ships."""

    SCRIPT = ("macos", "build.sh")

    def section(self, text):
        return ("set -e\ncd \"$(dirname \"$0\")\" || exit 1\n"
                + _between(text, "# gen_pkg.sh finds the .po files",
                           "# Pillow dlopens"))


if __name__ == "__main__":
    unittest.main()
