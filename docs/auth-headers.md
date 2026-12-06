# Where the access token may go

The Jellyfin access token authenticates every request this client makes. mpv
makes some of them on our behalf — the stream, and every external subtitle
sidecar — and there are two ways to give it the credential:

- **`Authorization: MediaBrowser Token="…"`**, via mpv's `http-header-fields`,
  given as the loaded file's **own** option (section 2c). The scheme that is
  *not* gated behind `EnableLegacyAuthorization`, and the one that keeps the
  token out of `ps` output and out of every proxy log in the path.
- **`?ApiKey=…`** in the URL. `ApiKey`, not `api_key`: the server reads both
  in the same place, but `api_key` is gated on `EnableLegacyAuthorization`,
  off by default from Jellyfin v12.

Everything awkward here follows from one fact: **mpv has no per-URL header.**
`http-header-fields` applies to every request mpv makes while it is in force.
The player no longer puts the header in the global, persistent option -- mpv
is not re-created between queue items, so that one outlived the item it was
set for (F57, section 2c) -- and empties any global value inherited from the
user's configuration when each mpv is built (section 2g). It gives the header as a **per-file** option instead, in
force for one file: that file's stream and every sidecar added while it plays.
That scope is still wider than one URL, which is why decisions A and B below
exist.

The tables below are enforced by `tests/test_auth_header_truth_table.py`.

## 1. Two decisions, at two times

| | Where | When | Asks |
|---|---|---|---|
| **A** | `_decide_auth_header` (`player.py`) | before the URL is built | may mpv hold our header at all? |
| **B** | the `same_origin` check in `play()`, and for subtitles `_refuse_header_for_negotiated_subtitles` in `get_playback_url` | after PlaybackInfo | do the media and every subtitle mpv may fetch actually come from us? |

Neither can move. A has to precede the URL because `_get_url_from_source`
needs to know whether the URL must carry a token itself. B has to follow it
because the stream's host does not exist until PlaybackInfo has run.

Both are only **decisions**. Neither touches mpv; the outcome reaches mpv
once, with the file, when `_play_media` loads it (`_auth_header_for_load`,
`_load_file`; section 2c).

## 2. Decision A — is the header installed?

Every row after the first answers "no". A "no" is a file loaded **without** a
per-file header, so the previous item's header -- its own file's option -- is
not in force for it, and there is nothing to clear: the global option never
holds it. (Under the old global write every "no" had to clear it explicitly;
forgetting to was a leak.)

| Condition | Installed | Why |
|-----------|-----------|-----|
| all clear | yes | the ordinary case |
| mpv is not alive | no | the handle is dead and `_ensure_mpv` re-creates it moments later. Kept as a "no" although the decision writes nothing: a URL carrying its own token does not depend on the rebuilt handle taking an option. `_auth_header_for_load` answers "no" for a dead handle too |
| no client | no | a half-built client must answer "no header", not `AttributeError` out of a start |
| the header cannot be built | no | same |
| the header carries no `Token=` | no | an unauthenticated probe. Claiming success would strip a URL that needs one |
| the item has a **foreign subtitle host** | no | even per file, the header covers every `sub-add` made while the file plays: mpv would send our token to whoever hosts that subtitle (measured, T3b in section 2d). There is no per-URL header option, so the only safe answer is not to give the file one |
| mpv rejects the per-file `loadfile` | no | learnt only at the load, after the URL was built without a token. An mpv older than 0.38 rejects the command's shape synchronously, before anything is loaded (section 2f), and `_load_file` falls back: `Video.authorize_url` puts `ApiKey` into our own stream URL and `reauthorize_sidecars` into our own sidecars, then the file is loaded plainly. Anything on another origin is left alone. **Never the global option** |
| mpv accepts the command but not the option | -- | fails closed, not over: mpv applies per-file options when the file starts, and one it cannot apply is a warning, not an error. The file then opens with no credential at all and the server answers 401. Measured with a misspelt option name on mpv 0.40; not reachable with `http-header-fields` itself, which every supported mpv has |

