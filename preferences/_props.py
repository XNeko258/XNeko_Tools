"""XNeko Tools — dynamic prop building, pref namespace, toggles and handlers."""
import sys
import importlib
import hashlib
import json
import os

import bpy
from bpy.props import StringProperty, BoolProperty

from .. import core
from ..common import error_reports as _reports
from . import _state as _st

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


def _module_path(full_id):
    """Filesystem path of a tool module, without importing it.

    The registry keys are full module ids (``XNeko_Tools.tools.<group>
    .<tool>``). The add-on root is derived from ``core.__file__``
    (``<root>/core/__init__.py``), so the source path is the dotted id
    with dots turned into separators. Used only by the static
    preference_props parse; a module that cannot be located that way
    simply falls back to the import path.
    """
    try:
        core_dir = os.path.dirname(core.__file__)
        root = os.path.dirname(core_dir)
        rel = full_id.split(".", 1)[1] if "." in full_id else full_id
        return os.path.join(root, rel.replace(".", os.sep) + ".py")
    except Exception:
        return None


# Blender's RNA identifier limit is 63 characters. The generated class
# name is "XNekoToolPrefs_<attr>", so attr must leave headroom for the
# fixed prefix ("XNekoToolPrefs_" = 15 chars). 40 keeps the full class
# name well under the limit, and the class-name length is re-checked in
# _build_tool_pg_classes as a second line of defense.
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


