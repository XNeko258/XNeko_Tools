"""Preset file management.

Write target is always the user resource directory, so user presets
survive addon updates and reinstalls. The addon-local folder is still
scanned as a legacy source, so presets written by earlier versions
remain readable and deletable. New presets are never written into the
addon folder.
"""

import os
import bpy

from . import atomic_io


__xneko_framework__ = True


# ============================================================
# Directory resolution
# ============================================================
def _addon_preset_dir():
    try:
        from .. import __path__ as addon_path
        return os.path.join(addon_path[0], "presets")
    except Exception:
        return None


# The user preset directory is resolved once per session. Repeated
# calls (list_presets, preset_exists, load_preset, delete_preset)
# would otherwise trigger makedirs on every redraw.
_user_preset_dir_cache = None


def _user_preset_dir():
    """Primary preset folder. Always writable, update-safe."""
    global _user_preset_dir_cache
    if _user_preset_dir_cache is None:
        _user_preset_dir_cache = bpy.utils.user_resource(
            'SCRIPTS',
            path=os.path.join("presets", "XNeko_Tools"),
            create=True,
        )
    return _user_preset_dir_cache


def _all_preset_dirs():
    """Directories to scan when listing / reading presets.

    User dir first (new location), legacy addon dir second (so existing
    installs keep working).
    """
    dirs = [_user_preset_dir()]
    addon_dir = _addon_preset_dir()
    if addon_dir and os.path.isdir(addon_dir):
        dirs.append(addon_dir)
    return dirs


def get_preset_dir():
    """Return the directory used for writing new presets."""
    return _user_preset_dir()


def get_preset_path(name):
    """Path used for writing new presets.

    Reads should use _find_preset_path() so legacy presets in the
    addon folder are still found.
    """
    return os.path.join(_user_preset_dir(), name + ".json")


def _find_preset_path(name):
    """Return the first existing path for `name`, or None."""
    for folder in _all_preset_dirs():
        candidate = os.path.join(folder, name + ".json")
        if os.path.isfile(candidate):
            return candidate
    return None


# ============================================================
# Listing
# ============================================================
def list_presets():
    names = set()
    for folder in _all_preset_dirs():
        if not os.path.isdir(folder):
            continue
        for fn in os.listdir(folder):
            if fn.endswith(".json"):
                names.add(fn[:-5])
    return sorted(names, key=lambda s: s.lower())


def preset_exists(name):
    return _find_preset_path(name) is not None


# ============================================================
# Load / save / delete
# ============================================================
def _require_sane_name(name):
    """Enforce storage-layer sanitisation (P1-16).

    Every read/write/delete entry point goes through this, so a caller
    that bypasses the UI (script, import helper, future operator) cannot
    smuggle path separators, Windows-reserved basenames, control
    characters or the "__" sentinel prefix into the file system. Returns
    the sanitised name, or raises ValueError when it sanitises to
    nothing.
    """
    clean = sanitize_name(name)
    if not clean:
        raise ValueError(f"Invalid preset name: {name!r}")
    return clean


def load_preset(name):
    path = _find_preset_path(_require_sane_name(name))
    if path is None:
        raise FileNotFoundError(name)
    return _load_json(path)


def _load_json(path):
    # utf-8-sig strips a leading UTF-8 BOM that some editors/text
    # re-exports prepend; a BOM under plain utf-8 would make json.load
    # fail on the first token (P1-12).
    import json
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    # A top-level list/string must not survive: callers call data.get()
    # on the result, which would raise AttributeError on anything but a
    # dict. Fail here with a clear message (P1-12).
    if not isinstance(data, dict):
        raise ValueError("XNeko preferences file must contain a dict")
    return data


def save_preset(name, data):
    name = _require_sane_name(name)
    data = dict(data)
    data["name"] = name
    # Always writes into the user directory.
    _save_json(get_preset_path(name), data)


def _save_json(path, data):
    """Write data as JSON atomically. Returns True on success.

    Raises only when the destination itself is unwritable; a failure
    is propagated so callers that surface it to the user (presets,
    project prefs) can report it, instead of a half-written file
    being mistaken for a successful save.

    Uses a unique temp file (see atomic_io) so concurrent Blender
    instances never truncate the same inode (P0-3), and keeps the
    unique tmp as a recoverable backup on a failed replace instead of
    deleting it (P1-15). The raised error is the replace exception; the
    backup lives next to the destination.
    """
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    ok, error, _tmp = atomic_io.atomic_write_json(path, data)
    if not ok:
        # Preserve the "propagate failure" contract: the caller decides
        # how to surface it. The unique tmp is retained by atomic_io as
        # a backup; re-raise the original error (P0-3 / P1-15).
        if error is None:
            error = RuntimeError(
                f"atomic write of '{path}' failed without an exception"
            )
        raise error
    return True


def _all_preset_paths(name):
    """Return every existing path for `name` (user dir + legacy dirs).

    P1-16: a preset written by an earlier version can exist as a legacy
    copy in the addon folder while the user dir holds the current copy.
    Deleting only the first hit would leave the legacy copy behind and
    the preset would "come back" on the next listing. The storage layer
    deletes every hit so a deleted name stays deleted.
    """
    paths = []
    for folder in _all_preset_dirs():
        candidate = os.path.join(folder, name + ".json")
        if os.path.isfile(candidate):
            paths.append(candidate)
    return paths


def delete_preset(name):
    # Delete from every location it actually lives (user + legacy).
    name = _require_sane_name(name)
    paths = _all_preset_paths(name)
    if not paths:
        return
    for path in paths:
        try:
            os.remove(path)
        except OSError as e:
            print(f"[XNeko] failed to delete preset '{name}': {e}")
            raise


# ============================================================
# Name sanitisation
# ============================================================
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM0", "LPT0",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_name(name):
    """Normalise a user-supplied preset name.

    - strips path separators, shell-hostile characters and control
      characters (ord(c) < 32)
    - strips leading/trailing whitespace and trailing dots
    - prefixes Windows reserved basenames with "_"
    - truncates overly long names (re-stripping trailing dots/spaces
      the truncation may expose)
    - returns "" for inputs that sanitise to nothing
    """
    if not name:
        return ""
    bad = set('\\/:*?"<>|')
    # Control characters (NUL, tab, newline, ...) are not shell
    # separators but are equally hostile in a file name: they render
    # invisible in the UI, can be confused with a different preset, and
    # trip Windows APIs. Strip every ord(c) < 32 alongside the shell set
    # (P2-9).
    cleaned = "".join(
        c for c in name if c not in bad and ord(c) >= 32
    ).strip()
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        return ""
    if cleaned.upper().split(".", 1)[0] in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    # Reserve the "__" prefix so preset names can never collide with
    # internal sentinels such as preferences.NONE_PRESET_ID.
    if cleaned.startswith("__"):
        cleaned = "_" + cleaned.lstrip("_")
    if len(cleaned) > 120:
        # A truncation can leave a trailing dot or space at the cut
        # point (e.g. "abc . " -> "abc "); re-strip so the stored name
        # stays clean (P2-9).
        cleaned = cleaned[:120].rstrip(". ")
    return cleaned