`foreign_subtitle_hosts()` reads each subtitle's **`Path`**, not its
`DeliveryUrl`, because this has to be answerable before PlaybackInfo. The
server sets `IsExternalUrl` exactly when `Path` is already an absolute
`http(s)` URI (`StreamInfo.cs:1264-1274`), so the same test on `Path` is the
honest pre-check. Both sides fail closed, and they have to, because only one of them can. A
raise that escapes the check is caught by `_decide_auth_header`, which then
answers "foreign". A failure *inside* it — `auth.server` unparseable, or a
malformed port — never reaches the caller at all, so the function answers
`{"unknown"}` itself. Returning an empty set there reads to the caller as
"nothing foreign", and it installs the header: the one shape where a guard
above cannot help, whatever the caller does.

**`IsExternalUrl` does not mean "third party."** It means the path was
absolute, which is often the same host (a plugin, a co-located file server)
and sometimes not, and the DTO does not say which. So the test everywhere in
this codebase is the origin, never the flag: `utils.same_origin`, one
implementation, used by the player, the sync downloader **and
`foreign_subtitle_hosts`** — which for a long time kept its own copy of the
tuple comparison while this paragraph claimed otherwise.

That copy is why the port rule is worth stating: an origin compares
scheme, host and port, and **a port the URL does not spell out is the
scheme's default**. Comparing raw ports made `https://host` and
`https://host:443` two origins, so a sidecar on our own server, written with
its port, was ruled foreign — which refuses the header *and* makes
`reauthorize_sidecars` skip it, leaving that URL with no credential of any
kind. `tests/test_auth_header_truth_table.py` pins the two against each
other, so a second copy fails the suite rather than the invariant.

## 2b. Decision B for subtitles — the negotiated map

Decision A reads the *item*. What `sub-add` fetches is `video.subtitle_url`,
which `map_streams` builds from the *negotiated* source, and the two need not
agree: PlaybackInfo can name a subtitle the item did not list, or listed
without a `Path` (a source a plugin adds at playback time, a live stream).
Decision A cannot see those, so the header went out to that host (F57, G1).

So the final map is asked again, by `negotiated_foreign_subtitle_hosts`, after
every `map_streams` in `get_playback_url` and **before**
`_get_url_from_source`. The order is the point: a direct-stream URL is built
without `ApiKey` while `auth_via_header` is set, so a refusal that came after
the URL would leave our own stream with no credential. Refusing first lets the
URL take its token the ordinary way; `play()` then sees the decision has
changed to "no", and the file is loaded without a per-file header.

The test is the same `utils.same_origin` as everywhere else, and it fails
closed: a URL that is malformed, empty, relative, not a string, carries a bad
port, or cannot be compared with an unreadable server address counts as
foreign. So does a plain local path — an offline copy's sidecars — which
costs nothing there, since the stream is a local file that needs no
credential either, and keeps "how would mpv resolve this?" out of a decision
about where a token may go.

`play()` also asks the same question of the finished URL as a safety net, for
a `get_playback_url` that skipped the check (a subclass, a stub). There the
URL is already built, so the net fails closed and may cost a 401; a leaked
token is not recoverable.

## 2c. How it reaches mpv — with the file, under `_lock`

Decisions A and B run in `play()`, outside `_lock`, before the start has
committed to anything: PlaybackInfo can still fail, the user can still
cancel, and another start can still overtake this one. Meanwhile the item
being replaced **is still playing** (a start is a hand-over), and it is
relying on the header in force for it -- a subtitle it adds later is fetched
with it.

`play()` used to write the global option there, and so (F57):

- **G2.** A start that raised (a failed PlaybackInfo) or was cancelled left
  its header installed under the item still playing. If that item's subtitle
  was on another host -- the very reason its own header had been withheld --
  picking that subtitle sent our token there.
- **G3.** Two overlapping starts: the second installed its header while the
  first, withheld for the same reason, was still loading.

