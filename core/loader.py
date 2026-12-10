# core/loader.py
# Tool loading, unloading, teardown, resource accounting (ToolContext),
# app-handler sweeping and batch toggle suppression (T12, T16).
#
# This module owns the load/unload half of the framework: loading a
# single tool (module import, class registration, scene-prop injection,
# on_load), unloading it, the teardown that makes unload safe even when
# a tool's own unload raised, the app-handler sweep that removes every
# handler a tool registered, and the push/pop suppression counter used
# by batch toggle operations. The diagnostics coordinator calls into
# this module for the batch paths; nothing here is defined anywhere
# else.
#
# ToolContext (T16) is the resource ledger the framework hands to every
# tool hook: on_load(ctx) registers resources through it, and the
# framework reclaims them in reverse registration order -- callback,
# timer, keymap, draw handler and custom teardown alike -- even when
# the tool's own on_unload raised.

import gc
import importlib
import sys

import bpy

from .state import (
    _TOOL_REGISTRY,
    _invalidate_tool_id_index,
    LOADED,
    FAILED,
    UNLOADED,
)
from .discovery import (
    find_assignment_line,
    find_class_line,
)
from .diagnostics import _report_diagnostic
from . import panels

__xneko_framework__ = True


# ============================================================
# ToolContext: per-tool resource ledger (T16)
# ============================================================
# The context is created for every load and handed to on_load(ctx).
# Each register_* call appends a (kind, payload) record; reclaim()
# walks the records in reverse order and releases each one, so a
# resource registered last is freed first. Every entry is guarded:
# a failure in one release reports and moves on to the next, so a
# broken teardown cannot strand the resources that came before it.
#
# The context lives as long as the tool: it is created at the start of
# load_tool() and only reclaimed after the tool's own on_unload has
# run (or been attempted). _teardown_tool_registration() reads
# tool["ctx"] so the on_load-failure rollback path reclaims through
# the same code as a normal unload.
class ToolContext:
    def __init__(self, tool_id):
        self.tool_id = tool_id
        self._entries = []

    def register_app_handler(self, handler_list, fn):
        """Register a persistent app handler.

        ``handler_list`` is a bpy.app.handlers.<event> list. The
        handler is appended only if it is not already present, so a
        double register cannot double-fire; the removal side removes
        only if present, so it cannot raise on an already-empty list.
        """
        if fn in handler_list:
            return
        handler_list.append(fn)
        self._entries.append(("handler", handler_list, fn))

    def register_timer(self, fn, first_interval=0.0, persistent=False):
        """Register a bpy.app.timers timer.

        ``first_interval`` is seconds before the first call,
        ``persistent`` keeps the timer across file loads. The callback
        decides the interval after that by its return value (None
        unregisters). Unregistering is membership-guarded, so an
        already-unregistered timer (one that returned None) is skipped
        without raising.
        """
        bpy.app.timers.register(
            fn, first_interval=first_interval, persistent=persistent
        )
        self._entries.append(("timer", fn))

    def register_keymap(self, keymap, keymap_item):
        """Register a keymap item for removal.

        ``keymap`` is the KeyMap and ``keymap_item`` the KeyMapItem
        returned by keymap.keymap_items.new(...). Removal is
        membership-guarded because Blender may already have dropped the
        item (modal operators that remove their own keymap items on
        cancel).
        """
        self._entries.append(("keymap", keymap, keymap_item))

    def register_draw_handler(self, space_type, fn, args=(), region_type="WINDOW",
                              draw_type="POST_PIXEL"):
        """Register a draw handler.

        ``space_type`` is a bpy.types.Space* class (e.g.
        SpaceView3D), ``args`` the argument tuple passed to the
        callback, ``region_type`` the region ('WINDOW') and
        ``draw_type`` one of 'PRE_VIEW' / 'POST_VIEW' / 'POST_PIXEL'.
        The returned handle is stored; removal uses it, so a handler
        registered without one could never be removed.
        """
        handle = space_type.draw_handler_add(
            fn, args, region_type, draw_type
        )
        self._entries.append(("draw", space_type, handle, region_type))

    def register_teardown(self, fn):
        """Register a custom teardown callback.

        Called in reverse registration order, after every resource
        above it has been released. Use for cleanup that is not one of
        the four resource kinds (file handles, sockets, caches).
        """
        self._entries.append(("teardown", fn))

    def reclaim(self):
        """Release every registered resource, newest first.

        Each entry is released independently; a failure is reported and
        does not stop the remaining releases. The entry list is cleared
        at the end, so a second reclaim is a no-op. Idempotence matters
        for the on_load-failure path: the tool's own on_unload may have
        removed some resources before the framework reclaims the rest.
        """
        failures = []
        while self._entries:
            entry = self._entries.pop()
            kind = entry[0]
            try:
                if kind == "handler":
                    _handler_list, fn = entry[1], entry[2]
                    if fn in _handler_list:
                        _handler_list.remove(fn)
                elif kind == "timer":
                    _fn = entry[1]
                    if bpy.app.timers.is_registered(_fn):
                        bpy.app.timers.unregister(_fn)
                elif kind == "keymap":
                    _km, _kmi = entry[1], entry[2]
                    try:
                        _km.keymap_items.remove(_kmi)
                    except Exception:
                        pass
                elif kind == "draw":
                    _space, _handle, _region = entry[1], entry[2], entry[3]
                    try:
                        _space.draw_handler_remove(_handle, _region)
                    except Exception:
                        pass
                elif kind == "teardown":
                    entry[1]()
                else:
                    failures.append(f"unknown entry kind {kind!r}")
            except Exception as e:
                failures.append(f"{kind}: {e}")
        if failures:
            _report_diagnostic(
                f"[XNeko] {self.tool_id}: ToolContext.reclaim() "
                f"left {len(failures)} release failure(s)",
                console=None,
                extra={
                    "tool_id": self.tool_id,
                    "failures": "; ".join(failures),
                    "effect": (
                        "the failed resource may still be registered; "
                        "see the individual failure messages"
                    ),
                },
            )


