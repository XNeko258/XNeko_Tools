"""XNeko Tools — dynamic prop building, pref namespace, toggles and handlers."""
import sys
import hashlib

import bpy
from bpy.props import StringProperty, BoolProperty

from .. import core
from ..common import prefs_io
from ..common import project_store
from ..common import error_reports as _reports
from . import _state as _st
from . import _session

__xneko_framework__ = True


def _is_property_like(value):
    """Best-effort check that `value` is a bpy.props.* property.

    In Blender 2.8+ bpy.props.XxxProperty() returns a _PropertyDeferred
    instance whose 'function' attribute holds the factory callable
    (e.g. BoolProperty itself), NOT a string. Older builds may return
    a bare RNA property descriptor. Accept either shape.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return False

    # Primary path: _PropertyDeferred exposes the factory as 'function'.
    fn = getattr(value, "function", None)
    if callable(fn):
        return True

    # Fallback: any object already shaped like an RNA property.
    try:
        return isinstance(value, bpy.types.Property)
    except Exception:
        return False


# ==================================================
# Helpers
# ==================================================


def _reset_pref_prefixes():
    _st._pref_prefix_map.clear()


# Blender's RNA identifier limit is 63 characters. The generated class
# name is "XNekoToolPrefs_{attr}_g{gen}", so attr must leave headroom
# for the fixed prefix ("XNekoToolPrefs_" = 15 chars) plus the "_g" and
# a multi-digit generation counter. 40 keeps attr under the limit even
# with a 20-digit generation, and the class-name length is re-checked
# in _build_tool_pg_classes as a second line of defense (P2-22).
_PREF_ATTR_MAX_LEN = 40


def _make_pref_attr(full_id):
    """Return a short, unique, stable attribute name for a tool's PG pointer.

    XNekoPreferences holds one PointerProperty per tool. The full
    dotted module path can exceed Blender's 63-char RNA name limit, so
    each tool gets a name bound to its ``tool_id`` (``t_<tool_id>``).
    Binding to ``tool_id`` instead of a sequential ``t1/t2/...`` counter
    means the same tool always maps to the same attribute name, no
    matter how many other tools exist or in what order they are
    registered (hot reload, add/remove tools).

    The returned name is capped at _PREF_ATTR_MAX_LEN (not 63) so the
    full generated class name never overflows Blender's RNA limit; the
    class-name length itself is also checked in _build_tool_pg_classes.
    """
    cached = _st._pref_prefix_map.get(full_id)
    if cached is not None:
        return cached
    tool_id = core.get_short_id(full_id)
    if tool_id:
        name = f"t_{tool_id}"
        if len(name) <= _PREF_ATTR_MAX_LEN:
            _st._pref_prefix_map[full_id] = name
            return name
    # Defensive fallback for an unregistered or unusually long tool_id:
    # a short hash of the full id keeps the name unique and in-range.
    digest = hashlib.md5(full_id.encode("utf-8", "surrogatepass")).hexdigest()[:10]
    name = f"t_{digest}"
    _st._pref_prefix_map[full_id] = name
    return name


def _build_tool_pg_classes():
    """Create one PropertyGroup class per tool.

    Each class holds only that tool's preference_props, so no single
    RNA type accumulates annotations across tools. Returns a list of
    (pg_cls, attr_name, tool_record) tuples. Class names carry a
    build-generation suffix so successive rebuilds do not clash while
    the previous generation is still registered.
    """
    _st._build_generation += 1
    gen = _st._build_generation

    _reset_pref_prefixes()
    result = []

    for full_id, tool in core._TOOL_REGISTRY.items():
        actual_tool_id = tool.get("tool_id", full_id)
        props = tool.get("preference_props") or {}

        tool_annotations = {}
        for name, prop in props.items():
            if not _is_property_like(prop):
                core._state.registration_issues.append({
                    "type": "invalid_pref_prop",
                    "tool_id": actual_tool_id,
                    "paths": [f"{full_id}.preference_props['{name}']"],
                    "error": (
                        f"value is {type(prop).__name__}, expected a "
                        f"bpy.props property (e.g. BoolProperty())"
                    ),
                })
                print(
                    f"[XNeko] dropped preference_props['{name}'] of "
                    f"{actual_tool_id}: not a bpy.props property"
                )
                mod = tool.get("module")
                mod_file = getattr(mod, "__file__", None) if mod else None
                _reports.report_tool_error(
                    "invalid preference prop dropped",
                    extra={
                        "tool_id": actual_tool_id,
                        "name": name,
                        "value_type": type(prop).__name__,
                        "file": mod_file,
                        "field": "preference_props",
                        "line": core.find_assignment_line(
                            mod_file, "preference_props"
                        ),
                    },
                )
                continue
            tool_annotations[name] = prop

        if not tool_annotations:
            tool["_pref_pg_cls"] = None
            tool["_pref_pg_attr"] = None
            continue

        attr_name = _make_pref_attr(full_id)
        cls_name = f"XNekoToolPrefs_{attr_name}_g{gen}"
        # Re-check the full class name against Blender's 63-char RNA
        # limit. _make_pref_attr keeps attr short enough for realistic
        # generation counters, but a runaway generation or a
        # pathological tool_id could still overflow. Falling back to a
        # hash name here keeps a single long id from dragging every
        # tool's preferences through the include_tool_props=False
        # fallback (P2-22).
        if len(cls_name) > 63:
            digest = hashlib.md5(
                full_id.encode("utf-8", "surrogatepass")
            ).hexdigest()[:10]
            attr_name = f"t_{digest}"
            cls_name = f"XNekoToolPrefs_{attr_name}_g{gen}"
        pg_cls = type(
            cls_name,
            (bpy.types.PropertyGroup,),
            {"__annotations__": tool_annotations},
        )

        tool["_pref_pg_cls"] = pg_cls
        tool["_pref_pg_attr"] = attr_name
        result.append((pg_cls, attr_name, tool))

    return result


def _full_id_map():
    """Return {tool_id: full_id} for every registered tool."""
    return {
        tool["tool_id"]: fid
        for fid, tool in core._TOOL_REGISTRY.items()
    }


def _set_tool_enabled(full_id, enabled):
    """Route to core.set_tool_enabled (tri-state: None/False/True).

    The wrapper exists so toggle callers have one import point for the
    semantic and never mix the short tool_id into the full_id parameter
    (P1-1). It does no extra compatibility checking -- core owns that
    (P2-20).
    """
    return core.set_tool_enabled(full_id, enabled)


def _redraw_view3d(context=None):
    # bpy.context during addon registration is a _RestrictContext that
    # has no 'screen'. Accessing it raises AttributeError. Since this
    # helper is called from property update callbacks that also fire
    # during init_tool_toggles(), every access must be defensive.
    screen = None
    if context is not None:
        try:
            screen = context.screen
        except Exception:
            screen = None
    if screen is None:
        try:
            screen = bpy.context.screen
        except Exception:
            return
    if screen is None:
        return
    for area in screen.areas:
        if area.type == 'VIEW_3D':
            area.tag_redraw()


class _ToolPrefNamespace:
    """Thin wrapper around a tool's preference PropertyGroup."""

    def __init__(self, pg, declared_names=()):
        object.__setattr__(self, "_pg", pg)
        object.__setattr__(self, "_declared_names", tuple(declared_names))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return getattr(self._pg, name)
        except AttributeError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        # Only non-underscore names are forwarded to the underlying
        # PropertyGroup. Any private attribute ("_pg", "_declared_names",
        # or anything future internals add) is stored on the wrapper via
        # object.__setattr__ so it never falls through to RNA setattr on
        # the group, which raises on unknown attributes (P2-21).
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._pg, name, value)

    def prop(self, layout, name, **kwargs):
        if not hasattr(self._pg, name):
            print(
                f"[XNeko] pref '{name}' not injected. "
                f"Restart Blender if you just added preference_props."
            )
            return None
        return layout.prop(self._pg, name, **kwargs)

    def __contains__(self, name):
        return hasattr(self._pg, name)

    def keys(self):
        # Read the declared names off the tool record instead of
        # filtering bl_rna.properties: a reflection-based answer also
        # returns the fields RNA adds to every PropertyGroup (owner,
        # id_data, name, rna_type), and a deny-list cannot be complete.
        #
        # An empty tuple means the caller supplied no declaration
        # (older external callers, or a tool without preference_props),
        # so fall back to reflection. That fallback is still lossy for
        # those groups, but it is the best answer available without
        # source data. Both branches return list, so a caller never has
        # to care which path produced the result.
        if self._declared_names:
            return list(self._declared_names)
        return [
            k for k in self._pg.bl_rna.properties.keys()
            if k not in ("name", "rna_type", "owner", "id_data")
        ]