Moving the global write into `_play_media`, under `_lock`, fixed both
(c1e18ed7), and left a third:

- **The asynchronous `sub-add`.** mpv's worker reads `http-header-fields`
  when it opens the connection, which is usually *after* `command_async` has
  returned. A foreign sidecar the playing item queued just before the next
  load wrote the global header went out with that header: 200 of 200 on
  libmpv and 199 of 200 on jsonipc, measured. `loadfile` aborts only
  requests not yet sent, and a request that has gone has sent its headers.

**So the global option never carries the header now** (its only write is the
startup clear, an empty list, section 2g). `_play_media` calls
`_auth_header_for_load` (pure: the `Authorization` line, or None and a URL
that carries its own token) and hands the header to mpv inside that file's
own load, `_load_file`:

    loadfile <url> replace -1 http-header-fields=%<bytes>%<value>

mpv applies a per-file option when the file **starts** and restores the
global value when it ends. A request queued for the previous file opens with
the previous file's answer however the two interleave, and the new file's
stream and its own sidecars get the header. Nothing has to be cleared,
because nothing global was set.

The value is escaped for both of mpv's list parsers (`per_file_header_option`):
the option is a string list split on commas, and the Authorization header is
full of them (`Client="…", Device="…", …`). Each comma is preceded by a
backslash, which mpv drops; the `%<bytes>%` prefix makes the key-value layer
take the rest verbatim. The count is UTF-8 bytes -- a device name can be
anything. Checked byte for byte against real mpv with commas, quotes, a
backslash before a comma and non-ASCII in the values.

`_play_media` still does this after `_ensure_mpv` (so on the handle that will
load the URL, a re-created one included) and only once the start has got as
far as replacing what is playing. G2 and G3 stay fixed for the same reason as
before: a start that never reaches a load gives mpv nothing, and loads are
serialised with each other and with the subtitle paths by `_lock`. No lock
was added.

**What `_lock` still has to guarantee.** A per-file header covers a `sub-add`
issued *after* its `loadfile`, even one meant for the old item (T4a in
section 2d). The old item's sidecar adds are all issued under `_lock`
(`_add_external_sub`), which `_play_media` holds from before the load until
the new item is the playing one, so none can be issued in that window; one
that lands late is dropped by its epoch.

Tests: `tests/test_per_file_auth.py` (the encoding, the exact command, the
fall-backs, and a source-level check that nothing in the package writes the
global option); `tests/test_auth_header_lifecycle.py` (that `play()` gives mpv
nothing on any path, G2 and G3); `tests/integration/test_auth_header_at_load.py`
(the real `_play_media` against the journaled fake); and
`tests/integration/test_realmpv_perfile_auth.py` (against a real mpv, per
backend: the exact header on our stream and sidecar, nothing to a foreign
sidecar, the queued-sidecar race with a control that shows the old write
leaking, and the pre-0.38 fall-back).

## 2d. Status of F57, and what is not settled

**Remediated and regression-tested:** G1 (section 2b), G2 and G3 (section
2c), the asynchronous `sub-add` (section 2c), the yt-dlp fallback (section
2e), and a global header inherited from `mpv.conf` or startup options
(section 2g). That is a claim about those paths. It is **not** a claim that
every way the token could reach another host is closed. **F57 stays open
until redirects are handled.**

**Measured 2026-12-04** with the player's own `_auth_header_for_load`,
`_load_file` and `_disable_ytdl_fallback` against real mpv 0.40 / FFmpeg 7.1,
offline (loopback only, no route out), synthetic token, two local origins.
500 rounds of the original interleaving on each backend (libmpv / jsonipc):

