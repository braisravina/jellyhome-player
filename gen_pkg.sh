#!/usr/bin/env bash
# This script:
# - Checks the current version
# - Verifies all versions match and are newer
# - Downloads/updates web client
# - Downloads the pinned default-shader-pack (see tools/shader_pack.py)
# - Generates locales
# - Builds the python package

cd "$(dirname "$0")" || exit 1

function download_compat {
    if [[ "$AZ_CACHE" != "" ]]
    then
        download_id=$(echo "$2" | md5sum | sed 's/ .*//g')
        if [[ -e "$AZ_CACHE/$3/$download_id" ]]
        then
            echo "Cache hit: $AZ_CACHE/$3/$download_id"
            cp "$AZ_CACHE/$3/$download_id" "$1"
            return
        elif [[ "$3" != "" ]]
        then
            rm -r "$AZ_CACHE/$3" 2> /dev/null
        fi
    fi
    if [[ "$(which wget 2>/dev/null)" != "" ]]
    then
        wget -qO "$1" "$2"
    else [[ "$(which curl)" != "" ]]
        curl -sL "$2" > "$1"
    fi
    if [[ "$AZ_CACHE" != "" ]]
    then
        echo "Saving to: $AZ_CACHE/$3/$download_id"
        mkdir -p "$AZ_CACHE/$3/"
        cp "$1" "$AZ_CACHE/$3/$download_id"
    fi
}

function get_resource_version {
    curl -s --head https://github.com/"$1"/releases/latest | \
        grep -i '^location: ' | sed 's/.*tag\///g' | tr -d '\r'
}

# Both of these have a Python fallback because the Windows ARM64 CI runner has
# no MSYS2 userland. The other Windows jobs get unzip and msgfmt from the Git
# for Windows SDK, which has no usable aarch64 flavor -- so on that runner the
# GNU tools are simply absent. Neither loop below stops on a missing command,
# so without a fallback the ARM64 build would produce an installer with every
# locale empty rather than fail.

# Resolved on first use rather than up front, so that the paths not needing it
# still run on a machine without Python. "python3" is not on PATH under a stock
# Windows Python install; "python" and "py" are.
PYTHON=""
function find_python {
    if [[ "$PYTHON" != "" ]]
    then
        return 0
    fi
    for candidate in python3 python py
    do
        if command -v "$candidate" > /dev/null 2>&1
        then
            PYTHON="$candidate"
            return 0
        fi
    done
    echo "Error: no Python interpreter found on PATH." >&2
    return 1
}

function extract_zip {
    # $1: archive, $2: destination directory (must exist)
    if command -v unzip > /dev/null 2>&1
    then
        unzip "$1" -d "$2" > /dev/null
    else
        find_python && "$PYTHON" -m zipfile -e "$1" "$2"
    fi
}

function compile_po {
    # $1: .po file, $2: .mo file to write
    #
    # Filtered before either compiler sees it: Weblate keeps delivering
    # translations that RAISE when the app formats them, and neither
    # compiler notices -- msgfmt exits 0 and the entry lands in the .mo. The
    # filter marks those entries fuzzy in a throwaway copy, which both
    # compilers already exclude, so the string falls back to English and the
    # rest of the locale is untouched. See tools/po_lint.py.
    #
    # In front of BOTH compilers rather than in one of them, because
    # covering only the path this machine happens to take is this repo's
    # recurring defect shape (docs/do-not-fix.md).
    #
    # Fail closed: only the checked copy is ever compiled. No Python, a
    # check that fails, crashes or is killed, and a copy that is empty or
    # has lost entries all stop the build -- the old fallback compiled the
    # unchecked catalog with a warning, which shipped the crash. GNU msgfmt
    # needs no Python, so "no Python" used to mean "nothing checked at all".
    find_python || {
        echo "Error: cannot check $1 for crashing translations without" \
             "Python; not compiling it unchecked." >&2
        return 1
    }
    local filtered
    filtered="$(mktemp)" || return 1
    if ! "$PYTHON" "$(dirname "$0")/tools/po_lint.py" \
            --filter "$1" -o "$filtered" \
            || [ ! -s "$filtered" ] \
            || [ "$(grep -c '^msgid ' "$filtered")" \
                 != "$(grep -c '^msgid ' "$1")" ]
    then
        echo "Error: could not check $1 for crashing translations;" \
             "not compiling it unchecked." >&2
        rm -f "$filtered"
        return 1
    fi
    local status=0
    if command -v msgfmt > /dev/null 2>&1
    then
        msgfmt "$filtered" -o "$2" || status=$?
    else
        "$PYTHON" "$(dirname "$0")/tools/msgfmt.py" \
            "$filtered" -o "$2" || status=$?
    fi
    rm -f "$filtered"
    return "$status"
}

# Say which one compiled the catalogs. The two are meant to be
# indistinguishable in their output, which also makes it impossible to tell
# from a build log which of them ran -- and "the fallback is exercised in CI"
# is then a belief rather than an observation.
function report_po_compiler {
    if command -v msgfmt > /dev/null 2>&1
    then
        echo "Compiling translations with GNU msgfmt."
    else
        echo "Compiling translations with tools/msgfmt.py (no GNU msgfmt on PATH)."
    fi
}

