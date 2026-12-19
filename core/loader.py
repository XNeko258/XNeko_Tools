# core/loader.py
# Tool loading, unloading, teardown, resource accounting (ToolContext),
# app-handler sweeping and batch toggle suppression.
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
# ToolContext is the resource ledger the framework hands to every tool
# hook: on_load(ctx) registers resources through it, and the framework
# reclaims them in reverse registration order -- callback, timer, keymap,
# draw handler and custom teardown alike -- even when the tool's own
# on_unload raised.

import gc
import importlib
import inspect
import sys

import bpy

from .state import (
    state,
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
# ToolContext: per-tool resource ledger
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
                "ToolContext.reclaim() left release failures",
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
    """Snapshot every bpy.app.handlers list once.

    unload_all_tools() sweeps one tool after another; a per-tool scan
    would walk every handler attribute for every tool, O(tools x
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
    handler walk instead of N. A stale index is safe: a callable that
    was already removed simply fails the remove and is skipped.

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
def _drop_module_refs(module_name):
    """Remove a tool module and every reference the import system keeps.

    Popping the sys.modules entry is not enough: importing a submodule
    also binds it as an attribute on its parent package
    (tools.bone_tools.zz_tool = <module>), and that attribute keeps the
    module object -- including whatever its globals hold -- alive after
    unload. Clearing both is what makes a disabled tool's memory
    actually reclaimable.
    """
    if not module_name:
        return
    module = sys.modules.get(module_name)
    parent_name, _sep, attr = module_name.rpartition(".")
    if parent_name and attr:
        parent = sys.modules.get(parent_name)
        if parent is not None:
            current = getattr(parent, attr, None)
            # Only remove the attribute when it really is this module;
            # an unrelated attribute that happens to share the name is
            # left alone.
            if getattr(current, "__name__", None) == module_name \
                    or (module is not None and current is module):
                try:
                    delattr(parent, attr)
                except Exception:
                    pass
    prefix = module_name + "."
    for mod_name in list(sys.modules):
        if mod_name == module_name or mod_name.startswith(prefix):
            sys.modules.pop(mod_name, None)


def _drop_tool_modules():
    """Remove every tool module (loaded or not) from sys.modules.

    The registry records the full module name for every discovered tool
    before any of them is loaded, so the drop covers tools that never
    loaded in this session. Submodule prefixes are dropped with the
    module; package namespaces (tools, tools.<group>) are not tool
    modules and are kept.
    """
    names = {
        tool.get("module_name") or ""
        for tool in _TOOL_REGISTRY.values()
        if tool.get("module_name")
    }
    for name in names:
        _drop_module_refs(name)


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
    batch unload path builds it once.
    """
    classes = tool.get("classes") or ()

    try:
        # Scene props injected by this tool. Only names this tool
        # actually injected are deleted, and the ownership registry is
        # released for them: a name another tool owns is never touched.
        scene_owners = state.scene_props_owners
        for name in tool.get("_loaded_scene_props") or ():
            if scene_owners.get(name) == tool.get("module_name"):
                scene_owners.pop(name, None)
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
        # tool record rather than swallowed silently.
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

        # Drop the module cache for this tool subtree, including the
        # parent-package attribute that would otherwise keep it alive.
        _drop_module_refs(tool.get("module_name") or "")
    finally:
        # Reclaim the per-tool resource ledger first: resources a tool
        # registered through ctx are released here even when the tool's
        # own on_unload raised or never ran. The sweep below then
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

        # Classes were unregistered above; the ownership cache must not
        # keep serving the stale map to the next load decision.
        _invalidate_idname_owners()


def _release_tool_state(tool, handler_index=None):
    """Drop a tool back to the not-loaded state. Single implementation.

    Both the on_load failure path in load_tool() and the finally block of
    unload_tool() need these three steps in this order. Keeping one
    implementation is what prevents the reachable states "loaded is True
    but classes is empty" and "group visibility still counts a tool that
    is gone". Group visibility is derived from the registry
    (core/panels.py), so there is no counter to keep in sync here.

    Does not call on_unload(): the two callers differ in how they treat a
    failing on_unload (rollback prints and continues, unload_tool
    re-raises into its finally), and that difference is intentional.

    ``handler_index`` is passed through to _teardown_tool_registration()
    so the batch unload path pays one handler walk.
    """
    _teardown_tool_registration(tool, handler_index=handler_index)
    tool["loaded"] = False
    tool["status"] = UNLOADED


# ============================================================
# Hook invocation
# ============================================================
def _call_hook(fn, ctx):
    """Call a tool hook with or without the context argument.

    A hook may declare ``def on_load():`` or ``def on_load(ctx):``. The
    signature is inspected once per call; a callable whose signature
    cannot be read (builtins, partials) is assumed to take ctx.
    Inspecting the signature is deliberate: catching TypeError instead
    would swallow a real TypeError raised inside the hook.
    """
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return fn(ctx)
    if any(
        p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        for p in params
    ):
        return fn(ctx)
    return fn()


# ============================================================
# Single tool load / unload
# ============================================================
def _record_load_failure(tool, full_id, error, exc=None, cls=None,
                         file=None, line=None):
    """Record one load failure on every surface (panel, console, report).

    Writes a load_failed registration issue keyed by the short tool_id
    with the full module id under 'module', then routes the same facts
    through _report_diagnostic so the console prints the error line and
    the opt-in report file gets the traceback. Every load-failure exit
    goes through this one entry so no failure can be recorded on one
    surface and missed on another.
    """
    issue = {
        "type": "load_failed",
        "tool_id": tool.get("tool_id") or full_id.rpartition(".")[2] or full_id,
        "module": full_id,
        "error": error,
    }
    if cls:
        issue["cls"] = cls
    if file:
        issue["file"] = file
    if line:
        issue["line"] = line
    state.registration_issues.append(issue)
    from .diagnostics import _set_issue_severity
    _set_issue_severity(state.registration_issues[-1])
    _report_diagnostic("load failed", exc=exc, extra=issue)


def _load_delegated_tool(tool, register_fn, full_id):
    """Load a standard add-on through its own register() (delegated mode).

    The add-on's register() owns class registration and scene-prop
    injection; the framework only mounts panels, calls register(), and
    verifies the outcome. A declared class that did not register means
    the add-on's register() took a divergent path (e.g. a host guard
    that returns early), so the load is rolled back rather than left
    half-registered: unregister() runs, every declared class still
    registered is released, and the tool reports FAILED.
    """
    try:
        _call_hook(register_fn, tool["ctx"])
    except Exception as e:
        _record_load_failure(
            tool, full_id, "register failed, tool unloaded", exc=e,
        )
        unreg = getattr(tool["module"], "unregister", None)
        if callable(unreg):
            try:
                unreg()
            except Exception as unreg_exc:
                _report_diagnostic(
                    "unregister during rollback failed",
                    exc=unreg_exc,
                    extra={"tool_id": full_id},
                )
        _release_tool_state(tool)
        tool["status"] = FAILED
        return

    # Every declared class must be registered; the add-on's own
    # register() may have skipped some, which leaves a tool with
    # missing pieces.
    missing = []
    for cls in tool["classes"]:
        if not isinstance(cls, type):
            continue
        if not _class_is_registered(cls):
            missing.append(getattr(cls, "__name__", repr(cls)))
    if missing:
        from .diagnostics import _set_issue_severity
        state.registration_issues.append({
            "type": "load_failed",
            "tool_id": tool.get("tool_id") or full_id,
            "module": full_id,
            "cls": ", ".join(missing),
            "error": (
                "delegated register() did not register: "
                + ", ".join(missing)
            ),
        })
        _set_issue_severity(state.registration_issues[-1])
        _report_diagnostic(
            "delegated register did not register all classes",
            extra={
                "type": "load_failed",
                "tool_id": full_id,
                "module": full_id,
                "missing": ", ".join(missing),
                "effect": (
                    "the tool is rolled back; a register() that is "
                    "guarded for hosted mode must register its classes "
                    "or be handled by the framework path"
                ),
            },
        )
        unreg = getattr(tool["module"], "unregister", None)
        if callable(unreg):
            try:
                unreg()
            except Exception as unreg_exc:
                _report_diagnostic(
                    "unregister during rollback failed",
                    exc=unreg_exc,
                    extra={"tool_id": full_id},
                )
        _release_tool_state(tool)
        tool["status"] = FAILED
        return

    tool["loaded"] = True
    tool["status"] = LOADED

    if callable(tool["on_load"]):
        try:
            _call_hook(tool["on_load"], tool["ctx"])
        except Exception as e:
            _record_load_failure(
                tool, full_id, "on_load failed, tool unloaded", exc=e,
            )
            if callable(tool["on_unload"]):
                try:
                    _call_hook(tool["on_unload"], tool["ctx"])
                except Exception as unload_exc:
                    _report_diagnostic(
                        "on_unload during rollback failed",
                        exc=unload_exc,
                        extra={"tool_id": full_id},
                    )
            _release_tool_state(tool)
            tool["status"] = FAILED
            return


def _class_is_registered(cls):
    """True when cls is currently registered as an RNA class."""
    registered = getattr(cls, "is_registered", None)
    if registered is not None:
        return bool(registered)
    try:
        return bool(cls.bl_rna)
    except Exception:
        return False


# ============================================================
# Hosting guards: a finished add-on must keep working untouched
# ============================================================
# Hosting is meant to cost the author a declaration, not an edit. The
# two guards below exist because Blender is silent where it should not
# be: a duplicate bl_idname is accepted, and a hosted AddonPreferences
# registers but can never be opened. Both are reported here so the
# author sees the cause instead of guessing.
def _iter_rna_subclasses(base):
    """Yield every indirect subclass of an RNA base, once each."""
    seen = set()
    stack = [base]
    while stack:
        cls = stack.pop()
        try:
            children = cls.__subclasses__()
        except Exception:
            continue
        for sub in children:
            if sub in seen:
                continue
            seen.add(sub)
            stack.append(sub)
            yield sub


def _declared_idnames(classes):
    """Return [(cls, bl_idname)] for the declared classes that have one."""
    out = []
    for cls in classes or ():
        if not isinstance(cls, type):
            continue
        try:
            bl_idname = cls.bl_idname
        except Exception:
            continue
        if isinstance(bl_idname, str) and bl_idname:
            out.append((cls, bl_idname))
    return out


# The scan roots are derived from the classes a tool actually declares
# (see _roots_for): a new RNA base a tool picks is covered without
# keeping a base list in sync, so no tool silently loses the
# duplicate-install guard.
def _rna_root(cls):
    """Return the bpy.types base a class ultimately derives from.

    Works through custom intermediate bases: only a class that is
    literally an attribute of bpy.types counts as a root.
    """
    for base in cls.__mro__[1:]:
        if not isinstance(base, type):
            continue
        if getattr(bpy.types, getattr(base, "__name__", ""), None) is base:
            return base
    return None


def _roots_for(classes):
    """Return the distinct bpy.types roots a tool declares classes under."""
    roots = []
    for cls in classes or ():
        if not isinstance(cls, type):
            continue
        root = _rna_root(cls)
        if root is not None and root not in roots:
            roots.append(root)
    return roots


def _invalidate_idname_owners():
    """Drop the scan cache; the next check starts from live state."""
    state.idname_owners = None


def begin_idname_batch():
    """Open a load batch: one scan per RNA root for the whole batch.

    A scan costs 0.1-0.5 ms per root and a tool needs one or two, so
    caching inside a batch is worth it. The cache never outlives the
    batch, which is what keeps the guard correct when the user enables
    another add-on between two loads.
    """
    state.idname_batch_depth += 1
    state.idname_owners = None


def end_idname_batch():
    """Close a load batch and drop the cache it filled."""
    if state.idname_batch_depth > 0:
        state.idname_batch_depth -= 1
    if state.idname_batch_depth == 0:
        state.idname_owners = None


def _owners_for_root(root):
    """Return {bl_idname: class} for classes registered under this root.

    Every registered class is collected, including this add-on's own:
    the ownership question is answered per load in _idname_conflict(),
    which excludes the loading tool's own classes (a stale teardown
    copy, not a cross-tool conflict) and lets every other class -- a
    standalone copy of the add-on or a sibling tool of this add-on --
    count as a conflict. The result is memoised for the current batch
    only.
    """
    cache = state.idname_owners
    if cache is None:
        cache = {}
        state.idname_owners = cache

    key = root.__name__
    owners = cache.get(key)
    if owners is not None:
        return owners

    owners = {}
    for cls in _iter_rna_subclasses(root):
        if not getattr(cls, "is_registered", False):
            continue
        try:
            owner_id = cls.bl_idname
        except Exception:
            continue
        if not isinstance(owner_id, str) or not owner_id:
            continue
        owners.setdefault(owner_id, cls)
    cache[key] = owners
    return owners


def _idname_conflict(tool):
    """Return (cls_name, bl_idname, owner_module) for the first conflict.

    register_class() does not refuse a second class with the same
    bl_idname: it succeeds and silently takes the name over, leaving the
    earlier class without bl_rna, so the *other* copy's unregister()
    raises "missing bl_rna attribute". A user who installs a hosted
    add-on while its standalone copy is enabled would therefore break
    the standalone copy. The ownership question has to be answered
    before registering, because no exception arrives afterwards.
    """
    declared = _declared_idnames(tool.get("classes") or ())
    if not declared:
        return None

    own_module = tool.get("module_name") or ""
    roots = {}
    for cls, _bl_idname in declared:
        root = _rna_root(cls)
        if root is not None:
            roots.setdefault(root, _owners_for_root(root))

    for cls, bl_idname in declared:
        owners = roots.get(_rna_root(cls)) or {}
        owner = owners.get(bl_idname)
        if owner is None or owner is cls:
            continue
        if not getattr(owner, "is_registered", False):
            # Stale entry: the owner was unregistered after the scan.
            owners.pop(bl_idname, None)
            continue
        owner_module = getattr(owner, "__module__", "") or ""
        # A stale copy from this same tool is a teardown failure, not a
        # hosting conflict; it is reported by _teardown_tool_registration.
        if own_module and (
            owner_module == own_module
            or owner_module.startswith(own_module + ".")
        ):
            continue
        return (
            getattr(cls, "__name__", "?"),
            bl_idname,
            owner_module or getattr(owner, "__name__", "?"),
        )
    return None


def _hosted_addon_prefs(tool):
    """Return the AddonPreferences classes a hosted tool declares.

    Such a class registers fine but is never drawn: its bl_idname is the
    hosted package path, which is not an add-on Blender knows, so
    Preferences > Add-ons has no row for it and every value behind it is
    unreachable. The tool keeps working, so this is a registration issue
    rather than a load failure.
    """
    found = []
    for cls in tool.get("classes") or ():
        try:
            if isinstance(cls, type) and issubclass(
                    cls, bpy.types.AddonPreferences):
                found.append(getattr(cls, "__name__", "?"))
        except TypeError:
            continue
    return found


def load_tool(full_id):
    """Load a tool by its full module id (key of _TOOL_REGISTRY).

    The parameter is deliberately named ``full_id``, not ``tool_id``:
    the registry is keyed by full module name, and the short tool_id is
    only ever resolved by get_tool_by_id(). A caller that passes a
    short id gets the documented behavior for an unknown id instead of
    silently no-oping on a name collision.
    """
    tool = _TOOL_REGISTRY.get(full_id)
    if not tool or tool["loaded"]:
        return

    if not tool.get("compatible", True):
        _record_load_failure(
            tool, full_id,
            "refusing to load incompatible tool: "
            + str(tool["incompatible_reason"]),
        )
        return

    if tool["module"] is None:
        try:
            module = importlib.import_module(tool["module_name"])
        except Exception as e:
            _record_load_failure(tool, full_id, "tool re-import failed", exc=e)
            return

        tool["module"] = module
        tool["classes"] = tuple(getattr(module, "classes", ()))
        tool["preference_props"] = dict(
            getattr(module, "preference_props", {})
        )
        tool["scene_props"] = dict(getattr(module, "scene_props", {}))
        tool["on_load"] = getattr(module, "on_load", None)
        tool["on_unload"] = getattr(module, "on_unload", None)
        tool["draw_preferences"] = getattr(module, "draw_preferences", None)
        # A fresh context accompanies every load. It survives the
        # module drop and is reclaimed only after on_unload has run, so
        # resources the tool registered through it are tracked across
        # hot reloads that replace the module object.
        tool["ctx"] = ToolContext(tool["tool_id"] or full_id)

    # ---- hosting guard 1: this add-on is already installed & enabled ----
    conflict = _idname_conflict(tool)
    if conflict is not None:
        cls_name, bl_idname, owner = conflict
        message = (
            f"{bl_idname} is already registered by "
            f"'{owner}'; the standalone copy of this add-on is still "
            f"enabled -- disable it before hosting this tool"
        )
        state.registration_issues.append({
            "type": "load_failed",
            "tool_id": tool.get("tool_id") or full_id,
            "module": full_id,
            "error": message,
            "cls": cls_name,
        })
        from .diagnostics import _set_issue_severity
        _set_issue_severity(state.registration_issues[-1])
        _report_diagnostic(
            "hosted tool conflicts with an enabled standalone copy",
            extra={
                "type": "load_failed",
                "tool_id": tool.get("tool_id") or full_id,
                "module": full_id,
                "cls": cls_name,
                "bl_idname": bl_idname,
                "owner": owner,
                "effect": "tool refused; the standalone add-on keeps working",
            },
        )
        tool["status"] = FAILED
        return

    # ---- hosting guard 2: its own preference class cannot be opened ----
    hosted_prefs = _hosted_addon_prefs(tool)
    if hosted_prefs:
        state.registration_issues.append({
            "type": "hosted_addon_prefs",
            "tool_id": tool.get("tool_id") or full_id,
            "module": full_id,
            "classes": hosted_prefs,
            "error": (
                "an AddonPreferences class cannot be reached through "
                "Preferences > Add-ons while hosted; move its properties "
                "into preference_props and read them through xneko_api"
            ),
        })
        from .diagnostics import _set_issue_severity
        _set_issue_severity(state.registration_issues[-1])
        _report_diagnostic(
            "hosted tool declares its own AddonPreferences",
            extra={
                "type": "load_failed",
                "tool_id": tool.get("tool_id") or full_id,
                "module": full_id,
                "classes": ", ".join(hosted_prefs),
                "effect": "the class registers but its panel is never drawn",
            },
        )

    panels.attach_panels_to_groups(tool)

    # A module with a callable register() runs in delegated mode: the
    # add-on's own register() registers its classes and injects its scene
    # props, so the framework must not register the same classes again
    # ("already registered as a subclass" rolls the whole load back) or
    # inject scene props the add-on manages itself. The framework still
    # mounts panels first, then calls register(), then verifies every
    # declared class actually registered. Plain tool modules (no
    # register()) use the framework-driven path below.
    register_fn = getattr(tool["module"], "register", None)
    if callable(register_fn):
        _load_delegated_tool(tool, register_fn, full_id)
        # The delegated register() may have registered classes; the
        # ownership cache must see them for the next tool in the batch.
        _invalidate_idname_owners()
        return

    # Count class-registration failures across both branches. A single
    # class that fails to register leaves a half-built tool, so the load
    # is rolled back and reported as a failure instead of being counted
    # as loaded with the checkbox stuck on.
    class_failures = 0

    # PropertyGroup classes
    for cls in tool["classes"]:
        if isinstance(cls, type) and issubclass(cls, bpy.types.PropertyGroup):
            try:
                bpy.utils.register_class(cls)
            except Exception as e:
                class_failures += 1
                _record_load_failure(
                    tool, full_id, "PropertyGroup register failed",
                    exc=e, cls=cls.__name__,
                )

    # Non-PropertyGroup classes
    #
    # A class that never registers is exactly the "half a tool on screen"
    # the report channel exists to explain, so this branch leaves the
    # same trail as the PropertyGroup branch above and the scene-prop
    # loop below: file, class, line.
    for cls in tool["classes"]:
        if isinstance(cls, type) and not issubclass(cls, bpy.types.PropertyGroup):
            try:
                bpy.utils.register_class(cls)
            except Exception as e:
                class_failures += 1
                cls_name = getattr(cls, "__name__", repr(cls))
                mod_file = getattr(tool.get("module"), "__file__", None)
                _record_load_failure(
                    tool, full_id, "class registration failed",
                    exc=e, cls=cls_name, file=mod_file,
                    line=find_class_line(mod_file, cls_name),
                )

    # Scene prop injection. Track which ones actually succeeded so unload
    # never deletes a prop that was never injected.
    #
    # The tracking list is attached to the tool record before the first
    # setattr and names are appended as they land, so a failure part-way
    # through still leaves the already-injected names recorded for
    # teardown.
    tool_file = getattr(tool["module"], "__file__", None)
    loaded_names = []
    tool["_loaded_scene_props"] = loaded_names

    scene_owners = state.scene_props_owners

    for name, prop in tool["scene_props"].items():
        # The name may already be owned by another tool of this add-on:
        # the second injection would silently overwrite the first tool's
        # property, so it is refused and reported instead of covering it.
        # The refusal is written before any registration side effect, so
        # it follows the pre-registration report pattern (issue +
        # severity + diagnostic) rather than the rollback entry.
        other_owner = scene_owners.get(name)
        if other_owner is not None and other_owner != full_id:
            message = (
                f"scene prop '{name}' is already owned by '{other_owner}'"
            )
            state.registration_issues.append({
                "type": "load_failed",
                "tool_id": tool.get("tool_id") or full_id,
                "module": full_id,
                "error": message,
            })
            from .diagnostics import _set_issue_severity
            _set_issue_severity(state.registration_issues[-1])
            _report_diagnostic(
                "scene prop conflict",
                extra={
                    "type": "load_failed",
                    "tool_id": tool.get("tool_id") or full_id,
                    "module": full_id,
                    "error": message,
                    "file": tool_file,
                    "line": find_assignment_line(tool_file, "scene_props"),
                    "effect": (
                        "the prop stays owned by its first tool; this "
                        "tool's prop is not injected"
                    ),
                },
            )
            continue
        try:
            setattr(bpy.types.Scene, name, prop)
        except Exception as e:
            _record_load_failure(
                tool, full_id, "scene prop injection failed",
                exc=e, file=tool_file,
                line=find_assignment_line(tool_file, "scene_props"),
            )
            continue
        scene_owners[name] = full_id
        loaded_names.append(name)

    # A class that failed to register leaves a half-built tool: the
    # checkbox would say "on" while the tool is missing pieces. Roll the
    # whole load back and report the failure instead.
    if class_failures:
        _record_load_failure(
            tool, full_id,
            f"tool load rolled back: {class_failures} class(es) "
            "failed to register",
        )
        _release_tool_state(tool)
        tool["status"] = FAILED
        return

    # Mark loaded before on_load so the unload path stays consistent
    # if on_load fails. Group visibility needs no update here: it is
    # derived from this status field.
    tool["loaded"] = True
    tool["status"] = LOADED
    tool["ctx"] = ToolContext(tool_id=full_id)
    # The classes above are now registered; the ownership cache must see
    # them for the next tool loaded in the same batch.
    _invalidate_idname_owners()

    if callable(tool["on_load"]):
        try:
            _call_hook(tool["on_load"], tool["ctx"])
        except Exception as e:
            _record_load_failure(
                tool, full_id, "on_load failed, tool unloaded", exc=e,
            )
            # Give the tool a chance to clean up whatever on_load
            # partially installed before we tear down. Guarded so a
            # second failure here cannot mask the original one.
            if callable(tool["on_unload"]):
                try:
                    _call_hook(tool["on_unload"], tool["ctx"])
                except Exception as unload_exc:
                    _report_diagnostic(
                        "on_unload during rollback failed",
                        exc=unload_exc,
                        extra={"tool_id": full_id},
                    )
            _release_tool_state(tool)
            tool["status"] = FAILED
            return


def unload_tool(full_id, handler_index=None):
    tool = _TOOL_REGISTRY.get(full_id)
    if not tool or not tool["loaded"]:
        return

    try:
        # Delegated mode: unregister() first so the add-on tears down what
        # its register() attached (classes, scene props, keymap / handler
        # / timer / icon), before the framework reclaims classes and the
        # module. A plain tool module has no unregister(); its hook is
        # on_unload below.
        reg = getattr(tool.get("module"), "unregister", None)
        if callable(reg):
            try:
                reg()
            except Exception as e:
                _report_diagnostic(
                    "unregister failed",
                    exc=e,
                    extra={"tool_id": full_id},
                )

        if callable(tool.get("on_unload")):
            try:
                _call_hook(tool["on_unload"], tool["ctx"])
            except Exception as e:
                _report_diagnostic(
                    "on_unload failed",
                    exc=e,
                    extra={"tool_id": full_id},
                )
    finally:
        # State reset runs even when on_unload raised: 'loaded' stuck
        # True blocks every later load. Group visibility derives from
        # the registry, so there is no counter to clear here.
        _release_tool_state(tool, handler_index=handler_index)


def set_tool_enabled(full_id, enabled):
    """Enable or disable a tool by its full module id.

    Returns a tri-state so an unknown id is distinguishable from a
    failed load:
      None  -- the id is not in _TOOL_REGISTRY at all
      False -- the id is known but the tool failed to load (or is
               version-incompatible)
      True  -- the requested state was reached

    The short tool_id is deliberately not accepted here: the registry
    is keyed by full module id, and short ids are resolved only by
    get_tool_by_id().
    """
    tool = _TOOL_REGISTRY.get(full_id)
    if tool is None:
        return None

    _prefs_snapshot = None

    if enabled and not tool.get("compatible", True):
        _report_diagnostic(
            "cannot enable incompatible tool",
            extra={
                "tool_id": full_id,
                "reason": tool["incompatible_reason"],
            },
        )
        return False

    if enabled:
        # A single toggle is its own batch, so the ownership scan runs
        # against live state: an add-on the user enabled a moment ago
        # must be seen. The startup / reload paths open one batch around
        # the whole loop instead.
        owns_batch = state.idname_batch_depth == 0
        if owns_batch:
            begin_idname_batch()
        try:
            load_tool(full_id)
        finally:
            if owns_batch:
                end_idname_batch()
        ok = bool(tool["loaded"])
    else:
        unload_tool(full_id)
        ok = True
    return ok


# ============================================================
# Batch load / unload
# ============================================================
def load_default_tools():
    # Fallback used only when hot reload ends with an empty toggle
    # collection (preferences/_lifecycle.py): every registry entry is
    # otherwise loaded through its toggle row.
    for full_id, tool in _TOOL_REGISTRY.items():
        if tool["enabled_by_default"]:
            set_tool_enabled(full_id, True)


def unload_all_tools():
    # One handler walk for the whole batch instead of one per tool; gc
    # runs only the youngest generation because the unload path frees
    # small objects in bulk and a full sweep per unload-all is needless
    # work.
    handler_index = _build_handler_index()
    _invalidate_idname_owners()
    for full_id in tuple(_TOOL_REGISTRY):
        unload_tool(full_id, handler_index=handler_index)
    # Never-loaded tools stay in sys.modules: unload_tool() returns
    # early while they are not loaded, and nothing ever imported-and-
    # dropped them. A later re-enable then reuses the stale module
    # object, so an edited tool file would never take effect until the
    # next Blender restart. The package namespaces themselves (tools,
    # tools.<group>) are intentionally left alone: they carry no
    # per-tool runtime state and re-import cheaply.
    _drop_tool_modules()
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
# fire redundant load/unload work for every tool. The counter lives
# on FrameworkState so state.reset() clears it at teardown.
# ============================================================
def push_toggle_suppress():
    state.suppress_toggle_load += 1


def pop_toggle_suppress():
    """Undo one push_toggle_suppress().

    An unmatched pop is reported with the stack that did it, so a
    caller bug is visible instead of silently turning the batch guard
    off mid-assignment.
    """
    if state.suppress_toggle_load <= 0:
        _report_diagnostic(
            "pop_toggle_suppress() called with no matching push",
            extra={
                "effect": (
                    "the batch guard is already off; the stack that "
                    "called is in the report"
                ),
            },
        )
        return
    state.suppress_toggle_load -= 1


def is_toggle_suppressed():
    return state.suppress_toggle_load > 0


# ============================================================


def push_toggle_suppress():
    state.suppress_toggle_load += 1


def pop_toggle_suppress():
    """Undo one push_toggle_suppress().

    An unmatched pop is reported with the stack that did it, so a
    caller bug is visible instead of silently turning the batch guard
    off mid-assignment.
    """
    if state.suppress_toggle_load <= 0:
        _report_diagnostic(
            "pop_toggle_suppress() called with no matching push",
            extra={
                "effect": (
                    "the batch guard is already off; the stack that "
                    "called is in the report"
                ),
            },
        )
        return
    state.suppress_toggle_load -= 1


def is_toggle_suppressed():
    return state.suppress_toggle_load > 0
