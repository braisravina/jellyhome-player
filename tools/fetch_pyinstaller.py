#!/usr/bin/env python3
"""Fetch the pinned PyInstaller source, and check the bootloader built from it.

The Windows installers are frozen with a PyInstaller whose bootloader is
compiled on the runner (the stock prebuilt one is on antivirus heuristic
lists). The source used to be "whatever GitHub's releases/latest redirected
to", fetched with an unchecked ``curl --head`` and a download that kept any
response body. When the redirect lookup returned no ``Location`` (a
rate-limited or failed request), the tag came back empty, the url became
``.../archive/.zip``, GitHub answered ``404 Not Found`` as plain text, and that
text was saved as the archive: unzip then reported "End-of-central-directory
signature not found", the extraction subshell failed, ``gen_pkg.sh`` still
exited 0, and the job stopped two commands later at ``cd pyinstaller/bootloader``.

Now:

* **Pinned.** One version, its sdist on PyPI, and the SHA-256 and size PyPI
  publishes for that file (pypi.org/pypi/pyinstaller/<version>/json) -- a
  record made by the upload, not by us, and the same one ``pip
  --require-hashes`` would check.
* **Fetched carefully.** HTTP errors fail. 404 and 403 are final; 429, 5xx,
  timeouts and dropped connections are retried a bounded number of times,
  honouring a short ``Retry-After``. A body of the wrong size is retried; one
  of the right size with the wrong hash is not -- that is a different file.
* **Checked before extraction.** Size, SHA-256, then every tar member: one
  ``pyinstaller-<version>/`` top directory, regular files and directories
  and links only, no absolute or ``..`` paths, and the files the next steps
  need (``bootloader/waf``, ``bootloader/wscript``, ``pyproject.toml``,
  ``hatch_build.py``, ``PyInstaller/__init__.py``). A link is accepted only
  if it resolves, inside the archive, to a regular file (see
  ``check_members``), and it is written out as a copy of that file: no link
  is ever created on disk, so nothing extracted can be redirected through one. Extraction goes to a private directory beside
  the destination, which is moved into place only when complete. The archive
  and the private directory are removed whether it worked or not.
* **Provenance in the log and the tree.** The url, version and hash are
  printed, and written to ``<dest>/JELLYHOME-SOURCE.txt`` together with the
  hashes of the prebuilt bootloaders the sdist shipped.
* **The build is checked, not assumed.** ``check-built`` confirms waf wrote
  ``run.exe`` / ``runw.exe`` for the expected architecture, that they are not
  the sdist's prebuilt files, and (through tools/check_win_arch.py's reader)
  that their PE machine type is right. ``check-installed`` confirms the
  installed PyInstaller is the pinned version carrying exactly those files.

Usage::

    fetch_pyinstaller.py version
    fetch_pyinstaller.py fetch DEST
    fetch_pyinstaller.py check-built DEST --arch x64|arm64
    fetch_pyinstaller.py check-installed DEST --arch x64|arm64

Exit status: 0 success, 1 failure (with the reason on stderr).
"""

import argparse
import hashlib
import http.client
import importlib.util
import os
import posixpath
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from typing import Callable, Optional

#: Pinned. Bump all four together, from pypi.org/pypi/pyinstaller/<v>/json
#: ("urls" -> the sdist's "digests"."sha256" and "size"), after reading the
#: release notes. 6.22.3 (uploaded 2026-09-12) supports Python 3.8-3.15, which
#: covers the 3.14 the Windows jobs use.
VERSION = "6.22.3"
URL = ("https://files.pythonhosted.org/packages/63/41/"
       "f90302845945abd4ed647933ff5ee7c6ac93983187be67f897b6cb613331/"
       "pyinstaller-6.22.3.tar.gz")
SHA256 = "05eb2f5615503e72939a7224d68b4aff572c6b0438ee4a17d0a4b481f399362d"
SIZE = 4437180

TOP = "pyinstaller-%s" % VERSION
#: Regular files the next steps need. 6.x builds with hatchling: there is no
#: setup.py, and pyproject.toml + hatch_build.py are what `pip install` runs.
REQUIRED = ("bootloader/waf", "bootloader/wscript", "pyproject.toml",
            "hatch_build.py", "PyInstaller/__init__.py")
#: How many links a link may pass through before it must reach a file.
MAX_LINK_HOPS = 8
PROVENANCE = "JELLYHOME-SOURCE.txt"

