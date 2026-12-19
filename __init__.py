# ============================================================
# Add-on metadata
# ============================================================
# Blender reads bl_info with AST, so the values must be literals. The
# version is duplicated in blender_manifest.toml; the test gate compares
# the two.
bl_info = {
    "name": "XNeko Tools",
    "author": "XNeko, Shao qin",
    "version": (0, 10, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > XNeko Tools",
    "description": (
        "This is a toolbox, you can freely modify any of its "
        "functions yourself, good luck"
    ),
    "doc_url": "https://github.com/XNeko258/XNeko_Tools",
    "tracker_url": "https://github.com/XNeko258/XNeko_Tools/issues",
    "category": "System",
}


import json

import bpy

from . import core
from . import preferences
from .common import error_reports as _reports


# ============================================================
# Compatibility floor
# ============================================================
# Floor only: "blender" in bl_info is a lower bound, never a range. The
# value lives in core/compat.py.
from .core.compat import MIN_BLENDER  # noqa: E402


def _version_string(v):
    """Render a version sequence as "4.5.0"."""
    return ".".join(str(part) for part in tuple(v)[:3])


def _blender_version_string():
    """Render bpy.app.version as "4.5.0"."""
    return _version_string(bpy.app.version)


def _class_is_registered(cls):
    """True when cls is currently registered as an RNA class.

    Delegates to core.loader so the whole add-on answers this question one
    way. A false "already registered" would make _register_class_once skip
    the registration, which breaks any CollectionProperty that references
    the type.
    """
    from .core.loader import _class_is_registered as _impl

    return _impl(cls)


def _register_class_once(cls):
    """Register cls unless Blender already holds it. Returns True if new.

    Only the "already registered" case is skipped. A genuinely invalid
    class still raises, so validation errors keep reaching the rollback
    path instead of being swallowed here.
    """
    if _class_is_registered(cls):
        return False
    bpy.utils.register_class(cls)
    return True


def _attach_handlers():
    """Attach the app handler, idempotently and atomically.

    Idempotent: a second register() without an unregister() must not
    append a second copy, so an already-present callable is skipped.

    Atomic: if the append raises, nothing is left half-attached.
    """
    attached = []
    try:
        for handlers, fn in (
            (bpy.app.handlers.load_post, preferences._on_load_post),
        ):
            if fn in handlers:
                continue
            handlers.append(fn)
            attached.append((handlers, fn))
    except Exception:
        for handlers, fn in reversed(attached):
            try:
                handlers.remove(fn)
            except Exception:
                pass
        raise


def _detach_handlers():
    """Remove every app handler that belongs to this add-on.

    Matching is by module, not by callable identity. After the module is
    re-imported the attached callable is an older generation's function
    object, so remove(current_fn) raises ValueError and the stale copy
    stays attached for the rest of the session, firing into a module
    that is no longer in sys.modules.

    The ValueError guard below covers the case where the callable is
    already gone.
    """
    for attr in dir(bpy.app.handlers):
        if attr.startswith("_"):
            continue
        handlers = getattr(bpy.app.handlers, attr, None)
        if handlers is None or not hasattr(handlers, "remove"):
            continue
        try:
            snapshot = list(handlers)
        except TypeError:
            continue
        for fn in snapshot:
            mod = getattr(fn, "__module__", "") or ""
            if mod != __package__ and not mod.startswith(__package__ + "."):
                continue
            try:
                handlers.remove(fn)
            except ValueError:
                pass


def register():
    """Top-level register entry.

    Wraps _register_impl so any unexpected exception is written to
    logs/critical/ before propagation, and so a half-registered add-on
    can still be enabled again. The failure is unwound through the same
    teardown Blender would have used.

    The exception is still re-raised so Blender knows the addon failed.
    """
    try:
        _register_impl()
    except Exception as e:
        _reports.report_critical_error(
            "addon register() failed", exc=e,
        )
        try:
            _unregister()
        except Exception as rollback_exc:
            print(
                f"[XNeko] rollback after failed register() failed: "
                f"{rollback_exc}"
            )
        raise


def _register_impl():
    # 0. Refuse to load below the floor.
    #
    # Blender only enforces the manifest inside the extension installer, so
    # an unzipped scripts/addons copy is re-checked here. Raising (not
    # returning) matters: a soft return would leave the add-on enabled with
    # no classes and addons[PACKAGE].preferences None.
    if bpy.app.version < MIN_BLENDER:
        _reports.report_critical_error(
            "unsupported Blender version",
            extra={
                "blender": _blender_version_string(),
                "requires": _version_string(MIN_BLENDER),
                "effect": "add-on disabled; no tools loaded",
            },
        )
        raise RuntimeError(
            f"{__package__} requires Blender "
            f"{_version_string(MIN_BLENDER)}+, "
            f"running {_blender_version_string()}; add-on not loaded."
        )

    # 1. Discover tools and collect any registration issues.
    core._initialize_tools()

    # 2. Register the base property groups.
    #
    # Idempotent: a class left registered by an earlier session makes a
    # bare register_class raise "already registered as a subclass".
    _register_class_once(preferences.XNekoToolToggle)
    _register_class_once(preferences.XNEKO_ApplyPresetEntry)

    # 4. Build and register the dynamic XNekoPreferences class and
    #    every per-tool preference PropertyGroup. install_preferences
    #    handles the fallback path internally if a prop slips past
    #    the duck-typed filter. A None return means even the fallback
    #    failed: the add-on would have no preference panel at all, so
    #    fail fast here instead of letting the pipeline run on into
    #    prefs-holding steps and mis-attributing the failure.
    installed = preferences.install_preferences()
    if installed is None:
        raise RuntimeError(
            "XNekoPreferences registration failed (both full and "
            "fallback builds); add-on aborted."
        )

    # 5. Write the reports queued during discovery.
    #
    # They were buffered because the reporting toggle did not exist yet.
    # No-op when the queue is empty or the toggle is off.
    _reports.flush_pending()

    # 6. Write registration issues and plugin version into prefs.
    try:
        prefs = bpy.context.preferences.addons[preferences.PACKAGE].preferences
        prefs.registration_issues = json.dumps(core._state.registration_issues)
        prefs.plugin_version = core.get_plugin_version()
    except Exception as e:
        _reports.report_tool_error(
            "failed to write prefs metadata",
            exc=e,
            extra={"effect": "registration issues not shown in prefs"},
        )

    # 7. Register the group panels and attach the tool panels to them.
    #
    # Groups are created on the configured category tab. A plain tool keeps
    # the category it declares; a tool that brings its own register() has
    # its panels moved onto the group tab.
    core.register_group_panels()
    core.attach_panels_to_groups()

    # 8. Populate the toggle list; the category is already applied by
    #    the mount above, so the refresh is a no-op check at this point.
    preferences.init_tool_toggles()
    preferences.refresh_panel_category()

    # 9. Load every tool whose toggle is on.
    #
    # Toggle state lives in the add-on preferences, which Blender persists;
    # nothing is read from a separate file. load_enabled_tools() returns the
    # ids that stayed on but loaded nothing: each becomes a registration
    # issue and a critical report, so the failure reaches the panel and the
    # log instead of only the opt-in channel.
    failed_loads = preferences.load_enabled_tools()
    if failed_loads:
        for tool_id in failed_loads:
            issue = {
                "type": "load_failed",
                "tool_id": tool_id,
                "error": "enabled but did not load at startup",
            }
            core._state.registration_issues.append(issue)
        _reports.report_critical_error(
            "enabled tools failed to load at startup",
            extra={
                "tools": ", ".join(failed_loads),
                "effect": (
                    "their toggles show enabled but the tools registered "
                    "nothing; see registration_issues"
                ),
            },
        )
        try:
            prefs = bpy.context.preferences.addons[preferences.PACKAGE].preferences
            prefs.registration_issues = json.dumps(
                core._state.registration_issues
            )
        except Exception as e:
            _reports.report_tool_error(
                "failed to write load-failure issues",
                exc=e,
                extra={"effect": "the red warning box may be incomplete"},
            )

    # Every tool got its PG at build time, so no rebuild is needed here.
    # The per-tool side-file that older builds wrote is not read any more;
    # a leftover copy is removed once so nobody mistakes it for config.
    try:
        from .common import preset_store
        preset_store.drop_legacy_state_file()
    except Exception:
        pass

    # 10. Re-apply the category now that the tool panels exist.
    #
    # attach_panels_to_groups() fills the group's category into every
    # tool panel before register_class, so this pass is a safety net
    # rather than the mechanism: it moves only panels the framework
    # owns and leaves author-declared categories alone.
    preferences.refresh_panel_category()

    # 11. Register the preference IO operators.
    for cls in preferences.iter_preference_operators():
        try:
            bpy.utils.register_class(cls)
        except Exception as e:
            _reports.report_tool_error(
                "preference operator registration failed",
                exc=e,
                extra={"cls": cls.__name__},
            )

    # 12. Register the app handler.
    _attach_handlers()


def unregister():
    """Blender entry point: full teardown."""
    _unregister()


def _unregister():
    """Tear the add-on down.

    FrameworkState.reset() covers every module-level mutable: the tool
    registry, group-panel tables, plugin state (groups / issues /
    previews), the preferences caches and counters, the dynamic prefs
    class reference and the panel category. Steps that act on Blender
    itself (handlers, operators, loaded tools, WM keys) stay explicit,
    as does reset_framework_state() for the module caches that live
    outside the state object (AST, icons, log probes). Each step that
    probes the preference store is individually guarded because this
    function also runs when the store was never fully installed (the
    rollback path taken when register() failed).
    """
    # 1. Remove the app handlers.
    _detach_handlers()

    # 2. Unregister the preference IO operators and the base property
    #    groups. Each is guarded: in the rollback path the classes may
    #    never have been registered.
    for cls in reversed(list(preferences.iter_preference_operators())):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    for cls in (
        preferences.XNEKO_ApplyPresetEntry,
        preferences.XNekoToolToggle,
    ):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass

    # 3. Unload every loaded tool.
    try:
        core.unload_all_tools()
    except Exception as e:
        _reports.report_tool_error(
            "unregister: tool teardown failed",
            exc=e,
            extra={"effect": "some tool resources may remain"},
        )

    # 4. Remove the group panels.
    core.unregister_group_panels()

    # 5. Unregister the dynamic XNekoPreferences class and every
    #    per-tool preference PropertyGroup.
    preferences.uninstall_preferences()

    # 6. Drop the window-manager keys left by the import-overwrite
    #    dialog, then clear the framework state. reset() releases the
    #    icon previews, clears the registry and every cache, and resets
    #    the counters; reset_framework_state() drops the module caches
    #    that live outside the state object; the critical-report dedup
    #    is cleared so the next enable can log a repeated register()
    #    failure again.
    try:
        wm = bpy.context.window_manager
        for key in ("xneko_pending_import_name", "xneko_pending_import_data"):
            if key in wm:
                del wm[key]
    except Exception:
        pass
    core.state.reset()
    core.reset_framework_state()
    try:
        _reports.reset_dedup()
    except Exception:
        pass
