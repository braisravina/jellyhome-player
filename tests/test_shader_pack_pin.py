"""The default shader pack is the pinned release on every packaging target.

linux/build-deb.sh holds the pin (tag + tree SHA-256). tools/shader_pack.py
reads it for gen_pkg.sh, which prepares the Windows, macOS and Flatpak builds.
These tests use small synthetic packs in temporary directories: nothing is
downloaded, and the real download commands are replaced by stubs that fail
the test if they run.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import hashlib
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import struct
import zipfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "shader_pack.py")
BUILD_DEB = os.path.join(ROOT, "linux", "build-deb.sh")
GEN_PKG = os.path.join(ROOT, "gen_pkg.sh")
BASH = shutil.which("bash")


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _load_tool():
    spec = importlib.util.spec_from_file_location("shader_pack_tool", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sp = _load_tool()

#: A small pack shaped like the real one: top-level files, a subdirectory,
#: names that sort differently as paths and as strings.
FIXTURE = {
    "LICENSE.md": b"shader licences\n",
    "README.md": b"readme\n",
    "pack.json": b'{"profiles": []}\n',
    "pack-hq.json": b'{"profiles": ["hq"]}\n',
    "shaders/FSRCNNX_x2_8-0-4-1.glsl": b"//!HOOK LUMA\n",
    "shaders/a/nested.glsl": b"// nested\n",
    "shaders/z.glsl": b"// z\n",
}
TOP = "default-shader-pack-9.9.9"


def _write_tree(base, files):
    for rel, content in files.items():
        path = os.path.join(base, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(content)


def _zip(path, files, top=TOP, dirs=True, extra=()):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        if dirs:
            zf.writestr(top + "/", b"")
        for rel, content in files.items():
            zf.writestr("%s/%s" % (top, rel), content)
        for info, content in extra:
            zf.writestr(info, content)
    return path


def _stored_zip(files, top=TOP):
    """A zip of ``files`` with no compression, as bytes."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for rel, content in files.items():
            zf.writestr("%s/%s" % (top, rel), content)
    return bytearray(buf.getvalue())


def _bad_deflate_zip(top=TOP):
    """A zip whose one entry claims deflate but holds bytes no inflater
    accepts: 0xFF opens a block of the reserved type 3, so every zlib reports
    "invalid block type" on its first block. Built by storing the bytes and
    then switching the method field to 8 in both headers, which leaves the
    sizes and the CRC consistent: the only thing wrong is the stream."""
    data = _stored_zip({"README.md": b"\xff" * 64}, top)
    struct.pack_into("<H", data, data.index(b"PK\x03\x04") + 8, 8)
    struct.pack_into("<H", data, data.index(b"PK\x01\x02") + 10, 8)
    return bytes(data)


def _deb_tree_hash(base):
    """build-deb.sh's own hash, run from the script text."""
    script = _read("linux", "build-deb.sh")
    m = re.search(r"<<'PY'\n(.*?)\nPY\n", script, re.S)
    assert m, "build-deb.sh's tree-hash program moved"
    out = subprocess.run([sys.executable, "-I", "-", base], input=m.group(1),
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sp-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        src = os.path.join(self.tmp, "fixture-src")
        _write_tree(src, FIXTURE)
        self.want = sp.tree_sha256_of_dir(src)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)


# 1, 2 -- one pin, used everywhere -------------------------------------------