#: waf's output directory and the PE machine type, per target.
ARCHES = {
    "x64": ("Windows-64bit-intel", "x64"),
    "arm64": ("Windows-64bit-arm", "ARM64"),
}
BOOTLOADERS = ("run.exe", "runw.exe")

ATTEMPTS = 4
BACKOFF = (2, 5, 10)
MAX_RETRY_AFTER = 30
TIMEOUT = 60
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FetchError(Exception):
    pass


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _retry_after(err):
    try:
        value = int(err.headers.get("Retry-After", ""))
    except (TypeError, ValueError, AttributeError):
        return None
    return max(0, min(value, MAX_RETRY_AFTER))


def download(url, path, opener: Callable = urllib.request.urlopen,
             sleep: Callable[[float], None] = time.sleep,
             size=SIZE, sha256=SHA256, log=print):
    """Download ``url`` to ``path`` and verify it. On failure ``path`` does
    not exist afterwards."""
    last = None
    for attempt in range(1, ATTEMPTS + 1):
        wait = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
        try:
            with opener(url, timeout=TIMEOUT) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise FetchError("unexpected HTTP %s from %s" % (status, url))
                with open(path, "wb") as fh:
                    shutil.copyfileobj(response, fh, 1 << 20)
        except urllib.error.HTTPError as err:
            _remove(path)
            if err.code not in RETRYABLE_STATUS:
                raise FetchError("HTTP %s %s from %s; not retried"
                                 % (err.code, err.reason, url))
            last = "HTTP %s %s" % (err.code, err.reason)
            hinted = _retry_after(err)
            if hinted is not None:
                wait = hinted
        except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
            _remove(path)
            if isinstance(err, FileNotFoundError):
                raise
            last = "%s: %s" % (type(err).__name__, err)
        except FetchError:
            _remove(path)
            raise
        else:
            got = os.path.getsize(path)
            if got == size:
                digest = _sha256(path)
                if digest != sha256:
                    _remove(path)
                    raise FetchError(
                        "%s has SHA-256 %s, expected %s; refusing it (not "
                        "retried: the right size with the wrong content is "
                        "a different file)" % (url, digest, sha256))
                return
            _remove(path)
            last = "incomplete body: %d of %d bytes" % (got, size)
        if attempt < ATTEMPTS:
            log("attempt %d/%d failed (%s); retrying in %ds"
                % (attempt, ATTEMPTS, last, wait))
            sleep(wait)
    raise FetchError("could not download %s after %d attempts: %s"
                     % (url, ATTEMPTS, last))


