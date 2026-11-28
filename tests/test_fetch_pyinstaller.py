"""The Windows jobs' PyInstaller source: pinned, verified, and fail-fast.

Everything here runs offline. HTTP is a fake ``opener`` handed to the
download function (and the real ``urlopen`` is made to fail the test if
anything reaches it); archives are small synthetic sdists built in temporary
directories; the bootloaders are minimal PE headers of the right machine type.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import email.message
import hashlib
import importlib.util
import io
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
import zlib
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "fetch_pyinstaller.py")
BASH = shutil.which("bash")


def _load():
    spec = importlib.util.spec_from_file_location("fetch_pyinstaller", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fp = _load()


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def pe(machine, salt=b""):
    """A minimal PE image check_win_arch can read."""
    head = bytearray(0x40)
    head[:2] = b"MZ"
    struct.pack_into("<I", head, 0x3C, 0x40)
    return bytes(head) + b"PE\0\0" + struct.pack("<H", machine) + b"\0" * 18 + salt


X64, ARM64 = 0x8664, 0xAA64

BASE_FILES = {
    # 6.x is built by hatchling: pyproject.toml + hatch_build.py, no setup.py.
    "pyproject.toml": b"[build-system]\n",
    "hatch_build.py": b"# hatch build hook\n",
    "PyInstaller/__init__.py": b"__version__ = '6.22.3'\n",
    "bootloader/waf": b"#!/usr/bin/env python\n",
    "bootloader/wscript": b"# wscript\n",
    "bootloader/src/main.c": b"int main(void){return 0;}\n",
    # What a real sdist ships prebuilt, and the build must replace.
    "PyInstaller/bootloader/Windows-64bit-intel/run.exe": pe(X64, b"prebuilt"),
    "PyInstaller/bootloader/Windows-64bit-intel/runw.exe": pe(X64, b"prebuiltw"),
}


def sdist(files=None, top=None, extra=()):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel, content in (BASE_FILES if files is None else files).items():
            info = tarfile.TarInfo("%s/%s" % (top or fp.TOP, rel))
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        for info, content in extra:
            tar.addfile(info, io.BytesIO(content) if content is not None else None)
    return buf.getvalue()


def link(name, target, hard=False):
    """A link member named ``<TOP>/name`` pointing at ``target`` (relative
    to the link for a symlink, an archive path for a hard link)."""
    info = tarfile.TarInfo("%s/%s" % (fp.TOP, name))
    info.type = tarfile.LNKTYPE if hard else tarfile.SYMTYPE
    info.linkname = target
    info.mode = 0o755
    return (info, None)


def member(name, content=b"x", kind=tarfile.REGTYPE):
    info = tarfile.TarInfo(name if name.startswith("/") else "%s/%s" % (fp.TOP, name))
    info.type = kind
    info.size = len(content) if kind == tarfile.REGTYPE else 0
    return (info, content if kind == tarfile.REGTYPE else None)


#: The three symlinks the real pyinstaller-6.22.3.tar.gz carries (seen in
#: the pinned file, sha256 05eb2f56...), with the files they point at. The
#: first is the member CI refused.
REAL_LINKS = {
    "news/README.txt": ("../doc/development/changelog-entries.rst",
                        "doc/development/changelog-entries.rst"),
    "tests/functional/data/appimage/AppIcon.svg": ("../../../../icons/icon-windowed.svg",
                                                   "icons/icon-windowed.svg"),
    "tests/functional/data/appimage/DirIcon.png": ("../splash/image.png",
                                                   "tests/functional/data/splash/image.png"),
}


def real_layout_sdist():
    files = dict(BASE_FILES)
    for _name, (_target, resolved) in REAL_LINKS.items():
        files[resolved] = ("content of %s\n" % resolved).encode()
    return sdist(files, extra=[link(n, t) for n, (t, _r) in REAL_LINKS.items()])


def damaged_sdist(at_header=False):
    """A gzip tar whose deflate stream turns invalid part-way through.

    The stream is a valid prefix (raw deflate, ended on a full flush so the
    next block starts byte-aligned) followed by 0xFF bytes, which open a block
    of the reserved type 3: every zlib reports "invalid block type" there.

    Where it breaks decides who sees it. ``at_header`` breaks it close to the
    first header, so tarfile meets it while reading that header and wraps it
    in ReadError. Otherwise it breaks half-way through a 1 MiB incompressible
    member -- far past gzip's read-ahead -- so tarfile meets it while
    seeking over that member's data, where it does NOT wrap it, and plain
    zlib.error comes out. The member is seeded, not random per run."""
    raw = io.BytesIO()
    big = random.Random(20261128).randbytes(1 << 20)
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for n, rel in enumerate(fp.REQUIRED):
            body = big if n == 0 else b"x" * 100
            info = tarfile.TarInfo("%s/%s" % (fp.TOP, rel))
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    cut = 1024 if at_header else 512 + (1 << 19)
    deflate = zlib.compressobj(9, zlib.DEFLATED, -15)
    stream = deflate.compress(raw.getvalue()[:cut]) + deflate.flush(zlib.Z_FULL_FLUSH)
    return b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff" + stream + b"\xff" * 64


class _Response(io.BytesIO):
    status = 200


def _http_error(code, reason, headers=None):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(fp.URL, code, reason, msg, io.BytesIO(b"x"))


class _Server:
    """A scripted sequence of answers: bytes, or an exception to raise."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, timeout=None):
        self.calls.append(url)
        if not self.answers:
            raise AssertionError("more requests than scripted")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return _Response(answer)


