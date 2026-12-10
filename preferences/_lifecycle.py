"""XNeko Tools — dynamic prefs class build/install/uninstall and tool hot-reload."""
import json
import importlib

import bpy
from bpy.props import (
    StringProperty, BoolProperty, CollectionProperty, IntProperty,
    EnumProperty, PointerProperty,
)

from .. import core
from ..common import prefs_io
from ..common import error_reports as _reports
from . import _state as _st
from . import _props
from . import _draw
from . import _operators

__xneko_framework__ = True


# ==================================================
# Dynamic preferences class builder
# ==================================================
def _panel_category_update_apply():
    """Run the panel-category update callback and return None.

    bpy update callbacks must return None or Blender raises
    "ValueError: the return value must be None". refresh_panel_category()
    now returns its lost-panel list (C1/P1-5), so this wrapper absorbs it
    and always returns None for the RNA property callback.
    """
    core.refresh_panel_category(force=True)
    return None


def _selected_preset_update(self, context):
    """Normalize a stale selected_preset to the sentinel.

    The presets panel draws an EnumProperty whose items are a dynamic
    callback (_operators._preset_items). The selected value can outlive
    its item -- a preset deleted from disk, or one carried over from an
    older install -- and a stale EnumProperty value can fail to resolve
    on read. The old code fixed it by writing back during draw (P0-11);
    that write moved here, to the property's update callback, so a
    stale assignment self-heals and draw stays read-only. The sentinel
    is always present in the items list, so re-entering this callback
    with the sentinel is a no-op and cannot recurse.
    """
    val = self.selected_preset
    if (val
            and val != _operators.NONE_PRESET_ID
            and val not in _operators._get_preset_list()):
        self.selected_preset = _operators.NONE_PRESET_ID


def build_preferences_class(include_tool_props=True):
    """Build the dynamic AddonPreferences class.

    Returns (prefs_cls, pg_entries). pg_entries is a list of
    (pg_cls, attr_name, tool_record) tuples matching the output of
    _props._build_tool_pg_classes(); the caller (install_preferences)
    needs attr_name to drop a failed PG's annotation from prefs_cls
    (P0-4). When include_tool_props is False, per-tool PG classes are
    skipped entirely and every tool's _pref_pg_cls is reset to None.
    """
    annotations = {
        "panel_category": StringProperty(
            name="N Panel Category",
            description=(
                "Category name shown in the N panel sidebar. "
                "Use the same name as another add-on to merge them."
            ),
            default=_st.DEFAULT_CATEGORY,
            update=lambda self, ctx: (
                None
                if _st._suppress_panel_category_refresh
                else _panel_category_update_apply()
            ),
        ),
        "active_category": StringProperty(default=""),
        "tab_page": IntProperty(default=0),
        "tool_toggles": CollectionProperty(type=_props.XNekoToolToggle),

        "project_section_expanded": BoolProperty(default=False),
        "presets_section_expanded": BoolProperty(default=False),
        "tools_section_expanded": BoolProperty(default=False),
        "links_section_expanded": BoolProperty(default=False),

        "save_to_project": BoolProperty(
            name="Save Preferences to .blend",
            description=(
                "When saving the .blend, also store the current "
                "preferences inside the project file"
            ),
            default=False,
        ),
        "use_project_prefs": BoolProperty(
            name="Use Project Preferences",
            description=(
                "When loading a .blend that stores preferences, "
                "apply them instead of using the current session state"
            ),
            default=False,
            update=lambda self, ctx: _props._on_use_project_prefs_toggle(self, ctx),
        ),

        "selected_preset": EnumProperty(
            name="Preset",
            items=_operators._preset_items,
            description="Preset to apply",
            default=0,
            update=_selected_preset_update,
        ),

        "diagnostics_section_expanded": BoolProperty(default=False),

        "enable_error_report": BoolProperty(
            name="Enable Error Reporting",
            description=(
                "When enabled, tool-module errors (import failures, "
                "invalid declarations, dropped preference props, "
                "panel attach failures) are written to "
                "logs/reports/. Disabled by default. Errors inside "
                "the addon itself always write to logs/critical/ "
                "regardless of this setting."
            ),
            default=False,
        ),
        "registration_issues": StringProperty(
            name="Registration Issues",
            default="",
            options={'HIDDEN'},
        ),
        "plugin_version": StringProperty(
            name="Plugin Version",
            default="",
        ),
    }

    pg_entries = []

    if include_tool_props:
        pg_entries = _props._build_tool_pg_classes()
        for pg_cls, attr_name, _tool in pg_entries:
            annotations[attr_name] = PointerProperty(type=pg_cls)
    else:
        for _tool in core._TOOL_REGISTRY.values():
            _tool["_pref_pg_cls"] = None
            _tool["_pref_pg_attr"] = None

    prefs_cls = type(
        "XNekoPreferences",
        (bpy.types.AddonPreferences,),
        {
            "bl_idname": _st.PACKAGE,
            "__annotations__": annotations,
            "draw": _draw._draw_preferences,
        },
    )

    return prefs_cls, pg_entries


