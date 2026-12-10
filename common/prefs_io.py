"""Serialization + preset file I/O for XNeko preferences.

Export / compatibility preview / import of preference payloads, plus
atomic JSON file read/write. Project-file (scene custom property)
storage lives in project_store.py.
"""

import os
import json
import time
import bpy

from . import atomic_io
from . import schema


__xneko_framework__ = True

# Performance budget instrumentation (docs/PERFORMANCE_BUDGET.md): every
# session/preset disk write is timed; only prints when the env var is set
# AND the budget is exceeded, so the hot path pays one perf_counter pair.
_PERF_ENV = os.environ.get("XNekoTools_DEBUG_PERF")
_PERF_BUDGET_WRITE = 0.010  # seconds; single session/preset file write

FORMAT_TAG = schema.FORMAT_TAG

SCHEMA_VERSION = schema.SCHEMA_VERSION


# ============================================================
# Introspection helpers
# ============================================================
def _normalize_version(v):
    """Coerce a version sequence to a 3-tuple of ints, or None if it
    cannot be parsed (P1-10).

    A malformed value (a float like 4.5, a dotted string like "4.5",
    or any non-int component) must never raise: it is reported as None
    so the caller can skip the entry instead of crashing mid-apply or
    half-applying a corrupt preset.
    """
    if not v:
        return None
    try:
        seq = list(v)
    except TypeError:
        return None
    parts = []
    for x in seq[:3]:
        try:
            parts.append(int(x))
        except (TypeError, ValueError):
            return None
    t = tuple(parts)
    return t + (0,) * (3 - len(t))


def _short_id(core, full_id):
    """Return the preset key for a registered tool.

    Delegates to core.get_short_id so the mapping lives in exactly one
    place across the whole codebase.
    """
    return core.get_short_id(full_id)


def _iter_all_tools(core):
    """Yield (short_id, full_id, tool_dict) for every registered tool."""
    for full_id, tool in core._TOOL_REGISTRY.items():
        short = _short_id(core, full_id)
        if not short:
            print(
                f"[XNeko] tool '{full_id}' has no usable tool_id; "
                f"skipped from preset export"
            )
            continue
        yield short, full_id, tool


def _plugin_version():
    try:
        from .. import bl_info
        return ".".join(str(x) for x in bl_info.get("version", (0, 0, 0)))
    except Exception:
        return "unknown"


def _blender_version():
    return ".".join(str(x) for x in bpy.app.version[:3])


def _tool_version_bounds(tool):
    """Return (min, max) version bounds for a tool.

    Prefer the bounds cached on the tool record at discovery time.
    Unloaded tools (module=None) previously exported null bounds and
    lost compatibility checks. The live-module read is kept as a
    fallback for external callers.
    """
    minv = _normalize_version(tool.get("version_min"))
    maxv = _normalize_version(tool.get("version_max"))
    if minv is not None or maxv is not None:
        return (
            list(minv) if minv else None,
            list(maxv) if maxv else None,
        )

    module = tool.get("module")
    if module is None:
        return None, None

    minv = _normalize_version(getattr(module, "blender_version_min", None))
    maxv = _normalize_version(getattr(module, "blender_version_max", None))
    return (
        list(minv) if minv else None,
        list(maxv) if maxv else None,
    )


def _set_tool_enabled(core, full_id, enabled):
    """Thin compatibility shim: drive core.set_tool_enabled by full id.

    Returns the tri-state from core: None (unknown id), False (failed
    load / incompatible), True (reached). A caller that needs to
    distinguish "unknown" from "failed" must branch on None (P0-13).
    """
    return core.set_tool_enabled(full_id, enabled)


# ============================================================
# Preference value collection
# ============================================================
def _json_safe(value):
    """Snapshot a preference value as plain Python data.

    RNA array views (bpy_prop_array) hold a pointer into the owning
    PropertyGroup's C-side storage. Storing one of those in the
    hot-reload snapshot and then rebuilding the PG class leaves a
    dangling pointer, which crashes pyrna the next time setattr()
    reads it. Converting to a plain list here severs the reference.
    """
    to_list = getattr(value, "to_list", None)
    if callable(to_list):
        try:
            return list(to_list())
        except Exception:
            pass
    # A dict value (which can carry a bpy ID, e.g. an object or material
    # reference) must not pass through verbatim into the JSON payload: it
    # would become an unserializable object and crash json.dump. Recurse
    # into both keys and values so every nested entry is snapshotted as
    # plain data (P1-11).
    if isinstance(value, dict):
        try:
            return {_json_safe(k): _json_safe(v) for k, v in value.items()}
        except Exception:
            return value
    if hasattr(value, "__iter__") and not isinstance(
            value, (str, bytes)):
        try:
            return [_json_safe(v) for v in value]
        except Exception:
            pass
    return value