def _refuse(*_a, **_k):
    raise AssertionError("the real network was used")


class _Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch("urllib.request.urlopen", _refuse)
        p.start()
        self.addCleanup(p.stop)
        self.tmp = tempfile.mkdtemp(prefix="pyi-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dest = os.path.join(self.tmp, "pyinstaller")
        self.sleeps = []
        self.logged = []

    def pinned(self, data):
        return dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())

    def fetch(self, server, data=None, **pin):
        if data is not None:
            pin = dict(self.pinned(data), **pin)
        fp.fetch(self.dest, opener=server, sleep=self.sleeps.append,
                 log=self.logged.append, **pin)

    def assert_clean_failure(self):
        """Nothing half-made: no destination, no archive, no staging."""
        self.assertFalse(os.path.exists(self.dest))
        self.assertEqual(os.listdir(self.tmp), [])


# The pin itself ----------------------------------------------------------------

class PinTest(unittest.TestCase):
    def test_one_exact_version_from_pypi_with_its_published_hash(self):
        self.assertRegex(fp.VERSION, r"^\d+\.\d+\.\d+$")
        self.assertEqual(fp.VERSION, "6.22.3")
        self.assertTrue(fp.URL.startswith("https://files.pythonhosted.org/packages/"))
        self.assertTrue(fp.URL.endswith("/pyinstaller-%s.tar.gz" % fp.VERSION))
        self.assertEqual(fp.SHA256,
                         "05eb2f5615503e72939a7224d68b4aff572c6b0438ee4a17d0a4b481f399362d")
        self.assertEqual(fp.SIZE, 4437180)

    def test_nothing_resolves_latest_any_more(self):
        gen = _read("gen_pkg.sh")
        self.assertNotIn("pyinstaller/pyinstaller", gen)
        self.assertNotIn("github.com/pyinstaller", gen)
        code = _read("tools", "fetch_pyinstaller.py").split('"""', 2)[2]  # past the docstring
        self.assertNotIn("releases/latest", code)
        self.assertNotIn("github.com", code)
        ci = _read(".github", "workflows", "main.yml")
        self.assertNotRegex(ci, r"pip install[^\n]*pyinstaller==?\s*$")

    def test_gen_pkg_delegates_and_propagates_failure(self):
        gen = _read("gen_pkg.sh")
        block = gen[gen.index('if [[ "$1" == "--get-pyinstaller" ]]'):
                    gen.index('elif [[ "$1" == "--gen-fingerprint" ]]')]
        self.assertIn('"$PYTHON" tools/fetch_pyinstaller.py fetch pyinstaller || exit 1',
                      block)
        for gone in ("mv pyinstaller-", "download_compat", "extract_zip", "release.zip"):
            self.assertNotIn(gone, block)

    def test_the_fingerprint_reports_the_pin(self):
        gen = _read("gen_pkg.sh")
        block = gen[gen.index('elif [[ "$1" == "--gen-fingerprint" ]]'):]
        block = block[:block.index("exit 0")]
        self.assertIn("tools/fetch_pyinstaller.py version", block)
        self.assertNotIn("get_resource_version", block)


# A valid archive -------------------------------------------------------------------