def _build_tool_pg_classes(enabled_ids=None):
    """Create one PropertyGroup class per enabled tool.

    Only tools that are (or will be) enabled get a PG: a disabled tool
    is not imported and gets no PG, so its module never executes. The
    module is imported here (when not already loaded) purely to read
    its preference_props; class registration stays with load_tool().

    ``enabled_ids`` is the set of full ids to build for. When None, the
    caller (install_preferences) expects the preference store's toggle
    rows to decide -- during the startup build the store may be absent
    (prefs class not registered yet), so the fallback is the tools'
    declared defaults.

    Each class holds only that tool's preference_props, so no single
    RNA type accumulates annotations across tools. Returns a list of
    (pg_cls, attr_name, tool_record) tuples. Class names derive from the
    tool_id alone and are identical across rebuilds; install_preferences
    unregisters the current classes before a rebuild, so a same-name
    class never clashes, and stored preference values keep resolving
    because the attribute path does not change.
    """
    _reset_pref_prefixes()
    result = []

    if enabled_ids is None:
        # Every registered tool gets a PG. Its props come from the static
        # AST parse, so a disabled tool's module is still never imported;
        # and because the PG exists before the user flips a toggle, a tool
        # can be enabled, disabled and re-enabled without rebuilding this
        # class -- which is what used to destroy every other tool's stored
        # values mid-session.
        enabled_ids = set(core._TOOL_REGISTRY)

    for full_id, tool in core._TOOL_REGISTRY.items():
        if full_id not in enabled_ids:
            tool["_pref_pg_cls"] = None
            tool["_pref_pg_attr"] = None
            continue

        actual_tool_id = tool.get("tool_id", full_id)

        # Preference props come from three sources, in order:
        #   1. the module, when it is already loaded (live values win);
        #   2. the static AST parse (F10/G5) -- no import, so a disabled
        #      tool's module never executes;
        #   3. a real import -- only for enabled tools whose declarations
        #      are not statically rebuildable.
        # The module is deliberately not stored on the record: load_tool()
        # owns "adopt the module and fill classes / scene_props / hooks /
        # ctx", and it only does so while tool["module"] is None.
        module = tool.get("module")
        props = tool.get("preference_props") or {}
        if module is not None:
            props = dict(getattr(module, "preference_props", {}))
        elif props:
            pass
        else:
            try:
                from ..core.discovery import static_preference_props
                props = static_preference_props(_module_path(full_id))
            except Exception:
                props = None
            if props:
                tool["preference_props"] = props
            else:
                # Static parse failed. An enabled tool may still import
                # (the documented one-import behaviour); a disabled tool
                # is skipped -- no PG, and its module stays out of
                # sys.modules (F10 close chain).
                if full_id not in enabled_ids:
                    tool["_pref_pg_cls"] = None
                    tool["_pref_pg_attr"] = None
                    continue
                try:
                    module = importlib.import_module(full_id)
                except Exception as e:
                    tool["_pref_pg_cls"] = None
                    tool["_pref_pg_attr"] = None
                    core._state.registration_issues.append({
                        "type": "import_failed",
                        "tool_id": actual_tool_id,
                        "paths": [full_id],
                        "error": str(e),
                    })
                    core._set_issue_severity(core._state.registration_issues[-1])
                    _reports.report_tool_error(
                        "tool import failed while building preferences",
                        exc=e,
                        extra={
                            "tool_id": actual_tool_id,
                            "module": full_id,
                            "effect": (
                                "no preference PG built; the tool may not load"
                            ),
                        },
                    )
                    continue
                props = dict(getattr(module, "preference_props", {}))
                tool["preference_props"] = props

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
                core._set_issue_severity(core._state.registration_issues[-1])
                _reports.report_tool_error(
                    "invalid preference prop dropped",
                    extra={
                        "tool_id": actual_tool_id,
                        "name": name,
                        "value_type": type(prop).__name__,
                        "file": getattr(module, "__file__", None),
                        "field": "preference_props",
                        "line": core.find_assignment_line(
                            getattr(module, "__file__", None),
                            "preference_props",
                        ),
                        "effect": "the prop is not injected",
                    },
                )
                continue
            tool_annotations[name] = prop

        if not tool_annotations:
            tool["_pref_pg_cls"] = None
            tool["_pref_pg_attr"] = None
            continue

        attr_name = _make_pref_attr(full_id)
        cls_name = f"XNekoToolPrefs_{attr_name}"
        # Re-check the full class name against Blender's 63-char RNA
        # limit. _make_pref_attr keeps attr short enough, but a
        # pathological tool_id could still overflow. Falling back to a
        # hash name here keeps a single long id from dragging every
        # tool's preferences through the include_tool_props=False
        # fallback.
        if len(cls_name) > 63:
            digest = hashlib.md5(
                full_id.encode("utf-8", "surrogatepass")
            ).hexdigest()[:10]
            attr_name = f"t_{digest}"
            cls_name = f"XNekoToolPrefs_{attr_name}"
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


def _snapshot_prefs_state(p):
    """Capture the preference instance's mutable state.

    A rebuild discards the live prefs instance (hot reload and a toggle
    reinstall both do it), so everything the UI shows must be captured
    first and written back onto the fresh instance.

    Returns (enabled_map, expanded_map, ui_scalars). enabled_map is
    full_id -> enabled flag; expanded_map is full_id -> expanded flag;
    ui_scalars holds the non-collection scalar properties (panel
    category, section toggles, preset selection, ...).
    """
    enabled_map = {}
    expanded_map = {}
    try:
        for it in p.tool_toggles:
            enabled_map[it.full_id] = bool(it.enabled)
            expanded_map[it.full_id] = bool(it.expanded)
    except Exception:
        pass

    ui_scalars = {}
    _SKIP = {
        "name", "rna_type",
        "tool_toggles", "registration_issues", "plugin_version",
    }
    try:
        for prop in p.bl_rna.properties:
            ident = prop.identifier
            if ident.startswith("rna_") or ident in _SKIP:
                continue
            if prop.type not in {'BOOLEAN', 'INT', 'FLOAT',
                                 'STRING', 'ENUM'}:
                continue
            try:
                ui_scalars[ident] = getattr(p, ident)
            except Exception:
                pass
    except Exception:
        pass
    return enabled_map, expanded_map, ui_scalars