class OnePinTest(unittest.TestCase):
    def test_the_tool_reads_the_debian_pin(self):
        script = _read("linux", "build-deb.sh")
        tag = re.search(r'(?m)^PINNED_SHADER_PACK_TAG="([^"]+)"$', script).group(1)
        tree = re.search(r'(?m)^PINNED_SHADER_PACK_TREE_SHA256="([^"]+)"$',
                         script).group(1)
        self.assertEqual(sp.read_pin(), (tag, tree))

    def test_the_pin_is_v3_0_0_with_its_reviewed_tree(self):
        self.assertEqual(sp.read_pin(), (
            "v3.0.0",
            "e950d3833a25045a37af18bc2c445c03d79bd4a7eb1189be4835206603991224"))

    def test_the_url_is_the_pinned_tags_archive(self):
        self.assertEqual(
            sp.archive_url("v3.0.0"),
            "https://github.com/iwalton3/default-shader-pack/archive/v3.0.0.zip")

    def test_the_pin_exists_only_in_build_deb(self):
        tree = sp.read_pin()[1]
        hits = []
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (
                ".git", "dist", "publish", "build", "__pycache__", ".claude",
                "pyinstaller", "jellyfin_mpv_shim.egg-info", "tests")]
            for name in files:
                path = os.path.join(base, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        if tree in fh.read():
                            hits.append(os.path.relpath(path, ROOT))
                except (UnicodeDecodeError, OSError):
                    pass
        self.assertEqual(hits, [os.path.join("linux", "build-deb.sh")])

    def test_a_missing_or_doubled_pin_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "build-deb.sh")
            for text in ("", 'PINNED_SHADER_PACK_TAG="v1.0.0"\n',
                         'PINNED_SHADER_PACK_TAG="v1.0.0"\n' * 2
                         + 'PINNED_SHADER_PACK_TREE_SHA256="%s"\n' % ("0" * 64)):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(text)
                with self.subTest(text=text), \
                        self.assertRaises(sp.VerificationError):
                    sp.read_pin(p)


class NoUnpinnedDownloadTest(unittest.TestCase):
    PACKAGING = ("gen_pkg.sh", "linux/build-deb.sh", "macos/build.sh",
                 "build-win.bat", "build-win-arm64.bat", "build-win-dbg.bat",
                 "flatpak/io.github.braisravina.JellyHomePlayer.json",
                 ".github/workflows/main.yml", "artifacts.sh")

    def test_no_target_resolves_the_latest_shader_release(self):
        for rel in self.PACKAGING:
            text = _read(*rel.split("/"))
            with self.subTest(path=rel):
                self.assertNotRegex(text, r"default-shader-pack/releases")
                self.assertNotRegex(
                    text, r"get_resource_version\s+iwalton3/default-shader-pack")
                self.assertNotIn(".last_sp_version", text)

    def test_only_the_two_pinned_paths_build_an_archive_url(self):
        for rel in self.PACKAGING:
            text = _read(*rel.split("/"))
            with self.subTest(path=rel):
                for m in re.finditer(r"default-shader-pack/archive/(\S+)", text):
                    self.assertEqual(rel, "linux/build-deb.sh", m.group(0))
                    self.assertTrue(m.group(1).startswith("$shader_tag"))

    def test_gen_pkg_installs_through_the_tool(self):
        text = _read("gen_pkg.sh")
        section = text[text.index("# Download default-shader-pack"):
                       text.index("# Generate package")]
        for needle in ("tools/shader_pack.py pin", "tools/shader_pack.py url",
                       "tools/shader_pack.py check",
                       "tools/shader_pack.py install"):
            self.assertIn(needle, section)
        self.assertNotIn("unzip", section)
        self.assertNotIn("SHADER_PACK_TAG", section,
                         "no override: other targets build only the pin")
        self.assertIn("exit 1", section)

    def test_every_non_debian_ci_build_runs_gen_pkg(self):
        ci = _read(".github", "workflows", "main.yml")
        jobs = re.split(r"(?m)^  (?=[a-z0-9-]+:\n)", ci)
        named = {j.split(":", 1)[0]: j for j in jobs}
        for job in ("build-win64", "build-win64-legacy", "build-win-arm64",
                    "build-flatpak", "build-macos"):
            with self.subTest(job=job):
                self.assertIn(job, named)
                self.assertIn("./gen_pkg.sh --skip-build", named[job])
                self.assertNotIn("SHADER_PACK", named[job])
                self.assertNotIn("AZ_CACHE", named[job])