class ValidArchiveTest(_Base):
    def test_fetch_extracts_the_source_and_records_provenance(self):
        data = sdist()
        server = _Server(data)
        self.fetch(server, data)
        self.assertEqual(server.calls, [fp.URL])
        for rel in fp.REQUIRED:
            self.assertTrue(os.path.isfile(os.path.join(self.dest, *rel.split("/"))), rel)
        with open(os.path.join(self.dest, fp.PROVENANCE), encoding="utf-8") as fh:
            prov = fh.read()
        self.assertIn("PyInstaller 6.22.3", prov)
        self.assertIn("url %s" % fp.URL, prov)
        self.assertIn("sha256 %s" % hashlib.sha256(data).hexdigest(), prov)
        self.assertIn("prebuilt %s PyInstaller/bootloader/Windows-64bit-intel/run.exe"
                      % hashlib.sha256(BASE_FILES[
                          "PyInstaller/bootloader/Windows-64bit-intel/run.exe"]).hexdigest(),
                      prov)
        self.assertTrue(any("source: %s" % fp.URL in m for m in self.logged))
        # Only the destination is left: no archive, no staging directory.
        self.assertEqual(os.listdir(self.tmp), ["pyinstaller"])
        self.assertEqual(self.sleeps, [])

    def test_an_existing_destination_is_refused_and_untouched(self):
        os.makedirs(self.dest)
        with open(os.path.join(self.dest, "mine.txt"), "w", encoding="utf-8") as fh:
            fh.write("keep")
        server = _Server()
        with self.assertRaisesRegex(fp.FetchError, "already exists"):
            self.fetch(server, sdist())
        self.assertEqual(server.calls, [])
        self.assertEqual(os.listdir(self.dest), ["mine.txt"])


# HTTP failures ---------------------------------------------------------------------