| Check | Result |
|---|---|
| T4: foreign `sub-add` queued, then at once the next file's load with its per-file header | 0 of 274 / 0 of 203 foreign requests carried any `Authorization`; 500 of 500 next-file requests carried exactly ours, on both |
| T4c control: the same with the old global write | 49 of 49 / 95 of 95 carried it |
| T4s: foreign sidecar already in flight at the header load | no `Authorization` |
| T1: our stream and our sidecar | the header byte for byte, real-shaped (commas, quotes, non-ASCII) |
| T2: a seek that reopens the stream (Range request) | authenticated |
| T3: foreign sidecar on a header-less file | nothing |
| T3b: foreign sidecar on a header-bearing file | **carried it** -- why decisions A and B stay |
| T4a: foreign `sub-add` issued *after* the header load | carried it (1 of 1 / 9 of 9) -- why the old item's adds must stay under `_lock` (section 2c) |
| T5: header load that fails (401), or is stopped at once; then a plain load and a foreign sidecar | nothing; global option still empty |
| T6: two loads back to back, both orders | each file got its own answer; foreign sidecar after: nothing |
| T7: retry, item change, EOF under keep-open then a sidecar | each its own answer; the EOF sidecar still authenticated |
| T8: the pre-0.38 argument shape | rejected synchronously; fell back to `ApiKey` in our URL; global option never set |
| T9: yt-dlp hook with `_disable_ytdl_fallback` | never ran, header or fall-back |

Every other row held on both backends. Raw results and the harness:
`~/jh-release-baseline-107c98b4/f57-perfile/`.

**Confirmed and not remediated:**

- **Redirects followed by mpv.** A header set through `http-header-fields` --
  global or per-file alike -- is re-sent to the redirect target whatever its
  origin: a different port or a different host name, for the stream and for
  `sub-add`. Every file the header is given to is same-origin, so reaching
  another host needs our server, or a reverse proxy in front of it, to
  redirect there. A token in the URL (`ApiKey=`) is not carried by mpv to the
  target; it arrives there only if the redirect's `Location` itself contains
  it (a proxy echoing the original URL into `?rd=`, for instance).
  `stream-lavf-o=max_redirects=0` stops it but also fails same-origin
  redirects. The requests this client makes itself are not affected:
  `requests` drops `Authorization` on a redirect to another host, a port
  change or https-to-http.

**Outside what the player controls:**

- **The user's own auto-profiles and scripts.** A `http-header-fields` in the
  plain `mpv.conf` or a startup option is emptied when mpv is built (section
  2g). Anything that sets it *later* is not: an auto-profile or a script
  re-applies it at every file load, over our per-file header, and it then
  goes to every host, foreign subtitles included (measured, section 2g). A
  user script also runs inside the same mpv: it can read the per-file value
  while the file plays, add sidecars of its own (which get the file's
  header), or turn `ytdl` back on. These are the user's own code and
  configuration.
- **mpv's own log.** At `debug` mpv logs the `loadfile` command, options
  included, so the token is in that line -- as it was in the property write
  before (measured on both backends: 2 lines per load, 1 for the old write).
  `log_utils` redacts both forms (`Token="…"` and its escaped form) when log
  sanitising is on. An mpv `log-file` set in the user's `mpv.conf` is not
  ours to redact.

## 2e. mpv's yt-dlp fallback is switched off

mpv's built-in `ytdl_hook` runs `yt-dlp` on any `http(s)` URL mpv fails to
open, with the URL on its command line. With the header off, our stream URL
carries `ApiKey=`, so a failed load put the token in a subprocess's argv,
readable by any local user, and had yt-dlp request it again. Measured on
mpv 0.40 with a stand-in yt-dlp that recorded only whether the token was in
its arguments: it was.

`PlayerManager._disable_ytdl_fallback` writes `ytdl=no` on every new mpv
handle (`_configure_new_mpv`), before anything is loaded into it. Nothing the
app plays needs the hook: remote trailers open in the browser.

