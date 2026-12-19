"""Preset file management.

Presets live in exactly one folder: <addon root>/presets. The add-on
owns them (user decision, decision record §6.1); the cost -- an
extension upgrade replaces the whole package, so presets are lost --
is carried by the documentation, not by a fallback to the user
resource directory.
"""

import os
import shutil
import bpy

from . import atomic_io
from . import error_reports as _reports
from . import schema


__xneko_framework__ = True


# ============================================================
# Directory resolution
# ============================================================
# The preset directory is resolved once per session; creation,
# the unwritable advisory and the one-time migration happen in
# _ensure_preset_dir() on that first resolution. Repeated calls
# (list_presets, preset_exists, load_preset, delete_preset) return
# the cached folder without touching the file system.
_preset_dir_cache = None

# A4: the unwritable advisory fires once per session, not on every
# save attempt.
_unwritable_advisory_reported = False


def _addon_root():
    """Absolute add-on root: the parent of this common/ package."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _preset_dir():
    """The one preset folder: <addon root>/presets (决策 §6.1).

    Written even when the package is an installed extension
    (__package__ starts with bl_ext.): the user decided not to fall
    back (决策 §6.2), so an unwritable folder is reported once
    (_advisory_if_unwritable), never worked around.
    """
    global _preset_dir_cache
    if _preset_dir_cache is None:
        _preset_dir_cache = os.path.join(_addon_root(), "presets")
        _ensure_preset_dir()
    return _preset_dir_cache

def drop_legacy_state_file():
    """Delete presets/_enabled.json left behind by an older build.

    The per-tool side-file is gone: enable state lives in Blender's own
    preferences, and every tool has a preference PG from startup, so
    nothing reads that file any more. Removing it once stops it being
    mistaken for configuration and stops it being copied into someone
    else's install. Best effort: a locked file is left alone.
    """
    path = os.path.join(_preset_dir(), "_enabled.json")
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _ensure_preset_dir():
    """Create the folder, warn once if unwritable, migrate old presets.

    Run once per session (guarded by _preset_dir_cache). The
    one-time migration (A2) copies, never moves, and only runs when
    the new folder holds no preset yet; the unwritable advisory (A4)
    is separate from the migration's failure report.
    """
    folder = _preset_dir_cache
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    _advisory_if_unwritable()
    migrate_legacy_presets()


def _advisory_if_unwritable():
    """One advisory per session when the preset folder cannot be written.

    Presets and the enabled side-file both live here, so an unwritable
    folder means neither survives; the user is told once instead of on
    every save attempt.
    """
    global _unwritable_advisory_reported
    if _unwritable_advisory_reported:
        return
    folder = _preset_dir_cache
    if atomic_io.probe_dir_writable(folder):
        return
    _unwritable_advisory_reported = True
    try:
        from .. import core
        issue = {
            "type": "preset_dir_unwritable",
            "error": "presets and tool enable-state cannot be saved",
            "severity": "advisory",
            "path": folder,
        }
        core._state.registration_issues.append(issue)
        core._set_issue_severity(issue)
    except Exception:
        pass


# ============================================================
# One-time migration from the old user-resource folder (A2)
# ============================================================
_MIGRATION_MARKER = ".migrated"


def _legacy_user_preset_dir():
    """The old preset folder under the user resources, or None."""
    try:
        return bpy.utils.user_resource(
            "SCRIPTS",
            path=os.path.join("presets", "XNeko_Tools"),
            create=False,
        )
    except Exception:
        return None


def migrate_legacy_presets():
    """Copy user-dir presets into the add-on folder, once (A2).

    Copy, never move (保险条款 1): the old files stay in the user
    directory. Runs only when no .migrated marker exists and the
    add-on folder holds no preset yet; a name that already exists in
    the new folder is left alone (the new folder wins). Each copy is
    verified byte-for-byte before the next, and the marker is written
    only after every copy succeeded, so an interrupted run simply
    retries next session.
    """
    if os.path.isfile(os.path.join(_preset_dir(), _MIGRATION_MARKER)):
        return
    folder = _preset_dir()
    if os.path.isdir(folder):
        if any(n.endswith(".json") for n in os.listdir(folder)):
            return
    legacy = _legacy_user_preset_dir()
    if not legacy or not os.path.isdir(legacy):
        return
    names = [
        n for n in os.listdir(legacy)
        if n.endswith(".json") and os.path.isfile(os.path.join(legacy, n))
    ]
    if not names:
        return
    try:
        os.makedirs(folder, exist_ok=True)
        for name in names:
            _copy_verified(os.path.join(legacy, name), os.path.join(folder, name))
        marker = os.path.join(folder, _MIGRATION_MARKER)
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("")
    except Exception as e:
        _reports.report_tool_error(
            "preset migration from user directory failed",
            exc=e,
            extra={
                "legacy": legacy,
                "effect": "old presets stay in the user directory",
            },
        )


def _copy_verified(src, dst):
    """Copy src to dst and verify byte equality; dst replaced atomically.

    The destination is written under a temp name and os.replace'd into
    place, so a failed copy never leaves a half-written preset that
    list_presets would pick up. The temp name (".migrating.tmp") does
    not end in .json, so it is never listed.
    """
    if os.path.isfile(dst):
        # The new folder wins over the legacy copy (A2: copy only
        # missing names).
        return
    tmp = dst + ".migrating.tmp"
    with open(src, "rb") as f_src, open(tmp, "wb") as f_tmp:
        shutil.copyfileobj(f_src, f_tmp)
        f_tmp.flush()
        os.fsync(f_tmp.fileno())
    with open(src, "rb") as f_src, open(tmp, "rb") as f_tmp:
        if f_src.read() != f_tmp.read():
            raise RuntimeError(f"copy verification failed: {src}")
    os.replace(tmp, dst)


def get_preset_dir():
    """Return the directory used for presets."""
    return _preset_dir()


def get_preset_path(name):
    """Path of the preset file for `name`."""
    return os.path.join(_preset_dir(), name + ".json")


def _find_preset_path(name):
    """Return the path for `name` when it exists on disk, else None."""
    candidate = get_preset_path(name)
    return candidate if os.path.isfile(candidate) else None


# ============================================================
# Listing
# ============================================================
def list_presets():
    """Names of every readable preset in the preset folder.

    A file counts when it parses as a dict carrying the XNeko format
    tag; no version field is consulted, so presets written by older
    builds are listed and offered for apply. A file that fails to parse
    (or is not an XNeko preset) is skipped, never deleted.
    """
    folder = _preset_dir()
    if not os.path.isdir(folder):
        return []
    names = []
    for fn in os.listdir(folder):
        if not fn.endswith(".json"):
            continue
        name = fn[:-5]
        try:
            data = _load_json(os.path.join(folder, fn))
        except Exception:
            continue
        if schema.validate_payload(data):
            names.append(name)
    return sorted(names, key=lambda s: s.lower())


def preset_exists(name):
    return _find_preset_path(name) is not None


# ============================================================
# Load / save / delete
# ============================================================
def _require_sane_name(name):
    """Enforce storage-layer sanitisation.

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
    data = _load_json(path)
    if not schema.validate_payload(data):
        raise ValueError(
            f"preset {name!r} is not an XNeko preferences file"
        )
    return data


