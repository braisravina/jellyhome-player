#!/usr/bin/env python3
"""Print the version each package format needs, derived from constants.CLIENT_VERSION.

``jellyfin_mpv_shim/constants.py:CLIENT_VERSION`` is the one place the version is written. Every build script asks
this tool for its own spelling of it instead of keeping a copy, so a bump is one edit and the platforms cannot drift:

    python3 -I tools/version_forms.py FORM
    python3 -I tools/version_forms.py --write-iss PATH

FORM is one of:

``app``         the version as written: ``--version``, the User-Agent, artifact names, the Inno Setup AppVersion.
``deb``         the Debian upstream version (the build adds the revision): a pre-release becomes ``3.3.0~rc1``, so
                it sorts BELOW ``3.3.0``. Without the tilde dpkg puts ``3.3.0rc1`` above ``3.3.0``.
``windows``     four numbers for the Windows version resources: ``X.Y.Z.N``.
``mac-short``   CFBundleShortVersionString: three integers, ``X.Y.Z``, and nothing else.
``mac-bundle``  CFBundleVersion, the build number macOS orders copies of the app by: one integer.
``check``       print nothing; the exit status says whether CLIENT_VERSION is a version this tool can package.

``--write-iss PATH`` writes the Inno Setup ``#define``s that "JellyHome Player.iss" includes.

Accepted versions are ``X.Y.Z`` and the pre-releases ``X.Y.ZrcN`` and ``X.Y.ZpreN`` (``pre`` is PEP 440's other
spelling of ``rc``, used by the 3.0.0 pre-releases). Anything else -- alphas, betas, post and dev releases, local
versions, a missing patch number -- is refused rather than given a guessed mapping: the numeric forms have to keep
every pre-release below its own release on every platform, and that is only worked out for these.

Ordering inside one X.Y.Z, used by the numeric forms: a pre-release N is ``N`` (1-998) and the final release is
999, so ``rc1 < rc2 < ... < final < next release's rc1``. Windows puts it in the fourth field (``3.3.0.999``,
``3.3.0.1``). macOS allows CFBundleVersion only up to three integers and the short version exactly three, so the
build number is the whole tuple as one integer: ``((X * 1000 + Y) * 1000 + Z) * 1000 + N``, ``3003000999`` for
3.3.0. It is never shown as the version; Finder and About show CFBundleShortVersionString.

Self-contained on purpose (no import of the package): it runs on the build machines before anything is installed,
under ``python -I``.
"""

import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONSTANTS = os.path.join(ROOT, "jellyfin_mpv_shim", "constants.py")

_CONSTANT_RE = re.compile(r'^CLIENT_VERSION\s*=\s*"([^"]*)"\s*(?:#.*)?$', re.M)
#: ASCII digits only, matched against the whole string (fullmatch): "$" alone would let a trailing newline through,
#: and "\d" would accept other scripts' digits, which int() then quietly converts.
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:(rc|pre)([1-9][0-9]*))?")

#: The final release's place after its own pre-releases, and so one more than the highest pre-release number.
FINAL = 999
#: Each of X, Y and Z: the macOS build number gives each three digits, Windows allows up to 65535.
MAX_PART = 999

FORMS = ("app", "deb", "windows", "mac-short", "mac-bundle", "check")


class VersionError(ValueError):
    pass


def read_client_version(path=CONSTANTS):
    """CLIENT_VERSION as written in constants.py, read as text (the file is never imported)."""
    with open(path, encoding="utf-8") as fh:
        found = _CONSTANT_RE.findall(fh.read())
    if len(found) != 1:
        raise VersionError("%s: expected exactly one CLIENT_VERSION = \"...\" line, found %d" % (path, len(found)))
    return found[0]


def split(version):
    """(X, Y, Z, label, N) for an accepted version; label and N are None for a final release."""
    m = _VERSION_RE.fullmatch(version)
    if m is None:
        raise VersionError(
            "CLIENT_VERSION %r is not X.Y.Z, X.Y.ZrcN or X.Y.ZpreN; the package formats are only defined for "
            "those (see tools/version_forms.py)" % version)
    x, y, z = (int(m.group(i)) for i in (1, 2, 3))
    label, n = m.group(4), (int(m.group(5)) if m.group(5) else None)
    for part in (x, y, z):
        if part > MAX_PART:
            raise VersionError("CLIENT_VERSION %r: each of X, Y and Z must be at most %d" % (version, MAX_PART))
    if n is not None and n >= FINAL:
        raise VersionError("CLIENT_VERSION %r: a pre-release number must be below %d" % (version, FINAL))
    return x, y, z, label, n


def ordinal(version):
    """The version's place among the builds of its X.Y.Z: N for pre-release N, FINAL for the release."""
    n = split(version)[4]
    return FINAL if n is None else n


def form(version, name):
    x, y, z, label, n = split(version)
    if name in ("app", "check"):
        return version
    if name == "deb":
        return "%d.%d.%d" % (x, y, z) + ("" if label is None else "~%s%d" % (label, n))
    if name == "windows":
        return "%d.%d.%d.%d" % (x, y, z, ordinal(version))
    if name == "mac-short":
        return "%d.%d.%d" % (x, y, z)
    if name == "mac-bundle":
        return str(((x * 1000 + y) * 1000 + z) * 1000 + ordinal(version))
    raise VersionError("unknown form %r (one of: %s)" % (name, ", ".join(FORMS)))


def iss_defines(version):
    """The Inno Setup include: the text version for AppVersion, the numeric one for the version resources."""
    return (
        "; Generated by tools/version_forms.py from jellyfin_mpv_shim/constants.py. Do not edit or commit.\n"
        '#define MyAppVersion "%s"\n'
        '#define MyAppNumericVersion "%s"\n' % (form(version, "app"), form(version, "windows"))
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("form", nargs="?", choices=FORMS)
    parser.add_argument("--write-iss", metavar="PATH", help="write the Inno Setup version include to PATH")
    parser.add_argument("--constants", default=CONSTANTS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if (args.form is None) == (args.write_iss is None):
        parser.error("give either a FORM or --write-iss PATH")
    try:
        version = read_client_version(args.constants)
        if args.write_iss:
            text = iss_defines(version)
            os.makedirs(os.path.dirname(os.path.abspath(args.write_iss)), exist_ok=True)
            with open(args.write_iss, "w", encoding="utf-8") as fh:
                fh.write(text)
            return 0
        value = form(version, args.form)
    except (OSError, VersionError) as e:
        print("version_forms.py: error: %s" % e, file=sys.stderr)
        return 1
    if args.form != "check":
        print(value)
    return 0


if __name__ == "__main__":
    sys.exit(main())