# ============================================================
# App-handler index
# ============================================================
def _build_handler_index():
    """Snapshot every bpy.app.handlers list once (P2-5).

    unload_all_tools() sweeps one tool after another; the old per-tool
    scan walked every handler attribute for every tool, O(tools x
    handlers). The index is a dict {attr: [handlers snapshot]}; each
    tool then removes only its own callables from the same snapshots.
    """
    index = {}
    for attr in dir(bpy.app.handlers):
        if attr.startswith("_"):
            continue
        handlers = getattr(bpy.app.handlers, attr, None)
        if handlers is None or not hasattr(handlers, "remove"):
            continue
        try:
            index[attr] = list(handlers)
        except TypeError:
            continue
    return index


def _sweep_tool_handlers(module_name, index=None):
    """Remove every app handler whose callable lives in module_name's tree.

    Tools register their own handlers in on_load() and remove them in
    on_unload(). Two paths leave them behind: on_unload raises (printed
    and swallowed by unload_tool), and a hot reload rebuilds the module
    so the freshly appended function object is not the one that was
    registered before -- the tool's own `if fn not in handlers` guard
    then adds the new copy and keeps the old one, and the logic runs
    twice per event.

    bpy exposes no enumeration for draw handlers, so those remain the
    tool's responsibility and are not covered here.

    ``index`` is an optional _build_handler_index() result; the batch
    unload path builds it once and passes it down so N tools pay one
    handler walk instead of N (P2-5). A stale index is safe: a
    callable that was already removed simply fails the remove and is
    skipped.

    Returns the list of removed callables.
    """
    if not module_name:
        return []
    if index is None:
        index = _build_handler_index()
    prefix = module_name + "."
    removed = []
    # bpy.app.handlers.* are not builtin lists, so membership is tested
    # by duck typing rather than isinstance(handlers, list). The module
    # also carries non-handler attributes (persistent, ...), which the
    # index build filters out.
    for attr, snapshot in index.items():
        handlers = getattr(bpy.app.handlers, attr, None)
        if handlers is None:
            continue
        for fn in snapshot:
            mod = getattr(fn, "__module__", "") or ""
            if mod != module_name and not mod.startswith(prefix):
                continue
            try:
                handlers.remove(fn)
                removed.append(fn)
            except Exception:
                pass
    return removed