def _remove(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _member_rel(name):
    """``name`` relative to the top directory, or FetchError."""
    if name.startswith("/") or "\\" in name or (len(name) > 1 and name[1] == ":"):
        raise FetchError("unsafe path in archive: %r" % name)
    parts = name.rstrip("/").split("/")
    if parts[0] != TOP or any(p in ("", ".", "..") for p in parts):
        raise FetchError("unexpected path in archive: %r" % name)
    return "/".join(parts[1:])


def _link_target(rel, m):
    """Where link member ``m`` (at ``rel``) points, relative to the top
    directory, or FetchError if that is outside it."""
    target = m.linkname
    if not target or target.startswith("/") or "\\" in target or \
            (len(target) > 1 and target[1] == ":"):
        raise FetchError("link %r has an unsafe target %r" % (m.name, target))
    if m.issym():
        # Relative to the link's own directory, as the OS would resolve it.
        joined = posixpath.join(posixpath.dirname(rel), target)
    else:
        # A hard link names another member by its archive path.
        if not target.startswith(TOP + "/"):
            raise FetchError("hard link %r points outside the archive: %r"
                             % (m.name, target))
        joined = target[len(TOP) + 1:]
    resolved = posixpath.normpath(joined)
    if resolved == "." or resolved.startswith("../") or resolved == "..":
        raise FetchError("link %r points outside the archive: %r"
                         % (m.name, target))
    return resolved


def check_members(tar):
    """Validate every member before anything is written.

    Returns ``(files, links, dirs)``: ``{relpath: TarInfo}`` of regular
    files, ``{relpath: relpath_of_the_regular_file_it_resolves_to}`` of
    links, and the set of directory entries.

    Directories and regular files are accepted as before. Symbolic and hard
    links are accepted only when the link, followed through any chain of
    other links in the archive (at most MAX_LINK_HOPS, no cycles), ends at a
    regular file of this archive inside the top directory. A link to a
    directory is refused, and so is any member whose path runs through a
    link, so no link can redirect where another member lands. Everything
    else (devices, FIFOs, unknown types) is refused."""
    files, links, dirs = {}, {}, set()
    for m in tar.getmembers():
        rel = _member_rel(m.name)
        if rel in files or rel in links or (rel in dirs and not m.isdir()):
            # A second member of the same name would replace the first --
            # a file swapped for a link, or the reverse -- after the check.
            raise FetchError("duplicate member in archive: %r" % m.name)
        if m.isdir():
            dirs.add(rel)
        elif m.isfile():
            files[rel] = m
        elif m.issym() or m.islnk():
            links[rel] = m
        else:
            raise FetchError("archive member is not a plain file, directory "
                             "or link: %r" % m.name)
    for rel in list(files) + list(links):
        parent = posixpath.dirname(rel)
        while parent:
            if parent in links or parent in files:
                raise FetchError("member %r is inside %r, which is not a "
                                 "directory" % (TOP + "/" + rel, TOP + "/" + parent))
            parent = posixpath.dirname(parent)
    resolved = {}
    for rel, m in links.items():
        seen, cur, member = [rel], rel, m
        for _hop in range(MAX_LINK_HOPS):
            cur = _link_target(cur, member)
            if cur in files:
                break
            if cur in seen:
                raise FetchError("link cycle in archive: %s"
                                 % " -> ".join(seen + [cur]))
            if cur in links:
                seen.append(cur)
                member = links[cur]
                continue
            if cur in dirs:
                raise FetchError("link %r points to a directory (%r); only "
                                 "links to files are accepted" % (m.name, cur))
            raise FetchError("link %r points to %r, which is not in the "
                             "archive" % (m.name, cur))
        else:
            raise FetchError("link %r passes through more than %d links"
                             % (m.name, MAX_LINK_HOPS))
        resolved[rel] = cur
    missing = [r for r in REQUIRED if r not in files]
    if missing:
        raise FetchError("archive lacks %s; it is not the PyInstaller source "
                         "these steps need" % ", ".join(missing))
    return files, resolved, dirs


def _extract(tar, files, links, dirs, root):
    """Write the checked members under ``root``: regular files from the
    archive, then each link as a copy of the file it resolves to. Never
    creates a link and never writes through one, so every path written is
    ``root`` joined with a name check_members accepted."""
    for rel in sorted(dirs):
        os.makedirs(os.path.join(root, *rel.split("/")) if rel else root,
                    exist_ok=True)
    for rel, m in files.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        src = tar.extractfile(m)
        assert src is not None  # a regular file always has data
        with src, open(path, "xb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        os.chmod(path, 0o755 if m.mode & 0o111 else 0o644)
    for rel, target in links.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(os.path.join(root, *target.split("/")), "rb") as src, \
                open(path, "xb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        os.chmod(path, 0o755 if files[target].mode & 0o111 else 0o644)


def _prebuilt_hashes(tar, files):
    out = {}
    for rel, m in sorted(files.items()):
        if rel.startswith("PyInstaller/bootloader/Windows-") and \
                os.path.basename(rel) in BOOTLOADERS:
            fh = tar.extractfile(m)
            assert fh is not None
            out[rel] = hashlib.sha256(fh.read()).hexdigest()
    return out


def fetch(dest, opener: Callable = urllib.request.urlopen,
          sleep: Callable[[float], None] = time.sleep, url=URL,
          size=SIZE, sha256=SHA256, log=print):
    dest = os.path.abspath(dest)
    if os.path.lexists(dest):
        raise FetchError("%s already exists; remove it first (it is not "
                         "replaced, so a previous build is never mixed in)"
                         % dest)
    parent = os.path.dirname(dest)
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".pyinstaller-src-", dir=parent)
    try:
        archive = os.path.join(staging, os.path.basename(url))
        log("PyInstaller %s source: %s" % (VERSION, url))
        download(url, archive, opener=opener, sleep=sleep, size=size,
                 sha256=sha256, log=log)
        log("sha256 %s verified (%d bytes)" % (sha256, size))
        try:
            with tarfile.open(archive, "r:gz") as tar:
                files, links, dirs = check_members(tar)
                prebuilt = _prebuilt_hashes(tar, files)
                _extract(tar, files, links, dirs, os.path.join(staging, TOP))
        # zlib.error: tarfile wraps a damaged deflate stream met while reading
        # a header, but not one met while skipping over a member's data.
        except (tarfile.TarError, EOFError, OSError, zlib.error) as err:
            raise FetchError("cannot read %s as a gzip tar: %s"
                             % (archive, err)) from err
        tree = os.path.join(staging, TOP)
        for rel in REQUIRED:
            if not os.path.isfile(os.path.join(tree, *rel.split("/"))):
                raise FetchError("%s missing after extraction" % rel)
        with open(os.path.join(tree, PROVENANCE), "w", encoding="utf-8") as fh:
            fh.write("PyInstaller %s\nurl %s\nsha256 %s\nsize %d\n"
                     % (VERSION, url, sha256, size))
            for rel, digest in prebuilt.items():
                fh.write("prebuilt %s %s\n" % (digest, rel))
        os.rename(tree, dest)
        log("extracted to %s" % dest)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _read_provenance(dest):
    path = os.path.join(dest, PROVENANCE)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        raise FetchError("%s is missing: %s was not made by `fetch`"
                         % (path, dest))
    if not lines or lines[0] != "PyInstaller %s" % VERSION:
        raise FetchError("%s is not PyInstaller %s source" % (dest, VERSION))
    prebuilt = {}
    for line in lines:
        if line.startswith("prebuilt "):
            _tag, digest, rel = line.split(" ", 2)
            prebuilt[rel] = digest
    return prebuilt


def _pe_machine(path):
    spec = importlib.util.spec_from_file_location(
        "check_win_arch", os.path.join(ROOT, "tools", "check_win_arch.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        return mod.pe_machine(path)
    except Exception as err:
        raise FetchError("%s: %s" % (path, err))


def check_built(dest, arch):
    """The bootloader waf just built, for ``arch``: present, compiled here
    (not the sdist's prebuilt copy) and of the right machine type.

    Returns ``{name: sha256}``."""
    subdir, machine = ARCHES[arch]
    prebuilt = _read_provenance(dest)
    out = {}
    for name in BOOTLOADERS:
        rel = "PyInstaller/bootloader/%s/%s" % (subdir, name)
        path = os.path.join(dest, *rel.split("/"))
        if not os.path.isfile(path):
            raise FetchError("%s was not built (waf failed, or built for "
                             "another target)" % rel)
        digest = _sha256(path)
        if prebuilt.get(rel) == digest:
            raise FetchError("%s is the sdist's prebuilt bootloader, not one "
                             "compiled here" % rel)
        found = _pe_machine(path)
        if found != machine:
            raise FetchError("%s is %s, expected %s" % (rel, found, machine))
        out[name] = digest
    return out


def check_installed(dest, arch, pyinstaller_dir: Optional[str] = None,
                    version: Optional[str] = None):
    """The installed PyInstaller is the pinned one carrying the bootloader
    built in ``dest``."""
    built = check_built(dest, arch)
    if pyinstaller_dir is None:
        import importlib

        # The interpreter pip installed into; tools/ is sys.path[0], so the
        # source tree beside it is not what this finds.
        PyInstaller = importlib.import_module("PyInstaller")
        pyinstaller_dir = os.path.dirname(os.path.abspath(PyInstaller.__file__))
        version = PyInstaller.__version__
    if version != VERSION:
        raise FetchError("installed PyInstaller is %s, expected %s"
                         % (version, VERSION))
    subdir = ARCHES[arch][0]
    for name, digest in built.items():
        path = os.path.join(pyinstaller_dir, "bootloader", subdir, name)
        if not os.path.isfile(path) or _sha256(path) != digest:
            raise FetchError("installed %s is not the bootloader built in %s"
                             % (path, dest))
    return built


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("version")
    sub.add_parser("fetch").add_argument("dest")
    for name in ("check-built", "check-installed"):
        p = sub.add_parser(name)
        p.add_argument("dest")
        p.add_argument("--arch", choices=sorted(ARCHES), required=True)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "version":
            print(VERSION)
        elif args.cmd == "fetch":
            fetch(args.dest)
        elif args.cmd == "check-built":
            for name, digest in check_built(args.dest, args.arch).items():
                print("built %s %s (%s, compiled here)" % (name, digest, args.arch))
        else:
            for name, digest in check_installed(args.dest, args.arch).items():
                print("installed PyInstaller %s with %s %s"
                      % (VERSION, name, digest))
    except FetchError as err:
        print("error: %s" % err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