# ==================================================
# Per-tool toggle
# ==================================================
class XNekoToolToggle(bpy.types.PropertyGroup):
    tool_id: StringProperty()
    display_name: StringProperty()
    enabled: BoolProperty(
        default=True,
        update=lambda self, ctx: _on_toggle(self, ctx),
    )
    expanded: BoolProperty(default=False)


# ==================================================
# Toggle / handler callbacks
# ==================================================
# Suppresses _on_use_project_prefs_toggle while hot_reload_tools
# restores the UI snapshot. Without this, restoring a saved
# use_project_prefs=True would immediately re-import the .blend's
# stored prefs, only for tool_snapshot to overwrite them one step
# later. The checkbox state is restored; the actual apply is left
# to the next .blend load or an explicit user toggle.


def _on_use_project_prefs_toggle(self, context):
    """Apply the loaded .blend's stored prefs when the user opts in.

    Note: unchecking 'Use Project Preferences' does NOT roll back the
    current state. It only means the next .blend load will skip the
    project-prefs branch and fall back to the session state.
    """
    if _st._suppress_project_prefs_apply > 0:
        return
    if not self.use_project_prefs:
        return
    data, present = project_store.get_project_data()
    if not present:
        return
    prefs_io.import_prefs(self, core, data)
    _redraw_view3d(context)
    _session._write_session()