def _restore_prefs_state(p, enabled_map, expanded_map):
    """Write a snapshot back onto a fresh preferences instance.

    The counterpart of _snapshot_prefs_state(). Toggle values are
    written suppressed so no per-row load/unload fires; loading is
    driven separately by the caller.
    """
    core.push_toggle_suppress()
    try:
        for it in p.tool_toggles:
            if it.full_id in expanded_map:
                try:
                    it.expanded = expanded_map[it.full_id]
                except Exception:
                    pass
            want = enabled_map.get(it.full_id)
            if want is not None and it.enabled != want:
                try:
                    it.enabled = want
                except Exception:
                    pass
    finally:
        core.pop_toggle_suppress()


def _set_tool_enabled(full_id, enabled):
    """Route to core.set_tool_enabled (tri-state: None/False/True).

    The wrapper exists so toggle callers have one import point for the
    semantic and never mix the short tool_id into the full_id parameter.
    It does no extra compatibility checking -- core owns that.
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
        # the group, which raises on unknown attributes.
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._pg, name, value)

    def prop(self, layout, name, **kwargs):
        if not hasattr(self._pg, name):
            _reports.report_tool_error(
                "pref prop not injected",
                extra={
                    "prop": name,
                    "effect": (
                        "restart Blender after adding preference_props"
                    ),
                },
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
    full_id: StringProperty()
    display_name: StringProperty()
    enabled: BoolProperty(
        default=True,
        update=lambda self, ctx: _on_toggle(self, ctx),
    )
    expanded: BoolProperty(default=False)


# ==================================================
# Handler callbacks
# ==================================================
@bpy.app.handlers.persistent
def _on_load_post(dummy):
    """Re-establish the persisted tool state after a .blend is loaded.

    The add-on preferences are the single source of truth for which
    tools are enabled, and they persist natively in the user
    preferences, independently of the .blend being opened. Opening a
    file therefore changes no state: this handler only restores the
    invariant that every enabled tool is actually running and that its
    preference group exists, which a load can otherwise miss (a file
    opened from a second window, or a tool enabled while no preference
    panel had been drawn yet).
    """
    try:
        addon = bpy.context.preferences.addons.get(_st.PACKAGE)
        if not addon or addon.preferences is None:
            return
        p = addon.preferences

        # The load_post handler can fire during add-on enable, before
        # init_tool_toggles() has synchronized the toggle rows with the
        # registry. At that point the rows still carry the RNA defaults
        # (all enabled), and acting on them would enable every tool.
        if not _st._prefs_initialized:
            return

        # A .blend load is a cheap repair point for the stored rows: the
        # user preferences can hold rows written by an older install (a
        # tool that no longer exists, a duplicate row, an empty id), and
        # those rows are what produced a phantom root tab and shifted
        # labels. The sync below is in place and idempotent, so a clean
        # store costs one pass over the rows and changes nothing, while a
        # stale one heals before the load pass reads the flags.
        try:
            init_tool_toggles()
        except Exception as exc:
            _reports.report_tool_error(
                "toggle row sync failed",
                exc=exc,
                extra={
                    "effect": "stale rows may stay in the tools panel",
                },
            )

        # import_prefs only drives a load when the toggle differs from
        # the snapshot value, so the "toggle on but module not loaded"
        # case needs this explicit pass. Incompatible tools stay closed:
        # set_tool_enabled refuses them.
        for it in p.tool_toggles:
            if not it.enabled:
                continue
            try:
                core.set_tool_enabled(it.full_id, True)
            except Exception:
                pass
        _redraw_view3d()
    except Exception as exc:
        _reports.report_tool_error(
            "load_post handler failed",
            exc=exc,
            extra={"effect": "tool state not re-checked after a file load"},
        )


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
    if not _st._prefs_initialized:
        # The userpref restore at enable assigns stored toggle values
        # before init_tool_toggles() has run; acting on those writes
        # would load tools and rebuild the prefs class mid-restore,
        # aborting the collection restore. The startup load pass drives
        # the real load after init_tool_toggles().
        return
    if core.is_toggle_suppressed():
        # Fired during init_tool_toggles() or a batch import, which
        # only reset toggle values. Actual load/unload is driven
        # separately by load_enabled_tools() / import_prefs().
        return
    _st._toggle_in_progress = True
    try:
        tool = core._TOOL_REGISTRY.get(item.full_id)
        if tool is None:
            return
        if item.enabled and not tool.get("compatible", True):
            _reports.report_tool_error(
                "tool cannot be enabled",
                extra={
                    "tool_id": item.full_id,
                    "reason": tool["incompatible_reason"],
                    "effect": "the toggle was rejected",
                },
            )
            # The row is disabled in the UI, so this branch is only
            # reachable through a script or preset writing the property
            # directly; reset the checkbox so it cannot stay "on" for a
            # tool that is not running. _toggle_in_progress is already
            # True, so this write cannot recurse into _on_toggle.
            item.enabled = False
            return
        result = _set_tool_enabled(item.full_id, item.enabled)
        if result is False and item.enabled:
            # Load failed (the id is known but the tool could not
            # register): flip the checkbox back so the UI never shows
            # "enabled" for a tool that is not running. None (unknown
            # id) is not a load failure -- a stale toggle row for a
            # tool that disappeared from the registry is left alone
            # rather than producing a fake failure report.
            item.enabled = False
            _reports.report_tool_error(
                "tool failed to load, toggle reverted",
                extra={
                    "tool_id": item.full_id,
                    "effect": "the checkbox shows the real state",
                },
            )
        _redraw_view3d(context)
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

    Sync in place rather than clearing and rebuilding: every clear() + add()
    pair fires a collection notification and repopulates each row's RNA,
    which storms the UI when the list is rebuilt on register or hot
    reload. The work itself lives in _reconcile_toggle_rows().

    The rows restored from the user preferences already hold the state
    the user last chose, so an existing row keeps its value and only a
    newly created row is seeded from the tool's declared default. The
    per-toggle load callback is suppressed during this pass: the actual
    load/unload is driven by load_enabled_tools() right after.
    """
    p = _st.get_prefs_or_none()
    if p is None:
        return
    core.push_toggle_suppress()
    try:
        _reconcile_toggle_rows(p)
    finally:
        core.pop_toggle_suppress()
    _st._prefs_initialized = True
    _st._invalidate_groups_cache()