class SameHashAsDebianTest(_Tmp):
    def test_the_tool_and_build_deb_compute_the_same_tree_hash(self):
        src = self.path("fixture-src")
        self.assertEqual(sp.tree_sha256_of_dir(src), _deb_tree_hash(src))

    def test_the_archive_hash_equals_the_extracted_hash(self):
        z = _zip(self.path("a.zip"), FIXTURE)
        sp.verify_archive(z, self.want)   # raises on mismatch

    def test_order_is_walk_order_not_string_order(self):
        # "shaders/a/nested.glsl" < "shaders/z.glsl" as strings, but os.walk
        # visits shaders/'s files before shaders/a/.
        order = sorted(FIXTURE, key=sp._walk_key)
        self.assertLess(order.index("shaders/z.glsl"),
                        order.index("shaders/a/nested.glsl"))


# 3 -- modified or corrupt archives are refused before extraction ------------

class ArchiveRejectionTest(_Tmp):
    def _refused(self, archive, pattern):
        dest = self.path("dest")
        _write_tree(dest, {"keep.txt": b"previous"})
        before = sorted(os.listdir(self.tmp))
        with self.assertRaisesRegex(sp.VerificationError, pattern) as cm:
            sp.install(archive, dest, self.want)
        # Nothing was extracted: the destination is as it was and no staging
        # directory is left beside it.
        self.assertEqual(os.listdir(dest), ["keep.txt"])
        self.assertEqual(sorted(os.listdir(self.tmp)), before)
        return cm.exception

    def _write(self, name, data):
        path = self.path(name)
        with open(path, "wb") as fh:
            fh.write(bytes(data))
        return path

    def test_modified_content(self):
        files = dict(FIXTURE, **{"shaders/z.glsl": b"// changed\n"})
        self._refused(_zip(self.path("m.zip"), files), "pinned hash")

    def test_an_added_file(self):
        files = dict(FIXTURE, **{"shaders/extra.glsl": b"x"})
        self._refused(_zip(self.path("m.zip"), files), "pinned hash")

    def test_a_removed_file(self):
        files = dict(FIXTURE)
        del files["LICENSE.md"]
        self._refused(_zip(self.path("m.zip"), files), "pinned hash")

    def test_a_renamed_file(self):
        files = dict(FIXTURE)
        files["shaders/renamed.glsl"] = files.pop("shaders/z.glsl")
        self._refused(_zip(self.path("m.zip"), files), "pinned hash")

    def test_a_truncated_download(self):
        good = _zip(self.path("g.zip"), FIXTURE)
        with open(good, "rb") as fh:
            data = fh.read()
        bad = self.path("t.zip")
        with open(bad, "wb") as fh:
            fh.write(data[: len(data) // 2])
        self._refused(bad, "not a readable zip|corrupt|truncated")

    def test_flipped_bytes_inside_an_entry(self):
        # Stored, so the flipped byte reaches the CRC check unchanged: the
        # same failure on every run and every zlib, unlike a flip inside a
        # compressed stream, whose effect depends on where it lands.
        content = b"stored entry content " * 8
        data = _stored_zip(dict(FIXTURE, **{"README.md": content}))
        data[data.index(content) + 5] ^= 0xFF
        err = self._refused(self._write("f.zip", data), "corrupt entry .*README.md")
        self.assertIsInstance(err.__cause__, zipfile.BadZipFile)

    def test_a_damaged_deflate_stream(self):
        # zipfile does not wrap zlib.error. Before it was caught, this one
        # escaped as a traceback instead of a verification failure.
        err = self._refused(self._write("z.zip", _bad_deflate_zip()),
                            "corrupt entry .*README.md.*invalid block type")
        self.assertIsInstance(err.__cause__, zlib.error)

    def test_a_damaged_deflate_stream_leaves_a_valid_pack_untouched(self):
        dest = self.path("default_shader_pack")
        sp.install(_zip(self.path("ok.zip"), FIXTURE), dest, self.want)
        before = sorted(os.listdir(self.tmp))
        with self.assertRaises(sp.VerificationError):
            sp.install(self._write("z.zip", _bad_deflate_zip()), dest, self.want)
        self.assertEqual(sp.tree_sha256_of_dir(dest), self.want)
        self.assertEqual(sorted(os.listdir(self.tmp)), before + ["z.zip"])

    def test_the_cli_reports_a_damaged_stream_as_a_failure(self):
        r = subprocess.run([sys.executable, "-I", TOOL, "install",
                            self._write("z.zip", _bad_deflate_zip()),
                            self.path("dest")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("error: corrupt entry", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(os.path.exists(self.path("dest")))

    def test_an_error_page_instead_of_an_archive(self):
        bad = self.path("e.zip")
        with open(bad, "wb") as fh:
            fh.write(b"<html>404 Not Found</html>")
        self._refused(bad, "not a readable zip")

    def test_an_empty_download(self):
        bad = self.path("empty.zip")
        open(bad, "wb").close()
        self._refused(bad, "not a readable zip")

    def test_path_traversal(self):
        self._refused(_zip(self.path("p.zip"), FIXTURE,
                           extra=[(TOP + "/../escape.txt", b"x")]), "unsafe path")

    def test_absolute_path(self):
        info = zipfile.ZipInfo("/etc/escape.txt")
        self._refused(_zip(self.path("p.zip"), FIXTURE, extra=[(info, b"x")]),
                      "unsafe path")

    def test_backslash_path(self):
        self._refused(_zip(self.path("p.zip"), FIXTURE,
                           extra=[(TOP + "\\..\\x", b"x")]), "unsafe path")

    def test_a_symlink_entry(self):
        info = zipfile.ZipInfo(TOP + "/shaders/link.glsl")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        self._refused(_zip(self.path("l.zip"), FIXTURE,
                           extra=[(info, b"/etc/passwd")]), "link")

    def test_a_second_top_directory(self):
        self._refused(_zip(self.path("two.zip"), FIXTURE,
                           extra=[("other/x.txt", b"x")]), "one default-shader-pack")

    def test_the_wrong_top_directory(self):
        self._refused(_zip(self.path("w.zip"), FIXTURE, top="something-else"),
                      "one default-shader-pack")

    def test_a_duplicate_entry(self):
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # zipfile warns on duplicates
            z = _zip(self.path("d.zip"), FIXTURE,
                     extra=[(TOP + "/README.md", b"second copy")])
        self._refused(z, "duplicate")

    def test_too_many_entries(self):
        files = {"f%05d" % i: b"" for i in range(sp.MAX_FILES + 1)}
        self._refused(_zip(self.path("many.zip"), files, dirs=False),
                      "entries")


# 4 -- valid copies, cached or installed, stay usable -------------------------

class ValidInstallTest(_Tmp):
    def test_install_writes_exactly_the_pack(self):
        dest = self.path("pkg", "default_shader_pack")
        sp.install(_zip(self.path("a.zip"), FIXTURE), dest, self.want)
        self.assertEqual(sp.tree_sha256_of_dir(dest), self.want)
        got = sorted(os.path.relpath(os.path.join(b, f), dest).replace(os.sep, "/")
                     for b, _d, fs in os.walk(dest) for f in fs)
        self.assertEqual(got, sorted(FIXTURE))
        self.assertEqual(os.listdir(self.path("pkg")), ["default_shader_pack"])

    def test_install_replaces_a_stale_copy(self):
        dest = self.path("default_shader_pack")
        _write_tree(dest, {"pack.json": b"old release", "old-only.glsl": b"x"})
        sp.install(_zip(self.path("a.zip"), FIXTURE), dest, self.want)
        self.assertEqual(sp.tree_sha256_of_dir(dest), self.want)
        self.assertFalse(os.path.exists(os.path.join(dest, "old-only.glsl")))

    def test_install_is_repeatable(self):
        dest = self.path("default_shader_pack")
        z = _zip(self.path("a.zip"), FIXTURE)
        sp.install(z, dest, self.want)
        sp.install(z, dest, self.want)
        self.assertEqual(sp.tree_sha256_of_dir(dest), self.want)

    def test_an_archive_without_directory_entries_is_fine(self):
        dest = self.path("default_shader_pack")
        sp.install(_zip(self.path("a.zip"), FIXTURE, dirs=False), dest,
                   self.want)
        self.assertEqual(sp.tree_sha256_of_dir(dest), self.want)

    def test_check_accepts_the_pinned_tree_and_refuses_others(self):
        src = self.path("fixture-src")
        self.assertEqual(sp.tree_sha256_of_dir(src), self.want)
        with open(os.path.join(src, "pack.json"), "ab") as fh:
            fh.write(b" ")
        self.assertNotEqual(sp.tree_sha256_of_dir(src), self.want)

    def test_check_refuses_a_link_in_a_cached_copy(self):
        src = self.path("fixture-src")
        os.symlink(os.path.join(src, "pack.json"),
                   os.path.join(src, "shaders", "link.json"))
        with self.assertRaisesRegex(sp.VerificationError, "link"):
            sp.tree_sha256_of_dir(src)


# 4, 5, 7 -- gen_pkg.sh's shader section, run for real -----------------------

@unittest.skipUnless(BASH, "needs bash")
class GenPkgShaderSectionTest(_Tmp):
    """The section of gen_pkg.sh between "# Download default-shader-pack" and
    "# Generate package", run with its real download_compat in a scratch
    checkout whose build-deb.sh pins the fixture pack. curl and wget are
    stubs: they copy a prepared file for the pinned url (or fail), and record
    every url they were asked for."""

    def setUp(self):
        super().setUp()
        self.repo = self.path("repo")
        os.makedirs(os.path.join(self.repo, "tools"))
        os.makedirs(os.path.join(self.repo, "linux"))
        os.makedirs(os.path.join(self.repo, "jellyfin_mpv_shim"))
        shutil.copy(TOOL, os.path.join(self.repo, "tools", "shader_pack.py"))
        with open(os.path.join(self.repo, "linux", "build-deb.sh"), "w", encoding="utf-8") as fh:
            fh.write('PINNED_SHADER_PACK_TAG="v9.9.9"\n'
                     'PINNED_SHADER_PACK_TREE_SHA256="%s"\n' % self.want)
        text = _read("gen_pkg.sh")
        fn = text[text.index("function download_compat {"):
                  text.index("function get_resource_version {")]
        finder = text[text.index('PYTHON=""\nfunction find_python {'):
                      text.index("function extract_zip {")]
        section = text[text.index("# Download default-shader-pack"):
                       text.index("# Generate package")]
        with open(os.path.join(self.repo, "section.sh"), "w", encoding="utf-8") as fh:
            fh.write("cd \"$(dirname \"$0\")\" || exit 1\n"
                     + fn + finder + section + "echo SECTION-DONE\n")
        self.bin = self.path("bin")
        os.makedirs(self.bin)
        self.log = self.path("urls.log")
        self.served = self.path("served.zip")
        stub = ("#!/bin/sh\n"
                "for a; do url=\"$a\"; done\n"
                "echo \"$url\" >> %s\n"
                "[ -f %s ] || exit 22\n"
                "case \"$1\" in -qO) cp %s \"$2\";; *) cat %s;; esac\n"
                % (self.log, self.served, self.served, self.served))
        for name in ("curl", "wget"):
            p = os.path.join(self.bin, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(stub)
            os.chmod(p, 0o755)
        py = os.path.join(self.bin, "python3")
        with open(py, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec %s \"$@\"\n" % sys.executable)
        os.chmod(py, 0o755)
        self.dest = os.path.join(self.repo, "jellyfin_mpv_shim",
                                 "default_shader_pack")

    def run_section(self, **env):
        e = {"PATH": self.bin + os.pathsep + "/usr/bin:/bin",
             "HOME": self.tmp, "LC_ALL": "C"}
        e.update(env)
        return subprocess.run([BASH, os.path.join(self.repo, "section.sh")],
                              env=e, capture_output=True, text=True,
                              timeout=60)

    def urls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            return fh.read().split()

    def leftovers(self):
        names = set(os.listdir(self.repo)) | {
            "jellyfin_mpv_shim/" + n
            for n in os.listdir(os.path.join(self.repo, "jellyfin_mpv_shim"))}
        return sorted(names - {"tools", "linux", "jellyfin_mpv_shim",
                               "section.sh",
                               "jellyfin_mpv_shim/default_shader_pack"})

    def test_a_fresh_checkout_downloads_the_pinned_tag_only(self):
        _zip(self.served, FIXTURE)
        r = self.run_section()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SECTION-DONE", r.stdout)
        self.assertEqual(self.urls(), [
            "https://github.com/iwalton3/default-shader-pack/archive/v9.9.9.zip"])
        self.assertEqual(sp.tree_sha256_of_dir(self.dest), self.want)
        self.assertEqual(self.leftovers(), [], "no archive or staging left")

    def test_a_valid_existing_copy_is_reused_without_a_request(self):
        _write_tree(self.dest, FIXTURE)
        r = self.run_section()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Using the existing shader pack v9.9.9", r.stdout)
        self.assertEqual(self.urls(), [])

    def test_a_stale_copy_is_replaced_by_the_pin(self):
        _write_tree(self.dest, {"pack.json": b"some other release"})
        _zip(self.served, FIXTURE)
        r = self.run_section()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sp.tree_sha256_of_dir(self.dest), self.want)
        self.assertEqual(len(self.urls()), 1)

    def test_an_unavailable_download_fails_clearly_and_tries_nothing_else(self):
        r = self.run_section()   # nothing served: the stubs exit 22
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("SECTION-DONE", r.stdout)
        self.assertIn("could not install shader pack v9.9.9", r.stderr)
        self.assertIn("Nothing else is tried", r.stderr)
        self.assertEqual(len(self.urls()), 1, "no second url, no 'latest'")
        self.assertFalse(os.path.exists(self.dest))
        self.assertEqual(self.leftovers(), [])

    def test_a_changed_release_fails_and_keeps_the_previous_copy(self):
        _write_tree(self.dest, {"pack.json": b"previous"})
        _zip(self.served, dict(FIXTURE, **{"pack.json": b"retagged"}))
        r = self.run_section()
        self.assertEqual(r.returncode, 1)
        self.assertIn("does not match its pinned hash", r.stderr)
        with open(os.path.join(self.dest, "pack.json"), "rb") as fh:
            self.assertEqual(fh.read(), b"previous")
        self.assertEqual(self.leftovers(), [])

    def _seed_cache(self, files):
        cache = self.path("azcache")
        url = "https://github.com/iwalton3/default-shader-pack/archive/v9.9.9.zip"
        digest = hashlib.md5((url + "\n").encode()).hexdigest()
        os.makedirs(os.path.join(cache, "sp"))
        _zip(os.path.join(cache, "sp", digest), files)
        return cache

    def test_a_valid_az_cache_entry_is_used_offline(self):
        cache = self._seed_cache(FIXTURE)
        r = self.run_section(AZ_CACHE=cache)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Cache hit", r.stdout)
        self.assertEqual(self.urls(), [])
        self.assertEqual(sp.tree_sha256_of_dir(self.dest), self.want)

    def test_a_corrupt_az_cache_entry_is_refused(self):
        cache = self._seed_cache(dict(FIXTURE, **{"README.md": b"tampered"}))
        r = self.run_section(AZ_CACHE=cache)
        self.assertEqual(r.returncode, 1)
        self.assertIn("pinned hash", r.stderr)
        self.assertIn("delete %s/sp" % cache, r.stderr)
        self.assertFalse(os.path.exists(self.dest))


class ToolCliTest(_Tmp):
    def _run(self, *args):
        return subprocess.run([sys.executable, "-I", TOOL] + list(args),
                              capture_output=True, text=True, timeout=60)

    def test_pin_and_url(self):
        tag, tree = sp.read_pin()
        self.assertEqual(self._run("pin").stdout.split(), [tag, tree])
        self.assertEqual(self._run("url").stdout.strip(), sp.archive_url(tag))

    def test_check_of_a_wrong_or_missing_directory_fails(self):
        r = self._run("check", self.path("fixture-src"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not shader pack", r.stderr)
        self.assertEqual(self._run("check", self.path("nope")).returncode, 1)

    def test_install_of_a_non_pinned_archive_fails(self):
        r = self._run("install", _zip(self.path("a.zip"), FIXTURE),
                      self.path("dest"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("pinned hash", r.stderr)
        self.assertFalse(os.path.exists(self.path("dest")))

    def test_bad_usage(self):
        self.assertEqual(self._run().returncode, 2)
        self.assertEqual(self._run("install", "only-one").returncode, 2)

    def test_the_tool_uses_no_network(self):
        text = _read("tools", "shader_pack.py")
        for mod in ("urllib", "requests", "http.client", "socket"):
            self.assertNotRegex(text, r"(?m)^\s*(import|from) %s" % re.escape(mod))


# 6, 7 -- layouts and what ships ---------------------------------------------

class PlatformLayoutTest(unittest.TestCase):
    def test_gen_pkg_installs_where_every_build_reads_it(self):
        self.assertIn("tools/shader_pack.py install sp-release.zip "
                      "jellyfin_mpv_shim/default_shader_pack", _read("gen_pkg.sh"))

    def test_windows_bundles_it_inside_the_package(self):
        for bat in ("build-win.bat", "build-win-arm64.bat", "build-win-dbg.bat"):
            with self.subTest(bat=bat):
                self.assertIn('--add-data "jellyfin_mpv_shim\\default_shader_pack;'
                              'jellyfin_mpv_shim\\default_shader_pack"', _read(bat))

    def test_macos_bundles_it_at_the_resource_root(self):
        self.assertIn('--add-data "jellyfin_mpv_shim/default_shader_pack:'
                      'default_shader_pack"', _read("macos", "build.sh"))

    def test_the_wheel_and_flatpak_carry_it_as_package_data(self):
        self.assertIn('"default_shader_pack/**/*"', _read("pyproject.toml"))
        self.assertIn("recursive-include jellyfin_mpv_shim/default_shader_pack *",
                      _read("MANIFEST.in"))
        self.assertIn("pip3 install --prefix=${FLATPAK_DEST}",
                      _read("flatpak", "io.github.braisravina.JellyHomePlayer.json"))

    def test_debian_copies_it_into_the_package_tree(self):
        self.assertIn('cp -r "$work"/sp/default-shader-pack-*/. '
                      '"$src/jellyfin_mpv_shim/default_shader_pack/"',
                      _read("linux", "build-deb.sh"))

    def test_the_app_still_looks_for_the_same_directory(self):
        self.assertIn('get_resource("default_shader_pack")',
                      _read("jellyfin_mpv_shim", "video_profile.py"))

    def test_the_tool_never_ships(self):
        self.assertFalse(os.path.exists(
            os.path.join(ROOT, "jellyfin_mpv_shim", "shader_pack.py")))
        for bat in ("build-win.bat", "build-win-arm64.bat", "build-win-dbg.bat"):
            self.assertNotIn("shader_pack.py", _read(bat))
        self.assertNotIn("shader_pack.py", _read("macos", "build.sh"))
        self.assertNotIn("tools", _read("MANIFEST.in"))

    def test_the_fetched_pack_stays_out_of_git(self):
        self.assertIn("jellyfin_mpv_shim/default_shader_pack/*", _read(".gitignore"))


class LicenceTest(unittest.TestCase):
    def test_the_notices_describe_one_pin_for_every_build(self):
        notices = _read("THIRD_PARTY_NOTICES.md")
        self.assertNotIn("still take the latest release", notices)
        self.assertIn("tools/shader_pack.py", notices)
        self.assertIn("iwalton3/default-shader-pack", notices)

    def test_the_packs_own_licence_ships_with_it_everywhere(self):
        # The licence is a file of the pack, so whole-directory bundling
        # carries it; Debian also installs it under /usr/share/doc.
        self.assertIn("LICENSE.md", FIXTURE)
        self.assertIn("shader-pack-LICENSE.md", _read("linux", "build-deb.sh"))

    def test_the_packaging_doc_names_the_pin(self):
        doc = _read("docs", "packaging.md")
        self.assertIn("PINNED_SHADER_PACK_TREE_SHA256", doc)
        self.assertIn("tools/shader_pack.py", doc)


if __name__ == "__main__":
    unittest.main()