@bpy.app.handlers.persistent
def _on_load_post(dummy):
    """Restore preferences when a .blend is loaded.

    Order of precedence:
      1. If Use Project Preferences is enabled AND the loaded file
         carries project prefs, apply those.
      2. Otherwise fall back to the last session state (the state at
         the time Blender was last closed).

    The session fallback is important: without it, loading a .blend
    that carries no prefs would leave the tool states exactly as the
    previously loaded file left them, rather than as the user last
    configured them.
    """
    try:
        addon = bpy.context.preferences.addons.get(_st.PACKAGE)
        if not addon:
            return
        p = addon.preferences

        # The .blend has just been swapped, so any cached project data
        # derived from the previous file is stale. Invalidate before read.
        project_store._invalidate_project_data_cache()

        if p.use_project_prefs:
            data, present = project_store.get_project_data()
            if present:
                applied, skipped = prefs_io.import_prefs(p, core, data)
                print(f"[XNeko] Loaded project prefs: applied "
                      f"{len(applied)}, skipped {len(skipped)}")
                for short, reason in skipped:
                    print(f"[XNeko]   skipped {short}: {reason}")
                _redraw_view3d()
                return

        # No project prefs (or the option is off): restore session.
        # apply_session_diff also guarantees every session-enabled tool is
        # loaded, since this load_post path has no later load pass (P2-31).
        _session.apply_session_diff()
        _redraw_view3d()
    except Exception as exc:
        print(f"[XNeko] load_post handler failed: {exc}")


