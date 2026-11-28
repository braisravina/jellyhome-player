#!/usr/bin/env python3
"""The pinned default shader pack: its identity, verification and installation.

Every packaging target bundles ``jellyfin_mpv_shim/default_shader_pack/``,
taken from a GitHub release archive of iwalton3/default-shader-pack. The
Debian build (``linux/build-deb.sh``) has pinned it by tag and by the SHA-256
of its extracted tree since it was first made reproducible. This module gives
``gen_pkg.sh`` -- which prepares the Windows, macOS and Flatpak builds -- the
same pin and the same identity check, instead of whatever release was
"latest" on the day.

**The pin lives in linux/build-deb.sh** (``PINNED_SHADER_PACK_TAG`` and
``PINNED_SHADER_PACK_TREE_SHA256``) and is read from there, so there is one
copy of it. Bump both together, after looking at the release.

**Why a tree hash rather than an archive hash.** GitHub generates the
``/archive/<tag>.zip`` on request and does not promise the bytes stay the same
(compression and metadata have changed before), so a SHA-256 of the zip could
start failing with nothing about the shaders changed. The tree hash covers
exactly what ships -- each file's path and content -- and nothing else. It is
the same function as build-deb.sh's: for every file in ``os.walk`` order
(directories and files sorted), ``relpath + NUL + sha256(content)``, all fed
into one SHA-256. Paths use "/" on every OS, so Windows agrees with Linux.

**Checked before anything is written.** ``install`` reads the archive's
entries into memory, refuses unsafe ones (absolute or ``..`` paths, links,
duplicates, more than one top-level directory, oversized content) and computes
the tree hash from the entries themselves. Only a match is extracted, into a
private directory next to the destination; that copy is hashed again and then
moved into place. A mismatch leaves the destination exactly as it was.

Usage::

    shader_pack.py pin                  # "<tag> <tree sha256>"
    shader_pack.py url                  # the archive URL for the pinned tag
    shader_pack.py check DIR            # exit 0 iff DIR is the pinned pack
    shader_pack.py install ARCHIVE DEST # verify ARCHIVE, then make DEST it

Exit status: 0 success, 1 verification failure, 2 usage or I/O error.
Standard library only, and no network access: downloading is the caller's.
"""

import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIN_SOURCE = os.path.join(ROOT, "linux", "build-deb.sh")
REPO = "iwalton3/default-shader-pack"
#: GitHub names the archive's single top-level directory after the repository
#: and the tag without its "v".
TOP_PREFIX = "default-shader-pack-"
#: Far above the real pack (65 files, about 6 MB) and far below anything that
#: could hurt a build machine.
MAX_FILES = 2000
MAX_TOTAL_BYTES = 64 * 1024 * 1024

_TAG = re.compile(r'(?m)^PINNED_SHADER_PACK_TAG="(v\d+\.\d+\.\d+)"$')
_TREE = re.compile(r'(?m)^PINNED_SHADER_PACK_TREE_SHA256="([0-9a-f]{64})"$')


class VerificationError(Exception):
    """The input is not the pinned shader pack, or is not safe to unpack."""