def _collect_tool_preferences(prefs_obj, tool):
    attr = tool.get("_pref_pg_attr")
    if not attr:
        return {}
    pg = getattr(prefs_obj, attr, None)
    if pg is None:
        return {}

    out = {}
    for local_name in (tool.get("preference_props") or {}):
        try:
            value = getattr(pg, local_name)
        except Exception:
            continue
        out[local_name] = _json_safe(value)
    return out


def _validate_pref_value(pg, local_name, value):
    """Return True if `value` can safely be assigned to pg.local_name.

    Blender 4.5 hard-crashes (EXCEPTION_ACCESS_VIOLATION inside
    RNA_property_array_dimension -> validate_array_type) when a
    malformed sequence is handed to an array RNA property. Python's
    try/except cannot catch that, so every array value is checked
    here and anything with the wrong length or element types is
    refused before it reaches pyrna.

    This also serves as a second line of defence for values that
    come from a stale session.json or a shared preset written by an
    older version.
    """
    try:
        prop = pg.bl_rna.properties.get(local_name)
    except Exception:
        return False
    if prop is None:
        return False

    try:
        array_len = prop.array_length
    except Exception:
        array_len = 0

    # Scalar property: accept as-is.
    if array_len <= 0:
        return True

    # Array property: must be a sequence of the exact expected
    # length, with numeric elements.
    if value is None:
        return False
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return False
    try:
        seq = list(value)
    except TypeError:
        return False

    if len(seq) != array_len:
        print(
            f"[XNeko] refusing malformed array for '{local_name}': "
            f"expected {array_len} items, got {len(seq)}"
        )
        return False

    if prop.type == 'BOOLEAN':
        return all(isinstance(x, (bool, int)) for x in seq)
    if prop.type in {'INT', 'FLOAT'}:
        return all(
            isinstance(x, (int, float)) and not isinstance(x, bool)
            for x in seq
        )
    return True


def _apply_tool_preferences(prefs_obj, tool, values):
    if not values:
        return

    attr = tool.get("_pref_pg_attr")
    if not attr:
        return
    pg = getattr(prefs_obj, attr, None)
    if pg is None:
        return

    for local_name, value in values.items():
        if not hasattr(pg, local_name):
            continue
        if not _validate_pref_value(pg, local_name, value):
            continue
        try:
            setattr(pg, local_name, value)
        except Exception as e:
            print(
                f"[XNeko] failed to apply pref '{local_name}' "
                f"for '{tool.get('tool_id', '?')}': {e}"
            )

# ============================================================
# Export
# ============================================================
def export_prefs(prefs_obj, core, name=""):
    enabled_map = {
        it.tool_id: bool(it.enabled) for it in prefs_obj.tool_toggles
    }

    data = {
        "format": FORMAT_TAG,
        "name": name,
        # Schema version. Readers reject any file with version != 3, so a
        # preset written by a newer build is never half-applied by an
        # older one, and a v1/v2 file is not half-applied either (T06).
        "version": SCHEMA_VERSION,
        "plugin_version": _plugin_version(),
        "blender_version": _blender_version(),
        "tools": {},
    }

    for short, full_id, tool in _iter_all_tools(core):
        # T17: incompatible tools are skipped from the payload and the
        # reason is recorded (console channel, matching the skip lines
        # above). Untested tools (compat_status "untested") export
        # normally: they may load, and a preset carrying them stays
        # complete for T18's version-boundary audit.
        if not tool.get("compatible", True):
            print(
                f"[XNeko] preset export skipped {short}: "
                f"{tool.get('incompatible_reason', 'incompatible')}"
            )
            continue

        minv, maxv = _tool_version_bounds(tool)
        entry = {
            "__enabled__": enabled_map.get(
                full_id, bool(tool.get("enabled_by_default", True))
            ),
            "__version_min__": minv,
            "__version_max__": maxv,
            # T17: the tool's declared contract version travels with the
            # entry so a later audit (T18) can tell which authoring
            # contract each preset row was written against. Not used for
            # apply-time decisions -- the live tool record is.
            "__contract_version__": tool.get("contract_version"),
        }

        prefs_values = _collect_tool_preferences(prefs_obj, tool)
        if prefs_values:
            entry["preferences"] = prefs_values

        data["tools"][short] = entry

    return data


