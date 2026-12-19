"""Atomic JSON writes: unique temp file, fsync, os.replace.

Shared by prefs_io and preset_store. Each write gets its own temp name, so
two Blender instances cannot truncate the same file; a failed replace keeps
the temp file as a recoverable copy; and the replace is retried a few times
to ride out a transient lock (antivirus, cloud sync).
"""

import os
import json
import re
import tempfile
import time

__xneko_framework__ = True

# A failed os.replace on Windows is usually a momentary lock held by
# another process; a few short retries clear it without stalling the UI
# thread.
_REPLACE_RETRIES = 3
_REPLACE_RETRY_DELAY = 0.05  # seconds between attempts

_dir_writable_cache = {}


def probe_dir_writable(folder):
    """Return True when a file can be created and removed in ``folder``.

    Creates and deletes a probe file rather than calling os.access, which
    on Windows only reads the read-only attribute and ignores ACLs. The
    result is cached per folder.
    """
    cached = _dir_writable_cache.get(folder)
    if cached is not None:
        return cached

    result = False
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, f".write_probe_{os.getpid()}")
        with open(probe, "w") as handle:
            handle.write("")
        os.remove(probe)
        result = True
    except OSError:
        result = False

    _dir_writable_cache[folder] = result
    return result


def atomic_write_json(path, data):
    """Atomically write ``data`` as JSON to ``path``. Never raises.

    Returns ``(ok, error, written_path)``:
      * ``(True, None, path)``            — the new file is in place.
      * ``(False, exc, tmp_path)``        — the replace could not be done
        even after retries, or the destination directory is not writable.
        When the replace fails after retries, ``tmp_path`` is the unique
        temp file that still holds the complete JSON, so the caller can
        report the lost write together with a recoverable backup instead
        of the data being gone. When the directory is missing or not
        writable, ``tmp_path`` is None (nothing was ever created).

    The temp file is created in the destination's directory, so the
    os.replace stays on one filesystem and never crosses a mount.

    The destination directory is checked for writability *before*
    tempfile.mkstemp is called. Blender's bundled tempfile re-probes an
    unwritable directory up to ``TMP_MAX`` (10000) times before giving up,
    which would turn a single unwritable preset write into a multi-second
    to multi-minute UI freeze. Fast-failing here keeps that a one-shot,
    near-instant ``(False, PermissionError, None)``.
    """
    folder = os.path.dirname(path) or "."
    tmp_path = None

    # Fast-fail on a missing or unwritable destination directory. This is
    # the common failure mode (preset dir held by another user or
    # read-only), and it must not enter tempfile's retry loop.
    if not os.path.isdir(folder):
        return False, PermissionError(
            f"atomic write: destination directory does not exist: {folder}"
        ), None
    if not probe_dir_writable(folder):
        return False, PermissionError(
            f"atomic write: destination directory is not writable: {folder}"
        ), None

    try:
        # mkstemp creates a file with a unique name; on POSIX only the
        # owner can read it. We then own the fd and close it, and drive
        # the actual write ourselves so fsync happens before replace.
        fd, tmp_path = tempfile.mkstemp(
            dir=folder,
            prefix=os.path.basename(path) + ".",
            suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(dumps_readable(data))
            f.flush()
            os.fsync(f.fileno())

        # Bounded retry on os.replace: an atomic rename on the same fs
        # either succeeds or fails whole, and a failure is almost always a
        # transient open handle on the destination.
        last_exc = None
        for attempt in range(_REPLACE_RETRIES):
            try:
                os.replace(tmp_path, path)
                return True, None, path
            except OSError as e:
                last_exc = e
                if attempt < _REPLACE_RETRIES - 1:
                    time.sleep(_REPLACE_RETRY_DELAY)
        # Keep the unique tmp: it still holds the complete JSON and is the
        # only recoverable copy. Never delete it on the failure path.
        return False, last_exc, tmp_path
    except OSError as e:
        # mkstemp itself hit a permission/path error (a TOCTOU race where
        # the directory became unwritable between the check above and the
        # open, or a cross-filesystem edge). Fail fast instead of letting
        # tempfile retry. If a partial temp was created, remove it.
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False, e, path
    except Exception as e:
        # The write itself (dump / fsync) failed before we had a complete
        # file. Best effort: clean up our own partial temp so it does not
        # accumulate, but only if it is genuinely ours and partial (not the
        # full backup a replace-failure would keep).
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False, e, path

# ============================================================
# Readable JSON
# ============================================================
# A preset is a file the user may open and hand-edit, so objects stay
# indented two spaces -- but json.dump(indent=2) also explodes every
# array into one line per element, which turns "blender_version": [4, 5,
# 18] into nine lines and a four-float colour into six. Arrays whose
# elements are all scalars are collapsed back onto one line; an array
# that contains an object or another array keeps the expanded form, so
# the regex below can never produce malformed output.
_FLAT_ARRAY_RE = re.compile(r"\[\s*\n((?:\s*[^\[\]{}\n]+,?\s*\n)+?)\s*\]")


def _collapse_flat_arrays(text):
    """Put scalar-only arrays back on a single line."""
    def _one_line(match):
        items = [
            line.strip().rstrip(",")
            for line in match.group(1).splitlines()
            if line.strip()
        ]
        return "[" + ", ".join(items) + "]"

    return _FLAT_ARRAY_RE.sub(_one_line, text)


def dumps_readable(data):
    """Serialise ``data`` as indented JSON with inline scalar arrays."""
    return _collapse_flat_arrays(
        json.dumps(data, indent=2, ensure_ascii=False)
    )