def read_pin(path=PIN_SOURCE):
    """``(tag, tree_sha256)`` from build-deb.sh. Raises if either is absent."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    tag, tree = _TAG.findall(text), _TREE.findall(text)
    if len(tag) != 1 or len(tree) != 1:
        raise VerificationError("%s must define PINNED_SHADER_PACK_TAG and "
                                "PINNED_SHADER_PACK_TREE_SHA256 exactly once"
                                % path)
    return tag[0], tree[0]


def archive_url(tag):
    return "https://github.com/%s/archive/%s.zip" % (REPO, tag)


def _walk_key(relpath):
    """Sort key giving ``os.walk``'s order with sorted names: a directory's
    files before its subdirectories, each group by name."""
    parts = relpath.split("/")
    return [(1, p) for p in parts[:-1]] + [(0, parts[-1])]


def _tree_hash(entries):
    """``entries``: iterable of ``(relpath, file_sha256_digest)``."""
    h = hashlib.sha256()
    for rel, digest in sorted(entries, key=lambda e: _walk_key(e[0])):
        h.update(rel.encode() + b"\0" + digest)
    return h.hexdigest()


def tree_sha256_of_dir(base):
    """The tree hash of a directory on disk. Refuses links, which a pack
    extracted by this module never contains."""
    if not os.path.isdir(base) or os.path.islink(base):
        raise VerificationError("%s is not a directory" % base)
    entries = []
    for dirpath, dirnames, filenames in os.walk(base):
        for name in dirnames + filenames:
            if os.path.islink(os.path.join(dirpath, name)):
                raise VerificationError("%s contains a link: %s"
                                        % (base, os.path.join(dirpath, name)))
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, base).replace(os.sep, "/")
            with open(path, "rb") as fh:
                entries.append((rel, hashlib.sha256(fh.read()).digest()))
    return _tree_hash(entries)


def _safe_members(zf):
    """``{relpath: ZipInfo}`` for the archive's files, relative to its single
    top-level directory, or VerificationError."""
    infos = zf.infolist()
    if len(infos) > MAX_FILES:
        raise VerificationError("archive has %d entries (limit %d)"
                                % (len(infos), MAX_FILES))
    tops, files, total = set(), {}, 0
    for info in infos:
        name = info.filename
        if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
            raise VerificationError("unsafe path in archive: %r" % name)
        parts = name.rstrip("/").split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise VerificationError("unsafe path in archive: %r" % name)
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise VerificationError("link in archive: %r" % name)
        if info.flag_bits & 0x1:
            raise VerificationError("encrypted entry in archive: %r" % name)
        tops.add(parts[0])
        if info.is_dir():
            continue
        if len(parts) < 2:
            raise VerificationError("file outside the top directory: %r" % name)
        rel = "/".join(parts[1:])
        if rel in files:
            raise VerificationError("duplicate entry in archive: %r" % name)
        total += info.file_size
        if total > MAX_TOTAL_BYTES:
            raise VerificationError("archive expands past %d bytes"
                                    % MAX_TOTAL_BYTES)
        files[rel] = info
    if len(tops) != 1 or not next(iter(tops)).startswith(TOP_PREFIX):
        raise VerificationError("archive must hold one %s* directory, has %s"
                                % (TOP_PREFIX, sorted(tops)))
    if not files:
        raise VerificationError("archive holds no files")
    return files


def verify_archive(archive, want_tree):
    """Read ``archive`` into memory and check it is the pinned pack.

    Returns ``{relpath: bytes}``; nothing is written to disk."""
    try:
        zf = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as e:
        raise VerificationError("%s is not a readable zip archive (%s); a "
                                "failed download saves an error page or "
                                "nothing" % (archive, e)) from e
    with zf:
        members = _safe_members(zf)
        data = {}
        for rel, info in members.items():
            # zlib.error is what a damaged deflate stream raises, and zipfile
            # lets it through unwrapped; it is a corrupt archive like the rest.
            try:
                content = zf.read(info)
            except (zipfile.BadZipFile, OSError, EOFError, zlib.error) as e:
                raise VerificationError("corrupt entry %r: %s"
                                        % (info.filename, e)) from e
            if len(content) != info.file_size:
                raise VerificationError("entry %r is truncated" % info.filename)
            data[rel] = content
    got = _tree_hash((rel, hashlib.sha256(c).digest())
                     for rel, c in data.items())
    if got != want_tree:
        raise VerificationError(
            "shader pack does not match its pinned hash\n"
            "       expected %s\n       got      %s" % (want_tree, got))
    return data


def install(archive, dest, want_tree):
    """Verify ``archive``, then replace ``dest`` with its contents.

    On any failure ``dest`` is left untouched and no partial copy remains."""
    data = verify_archive(archive, want_tree)
    parent = os.path.dirname(os.path.abspath(dest)) or "."
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".shader-pack-", dir=parent)
    try:
        tree = os.path.join(staging, "pack")
        for rel, content in data.items():
            path = os.path.join(tree, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(content)
        got = tree_sha256_of_dir(tree)
        if got != want_tree:  # what was written is what was checked
            raise VerificationError("extracted copy does not match: %s" % got)
        old = None
        if os.path.lexists(dest):
            old = os.path.join(staging, "old")
            os.rename(dest, old)
        os.rename(tree, dest)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv.pop(0) if argv else ""
    try:
        tag, tree = read_pin()
        if cmd == "pin" and not argv:
            print(tag, tree)
        elif cmd == "url" and not argv:
            print(archive_url(tag))
        elif cmd == "check" and len(argv) == 1:
            got = tree_sha256_of_dir(argv[0])
            if got != tree:
                print("%s is not shader pack %s (tree %s, expected %s)"
                      % (argv[0], tag, got, tree), file=sys.stderr)
                return 1
            print("%s is shader pack %s (tree sha256 verified)" % (argv[0], tag))
        elif cmd == "install" and len(argv) == 2:
            install(argv[0], argv[1], tree)
            print("default-shader-pack %s installed in %s (tree sha256 "
                  "verified)" % (tag, argv[1]))
        else:
            print(__doc__.split("Usage::")[1].split("Exit status")[0].rstrip(),
                  file=sys.stderr)
            return 2
    except VerificationError as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    except OSError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