def install_preferences():
    """Build and register XNekoPreferences plus every tool PG class.

    Returns the registered prefs class, or None when no usable class
    could be registered.

    A single PG class that fails to register no longer drags every
    tool's preferences down (P0-4): the failed class's annotation is
    dropped from prefs_cls, the tool's _pref_pg_cls/_pref_pg_attr are
    reset to None, and the rest of the preferences still register.
    """
    uninstall_preferences()
    _props._invalidate_prefs_cache()

    prefs_cls, pg_entries = build_preferences_class()

    registered_pg = []
    for pg_cls, attr_name, tool in pg_entries:
        try:
            bpy.utils.register_class(pg_cls)
            registered_pg.append(pg_cls)
        except Exception as e:
            print(f"[XNeko] PG class {pg_cls.__name__} failed: {e}")
            _reports.report_tool_error(
                f"preference PG registration failed: {pg_cls.__name__}",
                exc=e,
                extra={
                    "attr": attr_name,
                    "tool_id": tool.get("tool_id"),
                    "effect": (
                        "this tool's preference pointer is dropped; "
                        "other tools' preferences still register"
                    ),
                },
            )
            # Drop the annotation pointing at the unregistered class so
            # XNekoPreferences can still register with the remaining
            # PGs (P0-4). Without this, a single PG failure poisons the
            # prefs class registration and everything falls back to
            # include_tool_props=False, hiding all tools' preferences.
            if attr_name in prefs_cls.__annotations__:
                del prefs_cls.__annotations__[attr_name]
            tool["_pref_pg_cls"] = None
            tool["_pref_pg_attr"] = None

    _st._registered_pg_classes = registered_pg

    try:
        bpy.utils.register_class(prefs_cls)
    except Exception as e:
        print(f"[XNeko] XNekoPreferences registration failed: {e}")
        print("[XNeko] retrying without per-tool preference props")
        _reports.report_critical_error(
            "XNekoPreferences registration failed",
            exc=e,
            extra={"fallback": "include_tool_props=False"},
        )
        for pg_cls in reversed(registered_pg):
            try:
                bpy.utils.unregister_class(pg_cls)
            except Exception:
                pass
        _st._registered_pg_classes = []
        _props._invalidate_prefs_cache()

        prefs_cls2, _ = build_preferences_class(include_tool_props=False)
        try:
            bpy.utils.register_class(prefs_cls2)
            _st.XNekoPreferences = prefs_cls2
            return prefs_cls2
        except Exception as e2:
            print(f"[XNeko] fallback registration also failed: {e2}")
            _st.XNekoPreferences = None
            return None

    _st.XNekoPreferences = prefs_cls
    return prefs_cls


def uninstall_preferences():
    """Unregister XNekoPreferences and every tool PG class."""
    if _st.XNekoPreferences is not None:
        try:
            bpy.utils.unregister_class(_st.XNekoPreferences)
        except Exception:
            pass
        _st.XNekoPreferences = None

    for pg_cls in reversed(_st._registered_pg_classes):
        try:
            bpy.utils.unregister_class(pg_cls)
        except Exception:
            pass
    _st._registered_pg_classes = []
    _props._invalidate_prefs_cache()


