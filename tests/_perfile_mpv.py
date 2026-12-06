"""A stand-in for mpv's per-file ``http-header-fields``, for the auth tests.

The player gives mpv the Authorization header only as the loaded file's own
option -- ``loadfile <url> replace -1 http-header-fields=%N%...`` -- and never
writes the global option (docs/auth-headers.md section 2c). Real mpv, measured
on 0.40 with both backends:

* the per-file value is in force from the moment that file starts until the
  next one replaces it, for the stream and for every ``sub-add`` meanwhile;
* reading ``http-header-fields`` while it is in force returns it;
* a file loaded without the option gets the global value back.

So a fake models it as "the header of the file loaded last", which reading
``http_header_fields`` returns, and records any *write* of the global option
in ``global_writes`` so a test can assert that nothing makes one.
"""

import re

_OPTION = re.compile(r"^http-header-fields=%(\d+)%(.*)$", re.S)


def decode_option(option):
    """The header list a ``per_file_header_option`` string carries.
    Raises ``ValueError`` on anything else, so a malformed option fails the
    test rather than reading as "no header"."""
    m = _OPTION.match(option)
    if not m or int(m.group(1)) != len(m.group(2).encode("utf-8")):
        raise ValueError("not a per-file http-header-fields option")
    # mpv's string-list split: a comma ends an item unless a backslash is
    # directly before it, and that one backslash is dropped.
    items, cur, value = [], "", m.group(2)
    i = 0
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


class PerFileHeaders:
    """Mix into a fake mpv. ``refuse_per_file`` makes the per-file loadfile
    raise, the way an mpv older than 0.38 rejects its argument shape.

    Writes go through ``object.__setattr__`` so a subclass's own
    ``__setattr__`` journaling is not involved in this bookkeeping."""

    def _perfile_init(self, initial=()):
        object.__setattr__(self, "_file_fields", list(initial))
        object.__setattr__(self, "global_writes", [])
        object.__setattr__(self, "loads", [])       # (url, fields) per load
        object.__setattr__(self, "refuse_per_file", False)

    @property
    def http_header_fields(self):
        return list(self._file_fields)

    @http_header_fields.setter
    def http_header_fields(self, value):
        self.global_writes.append(list(value))

    def _perfile_load(self, url, fields):
        object.__setattr__(self, "_file_fields", list(fields))
        self.loads.append((url, list(fields)))

    def _perfile_command(self, args):
        """True if ``args`` was a per-file loadfile (and was handled)."""
        if len(args) == 5 and args[0] == "loadfile":
            if self.refuse_per_file:
                raise RuntimeError("Invalid parameter")
            self._perfile_load(args[1], decode_option(args[4]))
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