class HttpTest(_Base):
    def test_404_fails_at_once(self):
        server = _Server(_http_error(404, "Not Found"))
        with self.assertRaisesRegex(fp.FetchError, "HTTP 404 Not Found .*not retried"):
            self.fetch(server, sdist())
        self.assertEqual(len(server.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assert_clean_failure()

    def test_403_fails_at_once(self):
        server = _Server(_http_error(403, "Forbidden"))
        with self.assertRaisesRegex(fp.FetchError, "HTTP 403"):
            self.fetch(server, sdist())
        self.assertEqual(len(server.calls), 1)
        self.assert_clean_failure()

    def test_rate_limiting_is_retried_with_its_retry_after(self):
        data = sdist()
        server = _Server(_http_error(429, "Too Many Requests", {"Retry-After": "7"}),
                         data)
        self.fetch(server, data)
        self.assertEqual(len(server.calls), 2)
        self.assertEqual(self.sleeps, [7])
        self.assertTrue(os.path.isdir(self.dest))

    def test_a_long_retry_after_is_capped(self):
        data = sdist()
        server = _Server(_http_error(429, "Too Many Requests", {"Retry-After": "3600"}),
                         data)
        self.fetch(server, data)
        self.assertEqual(self.sleeps, [fp.MAX_RETRY_AFTER])

    def test_persistent_rate_limiting_gives_up_after_a_bounded_number(self):
        server = _Server(*[_http_error(429, "Too Many Requests")] * fp.ATTEMPTS)
        with self.assertRaisesRegex(fp.FetchError,
                                    "after %d attempts: HTTP 429" % fp.ATTEMPTS):
            self.fetch(server, sdist())
        self.assertEqual(len(server.calls), fp.ATTEMPTS)
        self.assertEqual(len(self.sleeps), fp.ATTEMPTS - 1)
        self.assertLessEqual(sum(self.sleeps), 60)
        self.assert_clean_failure()

    def test_server_errors_and_dropped_connections_are_retried(self):
        data = sdist()
        server = _Server(_http_error(503, "Service Unavailable"),
                         urllib.error.URLError("connection reset"),
                         TimeoutError("timed out"), data)
        self.fetch(server, data)
        self.assertEqual(len(server.calls), 4)
        self.assertEqual(self.sleeps, list(fp.BACKOFF))


# Bad content -------------------------------------------------------------------------

class ContentTest(_Base):
    def test_a_truncated_body_is_retried_then_refused(self):
        data = sdist()
        server = _Server(*[data[:100]] * fp.ATTEMPTS)
        with self.assertRaisesRegex(fp.FetchError, "incomplete body: 100 of"):
            self.fetch(server, data)
        self.assertEqual(len(server.calls), fp.ATTEMPTS)
        self.assert_clean_failure()

    def test_a_truncated_body_then_a_whole_one_succeeds(self):
        data = sdist()
        self.fetch(_Server(data[:100], data), data)
        self.assertTrue(os.path.isdir(self.dest))

    def test_a_checksum_mismatch_is_refused_and_not_retried(self):
        data = sdist()
        other = bytearray(data)
        other[-5] ^= 0xFF
        server = _Server(bytes(other))
        with self.assertRaisesRegex(fp.FetchError, "SHA-256 .* refusing it"):
            self.fetch(server, data)
        self.assertEqual(len(server.calls), 1)
        self.assert_clean_failure()

    def test_an_error_page_with_status_200_is_refused(self):
        page = b"Not Found"
        server = _Server(*[page] * fp.ATTEMPTS)
        with self.assertRaises(fp.FetchError):
            self.fetch(server, sdist())
        self.assert_clean_failure()

    def test_an_archive_that_is_not_a_tar_is_refused_before_extraction(self):
        junk = b"PK\x03\x04 this is not a gzip tar at all" * 10
        with self.assertRaisesRegex(fp.FetchError, "cannot read .* as a gzip tar"):
            self.fetch(_Server(junk), junk)
        self.assert_clean_failure()

    def test_a_truncated_tar_with_the_pinned_hash_is_refused(self):
        whole = sdist()
        cut = whole[: len(whole) // 2]
        with self.assertRaisesRegex(fp.FetchError, "cannot read"):
            self.fetch(_Server(cut), cut)
        self.assert_clean_failure()


class DamagedStreamTest(_Base):
    """A deflate error is a corrupt archive, reported as FetchError with the
    zlib error kept as its cause, and nothing is left behind. (It can only be
    reached with an archive matching the pinned SHA-256, so these pin the
    fixture's own hash.)"""

    def test_inside_member_data_where_tarfile_does_not_wrap_it(self):
        data = damaged_sdist()
        with self.assertRaisesRegex(fp.FetchError,
                                    "cannot read .* as a gzip tar: .*invalid block type") as cm:
            self.fetch(_Server(data), data)
        self.assertIsInstance(cm.exception.__cause__, zlib.error)
        self.assert_clean_failure()

    def test_at_a_header_where_tarfile_wraps_it(self):
        data = damaged_sdist(at_header=True)
        with self.assertRaisesRegex(fp.FetchError, "invalid block type") as cm:
            self.fetch(_Server(data), data)
        self.assertIsInstance(cm.exception.__cause__, tarfile.ReadError)
        self.assert_clean_failure()

    def test_it_is_not_retried(self):
        data = damaged_sdist()
        server = _Server(data)
        with self.assertRaises(fp.FetchError):
            self.fetch(server, data)
        self.assertEqual(len(server.calls), 1)
        self.assertEqual(self.sleeps, [])


class MembersTest(_Base):
    def _refused(self, data, pattern):
        with self.assertRaisesRegex(fp.FetchError, pattern):
            self.fetch(_Server(data), data)
        self.assert_clean_failure()

    def test_missing_bootloader_sources(self):
        files = {k: v for k, v in BASE_FILES.items() if not k.startswith("bootloader/")}
        self._refused(sdist(files), "lacks bootloader/waf, bootloader/wscript")

    def test_missing_build_files(self):
        for rel in ("pyproject.toml", "hatch_build.py"):
            files = dict(BASE_FILES)
            del files[rel]
            with self.subTest(rel=rel):
                self._refused(sdist(files), "lacks %s" % re.escape(rel))

    def test_setup_py_is_not_required(self):
        # The real 6.22.3 sdist has none; requiring it failed the next run.
        self.assertNotIn("setup.py", fp.REQUIRED)
        self.assertNotIn("setup.py", BASE_FILES)
        data = sdist()
        self.fetch(_Server(data), data)
        self.assertTrue(os.path.isdir(self.dest))

    def test_the_wrong_top_directory(self):
        self._refused(sdist(top="pyinstaller-6.0.0"), "unexpected path")

    def test_path_traversal(self):
        info = tarfile.TarInfo(fp.TOP + "/../escape.txt")
        info.size = 1
        self._refused(sdist(extra=[(info, b"x")]), "unexpected path")

    def test_an_absolute_path(self):
        info = tarfile.TarInfo("/etc/escape")
        info.size = 1
        self._refused(sdist(extra=[(info, b"x")]), "unsafe path")

    def test_a_symlink_to_an_absolute_path(self):
        self._refused(sdist(extra=[link("bootloader/link", "/etc/passwd")]),
                      "unsafe target '/etc/passwd'")

    def test_a_device_member(self):
        self._refused(sdist(extra=[member("dev", kind=tarfile.CHRTYPE)]),
                      "not a plain file, directory or link")

    def test_a_block_device_and_a_fifo(self):
        for kind in (tarfile.BLKTYPE, tarfile.FIFOTYPE):
            with self.subTest(kind=kind):
                self._refused(sdist(extra=[member("odd", kind=kind)]),
                              "not a plain file, directory or link")


class LinkTest(_Base):
    """Links: accepted only when they resolve to a regular file inside the
    archive, and written out as copies, never as links."""

    def _refused(self, data, pattern):
        with self.assertRaisesRegex(fp.FetchError, pattern):
            self.fetch(_Server(data), data)
        self.assert_clean_failure()

    def _links_on_disk(self):
        return [os.path.join(b, n) for b, ds, fs in os.walk(self.dest)
                for n in ds + fs if os.path.islink(os.path.join(b, n))]

    def test_the_real_archives_links_are_accepted_as_copies(self):
        data = real_layout_sdist()
        self.fetch(_Server(data), data)
        self.assertEqual(self._links_on_disk(), [])
        for name, (_target, resolved) in REAL_LINKS.items():
            with self.subTest(name=name):
                path = os.path.join(self.dest, *name.split("/"))
                self.assertTrue(os.path.isfile(path) and not os.path.islink(path))
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), ("content of %s\n" % resolved).encode())
        self.assertEqual(os.listdir(self.tmp), ["pyinstaller"])

    def test_the_member_ci_refused(self):
        # news/README.txt -> ../doc/development/changelog-entries.rst
        files = dict(BASE_FILES, **{"doc/development/changelog-entries.rst": b"entries"})
        data = sdist(files, extra=[link("news/README.txt",
                                        "../doc/development/changelog-entries.rst")])
        self.fetch(_Server(data), data)
        with open(os.path.join(self.dest, "news", "README.txt"), "rb") as fh:
            self.assertEqual(fh.read(), b"entries")

    def test_a_hard_link_inside_the_archive(self):
        data = sdist(extra=[link("copy.py", fp.TOP + "/PyInstaller/__init__.py", hard=True)])
        self.fetch(_Server(data), data)
        with open(os.path.join(self.dest, "copy.py"), "rb") as fh:
            self.assertEqual(fh.read(), BASE_FILES["PyInstaller/__init__.py"])
        self.assertEqual(self._links_on_disk(), [])

    def test_a_link_is_copied_even_when_it_comes_before_its_target(self):
        files = dict(BASE_FILES)
        data = sdist(files, extra=[link("a/early", "../late.txt"), member("late.txt", b"late")])
        self.fetch(_Server(data), data)
        with open(os.path.join(self.dest, "a", "early"), "rb") as fh:
            self.assertEqual(fh.read(), b"late")

    def test_an_executable_target_stays_executable(self):
        info, content = member("tool.sh", b"#!/bin/sh\n")
        info.mode = 0o755
        data = sdist(extra=[(info, content), link("tool-link", "tool.sh")])
        self.fetch(_Server(data), data)
        for name in ("tool.sh", "tool-link"):
            mode = os.stat(os.path.join(self.dest, name)).st_mode
            if os.name != "nt":
                self.assertTrue(mode & 0o100, name)

    # Refused ------------------------------------------------------------------

    def test_an_absolute_hard_link(self):
        self._refused(sdist(extra=[link("x", "/etc/passwd", hard=True)]), "unsafe target")

    def test_a_hard_link_to_another_tree(self):
        self._refused(sdist(extra=[link("x", "pyinstaller-0.0.1/setup.py", hard=True)]),
                      "points outside the archive")

    def test_a_relative_link_escaping_the_root(self):
        for target in ("../../etc/passwd", "../" * 2 + "x", "bootloader/../../../x"):
            with self.subTest(target=target):
                self._refused(sdist(extra=[link("news/README.txt", target)]),
                              "points outside the archive")

    def test_a_link_to_the_root_itself(self):
        self._refused(sdist(extra=[link("news/up", "..")]), "points outside the archive")

    def test_a_windows_style_target(self):
        for target in ("..\\..\\x", "C:/Windows/x", "C:x"):
            with self.subTest(target=target):
                self._refused(sdist(extra=[link("x", target)]), "unsafe target")

    def test_an_empty_target(self):
        self._refused(sdist(extra=[link("x", "")]), "unsafe target")

    def test_a_link_to_a_missing_file(self):
        self._refused(sdist(extra=[link("news/README.txt", "../doc/nope.rst")]),
                      "points to 'doc/nope.rst', which is not in the archive")

    def test_a_chain_to_a_file_is_accepted(self):
        data = sdist(extra=[link("a", "b"), link("b", "c"), link("c", "setup.cfg"),
                            member("setup.cfg", b"cfg")])
        self.fetch(_Server(data), data)
        with open(os.path.join(self.dest, "a"), "rb") as fh:
            self.assertEqual(fh.read(), b"cfg")

    def test_a_cycle(self):
        self._refused(sdist(extra=[link("a", "b"), link("b", "a")]), "link cycle in archive")

    def test_a_self_link(self):
        self._refused(sdist(extra=[link("a", "a")]), "link cycle in archive")

    def test_a_chain_longer_than_the_limit(self):
        n = fp.MAX_LINK_HOPS + 1
        chain = [link("l%d" % i, "l%d" % (i + 1)) for i in range(n)]
        chain.append(member("l%d" % n, b"end"))
        self._refused(sdist(extra=chain), "more than %d links" % fp.MAX_LINK_HOPS)

    def test_a_link_to_a_directory(self):
        # The way a link redirects later members: "bootloader" -> elsewhere.
        files = dict(BASE_FILES)
        data = sdist(files, extra=[member("realdir/", kind=tarfile.DIRTYPE),
                                   link("dirlink", "realdir")])
        self._refused(data, "points to a directory")

    def test_a_member_written_through_a_link(self):
        # Even when the link itself would be acceptable, nothing may be
        # extracted *through* it.
        data = sdist(extra=[link("sub", "PyInstaller/__init__.py"),
                            member("sub/evil.py", b"evil")])
        self._refused(data, "is inside .*sub.*, which is not a directory")

    def test_a_member_under_a_regular_file(self):
        self._refused(sdist(extra=[member("setup.cfg", b"x"), member("setup.cfg/y", b"y")]),
                      "which is not a directory")

    def test_a_file_replaced_by_a_link_of_the_same_name(self):
        self._refused(sdist(extra=[link("PyInstaller/__init__.py", "/etc/passwd")]),
                      "duplicate member")

    def test_a_link_replaced_by_a_file_of_the_same_name(self):
        data = sdist(extra=[link("x", "PyInstaller/__init__.py"), member("x", b"later")])
        self._refused(data, "duplicate member")

    def test_a_link_cannot_satisfy_a_required_file(self):
        files = {k: v for k, v in BASE_FILES.items() if k != "bootloader/wscript"}
        files["bootloader/wscript.real"] = b"# wscript"
        data = sdist(files, extra=[link("bootloader/wscript", "wscript.real")])
        self._refused(data, "lacks bootloader/wscript")

    def test_no_link_or_extractall_in_the_tool(self):
        code = _read("tools", "fetch_pyinstaller.py").split('"""', 2)[2]
        self.assertNotIn("extractall", code)
        self.assertNotIn("os.symlink", code)
        self.assertNotIn("os.link(", code)


# The bootloader built from it ---------------------------------------------------------

class BuiltBootloaderTest(_Base):
    def setUp(self):
        super().setUp()
        data = sdist()
        self.fetch(_Server(data), data)

    def build(self, subdir, machine, prebuilt=False):
        d = os.path.join(self.dest, "PyInstaller", "bootloader", subdir)
        os.makedirs(d, exist_ok=True)
        for name in fp.BOOTLOADERS:
            content = (BASE_FILES["PyInstaller/bootloader/%s/%s" % (subdir, name)]
                       if prebuilt else pe(machine, b"compiled " + name.encode()))
            with open(os.path.join(d, name), "wb") as fh:
                fh.write(content)
        return d

    def test_x64_built_here(self):
        self.build("Windows-64bit-intel", X64)
        got = fp.check_built(self.dest, "x64")
        self.assertEqual(sorted(got), sorted(fp.BOOTLOADERS))

    def test_arm64_built_here(self):
        self.build("Windows-64bit-arm", ARM64)
        self.assertEqual(sorted(fp.check_built(self.dest, "arm64")),
                         sorted(fp.BOOTLOADERS))

    def test_arm64_job_that_built_x64_is_caught(self):
        # waf guessing the target wrong: the file is where ARM64 expects it,
        # and is x64.
        self.build("Windows-64bit-arm", X64)
        with self.assertRaisesRegex(fp.FetchError, "is x64, expected ARM64"):
            fp.check_built(self.dest, "arm64")

    def test_arm64_job_with_only_an_x64_build_is_caught(self):
        self.build("Windows-64bit-intel", X64)
        with self.assertRaisesRegex(fp.FetchError, "Windows-64bit-arm/run.exe was not built"):
            fp.check_built(self.dest, "arm64")

    def test_the_sdists_prebuilt_bootloader_does_not_pass_as_ours(self):
        # waf failed silently, or never ran: what is there is what shipped.
        with self.assertRaisesRegex(fp.FetchError, "prebuilt bootloader, not one compiled"):
            fp.check_built(self.dest, "x64")

    def test_a_tree_not_made_by_fetch_is_refused(self):
        os.unlink(os.path.join(self.dest, fp.PROVENANCE))
        self.build("Windows-64bit-intel", X64)
        with self.assertRaisesRegex(fp.FetchError, "was not made by `fetch`"):
            fp.check_built(self.dest, "x64")

    def _installed(self, subdir, files):
        site = os.path.join(self.tmp, "site", "PyInstaller")
        d = os.path.join(site, "bootloader", subdir)
        os.makedirs(d)
        for name, content in files.items():
            with open(os.path.join(d, name), "wb") as fh:
                fh.write(content)
        return site

    def test_installed_is_the_pinned_version_with_our_bootloader(self):
        built = self.build("Windows-64bit-arm", ARM64)
        files = {}
        for name in fp.BOOTLOADERS:
            with open(os.path.join(built, name), "rb") as fh:
                files[name] = fh.read()
        site = self._installed("Windows-64bit-arm", files)
        fp.check_installed(self.dest, "arm64", pyinstaller_dir=site, version="6.22.3")

    def test_installed_wrong_version_is_refused(self):
        self.build("Windows-64bit-intel", X64)
        with self.assertRaisesRegex(fp.FetchError, "installed PyInstaller is 6.0.0"):
            fp.check_installed(self.dest, "x64", pyinstaller_dir=self.tmp, version="6.0.0")

    def test_installed_with_a_different_bootloader_is_refused(self):
        self.build("Windows-64bit-intel", X64)
        site = self._installed("Windows-64bit-intel",
                               {n: pe(X64, b"wheel") for n in fp.BOOTLOADERS})
        with self.assertRaisesRegex(fp.FetchError, "is not the bootloader built in"):
            fp.check_installed(self.dest, "x64", pyinstaller_dir=site, version="6.22.3")


# The CLI and gen_pkg.sh --------------------------------------------------------------

class CliTest(unittest.TestCase):
    def _run(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-I", TOOL] + list(args), cwd=cwd,
                              capture_output=True, text=True, timeout=60)

    def test_version(self):
        self.assertEqual(self._run("version").stdout.strip(), "6.22.3")

    def test_check_built_on_a_missing_tree_fails_with_a_reason(self):
        with tempfile.TemporaryDirectory() as d:
            r = self._run("check-built", os.path.join(d, "nope"), "--arch", "x64")
        self.assertEqual(r.returncode, 1)
        self.assertIn("was not made by `fetch`", r.stderr)

    def test_an_unknown_arch_is_a_usage_error(self):
        self.assertEqual(self._run("check-built", "x", "--arch", "x86").returncode, 2)


@unittest.skipUnless(BASH, "needs bash")
class GenPkgGetPyinstallerTest(unittest.TestCase):
    """`gen_pkg.sh --get-pyinstaller` in a scratch copy, with the tool
    replaced by a stub that succeeds or fails, and curl/wget by stubs that
    fail the test if called."""

    def _run(self, tool_exit):
        d = tempfile.mkdtemp(prefix="pyi-gen-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        shutil.copy(os.path.join(ROOT, "gen_pkg.sh"), d)
        os.makedirs(os.path.join(d, "tools"))
        with open(os.path.join(d, "tools", "fetch_pyinstaller.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("import sys\nprint('stub', sys.argv[1:])\nsys.exit(%d)\n" % tool_exit)
        bin_dir = os.path.join(d, "bin")
        os.makedirs(bin_dir)
        for name in ("curl", "wget"):
            p = os.path.join(bin_dir, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho NETWORK >&2\nexit 99\n")
            os.chmod(p, 0o755)
        py = os.path.join(bin_dir, "python3")
        with open(py, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec %s \"$@\"\n" % sys.executable)
        os.chmod(py, 0o755)
        r = subprocess.run([BASH, os.path.join(d, "gen_pkg.sh"), "--get-pyinstaller"],
                           env={"PATH": bin_dir + ":/usr/bin:/bin", "HOME": d},
                           capture_output=True, text=True, timeout=60)
        return r, d

    def test_success_is_success(self):
        r, d = self._run(0)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("stub ['fetch', 'pyinstaller']", r.stdout)
        self.assertNotIn("NETWORK", r.stderr)

    def test_a_failed_fetch_fails_the_script(self):
        r, d = self._run(1)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("NETWORK", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "pyinstaller")))
        self.assertFalse(os.path.exists(os.path.join(d, "release.zip")))


# The workflow steps ----------------------------------------------------------------

def _job(name):
    ci = _read(".github", "workflows", "main.yml")
    start = ci.index("\n  %s:\n" % name)
    nxt = re.search(r"\n  [a-z0-9-]+:\n", ci[start + 1:])
    return ci[start: start + 1 + nxt.start()] if nxt else ci[start:]


def _step_run(job, step):
    text = _job(job)
    i = text.index("- name: %s\n" % step)
    body = text[i:]
    j = body.find("\n    - name:", 1)
    body = body if j < 0 else body[:j]
    run = body[body.index("run: |\n") + len("run: |\n"):]
    lines = []
    for line in run.splitlines():
        if line.startswith("      shell:"):
            break
        lines.append(line.strip())
    return [ln for ln in lines if ln]


class DevelopmentDocTest(unittest.TestCase):
    """The manual steps are pasted into an interactive Git Bash, where a bare
    `set -e` would stay set and close the window at the next failing command.
    So fail-fast lives in a subshell there; CI keeps its own."""

    def _snippet(self):
        doc = _read("docs", "development.md")
        start = doc.index("build the PyInstaller bootloader from source")
        block = doc[doc.index("```bash\n", start) + len("```bash\n"):]
        return block[:block.index("```")]

    def test_fail_fast_is_confined_to_a_subshell(self):
        lines = [ln.strip() for ln in self._snippet().splitlines() if ln.strip()]
        self.assertEqual(lines[0], "(")
        self.assertEqual(lines[1], "set -euo pipefail")
        self.assertEqual(lines[-1], ")")
        self.assertEqual(sum(ln == "set -euo pipefail" for ln in lines), 1)

    def test_it_runs_the_same_checked_sequence_as_ci(self):
        lines = [ln.strip() for ln in self._snippet().splitlines() if ln.strip()]
        self.assertEqual(lines[2:-1], _step_run("build-win64", "PyInstaller Bootloader")[1:])

    def test_ci_keeps_fail_fast(self):
        for job in WorkflowTest.JOBS:
            self.assertEqual(_step_run(job, "PyInstaller Bootloader")[0],
                             "set -euo pipefail")


class WorkflowTest(unittest.TestCase):
    JOBS = {"build-win64": "x64", "build-win64-legacy": "x64", "build-win-arm64": "arm64"}

    def test_each_windows_job_runs_the_checked_sequence(self):
        for job, arch in self.JOBS.items():
            with self.subTest(job=job):
                cmds = _step_run(job, "PyInstaller Bootloader")
                self.assertEqual(cmds[0], "set -euo pipefail")
                self.assertEqual(cmds[1], "./gen_pkg.sh --get-pyinstaller")
                self.assertEqual(cmds[2], "cd pyinstaller/bootloader")
                self.assertTrue(cmds[3].startswith("python ./waf "))
                self.assertTrue(cmds[3].endswith(" distclean all"))
                self.assertEqual(cmds[4], "cd ../..")
                self.assertEqual(
                    cmds[5], "python tools/fetch_pyinstaller.py check-built pyinstaller --arch %s" % arch)
                self.assertEqual(cmds[6], "pip install ./pyinstaller")
                self.assertEqual(
                    cmds[7], "python tools/fetch_pyinstaller.py check-installed pyinstaller --arch %s" % arch)
                self.assertEqual(len(cmds), 8)
                for c in cmds:
                    self.assertNotIn(";", c, "no ';' chaining: one command per line")
                    self.assertNotIn("||", c)

    def test_only_arm64_pins_the_waf_target_and_compiler(self):
        for job, arch in self.JOBS.items():
            waf = _step_run(job, "PyInstaller Bootloader")[3]
            with self.subTest(job=job):
                if arch == "arm64":
                    self.assertEqual(waf, "python ./waf --target-arch=64bit-arm "
                                          "--check-c-compiler=msvc distclean all")
                else:
                    self.assertEqual(waf, "python ./waf distclean all")

    def test_the_bootloader_step_runs_in_bash(self):
        for job in self.JOBS:
            text = _job(job)
            step = text[text.index("- name: PyInstaller Bootloader"):]
            step = step[:step.index("\n    - name:", 1)]
            with self.subTest(job=job):
                self.assertIn("shell: bash", step)

    def test_arm64_still_checks_its_inputs_and_its_output(self):
        self.assertIn("python tools/check_win_arch.py mpv-2.dll",
                      _job("build-win-arm64"))
        self.assertIn("python tools/check_win_arch.py --skip-interpreter "
                      "dist/JellyHomePlayer/JellyHomePlayer.exe", _job("build-win-arm64"))

    def test_the_bootloader_comes_before_the_main_build(self):
        for job in self.JOBS:
            text = _job(job)
            with self.subTest(job=job):
                self.assertLess(text.index("- name: PyInstaller Bootloader"),
                                text.index("- name: Main Build"))

    def test_the_tools_never_ship(self):
        for bat in ("build-win.bat", "build-win-arm64.bat", "build-win-dbg.bat"):
            self.assertNotIn("fetch_pyinstaller", _read(bat))
        self.assertNotIn("tools", _read("MANIFEST.in"))


if __name__ == "__main__":
    unittest.main()