def _load_json(path):
    # utf-8-sig strips a leading UTF-8 BOM that some editors/text
    # re-exports prepend; a BOM under plain utf-8 would make json.load
    # fail on the first token.
    import json
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    # A top-level list/string must not survive: callers call data.get()
    # on the result, which would raise AttributeError on anything but a
    # dict. Fail here with a clear message.
    if not isinstance(data, dict):
        raise ValueError("XNeko preferences file must contain a dict")
    return data


def save_preset(name, data):
    name = _require_sane_name(name)
    data = dict(data)
    data["name"] = name
    # Always writes into the add-on preset directory.
    _save_json(get_preset_path(name), data)


def _save_json(path, data):
    """Write data as JSON atomically. Returns True on success.

    Raises only when the destination itself is unwritable; a failure
    is propagated so callers that surface it to the user can report it,
    instead of a half-written file being mistaken for a successful save.

    Uses a unique temp file (see atomic_io) so concurrent Blender
    instances never truncate the same inode, and keeps the unique tmp as
    a recoverable backup on a failed replace instead of deleting it. The
    raised error is the replace exception; the backup lives next to the
    destination.
    """
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    ok, error, _tmp = atomic_io.atomic_write_json(path, data)
    if not ok:
        # Preserve the "propagate failure" contract: the caller decides
        # how to surface it. The unique tmp is retained by atomic_io as
        # a backup; re-raise the original error.
        if error is None:
            error = RuntimeError(
                f"atomic write of '{path}' failed without an exception"
            )
        raise error
    return True


def _all_preset_paths(name):
    """Return every existing path for `name`.

    Kept as a list so delete_preset keeps iterating: a leftover
    temporary file from a failed atomic replace can sit next to the
    real preset, and the storage layer removes both so a deleted name
    stays deleted.
    """
    paths = []
    candidate = get_preset_path(name)
    if os.path.isfile(candidate):
        paths.append(candidate)
    return paths


def delete_preset(name):
    name = _require_sane_name(name)
    paths = _all_preset_paths(name)
    if not paths:
        return
    for path in paths:
        try:
            os.remove(path)
        except OSError as e:
            _reports.report_tool_error(
                "failed to delete preset",
                exc=e,
                extra={"preset": name, "path": path},
            )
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
    # trip Windows APIs. Strip every ord(c) < 32 alongside the shell set.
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
        # stays clean.
        cleaned = cleaned[:120].rstrip(". ")
    return cleaned