**A runtime write, because the construction option is not reliable.** The
player constructs mpv with `config=yes`. On libmpv the user's `mpv.conf`
overrides construction options, so `ytdl=yes` there beat a construction
`ytdl=no`; jsonipc passes construction options on mpv's command line, which
beats `mpv.conf`. A write after construction lands after `mpv.conf` on both
and unloads the hook. Measured on both backends with a user `mpv.conf` saying
`ytdl=yes`, and with an auto-profile turning it back on when a file loads: the
stand-in never ran, while HTTP playback, a same-origin sidecar and a local
file all still played.

What it does not cover, and is known not to:

- **A user script or `input.conf` binding that turns `ytdl` back on** while
  mpv is running. Those run the user's own code, inside the same mpv, and
  are theirs to configure.
- **A write mpv refuses, or a handle that still reports `ytdl` on**, is
  logged as a warning and playback goes on. The protection is not claimed in
  that case, but it is not enforced either: a start is not refused over it.
- **Measured only on mpv 0.40, on Linux** (libmpv and the external-mpv
  backend). The mpv builds packaged for Windows and macOS have not been
  tested against it yet.

## 2f. Supported mpv versions

`loadfile`'s options argument has been there for many releases; mpv 0.38
inserted an `index` argument before it. The player sends the 0.38 shape
(`replace -1 <options>`).

| Package | mpv | Per-file header |
|---|---|---|
| Debian `.deb` | the system's `libmpv2 (>= 0.38)`; Debian 13 has 0.40.0 | yes; measured on 0.40.0 |
| Flatpak | mpv master `182fa6ca` (after 0.41.0) | yes by version; not measured |
| Windows | shinchiro's build of the same `182fa6ca` | yes by version; not measured |
| macOS | upstream 0.41.0, always the external (jsonipc) backend | yes by version; not measured |
| An mpv the user supplies (external backend) | anything | 0.38+: yes. Older: below |

**Older than 0.38.** Not measured -- no older mpv is available offline here.
By mpv's argument order the `-1` lands where the options belong and the
options are one argument too many, which mpv rejects synchronously, as a 0.40
mpv rejects the pre-0.38 shape (T8). `_load_file` then falls back to
`ApiKey` in our own URL -- decision A's ordinary "no" -- and **never** to the
global option. Were an older mpv instead to accept the command and ignore the
options, the file would open with no credential and fail with a 401: closed,
not open. The libmpv backend needs 0.38 anyway: python-mpv 1.0.8's `play()`
does nothing on an older mpv.

## 2g. Inherited global headers are emptied when mpv is built

The player never gives the global `http-header-fields` a credential, but the
user can: a `http-header-fields=` line in `mpv.conf`, or the same option at
startup. mpv sends that global value with **every** request for a file loaded
without a per-file header of ours -- a decision-A "no", whose subtitles are on
another host by definition -- so a credential the user configured went to
those hosts. (Before per-file loading, the player's write at every load
overwrote it, so this is a regression the per-file change would have
introduced on its own.)

So `_clear_inherited_headers` empties it, once per mpv, and reads it back:

- **When:** in `_configure_new_mpv`, beside `_disable_ytdl_fallback` -- after
  construction, so after `mpv.conf` and the startup options are applied on
  both backends (the ordering section 2e measured), and before the handle is
  published, so before anything can be loaded. Every mpv goes through there:
  the first, an idle-quit re-creation, a crash re-creation, and every jsonipc
  connection -- a new mpv process, or, with `mpv_ext_start` off, a new
  connection to an mpv the user started (whose runtime value is emptied too;
  their `mpv.conf` is never touched). Verification is per handle
  (`_headers_cleared_on`), so a new mpv is not covered by its predecessor's.
- **The only write of the global option**, and only ever an empty list.
  `tests/test_per_file_auth.py` fails on any other write anywhere in the
  package, and on a clear moved after the handle is published.
- **Fail closed.** If the write is rejected, the value cannot be read, or it
  reads back non-empty, the handle is not recorded as cleared and
  `_play_media` loads nothing into it: the start is reported as an ordinary
  failed load ("mpv kept HTTP headers from its configuration"). The values
  are never logged -- they may be the user's credentials. Compatibility: the
  option has been a string list in every mpv this player supports, both
  bindings write `[]` natively, and a dead connection already fails the
  build, so the refusal is expected only when something re-sets the option
  between the write and the read.