# ============================================================
# Teardown / state release
# ============================================================
def _teardown_tool_registration(tool, handler_index=None):
    """Unregister a tool's classes, scene props, and drop its module.

    Every step is guarded individually, and the state reset runs
    in a finally block, so a failure part-way through cannot leave the
    tool half-registered: classes gone but 'loaded' still True, a stale
    group counter keeping the group panel on screen, or a leftover
    module in sys.modules answering the next import.

    Safe to call from both unload_tool() and the on_load failure path.
    Does not touch tool['loaded'] or the group counter; those are the
    caller's responsibility so the two call sites stay in sync.

    ``handler_index`` is passed through to _sweep_tool_handlers(); the
    batch unload path builds it once (P2-5).
    """
    classes = tool.get("classes") or ()

    try:
        # Scene props injected by this tool
        for name in tool.get("_loaded_scene_props") or ():
            try:
                delattr(bpy.types.Scene, name)
            except Exception:
                pass

        # Non-PropertyGroup classes first (operators, panels, ...),
        # PropertyGroup classes last: a PropertyGroup pointer may be
        # read by a class that unregisters before it.
        #
        # A class that fails to unregister stays registered and would
        # raise "already registered as a subclass" on the next load, so
        # the failure is reported and the class is written back to the
        # tool record rather than swallowed silently (P0-7).
        failures = []
        for want_pg in (False, True):
            for cls in reversed(classes):
                if not isinstance(cls, type):
                    continue
                try:
                    is_pg = issubclass(cls, bpy.types.PropertyGroup)
                except TypeError:
                    continue
                if is_pg != want_pg:
                    continue
                try:
                    bpy.utils.unregister_class(cls)
                except Exception as e:
                    cls_name = getattr(cls, "__name__", repr(cls))
                    failures.append(cls_name)
                    _report_diagnostic(
                        f"[XNeko] unregister {cls_name} failed: {e}",
                        "class unregister failed",
                        exc=e,
                        extra={
                            "tool_id": tool.get("tool_id", "?"),
                            "cls": cls_name,
                            "file": getattr(
                                tool.get("module"), "__file__", None
                            ),
                            "field": f"class {cls_name}",
                            "effect": (
                                "the class is still registered; the next "
                                "load will hit 'already registered'"
                            ),
                        },
                    )
        tool["unregister_failures"] = failures

        # Drop the module cache for this tool subtree
        module_name = tool.get("module_name") or ""
        if module_name:
            prefix = module_name + "."
            for mod_name in list(sys.modules):
                if mod_name == module_name or mod_name.startswith(prefix):
                    sys.modules.pop(mod_name, None)
    finally:
        # Reclaim the per-tool resource ledger first: resources a tool
        # registered through ctx are released here even when the tool's
        # own on_unload raised or never ran (T16). The sweep below then
        # catches any app handler the tool attached directly.
        ctx = tool.get("ctx")
        if ctx is not None:
            ctx.reclaim()
            tool["ctx"] = None
        # Tool-owned app handlers are swept here instead of being left
        # to on_unload(): the call above is already the "on_unload
        # raised" path, and the module is about to be dropped from
        # sys.modules, so a surviving handler would keep firing into a
        # module that no longer answers imports.
        swept = _sweep_tool_handlers(
            tool.get("module_name") or "", index=handler_index
        )
        if swept:
            _report_diagnostic(
                f"[XNeko] removed {len(swept)} stale handler(s) left by "
                f"{tool.get('tool_id', '?')}",
                "tool left handlers registered after unload",
                extra={
                    "tool_id": tool.get("tool_id", "?"),
                    "handlers": ", ".join(
                        getattr(fn, "__name__", repr(fn)) for fn in swept
                    ),
                    "effect": "removed by the framework",
                },
            )

        # State reset is unconditional: a tool that failed to tear
        # down must not stay marked as loaded, or the registry would
        # keep a dead entry that can never be re-loaded.
        tool["module"] = None
        tool["classes"] = ()
        tool["scene_props"] = {}
        tool["on_load"] = None
        tool["on_unload"] = None
        tool["draw_preferences"] = None