if [[ "$1" == "--get-pyinstaller" ]]
then
    # The pinned sdist, verified before it is extracted: see
    # tools/fetch_pyinstaller.py. Any failure is this script's exit status,
    # so nothing after it (waf, pip install) runs on a bad download.
    find_python || exit 1
    "$PYTHON" tools/fetch_pyinstaller.py fetch pyinstaller || exit 1
    exit 0
elif [[ "$1" == "--gen-fingerprint" ]]
then
    (
        find_python > /dev/null && "$PYTHON" tools/fetch_pyinstaller.py version
        find_python > /dev/null && "$PYTHON" tools/shader_pack.py pin | cut -d ' ' -f 1
    ) | tee az-cache-fingerprint.list
    exit 0
fi

# Verify versioning
# Note: pyproject.toml derives the version dynamically from constants.py, so it
# is not checked here. constants.py is the single source of truth for the
# Python package; the Inno Setup and Flatpak appdata files must be kept in sync
# manually.
current_version=$(get_resource_version braisravina/jellyhome-player)
current_version=${current_version:1}
constants_version=$(cat jellyfin_mpv_shim/constants.py | grep '^CLIENT_VERSION' | cut -d '"' -f 2)
iss_version=$(grep '^#define MyAppVersion' "JellyHome Player.iss" | cut -d '"' -f 2)
appdata_version=$(grep 'release version="' jellyfin_mpv_shim/integration/io.github.braisravina.JellyHomePlayer.appdata.xml | \
    head -n 1 | cut -d '"' -f 2)

if [[ "$current_version" == "$constants_version" ]]
then
    echo "Warning: This version matches the current published version."
    echo "If you are building a release, the publish will not succeed."
fi

if [[ "$constants_version" != "$iss_version" ]]
then
    echo "Error: The release does not have the same version numbers in all files!"
    echo "Please correct this before releasing!"
    echo "Constants: $constants_version, ISS: $iss_version"
fi

# The appdata is Flathub's changelog, and pre-releases are not published there,
# so it is expected to lag behind a "pre" version rather than match it. It is
# still checked for a stable release, and a pre-release that *did* get an entry
# is flagged, since that entry would ship to Flathub with the next stable build.
if [[ "$constants_version" == *pre* ]]
then
    if [[ "$appdata_version" == "$constants_version" ]]
    then
        echo "Warning: The Flatpak appdata has a release entry for pre-release"
        echo "$constants_version. Pre-releases are not published to Flathub;"
        echo "remove the entry unless you mean to ship it."
    fi
elif [[ "$constants_version" != "$appdata_version" ]]
then
    echo "Error: The release does not have the same version numbers in all files!"
    echo "Please correct this before releasing!"
    echo "Constants: $constants_version, Flatpak: $appdata_version"
fi

# Generate translations. Read from a process substitution rather than a pipe so
# that a failure here stops the build: the loop body of a pipeline runs in a
# subshell, where "exit" ends only the subshell and the script goes on to
# package an installer with no translations in it.
report_po_compiler
while read -r file
do
    compile_po "$file" "${file%.*}.mo" || exit 1
done < <(find -iname '*.po')

# The language picker's list, from the same .po files that were just
# compiled. Regenerated here so a release always carries current
# completeness numbers; a source checkout carries whatever was last
# committed. Not fatal: an out-of-date list is a wrong percentage, not a
# broken build.
if find_python
then
    "$PYTHON" tools/gen_locale_index.py || \
        echo "Warning: could not regenerate the language index."
fi

# Download default-shader-pack: the release pinned in linux/build-deb.sh, never
# "latest". tools/shader_pack.py holds the identity check. An existing copy is
# kept only if it is exactly the pinned tree; anything else -- an older or newer
# release from a previous build, a partial copy, a local edit -- is replaced.
# The archive is verified before anything is extracted, so a corrupt or changed
# download (or AZ_CACHE entry) stops the build here rather than shipping.
find_python || exit 1
sp_pin=$("$PYTHON" tools/shader_pack.py pin) || exit 1
sp_version=${sp_pin%% *}
if [[ -e "jellyfin_mpv_shim/default_shader_pack" ]] && \
    "$PYTHON" tools/shader_pack.py check jellyfin_mpv_shim/default_shader_pack
then
    echo "Using the existing shader pack $sp_version."
else
    echo "Downloading shaders ($sp_version)..."
    sp_url=$("$PYTHON" tools/shader_pack.py url) || exit 1
    rm -f sp-release.zip
    download_compat sp-release.zip "$sp_url" "sp"
    if ! "$PYTHON" tools/shader_pack.py install sp-release.zip jellyfin_mpv_shim/default_shader_pack
    then
        rm -f sp-release.zip
        echo "Error: could not install shader pack $sp_version from $sp_url." >&2
        echo "Nothing else is tried: the pin lives in linux/build-deb.sh." >&2
        if [[ "$AZ_CACHE" != "" ]]
        then
            echo "If the archive came from AZ_CACHE, delete $AZ_CACHE/sp and retry." >&2
        fi
        exit 1
    fi
    rm -f sp-release.zip
fi

# Generate package
if [[ "$1" == "--install" ]]
then
    pip3 install .[all]
elif [[ "$1" != "--skip-build" ]]
then
    rm -r build/ dist/ .eggs 2> /dev/null
    mkdir build/ dist/
    echo "Building release package."
    python3 -m build > /dev/null
fi