# ============================================================
# Compatibility preview (dry-run)
# ============================================================
def _classify(core, data):
    # The payload must be a dict before any .get() is safe. A top-level
    # list/string (bad BOM/JSON) must fail loudly instead of raising
    # AttributeError mid-loop (P1-11 / P1-12).
    if not isinstance(data, dict):
        raise ValueError("XNeko preferences payload must be a dict")

    if data.get("format") != FORMAT_TAG:
        raise ValueError("Not an XNeko preferences file")

    # Schema version gate (T06): only version 3 is supported. A v1/v2
    # file is an old-format preset ("旧版预设不再支持"), and a newer
    # build's file must not be half-applied. Both fail loudly.
    file_version = data.get("version")
    if not schema.validate_payload(data):
        if isinstance(file_version, int) and file_version < SCHEMA_VERSION:
            raise ValueError(
                f"XNeko preferences file version {file_version} is "
                f"no longer supported; this build reads v{SCHEMA_VERSION} "
                f"only"
            )
        raise ValueError(
            f"XNeko preferences file version {file_version!r} is not "
            f"supported by this build"
        )

    bv = tuple(bpy.app.version[:3])

    saved_tools = data.get("tools")
    if saved_tools is None:
        saved_tools = {}
    if not isinstance(saved_tools, dict):
        raise ValueError("XNeko preferences 'tools' must be a dict")

    available = {}
    for short, _full, tool in _iter_all_tools(core):
        available[short] = tool

    applied = []
    skipped = []

    for short, saved in saved_tools.items():
        if not isinstance(saved, dict):
            skipped.append((short, "Malformed entry"))
            continue

        tool = available.get(short)
        if tool is None:
            skipped.append((short, "Module not installed"))
            continue

        if not tool.get("compatible", True):
            skipped.append(
                (short, tool.get("incompatible_reason", "Incompatible"))
            )
            continue

        minv = _normalize_version(saved.get("__version_min__"))
        maxv = _normalize_version(saved.get("__version_max__"))
        # P1-10: a present-but-malformed version field must be skipped and
        # reported, not silently ignored (which would half-apply) nor
        # crash. Absent fields (None raw) are fine: no constraint.
        if saved.get("__version_min__") is not None and minv is None:
            skipped.append((short, "Bad version_min field"))
            continue
        if saved.get("__version_max__") is not None and maxv is None:
            skipped.append((short, "Bad version_max field"))
            continue
        if minv and bv < minv:
            skipped.append(
                (short, f"Requires Blender {'.'.join(map(str, minv))}+")
            )
            continue
        if maxv and bv > maxv:
            skipped.append(
                (short,
                 f"Supports Blender up to {'.'.join(map(str, maxv))}")
            )
            continue

        target = bool(saved.get("__enabled__", True))
        # T17: an untested tool is applied like any other. The warning
        # is surfaced by the callers (import_prefs prints it, the Apply
        # dialog shows it per row), so the applied entry keeps its
        # two-tuple shape for preview_compatibility / import_prefs.
        applied.append((short, "enable" if target else "disable"))

    return applied, skipped


def preview_compatibility(core, data):
    return _classify(core, data)