def _release_tool_state(tool, handler_index=None):
    """Drop a tool back to the not-loaded state. Single implementation.

    Both the on_load failure path in load_tool() and the finally block
    of unload_tool() need exactly these three steps in this order. They
    used to repeat them with a comment telling the next reader to keep
    the copies in sync, which is how "loaded is True but classes is
    empty" and "the group counter still counts a tool that is gone"
    become reachable states. Group visibility is derived from the
    registry (core/panels.py), so there is no counter to keep in sync
    here (T11).

    Does not call on_unload(): the two callers differ in how they treat
    a failing on_unload (rollback prints and continues, unload_tool
    re-raises into its finally), and that difference is intentional.

    ``handler_index`` is passed through to _teardown_tool_registration()
    so the batch unload path pays one handler walk (P2-5).
    """
    _teardown_tool_registration(tool, handler_index=handler_index)
    tool["loaded"] = False
    tool["status"] = UNLOADED


# ============================================================
# Single tool load / unload
# ============================================================
def load_tool(full_id):
    """Load a tool by its full module id (key of _TOOL_REGISTRY).

    The parameter is deliberately named ``full_id``, not ``tool_id``:
    the registry is keyed by full module name, and the short tool_id is
    only ever resolved by get_tool_by_id(). A caller that passes a
    short id gets the documented behavior for an unknown id instead of
    silently no-oping on a name collision (P1-1).
    """
    tool = _TOOL_REGISTRY.get(full_id)
    if not tool or tool["loaded"]:
        return

    if not tool.get("compatible", True):
        print(f"[XNeko] refusing to load {full_id}: "
              f"{tool['incompatible_reason']}")
        return

    if tool["module"] is None:
        try:
            module = importlib.import_module(tool["module_name"])
        except Exception as e:
            print(f"[XNeko] re-import {tool['module_name']} failed: {e}")
            return

        tool["module"] = module
        tool["classes"] = tuple(getattr(module, "classes", ()))
        tool["preference_classes"] = tuple(
            getattr(module, "preference_classes", ())
        )
        tool["scene_props"] = dict(getattr(module, "scene_props", {}))
        tool["on_load"] = getattr(module, "on_load", None)
        tool["on_unload"] = getattr(module, "on_unload", None)
        tool["draw_preferences"] = getattr(module, "draw_preferences", None)
        # T16: a fresh context accompanies every load. It survives the
        # module drop and is reclaimed only after on_unload has run, so
        # resources the tool registered through it are tracked across
        # hot reloads that replace the module object.
        tool["ctx"] = ToolContext(tool["tool_id"] or full_id)

    panels.attach_panels_to_groups(tool)

    # Count class-registration failures across both branches. A single
    # class that fails to register leaves a half-built tool, so the load
    # is rolled back and reported as a failure instead of being counted
    # as loaded with the checkbox stuck on (P0-8).
    class_failures = 0

    # PropertyGroup classes
    for cls in tool["classes"]:
        if isinstance(cls, type) and issubclass(cls, bpy.types.PropertyGroup):
            try:
                bpy.utils.register_class(cls)
            except Exception as e:
                class_failures += 1
                _report_diagnostic(
                    f"[XNeko] register PropertyGroup "
                    f"{cls.__name__} failed: {e}",
                    f"PropertyGroup register failed: {cls.__name__}",
                    exc=e,
                    extra={"tool_id": full_id},
                )

    # Non-PropertyGroup classes
    #
    # Failures here used to be a single Console line, unlike the
    # PropertyGroup branch above and the scene-prop loop below, which
    # both go through the report channel. A class that never registers
    # is exactly the kind of "half a tool on screen" the report exists
    # to explain, so it now leaves the same trail: file, class, line.
    for cls in tool["classes"]:
        if isinstance(cls, type) and not issubclass(cls, bpy.types.PropertyGroup):
            try:
                bpy.utils.register_class(cls)
            except Exception as e:
                class_failures += 1
                cls_name = getattr(cls, "__name__", repr(cls))
                mod_file = getattr(tool.get("module"), "__file__", None)
                _report_diagnostic(
                    f"[XNeko] register {cls_name} failed: {e}",
                    "class registration failed",
                    exc=e,
                    extra={
                        "tool_id": full_id,
                        "cls": cls_name,
                        "file": mod_file,
                        "field": f"class {cls_name}",
                        "line": find_class_line(mod_file, cls_name),
                        "effect": (
                            "this class is not registered; the tool is "
                            "rolled back rather than staying half-loaded"
                        ),
                    },
                )

    # Scene prop injection. Track which ones actually succeeded so
    # unload never deletes a prop that was never injected.
    #
    # The tracking list is attached to the tool record before the
    # first setattr, and names are appended as they land. The previous
    # version assigned it once after the loop: an exception escaping
    # the loop (not the per-prop guard, which continues) left the
    # already-injected properties recorded nowhere, so unload skipped
    # them and they stayed on bpy.types.Scene for the rest of the
    # session under this tool's names.
    tool_file = getattr(tool["module"], "__file__", None)
    loaded_names = []
    tool["_loaded_scene_props"] = loaded_names

    for name, prop in tool["scene_props"].items():
        try:
            setattr(bpy.types.Scene, name, prop)
        except Exception as e:
            _report_diagnostic(
                f"[XNeko] Scene.{name} for {full_id} failed: {e}",
                "scene prop injection failed",
                exc=e,
                extra={
                    "tool_id": full_id,
                    "prop": name,
                    "file": tool_file,
                    "field": "scene_props",
                    "line": find_assignment_line(
                        tool_file, "scene_props"
                    ),
                },
            )
            continue
        loaded_names.append(name)

    # A class that failed to register leaves a half-built tool: the
    # checkbox would say "on" while the tool is missing pieces. Roll the
    # whole load back and report the failure instead (P0-8).
    if class_failures:
        _report_diagnostic(
            f"[XNeko] {full_id} failed to register "
            f"{class_failures} class(es); rolling back",
            "tool load rolled back: class registration failed",
            extra={
                "tool_id": full_id,
                "failed_classes": class_failures,
                "effect": (
                    "not loaded; the toggle is not left 'on' for a "
                    "half-registered tool"
                ),
            },
        )
        _release_tool_state(tool)
        tool["status"] = FAILED
        return

    # Mark loaded before on_load so the unload path stays consistent
    # if on_load fails. Group visibility needs no update here: it is
    # derived from this status field (T11).
    tool["loaded"] = True
    tool["status"] = LOADED
    tool["ctx"] = ToolContext(tool_id=full_id)

    if callable(tool["on_load"]):
        try:
            tool["on_load"](tool["ctx"])
        except Exception as e:
            _report_diagnostic(
                f"[XNeko] on_load for {full_id} failed, rolling back: {e}",
                "on_load failed, tool unloaded",
                exc=e,
                extra={"tool_id": full_id},
            )
            # Give the tool a chance to clean up whatever on_load
            # partially installed before we tear down. Guarded so a
            # second failure here cannot mask the original one.
            if callable(tool["on_unload"]):
                try:
                    tool["on_unload"](tool["ctx"])
                except Exception as unload_exc:
                    print(
                        f"[XNeko] on_unload during rollback for "
                        f"{full_id} failed: {unload_exc}"
                    )
            _release_tool_state(tool)
            tool["status"] = FAILED
            return


