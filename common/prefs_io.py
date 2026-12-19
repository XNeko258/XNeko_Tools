"""Serialization + preset file I/O for XNeko preferences.

A preset is a named snapshot: every registered tool with its enable
flag, version bounds and preference values. Save / load / apply of such
a snapshot, plus atomic JSON file read/write. Runtime state itself is
not stored here -- it lives in the add-on preferences (native
userpref persistence).
"""

import os
import json
import time
import bpy

from . import atomic_io
from . import error_reports as _reports
from . import schema


__xneko_framework__ = True

# Performance budget instrumentation (docs/PERFORMANCE_BUDGET.md): every
# preset disk write is timed; only prints when the env var is set
# AND the budget is exceeded, so the hot path pays one perf_counter pair.
_PERF_ENV = os.environ.get("XNekoTools_DEBUG_PERF")
_PERF_BUDGET_WRITE = 0.010  # seconds; single preset file write

FORMAT_TAG = schema.FORMAT_TAG

# Preset string values longer than this are refused at apply time.
MAX_PREF_STRING = 4096

# Decimals kept when a float preference is snapshotted (see _json_safe).
FLOAT_DIGITS = 6


# ============================================================
# Introspection helpers
# ============================================================
def _normalize_version(v):
    """Coerce a version sequence to a 3-tuple of ints, or None if it
    cannot be parsed.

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
            _reports.report_tool_error(
                "tool has no usable tool_id",
                extra={
                    "tool_id": full_id,
                    "effect": "skipped from preset export",
                },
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
    return list(bpy.app.version[:3])


def format_blender_version(value):
    """Render a stored blender_version field for display.

    Accepts the list written by export_prefs and the dotted string an
    older preset may carry, so a label never shows a raw Python list.
    """
    if isinstance(value, (list, tuple)):
        return ".".join(str(x) for x in value)
    return str(value)


def _set_tool_enabled(core, full_id, enabled):
    """Thin compatibility shim: drive core.set_tool_enabled by full id.

    Returns the tri-state from core: None (unknown id), False (failed
    load / incompatible), True (reached). A caller that needs to
    distinguish "unknown" from "failed" must branch on None.
    """
    return core.set_tool_enabled(full_id, enabled)


# ============================================================
# Preference value collection
# ============================================================
def _json_safe(value):
    """Snapshot a preference value as plain Python data.

    RNA array views (bpy_prop_array) hold a pointer into the owning
    PropertyGroup's C-side storage. Storing one of those in a preset
    payload and then rebuilding the PG class leaves a dangling pointer,
    which crashes pyrna the next time setattr() reads it. Converting to
    a plain list here severs the reference.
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
    # plain data.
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
    # A float32 RNA property reads back as 0.20000000298023224, which
    # bloats every colour and scale in the payload and makes a hand-edited
    # file look wrong. Six decimals is finer than any preference this
    # add-on stores (colours, sizes, angles, timings).
    if isinstance(value, float):
        return round(value, FLOAT_DIGITS)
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
    come from a preset written by another build.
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

    # Scalar property: the value has to match the RNA type, so a
    # hand-edited or cross-build preset cannot hand a string to a bool.
    if array_len <= 0:
        if not _scalar_type_ok(prop, value):
            return False
        if prop.type == 'STRING' and len(value) > MAX_PREF_STRING:
            _reports.report_tool_error(
                "preset string value exceeds limit",
                extra={
                    "prop": local_name,
                    "length": len(value),
                    "max": MAX_PREF_STRING,
                },
            )
            return False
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
        _reports.report_tool_error(
            "refusing malformed array value",
            extra={
                "prop": local_name,
                "expected": array_len,
                "got": len(seq),
            },
        )
        return False

    if prop.type == 'BOOLEAN':
        return all(isinstance(x, (bool, int)) for x in seq)
    if prop.type in {'INT', 'FLOAT'}:
        return all(
            isinstance(x, (int, float)) and not isinstance(x, bool)
            for x in seq
        )
    if prop.type == 'STRING':
        if any(
            isinstance(x, str) and len(x) > MAX_PREF_STRING
            for x in seq
        ):
            _reports.report_tool_error(
                "preset string array value exceeds limit",
                extra={
                    "prop": local_name,
                    "max": MAX_PREF_STRING,
                },
            )
            return False
        return True
    return True


def _scalar_type_ok(prop, value):
    """Reject a scalar value that the RNA type cannot hold.

    Numeric RNA properties accept the JSON number shapes (an int for a
    float field is normal after a round trip); anything else, including
    a string handed to a bool, is refused so the caller can report the
    field as skipped instead of raising from setattr.
    """
    if value is None:
        return False
    if prop.type == 'BOOLEAN':
        return isinstance(value, (bool, int))
    if prop.type == 'INT':
        return isinstance(value, int) and not isinstance(value, bool)
    if prop.type == 'FLOAT':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if prop.type == 'STRING':
        return isinstance(value, str)
    return True