def _toggle_row_ids(toggles):
    """Snapshot the row ids as plain strings.

    Reading into plain values first is what makes the reconciler safe: a
    CollectionProperty item wrapper addresses one slot of the collection's
    underlying array, and remove() shifts that array. A wrapper kept
    across a removal therefore starts reading -- and writing -- a
    *different* row, which is how a stale store turned into shifted tool
    labels, duplicate rows left behind and a phantom root group.
    """
    return [item.full_id for item in toggles]


def _reconcile_toggle_rows(prefs_obj):
    """Bring the toggle collection in line with the registry, in place.

    Every mutation goes through an index into the live collection; no
    item reference survives a removal. The order of operations matters:

      1. read the rows out as plain data;
      2. plan removals: a row whose full_id names no tool (a tool deleted
         from the tree, or an empty id left by an older store) and every
         duplicate of an id that appears more than once;
      3. remove them from the highest index down, so the indices planned
         in step 2 stay valid;
      4. rewrite display_name for the rows that survived -- the stored
         name can be stale, and a label must never follow a store whose
         row order changed;
      5. append a row for every registry tool that has none.

    Values the user chose survive: an existing row keeps its enabled /
    expanded flags, and only a new row is seeded from the tool's declared
    default (off for an incompatible tool).

    Returns (added, removed) row counts.
    """
    registry = core._TOOL_REGISTRY
    row_ids = _toggle_row_ids(prefs_obj.tool_toggles)

    # A row is kept only when its id names a live tool and it is the
    # first row for that id. Everything else is removed: an unknown id
    # has no group, no panel and no load target, so keeping it would
    # render a row that cannot work.
    kept = set()
    remove_idx = []
    for idx, full_id in enumerate(row_ids):
        if not full_id or full_id not in registry or full_id in kept:
            remove_idx.append(idx)
            continue
        kept.add(full_id)

    for idx in reversed(remove_idx):
        prefs_obj.tool_toggles.remove(idx)

    # Re-fetch each row by index instead of reusing any wrapper from the
    # loop above: the array moved under the removals.
    for idx in range(len(prefs_obj.tool_toggles)):
        item = prefs_obj.tool_toggles[idx]
        tool = registry.get(item.full_id)
        if tool is None:
            # Cannot happen after the removals; guarded so a future
            # mutation added above cannot write through a stale row.
            continue
        want_name = tool["display_name"]
        if item.display_name != want_name:
            item.display_name = want_name
        # An incompatible tool is never on: the row is disabled in the
        # UI, and a stored "on" would claim a tool is running that the
        # load path refuses.
        if not tool.get("compatible", True) and item.enabled:
            item.enabled = False

    added = 0
    for full_id, tool in registry.items():
        if full_id in kept:
            continue
        item = prefs_obj.tool_toggles.add()
        item.full_id = full_id
        item.display_name = tool["display_name"]
        item.enabled = (
            bool(tool.get("enabled_by_default", True))
            if tool.get("compatible", True) else False
        )
        added += 1
    return added, len(remove_idx)