def unload_tool(full_id, handler_index=None):
    tool = _TOOL_REGISTRY.get(full_id)
    if not tool or not tool["loaded"]:
        return

    try:
        if callable(tool.get("on_unload")):
            try:
                tool["on_unload"](tool["ctx"])
            except Exception as e:
                print(f"[XNeko] on_unload for {full_id} failed: {e}")
    finally:
        # State reset runs even when on_unload raised: 'loaded' stuck
        # True blocks every later load. Group visibility derives from
        # the registry, so there is no counter to clear here (T11).
        _release_tool_state(tool, handler_index=handler_index)


def set_tool_enabled(full_id, enabled):
    """Enable or disable a tool by its full module id.

    Returns a tri-state so an unknown id is distinguishable from a
    failed load (P0-13):
      None  -- the id is not in _TOOL_REGISTRY at all
      False -- the id is known but the tool failed to load (or is
               version-incompatible)
      True  -- the requested state was reached

    The short tool_id is deliberately not accepted here: the registry
    is keyed by full module id, and short ids are resolved only by
    get_tool_by_id() (P1-1).
    """
    tool = _TOOL_REGISTRY.get(full_id)
    if tool is None:
        return None

    if enabled and not tool.get("compatible", True):
        print(f"[XNeko] cannot enable {full_id}: "
              f"{tool['incompatible_reason']}")
        return False

    if enabled:
        load_tool(full_id)
        return bool(tool["loaded"])
    unload_tool(full_id)
    return True