- **What it costs.** A header the user set globally for a reverse proxy no
  longer reaches our server on header-less files. That is what the previous
  per-load overwrite did as well; nothing the player ships sets the option.

**Measured 2026-12-04**, real mpv 0.40, both backends, loopback only,
synthetic credentials (`tests/integration/test_realmpv_perfile_auth.py`,
`InheritedHeadersOnRealMpvTest`, and the harness in
`~/jh-release-baseline-107c98b4/f57-perfile/`):

| Case | Without the clear | With it |
|---|---|---|
| `mpv.conf` header; our header-less file, its foreign subtitle | both got the user's `Authorization` | nothing to either |
| Startup-option header; same | both got it | nothing to either |
| Either; a file with our header, our subtitle | ours (the per-file value replaces the global) | ours |
| Either; a header-less file after it | the user's again | nothing |
| Previous item's queued foreign sub-add, then our header load (10 rounds) | -- | no `Authorization` at all |
| A second mpv built after the first was cleared | carries the user's header until its own clear | cleared on its own |

**What the clear cannot cover** -- configuration and code that act *after*
initialisation, measured with the same harness, identical on both backends:

| User configuration | Effect |
|---|---|
| Auto-profile (`profile-cond=…` with `http-header-fields=`), with or without `profile-restore=copy` | applied at every file load, as a **global** write: the user's header replaces ours on our own stream (a 401 or the user's own credential to our server) and goes to every foreign subtitle. Our token never ended up in the global value |
| Script setting it at every `start-file` | the same |
| Script setting it once at its own load | landed before the clear; cleared, nothing leaked |
| Script that puts the value back whenever it changes | the read-back passed (the script answers asynchronously) and the user's header then went everywhere |
| Script that only reads the option while our file plays | sees our header (that is per-file scope; scripts run inside mpv) |

These are the user's own configuration and code, running inside mpv with the
same access the player has; the player does not try to police them.

## 3. The invariant across both

> **If mpv is not carrying our header, our own same-origin sidecar URLs must
> carry a token themselves.**

`map_streams` builds a sidecar URL from its `DeliveryUrl` and deliberately
adds no token, on the assumption the header will cover it. So every path that
ends with the header off strands those URLs with no credential at all — a 401
and no captions.

This is stated once, on the *outcome* (`if not video.auth_via_header:` in
`play`), and not per branch. It used to live inside decision B's revoke, which
is one of the several ways the header ends up off — and the miss was worse
than random, because decision A's most likely refusal is the foreign-subtitle
one, where the reason the header is declined **is** that the item has external
subtitles. There is always one of ours beside the third-party one.

`reauthorize_sidecars` is same-origin-gated and idempotent, which is what
makes saying it once for every outcome safe where saying it per branch was
not. A sidecar on somebody else's host still gets nothing, which is the rule
the whole subsystem exists to enforce; `test_and_the_foreign_one_still_gets_nothing`
is the control on that.

Decision B's other half: when the header is revoked because the *media* is on
another host, the URL is left as the server gave it and never gains a token.
That is correct — `_get_url_from_source` returns a foreign path unchanged and
has nothing to lose.

## 4. The same rule in the downloader

`sync/manager.py` fetches media, artwork, trickplay tiles, subtitles and
playlist posters itself, and authenticates all of them through one function,
`_headers_for`. It is one function rather than a line per call site because
the call sites *were* the failure mode: the subtitle sidecar was converted to
the header and the other six requests were not, so an offline download went on
fetching everything else with `?ApiKey=` in the URL. Six of the seven swallow
their own exceptions, so against a proxy requiring the header they fail
silently — the download completes and the artwork is simply absent.

`tests/test_sync_auth_headers.py` enumerates the call sites so a new one
cannot repeat it. Add a request to that module and add it to that test.
