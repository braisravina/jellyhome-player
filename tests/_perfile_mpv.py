"""A stand-in for mpv's per-file ``http-header-fields``, for the auth tests.

The player gives mpv the Authorization header only as the loaded file's own
option -- ``loadfile <url> replace -1 http-header-fields=%N%...`` -- and never
puts it in the global option, which it only empties when mpv is built
(docs/auth-headers.md sections 2c, 2g). A load that carries a credential also
refuses redirects for that file (``stream-lavf-o-append=%15%max_redirects=0``,
section 2h). Real mpv, measured on 0.40 with both backends:

* the per-file value is in force from the moment that file starts until the
  next one replaces it, for the stream and for every ``sub-add`` meanwhile;
* reading ``http-header-fields`` while it is in force returns it;
* a file loaded without the option gets the global value back.

So a fake models it as "the header of the file loaded last", which reading
``http_header_fields`` returns, and records any *write* of the global option
in ``global_writes`` so a test can assert that nothing makes one. Each load's
redirect refusal is in ``load_refuses_redirects``: per file, or by the global
``change-list stream-lavf-o append`` an mpv without per-file options gets.
"""


def parse_options(options):
    """``loadfile``'s options argument as mpv's key-value list parser reads
    it: ``key=value`` pairs split on ``,``, where a value written
    ``%<bytes>%...`` is taken verbatim for that many UTF-8 bytes. Raises
    ``ValueError`` on anything malformed, so a bad option fails the test."""
    raw, out, i = options.encode("utf-8"), {}, 0
    while i < len(raw):
        eq = raw.index(b"=", i)
        key = raw[i:eq].decode()
        i = eq + 1
        if raw[i:i + 1] == b"%":
            end = raw.index(b"%", i + 1)
            n = int(raw[i + 1:end])
            value = raw[end + 1:end + 1 + n]
            if len(value) != n:
                raise ValueError("length prefix runs past the end")
            i = end + 1 + n
        else:
            end = raw.find(b",", i)
            end = len(raw) if end < 0 else end
            value, i = raw[i:end], end
        if i < len(raw):
            if raw[i:i + 1] != b",":
                raise ValueError("junk after a value")
            i += 1
        out[key] = value.decode("utf-8")
    if not out:
        raise ValueError("no options")
    return out


def split_header_fields(value):
    """mpv's string-list split: a comma ends an item unless a backslash is
    directly before it, and that one backslash is dropped."""
    items, cur, i = [], "", 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value) and value[i + 1] == ",":
            cur += ","
            i += 2
            continue
        if value[i] == ",":
            items.append(cur)
            cur = ""
        else:
            cur += value[i]
        i += 1
    items.append(cur)
    return items


#: The redirect refusal the player adds to every credential-bearing load.
NO_REDIRECTS = ("stream-lavf-o-append", "max_redirects=0")


def decode_option(option):
    """The header list a per-file options string carries ([] if it sets no
    header). Raises ``ValueError`` on a malformed string."""
    opts = parse_options(option)
    unknown = set(opts) - {"http-header-fields", NO_REDIRECTS[0]}
    if unknown:
        raise ValueError("unexpected per-file options %s" % sorted(unknown))
    if NO_REDIRECTS[0] in opts and opts[NO_REDIRECTS[0]] != NO_REDIRECTS[1]:
        raise ValueError("unexpected stream-lavf-o-append value")
    if "http-header-fields" not in opts:
        return []
    return split_header_fields(opts["http-header-fields"])


def refuses_redirects(option):
    return parse_options(option).get(NO_REDIRECTS[0]) == NO_REDIRECTS[1]


class PerFileHeaders:
    """Mix into a fake mpv. ``refuse_per_file`` makes the per-file loadfile
    raise, the way an mpv older than 0.38 rejects its argument shape.

    Writes go through ``object.__setattr__`` so a subclass's own
    ``__setattr__`` journaling is not involved in this bookkeeping."""

    def _perfile_init(self, initial=()):
        object.__setattr__(self, "_file_fields", list(initial))
        object.__setattr__(self, "global_writes", [])
        object.__setattr__(self, "loads", [])       # (url, fields) per load
        # per load: whether it refused redirects (per file, or globally)
        object.__setattr__(self, "load_refuses_redirects", [])
        object.__setattr__(self, "refuse_per_file", False)
        object.__setattr__(self, "_lavf_o", {})

    @property
    def stream_lavf_o(self):
        return dict(self._lavf_o)

    @property
    def http_header_fields(self):
        return list(self._file_fields)

    @http_header_fields.setter
    def http_header_fields(self, value):
        self.global_writes.append(list(value))

    def _perfile_load(self, url, fields, no_redirects=False):
        object.__setattr__(self, "_file_fields", list(fields))
        self.loads.append((url, list(fields)))
        self.load_refuses_redirects.append(
            no_redirects or self._lavf_o.get("max_redirects") == "0")

    def _perfile_command(self, args):
        """True if ``args`` was a per-file loadfile (and was handled)."""
        if len(args) == 5 and args[0] == "loadfile":
            if self.refuse_per_file:
                raise RuntimeError("Invalid parameter")
            self._perfile_load(args[1], decode_option(args[4]),
                               refuses_redirects(args[4]))
            return True
        if args[:3] == ("change-list", "stream-lavf-o", "append"):
            key, _, value = args[3].partition("=")
            self._lavf_o[key] = value
            return True
        return False

    def command(self, *args):
        self._perfile_command(args)

    def play(self, url):
        self._perfile_load(url, [])


def load_like_play_media(pm, video, url):
    """What the real ``_play_media`` does with the url, under ``_lock``:
    work out this load's credential, then hand mpv the file with it.
    Returns the url actually loaded."""
    url, header = pm._auth_header_for_load(video, url)
    return pm._load_file(video, url, header)
