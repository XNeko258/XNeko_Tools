"""Session persistence for XNeko preferences.

Stores the last-known tool enable flags and per-tool preference values
in a JSON file under the user config directory, independent of
Blender's own userpref save/load cycle.

This makes the plugin state survive Blender restarts even when the
user never explicitly runs "Save Preferences", and gives the
load_post handler a baseline to fall back on when the loaded .blend
carries no project preferences.
"""

import os
import json

import bpy

from . import atomic_io
from . import schema


__xneko_framework__ = True

SESSION_FILE_NAME = "session.json"

# The session config directory is resolved once per session. Repeated
# calls (session_path, has_session, load_session, save_session) would
# otherwise trigger makedirs + directory resolution on every write and
# every load_post handler run (P2-16). Mirrors preset_store's cache.
_session_dir_cache = None


def _session_dir():
    global _session_dir_cache
    if _session_dir_cache is None:
        _session_dir_cache = bpy.utils.user_resource(
            "CONFIG",
            path=os.path.join("xneko_tools"),
            create=True,
        )
    return _session_dir_cache


def session_path():
    """Return the absolute path of the session file."""
    return os.path.join(_session_dir(), SESSION_FILE_NAME)


def has_session():
    return os.path.isfile(session_path())


def load_session():
    """Return the parsed session dict, or None when missing/corrupt."""
    path = session_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[XNeko] failed to load session: {e}")
        return None
    if not isinstance(data, dict):
        return None
    # T06: only schema v3 sessions are read. An old v1/v2 session is
    # ignored (not migrated, not applied); the file itself is left in
    # place so the user keeps their data.
    if not schema.validate_payload(data):
        print(
            f"[XNeko] ignoring session file: schema version "
            f"{data.get('version')!r} is not v{schema.SCHEMA_VERSION}; "
            f"old sessions are not applied"
        )
        return None
    return data


def save_session(data):
    """Write the session dict to disk atomically.

    Never raises. Returns (ok, error, path): `ok` is True when the new
    file is in place, `error` is the exception that stopped the replace
    (or None), and `path` is the destination, so a caller can report the
    lost write together with the file it failed to replace.
    Write-to-unique-tmp + fsync + os.replace: a crash mid-write leaves
    either the previous file or the new one, never a truncated JSON, and
    two concurrent Blender instances never truncate the same temp inode
    (P0-3). On a failed replace the unique temp file is kept as a
    recoverable backup instead of being deleted, so no data is silently
    lost (P1-15).
    """
    path = session_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return atomic_io.atomic_write_json(path, data)


def clear_session():
    path = session_path()
    if os.path.isfile(path):
        try:
            os.remove(path)
        except Exception as e:
            print(f"[XNeko] failed to clear session: {e}")