def _apply_tool_preferences(prefs_obj, tool, values):
    """Write snapshot values onto a tool's live preference group.

    Only fields that exist on the live group and accept the value are
    written; every other field keeps its current value and is returned
    as (tool_id, key, reason) so the caller can name it in the apply
    report.
    """
    short = tool.get("tool_id") or "?"
    attr = tool.get("_pref_pg_attr")
    if not attr:
        return [(short, "*", "No preference store")]
    pg = getattr(prefs_obj, attr, None)
    if pg is None:
        return [(short, "*", "No preference store")]

    skipped = []
    for local_name, value in values.items():
        if not hasattr(pg, local_name):
            skipped.append(
                (short, local_name, f"Field '{local_name}' no longer exists")
            )
            continue
        if not _validate_pref_value(pg, local_name, value):
            skipped.append(
                (short, local_name, f"Field '{local_name}' value rejected")
            )
            continue
        try:
            setattr(pg, local_name, value)
        except Exception as e:
            skipped.append(
                (short, local_name, f"Field '{local_name}' write failed")
            )
            _reports.report_tool_error(
                "failed to apply pref value",
                exc=e,
                extra={
                    "tool_id": short,
                    "prop": local_name,
                },
            )
    return skipped


# ============================================================
# Export
# ============================================================
def export_prefs(prefs_obj, core):
    """Snapshot the whole tool set as a preset payload."""
    enabled_map = {
        it.full_id: bool(it.enabled) for it in prefs_obj.tool_toggles
    }

    data = {
        "format": FORMAT_TAG,
        "plugin_version": _plugin_version(),
        "blender_version": _blender_version(),
        "tools": {},
    }
    disabled = []

    for short, full_id, tool in _iter_all_tools(core):
        enabled = enabled_map.get(
            full_id, bool(tool.get("enabled_by_default", True))
        )
        # A disabled tool is recorded by name only: it will not be loaded
        # when the preset is applied, so its values are unreadable noise.
        # The absence of a per-tool version bound is deliberate too -- the
        # bound is a property of the tool in *this* build, and the apply
        # side reads it from the live record instead of trusting a snapshot.
        if not enabled:
            disabled.append(short)
            continue
        entry = {}
        prefs = _collect_tool_preferences(prefs_obj, tool)
        if prefs:
            entry["prefs"] = prefs
        # The empty entry is kept on purpose: it is the only evidence that
        # the preset wants this tool enabled.
        data["tools"][short] = entry

    if disabled:
        data["disabled"] = disabled
    return data


# ============================================================
# Compatibility preview (dry-run)
# ============================================================
def _classify(core, data):
    """Split a payload into (applied, tool_skips, field_skips, unreadable)
    without touching state.

    The only whole-payload failure is "not an XNeko preset": the format
    tag is the type marker, no version field is consulted, and a leftover
    format version in an old file is ignored. Every entry that cannot be
    applied lands in the skipped lists with a human-readable reason, so
    the caller can report exactly what stayed at its current value
    instead of dropping it silently.

    ``applied``     list of (short, "enable"|"disable")
    ``tool_skips``  list of (short, reason) for whole-tool refusals
    ``field_skips`` list of (short, key, reason) for per-field refusals
    ``unreadable``  list of (short, reason) for malformed entries

    Two payload shapes are accepted. The current one stores enabled tools
    under "tools" (with an optional "prefs" block) and disabled ones as a
    flat "disabled" list of short ids. The older shape put every tool
    under "tools" with an "enabled" flag plus per-tool version bounds;
    those bounds are read but ignored now, because the live tool record
    already carries the authoritative ones.
    """
    # The payload must be a dict before any .get() is safe. A top-level
    # list/string (bad BOM/JSON) must fail loudly instead of raising
    # AttributeError mid-loop.
    if not isinstance(data, dict):
        raise ValueError("XNeko preferences payload must be a dict")

    if data.get("format") != FORMAT_TAG:
        raise ValueError("Not an XNeko preferences file")

    saved_tools = data.get("tools")
    if saved_tools is None:
        saved_tools = {}
    if not isinstance(saved_tools, dict):
        # A malformed tools block fails the whole payload: nothing can
        # be applied and every entry would be unreadable anyway.
        raise ValueError("XNeko preferences 'tools' must be a dict")

    saved_disabled = data.get("disabled")
    if saved_disabled is None:
        saved_disabled = []
    if not isinstance(saved_disabled, list):
        saved_disabled = []

    available = {}
    for short, _full, tool in _iter_all_tools(core):
        available[short] = tool

    applied = []
    tool_skips = []
    field_skips = []
    unreadable = []

    for short, saved in saved_tools.items():
        if not isinstance(saved, dict):
            unreadable.append((short, "Malformed entry"))
            continue

        tool = available.get(short)
        if tool is None:
            tool_skips.append((short, "Tool not installed (removed or renamed in this build)"))
            continue

        if not tool.get("compatible", True):
            tool_skips.append(
                (short, tool.get("incompatible_reason", "Incompatible"))
            )
            continue

        target = bool(saved.get("enabled", True))
        # An untested tool is applied like any other. The warning is
        # surfaced by the callers (import_prefs reports it, the Apply
        # dialog shows it per row).
        applied.append((short, "enable" if target else "disable"))

    for short in saved_disabled:
        if not isinstance(short, str):
            unreadable.append((str(short), "Malformed disabled entry"))
            continue
        tool = available.get(short)
        if tool is None:
            tool_skips.append((short, "Tool not installed (removed or renamed in this build)"))
            continue
        if not tool.get("compatible", True):
            tool_skips.append(
                (short, tool.get("incompatible_reason", "Incompatible"))
            )
            continue
        applied.append((short, "disable"))

    return applied, tool_skips, field_skips, unreadable