@bpy.app.handlers.persistent
def _on_save_pre(dummy):
    """Persist preferences when a .blend is saved.

    Always refreshes the session file (so the state is retained even
    if the user never saves preferences explicitly). Additionally,
    writes the prefs into the .blend when Save Preferences to .blend
    is enabled.
    """
    try:
        addon = bpy.context.preferences.addons.get(_st.PACKAGE)
        if not addon:
            return
        p = addon.preferences

        if _st._session_dirty_rev and not _session._flush_session_now():
            print(
                "[XNeko] save_pre: session state was not written; "
                "the .blend save continues"
            )

        if p.save_to_project:
            project_data = prefs_io.export_prefs(p, core, name="__project__")
            written = project_store.set_project_data(project_data)
            if not written:
                print(
                    "[XNeko] save_pre: project preferences were not "
                    "written to any scene"
                )
    except Exception as exc:
        print(f"[XNeko] save_pre handler failed: {exc}")


# ==================================================
# Access layer
# ==================================================


def _get_prefs_obj():
    if _st._cached_prefs_obj is not None:
        return _st._cached_prefs_obj
    addon = bpy.context.preferences.addons.get(_st.PACKAGE)
    if not addon:
        return None
    _st._cached_prefs_obj = addon.preferences
    return _st._cached_prefs_obj


def _invalidate_prefs_cache():
    _st._cached_prefs_obj = None
    project_store._invalidate_project_data_cache()


def _make_tool_namespace(tool):
    prefs_obj = _get_prefs_obj()
    if prefs_obj is None:
        return None
    attr = tool.get("_pref_pg_attr")
    if not attr:
        return None
    pg = getattr(prefs_obj, attr, None)
    if pg is None:
        return None
    declared = tuple(tool.get("preference_props") or ())
    return _ToolPrefNamespace(pg, declared)


def get_tool_prefs(tool_id):
    """Public accessor for tools to read/write their own prefs."""
    tool = core.get_tool_by_id(tool_id)
    if tool is None:
        return None
    return _make_tool_namespace(tool)


# ==================================================
# Callbacks
# ==================================================


def _on_toggle(item, context=None):
    if _st._toggle_in_progress:
        return
    if core.is_toggle_suppressed():
        # Fired during init_tool_toggles() or a batch import, which
        # only reset toggle values. Actual load/unload is driven
        # separately by load_enabled_tools() / import_prefs().
        return
    _st._toggle_in_progress = True
    try:
        tool = core._TOOL_REGISTRY.get(item.tool_id)
        if tool is None:
            return
        if item.enabled and not tool.get("compatible", True):
            item.enabled = False
            print(f"[XNeko] {item.tool_id} cannot be enabled: "
                  f"{tool['incompatible_reason']}")
            # The re-entrant call triggered by the line above was
            # suppressed by the guard, so persist the rejection here.
            _session._write_session()
            return
        result = _set_tool_enabled(item.tool_id, item.enabled)
        if result is False and item.enabled:
            # Load failed (the id is known but the tool could not
            # register): flip the checkbox back so the UI never shows
            # "enabled" for a tool that is not running. None (unknown
            # id) is not a load failure -- a stale toggle row for a
            # tool that disappeared from the registry is left alone
            # rather than producing a fake failure report (P0-13).
            item.enabled = False
            print(f"[XNeko] {item.tool_id} failed to load; "
                  f"toggle reverted")
        _redraw_view3d(context)
        _session._write_session()
    finally:
        _st._toggle_in_progress = False


def _drop_tool_submodules():
    """Evict every non-framework module under the addon package."""
    prefix = _st.PACKAGE + "."
    dropped = 0
    for name in list(sys.modules.keys()):
        if not name.startswith(prefix):
            continue
        mod = sys.modules.get(name)
        if mod is None:
            continue
        if getattr(mod, "__xneko_framework__", False):
            continue
        sys.modules.pop(name, None)
        dropped += 1
    return dropped


# ==================================================
# Toggle list helpers
# ==================================================


