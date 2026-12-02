# Where the access token may go

The Jellyfin access token authenticates every request this client makes. mpv
makes some of them on our behalf — the stream, and every external subtitle
sidecar — and there are two ways to give it the credential:

- **`Authorization: MediaBrowser Token="…"`**, via mpv's `http-header-fields`.
  The scheme that is *not* gated behind `EnableLegacyAuthorization`, and the
  one that keeps the token out of logs, out of `ps` output and out of every
  proxy in the path.
- **`?ApiKey=…`** in the URL. `ApiKey`, not `api_key`: the server reads both
  in the same place, but `api_key` is gated on `EnableLegacyAuthorization`,
  off by default from Jellyfin v12.

Everything awkward here follows from one fact: **`http-header-fields` is
global and persistent.** It applies to every request mpv makes, not just the
one we set it for, and mpv is not re-created between queue items
(`docs/mpv-backends.md` section 6). So a per-item decision has to be
implemented on an option with no per-item scope.

The tables below are enforced by `tests/test_auth_header_truth_table.py`.

## 1. Two decisions, at two times

| | Where | When | Asks |
|---|---|---|---|
| **A** | `_decide_auth_header` (`player.py`) | before the URL is built | may mpv hold our header at all? |
| **B** | the `same_origin` check in `play()`, and for subtitles `_refuse_header_for_negotiated_subtitles` in `get_playback_url` | after PlaybackInfo | do the media and every subtitle mpv may fetch actually come from us? |

Neither can move. A has to precede the URL because `_get_url_from_source`
needs to know whether the URL must carry a token itself. B has to follow it
because the stream's host does not exist until PlaybackInfo has run.

Both are only **decisions**. Neither writes to mpv; the outcome is written
once, by `_install_auth_header`, at the load (section 2c).

## 2. Decision A — is the header installed?

Every row after the first answers "no", and **every "no" must still clear the
option**: the previous item's token is sitting in it, and declining to set a
new one is not the same as taking the old one back. The clear is the
fall-through of `_install_auth_header` -- every outcome but "install" ends in
it -- rather than a write on each `return False`, for exactly that reason.

| Condition | Installed | Why |
|-----------|-----------|-----|
| all clear | yes | the ordinary case |
| mpv is not alive | no | the handle is dead and `_ensure_mpv` re-creates it moments later. Kept as a "no" although the decision writes nothing: a URL carrying its own token does not depend on the rebuilt handle taking an option. `_install_auth_header` never writes to a dead handle either -- a property write on a destroyed libmpv handle takes the process with it |
| no client | no | a half-built client must answer "no header", not `AttributeError` out of a start |
| the header cannot be built | no | same |
| the header carries no `Token=` | no | an unauthenticated probe. Claiming success would strip a URL that needs one |
| the item has a **foreign subtitle host** | no | `http-header-fields` is global: mpv would send our token to whoever hosts that subtitle. There is no per-URL header option, so the only safe answer is not to set it |
| mpv refuses the option | no | learnt only at the load, after the URL was built without a token, so `_install_auth_header` falls back itself: `Video.authorize_url` puts `ApiKey` into our own stream URL and `reauthorize_sidecars` into our own sidecars. Anything on another origin is left alone |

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
URL take its token the ordinary way; `play()` then sees the header was
installed and is now refused, and clears the option.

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

## 2c. When it is written — at the load, under `_lock`

Decisions A and B run in `play()`, outside `_lock`, before the start has
committed to anything: PlaybackInfo can still fail, the user can still
cancel, and another start can still overtake this one. Meanwhile the item
being replaced **is still playing** (a start is a hand-over), and it is
relying on whatever the option holds -- a subtitle it adds later is fetched
with it.

`play()` used to write the option there, and so (F57):

- **G2.** A start that raised (a failed PlaybackInfo) or was cancelled left
  its header installed under the item still playing. If that item's subtitle
  was on another host -- the very reason its own header had been withheld --
  picking that subtitle sent our token there.
- **G3.** Two overlapping starts: the second installed its header while the
  first, withheld for the same reason, was still loading.

So `play()` writes nothing. `_play_media` calls `_install_auth_header` under
`_lock`, after `_ensure_mpv` (so on the handle that will load the URL, a
re-created one included) and before the file is handed over. A start that
never reaches a load never touches the option; one that does writes it in
load order, serialised with every other load and with the subtitle
selection paths, which take `_lock` too.

`tests/test_auth_header_lifecycle.py` pins that `play()` writes nothing on
any path and drives G2 and G3; `tests/integration/test_auth_header_at_load.py`
pins the real `_play_media`'s half against the journaled fake mpv.

## 2d. Status of F57, and what is not settled

**Remediated and regression-tested:** G1 (section 2b), G2 and G3 (section
2c), and the yt-dlp fallback (section 2e). That is a claim about those paths.
It is **not** a claim that every way the token could reach another host is
closed. Two are **confirmed and not yet remediated**, measured on 2026-12-02
against real mpv 0.40 / FFmpeg 7.1 on both backends, offline:

- **Redirects followed by mpv.** A header set through `http-header-fields` is
  re-sent to the redirect target whatever its origin -- a different port or a
  different host name, for the stream and for `sub-add` alike. Every URL the
  header is installed for is same-origin, so reaching another host needs our
  server, or a reverse proxy in front of it, to redirect there. A token in
  the URL (`ApiKey=`) is not carried by mpv to the target; it arrives there
  only if the redirect's `Location` itself contains it (a proxy echoing the
  original URL into `?rd=`, for instance). The requests this client makes
  itself are not affected: `requests` drops `Authorization` on a redirect to
  another host, a port change or https-to-http.
- **Asynchronous `sub-add`.** mpv reads `http-header-fields` when its worker
  opens the connection, which is usually *after* `command_async` has
  returned. A foreign sidecar queued immediately before the next load writes
  the header went out with it (200 of 200 on libmpv, 199 of 200 on jsonipc);
  with a gap of 1 ms or more it never did (0 of 50 at each of 1, 5, 20 and
  100 ms). **The next `loadfile` is not a mitigation:** it aborts only
  requests not yet sent, and every request that did go out after the write
  carried the token. A request already in flight has already sent its
  headers when it is aborted.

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