# ============================================================
# Import (apply)
# ============================================================
def import_prefs(prefs_obj, core, data, only_tools=None):
    """Apply a preset to the live add-on state.

    Applying overwrites only what the preset names and what still
    matches: a tool that is gone, out of its version range, or a field
    that no longer exists keeps its current value and is reported.

    ``only_tools`` is the sole filter for which entries are acted on: when
    given, every short id outside the set is skipped and recorded as
    "Deselected". Callers that present a per-entry checkbox UI build this
    set instead of filtering the loop themselves, so the two layers cannot
    disagree about what was applied.

    Returns (applied, tool_skips, field_skips, unreadable):
      applied     list of (short, "enable"|"disable") that were acted on
      tool_skips  list of (short, reason) for whole-tool refusals
      field_skips list of (short, key, reason) for per-field refusals
      unreadable  list of (short, reason) for malformed entries

    Each entry that is acted on is reported back exactly once, in one of
    the returned lists. An entry is never silently dropped: a short id
    whose registry entry disappeared between classification and apply is
    recorded in the skipped list like any other refused entry, and a
    single refused field is recorded alongside the tool it belongs to.
    """
    applied, tool_skips, _field_skips, unreadable = _classify(core, data)
    field_skips = list(_field_skips)

    saved_tools = data.get("tools", {})

    short_to_full = {}
    for short, full, _tool in _iter_all_tools(core):
        short_to_full[short] = full

    toggles = {it.full_id: it for it in prefs_obj.tool_toggles}

    applied_out = []
    skipped_out = [(short, reason) for short, reason in tool_skips]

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

        saved_entry = saved_tools.get(short) or {}
        # ``info`` is the verdict from _classify and is authoritative:
        # a tool listed under "disabled" has no entry in saved_tools at
        # all, so falling back to saved_entry["enabled"] would default to
        # True and enable exactly the tools the preset turned off.
        target = (info == "enable")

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

        # An untested tool is applied and the importer says so (reports
        # channel; the Apply dialog adds its own per-row warning). The
        # hint is informational, not a gate.
        tool = core._TOOL_REGISTRY.get(full_id)
        if tool is not None and \
                tool.get("compat_status") == "untested":
            _reports.report_tool_error(
                "applied untested tool",
                extra={
                    "tool_id": short,
                    "blender": ".".join(str(x) for x in bpy.app.version[:3]),
                    "tested_up_to": ".".join(map(str, core.TESTED_MAX)),
                },
            )

        values = saved_entry.get("prefs")
        # The per-tool "prefs" block must be a dict. A list or scalar
        # would crash on values.items(); a malformed block is skipped
        # (and reported) rather than allowed to abort the whole import.
        if not isinstance(values, dict):
            if values is not None:
                field_skips.append((short, "*", "Malformed prefs block"))
                values = {}
        if target and values and tool is not None:
            field_skips.extend(
                _apply_tool_preferences(prefs_obj, tool, values)
            )

        applied_out.append((short, info))

    # Fold per-field and per-entry refusals into the flat skip list, so
    # a caller that only needs (applied, skipped) has every rejection
    # in one place; the structured lists carry the detail.
    skipped_out += [
        (short, reason) for short, _key, reason in field_skips
    ]
    skipped_out += list(unreadable)
    return applied_out, skipped_out, field_skips, unreadable


# ============================================================
# File I/O
# ============================================================
def save_to_file(path, data):
    """Write data as JSON atomically. Returns True on success.

    Raises only when the destination itself is unwritable; a failure
    is propagated so callers that surface it to the user can report it,
    instead of a half-written file being mistaken for a successful save.

    Uses a unique temp file (see atomic_io) so concurrent Blender
    instances never truncate the same inode, and keeps the unique tmp
    as a recoverable backup on a failed replace instead of deleting it.
    The raised error is the replace exception; the backup lives next to
    the destination.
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
        # a backup; re-raise the original error.
        if error is None:
            error = RuntimeError(
                f"atomic write of '{path}' failed without an exception"
            )
        raise error
    return True


def load_from_file(path):
    # utf-8-sig strips a leading UTF-8 BOM that some editors/text
    # re-exports prepend; a BOM under plain utf-8 would make json.load
    # fail on the first token.
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    # A top-level list/string must not survive: callers call data.get()
    # on the result, which would raise AttributeError on anything but a
    # dict. Fail here with a clear message.
    if not isinstance(data, dict):
        raise ValueError("XNeko preferences file must contain a dict")
    return data
