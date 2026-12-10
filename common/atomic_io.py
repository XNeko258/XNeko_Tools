"""Atomic JSON file writes for XNeko Tools.

Single home for the write-to-unique-tmp + fsync + os.replace pattern
that used to be duplicated in session_store.save_session and
prefs_io.save_to_file. Both used a fixed ``path + ".tmp"`` name, so two
Blender instances writing at the same moment truncated the same inode and
the later os.replace moved a truncated JSON over the good one — silently
eating the user's session or presets (P0-3).

This module fixes that by:
  1. giving every write a unique temp name (tempfile.mkstemp), so
     concurrent processes never touch the same file;
  2. never deleting the temp file on a failed replace, so data is never
     silently lost — the unique tmp doubles as a recoverable backup
     (P1-15);
  3. retrying the replace a bounded number of times before giving up, to
     ride out transient destination locks (Windows cloud sync / AV holding
     the file open for a moment).
"""

import os
import json
import tempfile
import time

__xneko_framework__ = True

# A failed os.replace on Windows is usually a transient lock held by
# another process (antivirus scan, cloud-sync client, the second Blender
# instance still flushing). A couple of short retries ride that out while
# staying negligible on a UI thread.
_REPLACE_RETRIES = 3
_REPLACE_RETRY_DELAY = 0.05  # seconds between attempts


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
    which would turn a single unwritable session/preset write into a
    multi-second to multi-minute UI freeze on add-on disable. Fast-failing
    here keeps that a one-shot, near-instant ``(False, PermissionError,
    None)`` (A2 supplemental ticket).
    """
    folder = os.path.dirname(path) or "."
    tmp_path = None

    # Fast-fail on a missing or unwritable destination directory. This is
    # the common failure mode (session/preset dir held by another user or
    # read-only), and it must not enter tempfile's retry loop.
    if not os.path.isdir(folder):
        return False, PermissionError(
            f"atomic write: destination directory does not exist: {folder}"
        ), None
    if not os.access(folder, os.W_OK):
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
            json.dump(data, f, indent=2, ensure_ascii=False)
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