def init_tool_toggles():
    """Synchronize the toggle list with the registry, in place.

    The previous version cleared the collection and re-added every
    entry. Each clear()+add() pair fires a collection notification and
    re-populates every row's RNA, which storms the UI when toggles are
    rebuilt (hot reload, register). Sync in place instead: add rows for
    tools that are missing, drop rows for tools that left the registry,
    and only write values that actually changed (P2-12). This keeps the
    existing collection pointers alive and leaves unrelated rows alone.

    Both session write and per-toggle load are suppressed during this
    pass: the values here are provisional, and the actual load/unload
    is driven by load_enabled_tools() right after.
    """
    p = _st.get_prefs_or_none()
    if p is None:
        return
    _session._push_suppress_session()
    core.push_toggle_suppress()
    try:
        existing = {it.tool_id: it for it in p.tool_toggles}

        # Drop rows whose tool left the registry.
        for tool_id in [tid for tid in existing if tid not in core._TOOL_REGISTRY]:
            idx = next(
                (i for i, it in enumerate(p.tool_toggles)
                 if it.tool_id == tool_id),
                None,
            )
            if idx is not None:
                p.tool_toggles.remove(idx)
                del existing[tool_id]

        # Add missing rows and update changed values.
        for tool_id, tool in core._TOOL_REGISTRY.items():
            item = existing.get(tool_id)
            if item is None:
                item = p.tool_toggles.add()
                item.tool_id = tool_id
                existing[tool_id] = item
            if item.display_name != tool["display_name"]:
                item.display_name = tool["display_name"]

            # T17: per-status default.
            #  - incompatible: never on (the row is disabled in the UI).
            #  - untested: keep the previous toggle state when the row
            #    already exists (the user's last decision survives a hot
            #    reload / re-init); a fresh row falls back to the tool's
            #    declared default.
            #  - compatible: the tool's declared default.
            if not tool.get("compatible", True):
                want_enabled = False
            elif tool.get("compat_status") == "untested" \
                    and item is not None:
                want_enabled = item.enabled
            else:
                want_enabled = tool.get("enabled_by_default", True)
            if item.enabled != want_enabled:
                item.enabled = want_enabled
    finally:
        core.pop_toggle_suppress()
        _session._pop_suppress_session()
    _st._invalidate_groups_cache()


def load_enabled_tools():
    """Load every tool whose toggle is currently enabled.

    Returns the tool ids that were enabled but did not load, after
    rolling their checkbox back to off.

    The return value used to be dropped silently: set_tool_enabled
    reports False on a failed load (the tool is rolled back, and P0-8
    also rolls back a partial class registration), and the checkbox kept
    saying "on" for a tool that registered nothing -- with no line
    anywhere saying so (P0-9). The checkbox is now rolled back here so
    the UI matches reality; the caller additionally records the ids in
    registration_issues and forces a critical report.
    """
    prefs = bpy.context.preferences.addons.get(_st.PACKAGE)
    if not prefs:
        return []
    failed = []
    toggles = prefs.preferences.tool_toggles
    for item in toggles:
        if not item.enabled:
            continue
        tool_id = item.tool_id
        result = core.set_tool_enabled(tool_id, True)
        if result is not False:
            # True = loaded. None = the id is not in the registry (a
            # stale toggle row); that is not a load failure and must
            # not produce a fake report pointing at a tool that does
            # not exist (P0-13).
            continue
        failed.append(tool_id)
        print(
            f"[XNeko] '{tool_id}' is enabled but did not load; "
            f"the toggle is rolled back to off"
        )
        _reports.report_tool_error(
            "enabled tool failed to load at startup",
            extra={
                "tool_id": tool_id,
                "effect": (
                    "toggle rolled back to off; the tool registered "
                    "nothing, see logs for the failure"
                ),
            },
        )
    if failed:
        # Flip the checkbox back so the UI does not claim a tool is
        # running when it registered nothing. Suppressions keep the RNA
        # write from firing the toggle update callback (which would try
        # to load/unload again) or scheduling a session write mid-init.
        failed_ids = set(failed)
        core.push_toggle_suppress()
        _session._push_suppress_session()
        try:
            for item in toggles:
                if item.tool_id in failed_ids:
                    item.enabled = False
        finally:
            core.pop_toggle_suppress()
            _session._pop_suppress_session()
    return failed


def clear_tool_toggles():
    prefs = bpy.context.preferences.addons.get(_st.PACKAGE)
    if not prefs:
        return
    prefs.preferences.tool_toggles.clear()
    _st._invalidate_groups_cache()