# ============================================================
# Batch load / unload
# ============================================================
def load_default_tools():
    for full_id, tool in _TOOL_REGISTRY.items():
        if tool["enabled_by_default"]:
            set_tool_enabled(full_id, True)


def unload_all_tools():
    # One handler walk for the whole batch instead of one per tool
    # (P2-5); gc runs only the youngest generation because the unload
    # path frees small objects in bulk and a full sweep per unload-all
    # is needless work (P2-4).
    handler_index = _build_handler_index()
    for full_id in tuple(_TOOL_REGISTRY):
        unload_tool(full_id, handler_index=handler_index)
    gc.collect(1)
    # unload_tool only flips 'loaded', but the unload-all path is where a
    # downstream registry replacement may follow; drop the reverse index
    # so a subsequent get_tool_by_id() sees any new registration state.
    _invalidate_tool_id_index()


# ============================================================
# Toggle suppression
#
# Batch operations (init_tool_toggles, import_prefs) push this
# counter while assigning toggle values, so _on_toggle does not
# fire redundant load/unload work for every tool.
# ============================================================
_suppress_toggle_load = 0


def push_toggle_suppress():
    global _suppress_toggle_load
    _suppress_toggle_load += 1


def pop_toggle_suppress():
    """Undo one push_toggle_suppress().

    An unmatched pop used to be absorbed silently: the counter simply
    stayed at 0, is_toggle_suppressed() turned False, and any remaining
    batch assignment started driving real load/unload work per tool --
    visible as a stutter with no explanation anywhere. Say so instead,
    with the stack that did it, so the caller can be found.
    """
    global _suppress_toggle_load
    if _suppress_toggle_load <= 0:
        import traceback
        print(
            "[XNeko] pop_toggle_suppress() called with no matching push; "
            "the batch guard is already off"
        )
        for line in traceback.format_stack(limit=4)[:-1]:
            print(line.rstrip())
        return
    _suppress_toggle_load -= 1


def is_toggle_suppressed():
    return _suppress_toggle_load > 0