def register_tool_preference_classes():
    """Register every tool's preference_classes.

    Single source of truth: called from __init__ at addon register
    and from hot_reload_tools after a re-discovery. Keeping this in
    one place means the register/unregister logic can no longer
    drift between callers.

    Only successfully-registered classes are recorded in
    _st._registered_tool_pref_classes, so unregister_tool_preference_
    classes() can safely unregister exactly what this session created
    (P1-2). The ledger is rebuilt from scratch each call: a prior
    unregister already cleared it, and any classes left over from an
    earlier generation are not ours to touch.
    """
    _st._registered_tool_pref_classes = []
    for tool in core._TOOL_REGISTRY.values():
        for cls in tool.get("preference_classes", ()):
            if not isinstance(cls, type):
                continue
            try:
                bpy.utils.register_class(cls)
                _st._registered_tool_pref_classes.append(cls)
            except Exception as e:
                print(
                    f"[XNeko] preference class {cls.__name__} failed: {e}"
                )
                _reports.report_tool_error(
                    f"preference class failed: {cls.__name__}",
                    exc=e,
                )


def unregister_tool_preference_classes():
    """Reverse of register_tool_preference_classes.

    Iterates the registration ledger instead of the declared classes on
    the tool records, so it can never unregister a class that failed to
    register (or that belongs to a different generation). Clears the
    ledger when done (P1-2).
    """
    for cls in reversed(_st._registered_tool_pref_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _st._registered_tool_pref_classes = []


def hot_reload_tools():
    """Hot-reload every tool module and rebuild the dynamic
    XNekoPreferences class.

    This is the heavy version of core.rescan_tools: it drops the
    Python module cache for the tools/ subtree, unloads every loaded
    tool, rebuilds the dynamic XNekoPreferences class (so newly added
    or removed preference_props take effect), and re-applies the
    previous state.

    Returns (success: bool, message: str).
    """

    # A suppressed-apply counter that leaked past its finally block
    # (e.g. through KeyboardInterrupt or a reload triggered from
    # inside the block) would permanently ignore use_project_prefs or
    # session writes, and nothing in the UI would say so. Hot reload is
    # the one path that can repair the add-on without a restart, so it
    # resets every suppression counter before doing anything else
    # (P1-22).
    _st.reset_suppression()

    addon = bpy.context.preferences.addons.get(_st.PACKAGE)
    if addon is None:
        return False, "Add-on is not loaded"

    old_prefs = addon.preferences
    if old_prefs is None:
        return False, "Add-on preferences are not available"

    # 1. Snapshot tool state (enabled flags + per-tool props).
    try:
        tool_snapshot = prefs_io.export_prefs(
            old_prefs, core, name="__hot_reload__",
        )
    except Exception as e:
        print(f"[XNeko] hot reload: tool snapshot failed: {e}")
        _reports.report_critical_error(
            "hot reload: tool snapshot failed",
            exc=e,
            extra={"effect": "tool states reset to defaults after reload"},
        )
        tool_snapshot = None

    # UI state is not covered by prefs_io.export_prefs, so collect
    # every scalar property on the preferences instance. Excluding
    # collection and metadata fields is enough.
    ui_snapshot = {}
    _SKIP = {
        "name", "rna_type",
        "tool_toggles", "registration_issues", "plugin_version",
    }
    try:
        for prop in old_prefs.bl_rna.properties:
            ident = prop.identifier
            if ident.startswith("rna_") or ident in _SKIP:
                continue
            if prop.type not in {'BOOLEAN', 'INT', 'FLOAT',
                                 'STRING', 'ENUM'}:
                continue
            try:
                ui_snapshot[ident] = getattr(old_prefs, ident)
            except Exception:
                pass
    except Exception as e:
        print(f"[XNeko] hot reload: ui snapshot failed: {e}")

    expanded_snapshot = {}
    try:
        for it in old_prefs.tool_toggles:
            expanded_snapshot[it.tool_id] = bool(it.expanded)
    except Exception:
        pass

    # The enabled-by-tool map is captured directly from the live toggle
    # collection, independent of the export snapshot above (P0-14). If
    # export_prefs later fails, this same-source toggle snapshot still
    # records what the user had enabled, so step 8c never falls back to
    # loading every enabled-by-default tool and re-enabling disabled ones.
    enabled_map = {}
    try:
        for it in old_prefs.tool_toggles:
            enabled_map[it.tool_id] = bool(it.enabled)
    except Exception:
        enabled_map = {}

    # 2. Unload every loaded tool.
    try:
        core.unload_all_tools()
    except Exception as e:
        print(f"[XNeko] hot reload: unload_all_tools failed: {e}")

    # 3. Drop the module cache and invalidate import caches.
    try:
        _props._drop_tool_submodules()
        importlib.invalidate_caches()
    except Exception as e:
        print(f"[XNeko] hot reload: module cache drop failed: {e}")

    # 4. Unregister the old tool-owned preference classes.
    try:
        unregister_tool_preference_classes()
    except Exception as e:
        print(f"[XNeko] hot reload: pref class teardown failed: {e}")

    # 5. Re-discover every tool.
    #
    # A failure here leaves the registry in whatever state discovery
    # reached (possibly empty). Do not abort: continue to rebuild
    # preferences so the user sees the current state in the UI and
    # can hot-reload again after fixing the underlying issue,
    # instead of being forced to restart Blender.
    try:
        core._initialize_tools()
    except Exception as e:
        print(f"[XNeko] hot reload: discovery failed: {e}")
        _reports.report_critical_error(
            "hot reload: discovery failed",
            exc=e,
            extra={
                "effect": (
                    "tool registry may be empty or partial; "
                    "fix the issue and hot-reload again"
                ),
            },
        )

    # 5b. An empty registry means discovery found nothing at all. The
    # steps above (2/3/4) have already unloaded tools and dropped their
    # modules, so the previous preference class would otherwise stay
    # registered pointing at unregistered tool PGs -- a torn state that
    # the old "previous tool set stays registered" message claimed to
    # preserve but did not (P0-10). Restore a consistent, usable state:
    # rebuild the preferences from the (empty) registry and re-init the
    # toggles so the preference panel still works and the user can fix
    # the tree and hot-reload again instead of restarting Blender.
    if not core._TOOL_REGISTRY:
        try:
            register_tool_preference_classes()  # no-op: registry is empty
            install_preferences()               # rebuild a clean prefs class
            _props.init_tool_toggles()          # empty toggle list
            core.register_group_panels()
            core.attach_panels_to_groups()
            core.refresh_panel_category(force=True)
        except Exception as e:
            print(f"[XNeko] hot reload: restore after empty registry failed: {e}")
        _reports.report_critical_error(
            "hot reload: no tools discovered",
            extra={
                "effect": (
                    "reload aborted; the add-on now has no tools and the "
                    "preference panel was rebuilt so it stays usable"
                ),
                "hint": (
                    "inspect tools/ for a syntax or import error, then "
                    "hot-reload again"
                ),
            },
        )
        return False, (
            "No tools discovered; reload aborted so the add-on stays "
            "usable from its preference panel"
        )

    # 6. Register the new tool-owned preference classes.
    register_tool_preference_classes()

    # 7. Rebuild the dynamic XNekoPreferences class and tool PG classes.
    #
    # install_preferences() unregisters the current class before it
    # builds the next one, so a None here means the add-on now has no
    # preference panel at all -- including the button that runs this
    # operator. Say what to do instead of returning a dead end.
    new_cls = install_preferences()
    if new_cls is None:
        _reports.report_critical_error(
            "hot reload: preference class rebuild failed",
            extra={
                "effect": (
                    "the XNeko Tools preference panel is gone for this "
                    "session"
                ),
                "hint": (
                    "Preferences > Add-ons: disable and re-enable "
                    "XNeko Tools, or restart Blender"
                ),
            },
        )
        return False, (
            "Preferences rebuild failed; disable and re-enable the "
            "add-on (or restart Blender)"
        )

    # 8. Post-rebuild steps.
    #
    # Each sub-step is wrapped so a late failure does not crash the
    # operator or leave the addon half-broken.
    try:
        new_prefs = _st.get_prefs_or_none()
        if new_prefs is None:
            return False, "Preferences instance missing after rebuild"

        # 8a. Restore UI state onto the fresh instance.
        #
        # use_project_prefs carries an update callback that would
        # re-import the .blend's stored prefs here. That apply is
        # wrong during hot reload: the very next steps re-init the
        # toggles and overlay tool_snapshot, so the project prefs
        # would be applied and then immediately overwritten. Suppress
        # the callback so only the checkbox state is restored; the
        # actual apply waits for the next .blend load.
        #
        # The counter is already declared global at the top of this
        # function, next to its reset. Repeating the declaration here
        # is not just redundant: it sits below an assignment to the
        # same name, which Python rejects at compile time with
        # "name is assigned to before global declaration".
        # Save-and-restore instead of +1/-1. An interrupt between the two
        # counter operations left the counter stuck above zero, and the
        # guard in _on_use_project_prefs_toggle then swallowed every
        # later apply for the rest of the session -- silently, with Hot
        # Reload as the only way out. Restoring the previous value makes
        # the pair idempotent: a second finally cannot double-decrement,
        # and an interrupted restore still reads as "not suppressed" for
        # the next caller, because the value it restores is whatever was
        # there before this block, not "zero minus one".
        #
        # panel_category is suppressed the same way (P2-10): restoring it
        # here would fire its update callback and rebuild panels before
        # the tools exist; the single force refresh in 8c handles it.
        _prev_suppress = _st._suppress_project_prefs_apply
        _prev_suppress_cat = _st._suppress_panel_category_refresh
        _st._suppress_project_prefs_apply = 1
        _st._suppress_panel_category_refresh = 1
        try:
            for attr, value in ui_snapshot.items():
                try:
                    setattr(new_prefs, attr, value)
                except Exception:
                    pass
        finally:
            _st._suppress_project_prefs_apply = _prev_suppress
            _st._suppress_panel_category_refresh = _prev_suppress_cat

        # 8b. Mount the group panels. No force refresh here: the panels
        # are not all on screen yet, and rebuilding them now just to
        # rebuild them again after the tools load is the ≥3x churn P2-10
        # removes. The single force pass happens once in 8c, after every
        # tool panel exists.
        try:
            core.register_group_panels()
            core.attach_panels_to_groups()
        except Exception as e:
            print(f"[XNeko] hot reload: panel rebuild failed: {e}")

        # 8c. Re-init toggles, then restore per-tool state.
        _props.init_tool_toggles()

        for it in new_prefs.tool_toggles:
            if it.tool_id in expanded_snapshot:
                try:
                    it.expanded = expanded_snapshot[it.tool_id]
                except Exception:
                    pass

        # Load exactly the tools that were enabled before the reload,
        # decided directly from the pre-teardown toggle snapshot -- never
        # by loading every enabled-by-default tool and letting the import
        # revert the disabled ones (P2-13). If no enabled map was captured
        # (fresh reload with no prior toggles) and there is no export
        # snapshot to reconcile against, fall back to the defaults so a
        # first reload still populates something (P0-14).
        _loaded_any = False
        for _full_id, _want in enabled_map.items():
            if _want:
                try:
                    core.set_tool_enabled(_full_id, True)
                    _loaded_any = True
                except Exception as e:
                    print(
                        f"[XNeko] hot reload: re-enable {_full_id} "
                        f"failed: {e}"
                    )
        if tool_snapshot is None and not _loaded_any and not enabled_map:
            core.load_default_tools()

        # Restore per-tool preference values from the export snapshot.
        # Load state was already set above, so import_prefs only applies
        # the preference values; it does not re-drive tool enable/disable.
        if tool_snapshot is not None:
            try:
                prefs_io.import_prefs(new_prefs, core, tool_snapshot)
            except Exception as e:
                print(f"[XNeko] hot reload: state restore failed: {e}")

        # The single force refresh for this reload (P2-10). It runs last,
        # after every tool panel exists, so panels that declare their own
        # bl_category are on screen and land on the right tab in one pass.
        try:
            core.refresh_panel_category(force=True)
        except Exception as e:
            print(f"[XNeko] hot reload: category re-apply failed: {e}")

        # 8d. Refresh the issue blob on the new instance.
        try:
            new_prefs.registration_issues = json.dumps(
                core._state.registration_issues
            )
            new_prefs.plugin_version = core.get_plugin_version()
        except Exception:
            pass
    except Exception as e:
        print(f"[XNeko] hot reload: post-rebuild step failed: {e}")
        return False, f"Post-rebuild failed: {e}"

    _reports.reset_dedup()

    return True, "Tools hot-reloaded"