# ============================================================
# Import (apply)
# ============================================================
def import_prefs(prefs_obj, core, data, only_tools=None):
    """Apply a preset to the live add-on state.

    ``only_tools`` is the sole filter for which entries are acted on: when
    given, every short id outside the set is skipped and recorded as
    "Deselected". Callers that present a per-entry checkbox UI build this
    set instead of filtering the loop themselves, so the two layers cannot
    disagree about what was applied.

    Each entry that is acted on is reported back exactly once, in one of
    the two returned lists. An entry is never silently dropped: a short id
    whose registry entry disappeared between classification and apply is
    recorded in the skipped list like any other refused entry.
    """
    applied, skipped = _classify(core, data)

    saved_tools = data.get("tools", {})

    short_to_full = {}
    for short, full, _tool in _iter_all_tools(core):
        short_to_full[short] = full

    toggles = {it.tool_id: it for it in prefs_obj.tool_toggles}

    applied_out = []
    skipped_out = list(skipped)

    for short, info in applied:
        if only_tools is not None and short not in only_tools:
            skipped_out.append((short, "Deselected"))
            continue

        full_id = short_to_full.get(short)
        if full_id is None:
            # The tool vanished from the registry between _classify and
            # this loop. Record it rather than dropping it silently: the
            # caller compares applied + skipped against the preset size.
            skipped_out.append((short, "No longer registered"))
            continue

        saved_entry = saved_tools.get(short, {})
        target = bool(saved_entry.get("__enabled__", True))

        item = toggles.get(full_id)
        loaded = True

        if item is None:
            # No toggle row for this tool, so nothing else tracks the load
            # result. A failed load must not be reported as applied.
            loaded = _set_tool_enabled(core, full_id, target)
        elif item.enabled != target:
            ok = _set_tool_enabled(core, full_id, target)
            if ok:
                core.push_toggle_suppress()
                try:
                    item.enabled = target
                finally:
                    core.pop_toggle_suppress()
            loaded = ok

        if not loaded:
            skipped_out.append((short, "Failed to load"))
            continue

        # T17: an untested tool is applied and the importer says so
        # (console channel; the Apply dialog adds its own per-row
        # warning). The hint is informational, not a gate.
        tool = core._TOOL_REGISTRY.get(full_id)
        if tool is not None and \
                tool.get("compat_status") == "untested":
            print(
                f"[XNeko] applied {short}: untested on this Blender "
                f"({_blender_version()}); "
                f"tested up to "
                f"{'.'.join(map(str, core.TESTED_MAX))}"
            )

        values = saved_entry.get("preferences")
        # P1-11: the per-tool "preferences" block must be a dict. A list or
        # scalar would crash _apply_tool_preferences on values.items(); a
        # malformed block is skipped (and reported) rather than allowed to
        # abort the whole import.
        if not isinstance(values, dict):
            if values is not None:
                skipped_out.append((short, "Malformed preferences block"))
                continue
            values = {}
        if target and values:
            tool = core._TOOL_REGISTRY.get(full_id)
            if tool is not None:
                _apply_tool_preferences(prefs_obj, tool, values)

        applied_out.append((short, info))

    return applied_out, skipped_out


# ============================================================
# File I/O
# ============================================================
def save_to_file(path, data):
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
    _t0 = time.perf_counter()
    ok, error, _tmp = atomic_io.atomic_write_json(path, data)
    if _PERF_ENV:
        _dt = time.perf_counter() - _t0
        if _dt > _PERF_BUDGET_WRITE:
            print(
                f"[XNeko] perf: save_to_file {_dt * 1000:.1f}ms "
                f"(budget {_PERF_BUDGET_WRITE * 1000:.0f}ms)"
            )
    if not ok:
        # Preserve the "propagate failure" contract: the caller decides
        # how to surface it. The unique tmp is retained by atomic_io as
        # a backup; re-raise the original error (P0-3 / P1-15).
        if error is None:
            error = RuntimeError(
                f"atomic write of '{path}' failed without an exception"
            )
        raise error
    if _PERF_ENV:
        _dt = time.perf_counter() - _t0
        if _dt > _PERF_BUDGET_WRITE:
            print(
                f"[XNeko] perf: save_to_file "
                f"{_dt * 1000:.1f}ms "
                f"(budget {_PERF_BUDGET_WRITE * 1000:.0f}ms)"
            )
    return True


def load_from_file(path):
    # utf-8-sig strips a leading UTF-8 BOM that some editors/text
    # re-exports prepend; a BOM under plain utf-8 would make json.load
    # fail on the first token (P1-12).
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    # A top-level list/string must not survive: callers call data.get()
    # on the result, which would raise AttributeError on anything but a
    # dict. Fail here with a clear message (P1-12).
    if not isinstance(data, dict):
        raise ValueError("XNeko preferences file must contain a dict")
    return data