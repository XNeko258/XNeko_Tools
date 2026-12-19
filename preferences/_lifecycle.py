"""XNeko Tools — dynamic prefs class build/install/uninstall and tool hot-reload."""
import json
import importlib

import bpy
from bpy.props import (
    StringProperty, BoolProperty, CollectionProperty, IntProperty,
    EnumProperty, PointerProperty,
)

from .. import core
from ..common import error_reports as _reports
from . import _state as _st
from . import _props
from . import _draw
from . import _operators

__xneko_framework__ = True


# ==================================================
# Deferred hot reload (operator-side quick half + one-shot timer)
# ==================================================
# The heavy half of a hot reload (rescan -> prefs rebuild -> panel
# mount -> tool load) blocks the event loop for ~287 ms. The operator
# runs the quick half (unload_all_tools + cache drop) synchronously,
# then schedules the heavy half as a one-shot timer so the UI stays
# interactive between the click and the reload completing.
#
# The timer callback only touches data interfaces (the tool registry
# and the preferences instance); it never reads context attributes
# (context.active_object etc.) that may be incomplete inside a timer.
_HOT_RELOAD_TIMER_FN = None
_reload_in_progress = False


def _finish_hot_reload_timer():
    """Run the deferred heavy half; one-shot, always returns None."""
    global _HOT_RELOAD_TIMER_FN, _reload_in_progress
    try:
        ok, msg = hot_reload_tools()
        if not ok:
            _reports.report_tool_error(
                "hot reload (deferred) failed",
                extra={"message": msg},
            )
    except Exception as e:
        _reports.report_tool_error(
            "hot reload (deferred) raised",
            exc=e,
        )
    _HOT_RELOAD_TIMER_FN = None
    _reload_in_progress = False
    return None


def begin_hot_reload():
    """Run the quick half of a hot reload synchronously.

    Returns (success, message). On success the heavy half is scheduled
    as a one-shot timer that runs it, resets the re-entry guard and
    unregisters itself by returning None. The operator calls this only
    when a window exists; headless callers (no event loop) keep calling
    hot_reload_tools() directly.
    """
    global _HOT_RELOAD_TIMER_FN, _reload_in_progress
    if _reload_in_progress:
        return True, "Hot reload already in progress"
    try:
        core.unload_all_tools()
        _props._drop_tool_submodules()
        importlib.invalidate_caches()
    except Exception as e:
        _reports.report_tool_error(
            "hot reload: quick half failed",
            exc=e,
            extra={"effect": "the reload was not started"},
        )
        return False, f"Hot reload start failed: {e}"

    _reload_in_progress = True

    def _deferred():
        return _finish_hot_reload_timer()

    _HOT_RELOAD_TIMER_FN = _deferred
    bpy.app.timers.register(
        _HOT_RELOAD_TIMER_FN, first_interval=0.0,
    )
    return True, "Tools reloading"


# ==================================================
# Dynamic preferences class builder
# ==================================================
def _panel_category_update_apply():
    """Run the panel-category update callback and return None.

    bpy update callbacks must return None or Blender raises
    "ValueError: the return value must be None". refresh_panel_category()
    returns its lost-panel list, so this wrapper absorbs it and always
    returns None for the RNA property callback.
    """
    core.refresh_panel_category()
    return None


def _selected_preset_update(self, context):
    """Normalize a stale selected_preset to the sentinel.

    The presets panel draws an EnumProperty whose items come from a
    dynamic callback (_operators._preset_items). The selected value can
    outlive its item -- a preset deleted from disk, or one carried over
    from an older install -- and a stale EnumProperty value can fail to
    resolve on read.

    The normalization lives here, in the property's update callback, so a
    stale assignment self-heals and draw stays read-only. The sentinel is
    always present in the items list, so re-entering this callback with
    the sentinel is a no-op and cannot recurse.
    """
    val = self.selected_preset
    if (val
            and val != _operators.NONE_PRESET_ID
            and val not in _operators._get_preset_list()):
        self.selected_preset = _operators.NONE_PRESET_ID