def load_enabled_tools():
    """Load every tool whose toggle is currently enabled.

    Returns the tool ids that were enabled but did not load, after
    rolling their checkbox back to off.

    set_tool_enabled reports False on a failed load (the tool is rolled
    back, including a partial class registration), and the checkbox is
    rolled back here so the UI matches reality. The caller additionally
    records the returned ids in registration_issues and forces a
    critical report.
    """
    prefs = bpy.context.preferences.addons.get(_st.PACKAGE)
    if not prefs:
        return []
    failed = []
    toggles = prefs.preferences.tool_toggles
    # One ownership scan for the whole startup / reload load pass; it is
    # dropped again when the loop ends so a later decision is fresh.
    core.begin_idname_batch()
    try:
        failed = _load_enabled_tool_rows(toggles, failed)
    finally:
        core.end_idname_batch()
    if failed:
        _rollback_failed_rows(toggles, failed)
    return failed


def _load_enabled_tool_rows(toggles, failed):
    for item in toggles:
        if not item.enabled:
            continue
        full_id = item.full_id
        result = core.set_tool_enabled(full_id, True)
        if result is not False:
            # True = loaded. None = the id is not in the registry (a
            # stale toggle row); that is not a load failure and must
            # not produce a fake report pointing at a tool that does
            # not exist.
            continue
        failed.append(full_id)
        _reports.report_tool_error(
            "enabled tool failed to load at startup",
            extra={
                "tool_id": full_id,
                "effect": (
                    "toggle rolled back to off; the tool registered "
                    "nothing, see logs for the failure"
                ),
            },
        )
    return failed


def _rollback_failed_rows(toggles, failed):
    """Flip the checkbox back for every tool that did not load.

    Kept out of the load loop so the batch scope there stays one
    begin/end pair: the RNA write is suppressed so it cannot fire the
    toggle update callback and start a second load.
    """
    failed_ids = set(failed)
    core.push_toggle_suppress()
    try:
        for item in toggles:
            if item.full_id in failed_ids:
                item.enabled = False
    finally:
        core.pop_toggle_suppress()


def clear_tool_toggles():
    prefs = bpy.context.preferences.addons.get(_st.PACKAGE)
    if not prefs:
        return
    prefs.preferences.tool_toggles.clear()
    _st._invalidate_groups_cache()