def build_preferences_class(include_tool_props=True, enabled_ids=None):
    """Build the dynamic AddonPreferences class.

    Returns (prefs_cls, pg_entries). pg_entries is a list of
    (pg_cls, attr_name, tool_record) tuples matching the output of
    _props._build_tool_pg_classes(); the caller (install_preferences)
    needs attr_name to drop a failed PG's annotation from prefs_cls.
    When include_tool_props is False, per-tool PG classes are skipped
    entirely and every tool's _pref_pg_cls is reset to None.

    ``enabled_ids`` is forwarded to _build_tool_pg_classes(); it names
    the tools whose PGs are built. None lets the builder decide from
    the live toggle collection (or the declared defaults when the
    preference store is not registered yet).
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
        ),        "active_category": StringProperty(default=""),
        "tab_page": IntProperty(default=0),
        "tool_toggles": CollectionProperty(type=_props.XNekoToolToggle),

        "presets_section_expanded": BoolProperty(default=False),
        "tools_section_expanded": BoolProperty(default=False),
        "links_section_expanded": BoolProperty(default=False),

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
        pg_entries = _props._build_tool_pg_classes(enabled_ids=enabled_ids)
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


def install_preferences(enabled_ids=None):
    """Build and register XNekoPreferences plus every tool PG class.

    Returns the registered prefs class, or None when no usable class
    could be registered.

    Idempotent when the class is already registered: re-registering the
    same-named class would discard the instance the user preferences
    restored into, so a second enable (startup auto-enable plus an
    explicit addon_utils.enable) must not rebuild. Rebuilds still
    happen on hot reload and on a late tool enable, which call
    uninstall_preferences() first.

    A single PG class that fails to register does not drag every tool's
    preferences down: the failed class's annotation is dropped from
    prefs_cls, the tool's _pref_pg_cls/_pref_pg_attr are reset to None,
    and the rest of the preferences still register.

    ``enabled_ids`` is forwarded to build_preferences_class(); it is
    the set of tools that must get a PG (hot reload passes the
    pre-teardown enabled map plus newly default-on tools).
    """
    if (_st.XNekoPreferences is not None
            and getattr(_st.XNekoPreferences, "is_registered", False)
            and enabled_ids is None):
        return _st.XNekoPreferences
    uninstall_preferences()
    _props._invalidate_prefs_cache()

    prefs_cls, pg_entries = build_preferences_class(
        enabled_ids=enabled_ids,
    )

    registered_pg = []
    for pg_cls, attr_name, tool in pg_entries:
        try:
            bpy.utils.register_class(pg_cls)
            registered_pg.append(pg_cls)
        except Exception as e:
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
            # PGs. Without this, a single PG failure poisons the prefs
            # class registration and everything falls back to
            # include_tool_props=False, hiding all tools' preferences.
            if attr_name in prefs_cls.__annotations__:
                del prefs_cls.__annotations__[attr_name]
            tool["_pref_pg_cls"] = None
            tool["_pref_pg_attr"] = None

    _st._registered_pg_classes = registered_pg

    try:
        bpy.utils.register_class(prefs_cls)
    except Exception as e:
        _reports.report_critical_error(
            "XNekoPreferences registration failed",
            exc=e,
            extra={
                "fallback": "include_tool_props=False",
            },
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
            _reports.report_critical_error(
                "fallback preferences registration failed",
                exc=e2,
                extra={
                    "effect": "no preference panel this session",
                },
            )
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


def hot_reload_tools():
    """Hot-reload every tool module and rebuild the dynamic
    XNekoPreferences class.

    This is the heavy version of core.unload_all_tools: it drops the
    Python module cache for the tools/ subtree, unloads every loaded
    tool, rebuilds the dynamic XNekoPreferences class (so newly added
    or removed preference_props take effect), and re-loads whatever the
    toggles say is enabled.

    Returns (success: bool, message: str).
    """

    # A suppression counter that leaked past its finally block (e.g.
    # through KeyboardInterrupt or a reload triggered from inside the
    # block) would permanently silence the panel-category refresh, and
    # nothing in the UI would say so. Hot reload is the one path that can
    # repair the add-on without a restart, so it resets the counters
    # before doing anything else.
    _st.reset_suppression()

    addon = bpy.context.preferences.addons.get(_st.PACKAGE)
    if addon is None:
        return False, "Add-on is not loaded"

    old_prefs = addon.preferences
    if old_prefs is None:
        return False, "Add-on preferences are not available"

    # 1. Snapshot the scalar UI state (panel category, section toggles,
    # preset selection). Per-tool values and the enable flags are not
    # snapshotted: they live in the preferences instance itself and come
    # back unchanged when the class is rebuilt under the same
    # attribute names.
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
        _reports.report_tool_error(
            "hot reload: ui snapshot failed",
            exc=e,
            extra={"effect": "UI state resets to defaults after reload"},
        )

    expanded_snapshot = {}
    try:
        for it in old_prefs.tool_toggles:
            expanded_snapshot[it.full_id] = bool(it.expanded)
    except Exception:
        pass

    # The enabled-by-tool map is captured directly from the live toggle
    # collection, independent of the export snapshot above. If export_prefs
    # later fails, this same-source toggle snapshot still records what the
    # user had enabled, so step 8c never falls back to loading every
    # enabled-by-default tool and re-enabling disabled ones.
    enabled_map = {}
    try:
        for it in old_prefs.tool_toggles:
            enabled_map[it.full_id] = bool(it.enabled)
    except Exception:
        enabled_map = {}

    # 2. Unload every loaded tool.
    try:
        core.unload_all_tools()
    except Exception as e:
        _reports.report_tool_error(
            "hot reload: unload_all_tools failed",
            exc=e,
            extra={"effect": "some tools may still be loaded"},
        )

    # 3. Drop the module cache and invalidate import caches.
    try:
        _props._drop_tool_submodules()
        importlib.invalidate_caches()
    except Exception as e:
        _reports.report_tool_error(
            "hot reload: module cache drop failed",
            exc=e,
            extra={"effect": "edited tool files may not be picked up"},
        )

    # 4. Re-discover every tool.
    #
    # A failure here leaves the registry in whatever state discovery
    # reached (possibly empty). Do not abort: continue to rebuild
    # preferences so the user sees the current state in the UI and
    # can hot-reload again after fixing the underlying issue,
    # instead of being forced to restart Blender.
    try:
        core._initialize_tools()
    except Exception as e:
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
    # modules, so leaving the current preference class registered would
    # point it at tool PGs that are no longer registered. Restore a
    # consistent, usable state instead: rebuild the preferences from the
    # (empty) registry and re-init the toggles, so the preference panel
    # still works and the user can fix the tree and hot-reload again
    # instead of restarting Blender.
    if not core._TOOL_REGISTRY:
        try:
            install_preferences()               # rebuild a clean prefs class
            _props.init_tool_toggles()          # empty toggle list
            core.register_group_panels()
            core.attach_panels_to_groups()
            core.refresh_panel_category()
        except Exception as e:
            _reports.report_tool_error(
                "hot reload: restore after empty registry failed",
                exc=e,
                extra={
                    "effect": "the preference panel may not be rebuilt",
                },
            )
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

    # 5. Rebuild the dynamic XNekoPreferences class and tool PG classes.
    #
    # install_preferences() unregisters the current class before it
    # builds the next one, so a None here means the add-on now has no
    # preference panel at all -- including the button that runs this
    # operator. Say what to do instead of returning a dead end.
    #
    # PGs are built only for the tools that will be enabled after this
    # reload: the pre-teardown enabled_map plus any tool that did not
    # exist before (its row falls back to the declared default).
    enabled_ids = {fid for fid, on in enabled_map.items() if on}
    for fid, tool in core._TOOL_REGISTRY.items():
        if fid not in enabled_ids and tool.get("enabled_by_default", True):
            enabled_ids.add(fid)
    new_cls = install_preferences(enabled_ids=enabled_ids)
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
        # panel_category is suppressed: restoring it here would fire its
        # update callback and rebuild panels before the tools exist; the
        # single force refresh in 8c handles it. Save-and-restore instead
        # of +1/-1 keeps the pair idempotent: an interrupted restore still
        # reads as "not suppressed" for the next caller.
        _prev_suppress_cat = _st._suppress_panel_category_refresh
        _st._suppress_panel_category_refresh = 1
        try:
            for attr, value in ui_snapshot.items():
                try:
                    setattr(new_prefs, attr, value)
                except Exception:
                    pass
        finally:
            _st._suppress_panel_category_refresh = _prev_suppress_cat

        # 8b. Mount the group panels. No force refresh here: the panels
        # are not all on screen yet, and rebuilding them now just to
        # rebuild them again after the tools load is the multiple-pass
        # churn the single force refresh in 8c removes.
        try:
            core.register_group_panels()
            core.attach_panels_to_groups()
        except Exception as e:
            _reports.report_tool_error(
                "hot reload: panel rebuild failed",
                exc=e,
                extra={"effect": "some group/tool panels may be missing"},
            )

        # 8c. Re-init toggles, restore the pre-teardown row state, then
        # load whatever is checked.
        #
        # init_tool_toggles() keeps the value of a row that already
        # exists and seeds only new rows, so the flags captured before
        # the teardown are written back as a safety net for the row
        # collection itself. These writes are suppressed so they do not
        # drive a load/unload per row; one pass below does all the
        # loading.
        _props.init_tool_toggles()

        core.push_toggle_suppress()
        try:
            for it in new_prefs.tool_toggles:
                if it.full_id in expanded_snapshot:
                    try:
                        it.expanded = expanded_snapshot[it.full_id]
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

        # Loading by "what is checked now" is the only pass that also
        # covers a tool that did not exist before this reload: it has no
        # entry in the pre-teardown map, and its row was just seeded from
        # the tool default, so nothing else would ever load it -- it would
        # show as enabled with no panel and no way to notice.
        try:
            failed_loads = _props.load_enabled_tools()
        except Exception as e:
            failed_loads = []
            _reports.report_tool_error(
                "hot reload: tool load pass failed",
                exc=e,
                extra={"effect": "tools were not loaded by this reload"},
            )
        if failed_loads:
            # Same feedback as the startup load pass: every failed id
            # becomes a load_failed registration issue (drawn as the red
            # box in the preferences panel via step 8d) plus one critical
            # report, so a tool that shows enabled but registered nothing
            # is never silent after a reload either.
            for full_id in failed_loads:
                core._state.registration_issues.append({
                    "type": "load_failed",
                    "tool_id": full_id,
                    "error": "enabled but did not load after hot reload",
                })
                core._set_issue_severity(core._state.registration_issues[-1])
            _reports.report_critical_error(
                "hot reload: enabled tools failed to load",
                extra={
                    "tools": ", ".join(failed_loads),
                    "effect": (
                        "their toggles were rolled back to off; see "
                        "registration_issues in the preferences panel"
                    ),
                },
            )
        if not len(new_prefs.tool_toggles):
            core.load_default_tools()

        # The single force refresh for this reload. It runs last, after
        # every tool panel exists, so panels that declare their own
        # bl_category are on screen and land on the right tab in one pass.
        try:
            core.refresh_panel_category()
        except Exception as e:
            _reports.report_tool_error(
                "hot reload: category re-apply failed",
                exc=e,
                extra={"effect": "some panels may keep their old tab"},
            )

        # 8d. Refresh the issue blob on the new instance.
        try:
            new_prefs.registration_issues = json.dumps(
                core._state.registration_issues
            )
            new_prefs.plugin_version = core.get_plugin_version()
        except Exception:
            pass

    except Exception as e:
        _reports.report_tool_error(
            "hot reload: post-rebuild step failed",
            exc=e,
            extra={"effect": "the reload may be incomplete"},
        )
        return False, f"Post-rebuild failed: {e}"

    _reports.reset_dedup()

    return True, "Tools hot-reloaded"
