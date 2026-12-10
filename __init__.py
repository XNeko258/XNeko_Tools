# ============================================================
# Add-on metadata
# ============================================================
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
from .common import project_store as _project_store


# ============================================================
# Compatibility floor
# ============================================================
# Lower bound only. No upper bound is declared: the add-on is meant to
# keep loading on later Blender releases without a new version here, and
# the schema treats "blender" in bl_info as a floor rather than a range.
# Single source of truth lives in core/compat.py (T10).
from .core.compat import MIN_BLENDER  # noqa: E402


def _version_string(v):
    """Render a version sequence as "4.5.0"."""
    return ".".join(str(part) for part in tuple(v)[:3])


def _blender_version_string():
    """Render bpy.app.version as "4.5.0"."""
    return _version_string(bpy.app.version)


def _class_is_registered(cls):
    """True when cls is currently registered as an RNA class.

    ``is_registered`` is the direct answer (an attribute of every RNA
    subclass; Blender's own bpy.utils.load_scripts() uses it). The
    previous implementation walked cls.__mro__[1:] and tested
    ``cls in base.__subclasses__()`` -- __subclasses__() only returns
    direct subclasses, and testing against bpy_struct/object walked the
    whole process's class tree, which could report a not-yet-registered
    class as present. A false "already registered" then made
    _register_class_once skip the registration, and the CollectionProperty
    that referenced the type later failed with "could not register".

    getattr keeps this working if a future build drops the attribute.
    """
    registered = getattr(cls, "is_registered", None)
    if registered is not None:
        return bool(registered)
    for base in cls.__mro__[1:]:
        try:
            if cls in base.__subclasses__():
                return True
        except Exception:
            continue
    return False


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
    """Attach the two app handlers, idempotently and atomically.

    Idempotent: a second register() without an unregister() must not
    append a second copy, so an already-present callable is skipped.

    Atomic: if the second append raises, the first is detached again.
    Left alone it would survive with no counterpart, and the next
    unregister() would remove only the handler that was never attached.
    """
    attached = []
    try:
        for handlers, fn in (
            (bpy.app.handlers.load_post, preferences._on_load_post),
            (bpy.app.handlers.save_pre, preferences._on_save_pre),
            # P1-13: undo/redo can leave the project-data cache stale, so
            # the cache is invalidated on every undo step. Detached by
            # module match in _detach_handlers like the others.
            (bpy.app.handlers.undo_post, _project_store._on_undo_post),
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

    remove() raises ValueError when the callable is absent, and the old
    bare except hid the interesting half of that: after the module is
    re-imported the attached callable is an older generation's function
    object, so remove(current_fn) fails and the old one stays attached
    for the rest of the session -- firing into a module no longer in
    sys.modules.

    Matching by module instead of identity removes every generation,
    and the ValueError is kept as a guard rather than as the mechanism.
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
    teardown Blender would have used, minus the session write: a
    half-built add-on has no toggle collection yet, and flushing there
    would replace the user's saved session with an empty tool list.

    The exception is still re-raised so Blender knows the addon failed.
    """
    try:
        _register_impl()
    except Exception as e:
        _reports.report_critical_error(
            "addon register() failed", exc=e,
        )
        try:
            _unregister(skip_session=True)
        except Exception as rollback_exc:
            print(
                f"[XNeko] rollback after failed register() failed: "
                f"{rollback_exc}"
            )
        raise


def _register_impl():
    # 0. Refuse to load below the supported floor.
    #
    # Blender's metadata check only runs in the extension installer.
    # Unzipping the add-on into scripts/addons bypasses it completely, so
    # the floor is re-checked here before a single class is touched.
    # Raising (instead of returning) keeps the add-on from being marked
    # "enabled" with zero classes registered: a soft return leaves
    # addons[PACKAGE].preferences None, and disabling it later blows up
    # the session flush with a bogus critical report. The raised error is
    # caught by register()'s rollback handler, which unwinds nothing (step
    # 0 registered nothing) and re-raises so Blender reports the failure.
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
    #
    # Trim the log directories unconditionally once at startup: a
    # directory that has never received a report would otherwise keep
    # accumulating files with no cap (P2-27).
    _reports.prune_all()
    core._initialize_tools()

    # 2. Register every tool-owned PropertyGroup used by preferences.
    preferences.register_tool_preference_classes()

    # 3. Register the base property groups.
    #
    # Idempotent on purpose: an older build could leave these two
    # registered without a rollback (the failure mode this patch
    # fixes), and a bare register_class then raises
    # "already registered as a subclass", which is unrecoverable
    # without restarting Blender.
    _register_class_once(preferences.XNekoToolToggle)
    _register_class_once(preferences.XNEKO_ApplyPresetEntry)

    # 4. Build and register the dynamic XNekoPreferences class and
    #    every per-tool preference PropertyGroup. install_preferences
    #    handles the fallback path internally if a prop slips past
    #    the duck-typed filter. A None return means even the fallback
    #    failed: the add-on would have no preference panel at all, so
    #    fail fast here instead of letting the pipeline run on into
    #    prefs-holding steps and mis-attributing the failure (P0-5).
    installed = preferences.install_preferences()
    if installed is None:
        raise RuntimeError(
            "XNekoPreferences registration failed (both full and "
            "fallback builds); add-on aborted."
        )

    # 5. Flush tool reports queued during discovery.
    #
    # Discovery runs before preferences are registered, so reports
    # raised there are buffered. Now that XNekoPreferences exists,
    # the user toggle can be read and pending reports written. No-op
    # if the queue is empty or the toggle is off.
    _reports.flush_pending()

    # 6. Write registration issues and plugin version into prefs.
    try:
        prefs = bpy.context.preferences.addons[preferences.PACKAGE].preferences
        prefs.registration_issues = json.dumps(core._state.registration_issues)
        prefs.plugin_version = core.get_plugin_version()
    except Exception as e:
        print(f"[XNeko] failed to write prefs metadata: {e}")

    # 7. Register the group panels and attach tool panels to them.
    #
    # register_group_panels() reads the configured category itself, so
    # the groups are born on the user's tab instead of the default one;
    # attach then mounts every tool panel on that same value. Before
    # that, step 8 was the first place the category was applied at all,
    # which is why a second forced pass was needed at step 11.
    core.register_group_panels()
    core.attach_panels_to_groups()

    # 8. Populate the toggle list and apply the panel category.
    preferences.init_tool_toggles()
    preferences.refresh_panel_category()

    # 9. Overlay the session state before loading anything, so tools
    #    that are on by default but disabled in the session never load.
    preferences.apply_session_diff()

    # 10. Load every tool whose toggle is currently on.
    #
    # load_enabled_tools() returns the ids that stayed enabled in the
    # UI but did not load. Those are exactly the "toggle shows on but
    # the tool registered nothing" cases, so the list is not dropped:
    # each failure becomes a registration issue (so the preferences
    # panel shows the red warning) and a critical report, forcing it
    # through the always-on channel instead of the opt-in one (P0-9).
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
            print(f"[XNeko] failed to write load-failure issues: {e}")

    # 11. Re-apply the category now that the tool panels exist.
    #
    # core.attach_panels_to_groups() mounts every tool panel on the
    # group's current category before register_class, so this pass is a
    # safety net rather than the mechanism: it catches a panel that
    # changed its own category after mounting. force is deliberately not
    # passed. The value has not changed since step 8, and a forced pass
    # would unregister and re-register every panel a second time on
    # every startup for no change in outcome.
    preferences.refresh_panel_category()

    # 12. Register the preference IO operators.
    for cls in preferences.iter_preference_operators():
        try:
            bpy.utils.register_class(cls)
        except Exception as e:
            print(f"[XNeko] register {cls.__name__} failed: {e}")

    # 13. Register the app handlers.
    _attach_handlers()


def unregister(skip_session=False):
    """Blender entry point: full teardown, session included.

    skip_session=True is only used on the rollback path (a failed
    register() unwinding through _unregister directly); Blender itself
    always calls this with the default, which flushes the session.
    """
    _unregister(skip_session=skip_session)


def _unregister(skip_session=False):
    """Tear the add-on down.

    skip_session=True is the rollback path taken when register() failed.
    The session file must not be rewritten from a half-built add-on:
    the toggle collection is not populated yet, and the write would
    replace the user's saved tool states with an empty list.

    Everything below stays in the same order as before. Steps that
    probe the preference store are individually guarded because this
    function now also runs when the store was never fully installed.
    """
    # 1. Cancel the pending session timer, then flush once.
    #
    # The timer is unregistered before the flush so a 0.5s callback
    # cannot fire while the module tree below is being torn down.
    # Order matters: cancel, then write.
    try:
        preferences.cancel_session_timer()
    except Exception:
        pass

    if not skip_session:
        try:
            if not preferences._flush_session_now():
                print(
                    "[XNeko] unregister: session state was not written; "
                    "the next launch starts from the previous snapshot"
                )
        except Exception:
            pass

    try:
        from .common import icon_store as _icon_store
        _icon_store.clear()
    except Exception:
        pass

    # 2. Remove the app handlers.
    _detach_handlers()

    # 3. Unregister the preference IO operators.
    for cls in reversed(list(preferences.iter_preference_operators())):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass

    # 4. Unload every loaded tool.
    try:
        core.unload_all_tools()
    except Exception as e:
        print(f"[XNeko] unregister: tool teardown failed: {e}")

    # 5. Clear the toggle list.
    #
    # clear_tool_toggles() reads prefs.preferences.tool_toggles. In the
    # rollback path that attribute can be missing (register died before
    # install_preferences), and an exception here would abort the rest
    # of the teardown, leaving group panels and preference classes
    # registered -- which is exactly the state that blocks the next
    # enable.
    try:
        preferences.clear_tool_toggles()
    except Exception as e:
        print(f"[XNeko] unregister: toggle list not cleared: {e}")

    # 6. Remove the group panels.
    core.unregister_group_panels()

    # 7. Unregister the dynamic XNekoPreferences class and every
    #    per-tool preference PropertyGroup.
    preferences.uninstall_preferences()

    # 8. Unregister the base property groups.
    try:
        bpy.utils.unregister_class(preferences.XNEKO_ApplyPresetEntry)
    except Exception:
        pass
    try:
        bpy.utils.unregister_class(preferences.XNekoToolToggle)
    except Exception:
        pass

    # 9. Unregister tool-owned preference classes.
    preferences.unregister_tool_preference_classes()

    # 10. Clear the plugin state.
    #
    # _state.clear() resets groups / issues / previews but deliberately
    # leaves _TOOL_REGISTRY alone (discover_tools re-clears it on the
    # next register). Clear it here too so a disabled addon does not
    # expose a stale registry to external code.
    core._state.clear()
    core._TOOL_REGISTRY.clear()
    core._invalidate_tool_id_index()
    core.reset_framework_state()
    preferences._reset_panel_category_cache()

    # 11. Let the next enable log the same critical error again.
    #
    # The critical-report dedup is session-scoped. Teardown is exactly
    # where a register() failure leaves its breadcrumb, so if the set is
    # not cleared here, re-enabling the add-on silently drops the very
    # report that would diagnose its repeated failure to start (P1-19).
    # hot_reload_tools clears it too; this is the matching teardown
    # unregister that was previously missing.
    try:
        _reports.reset_dedup()
    except Exception:
        pass

    # 12. Cancel the session timer a second time (P1-3).
    #
    # Step 1 cancelled it before the tool teardown, but a tool's
    # on_unload (or an intermediate step) can re-register the timer.
    # The late tools being dropped here could then fire a stale callback
    # into an already-unloaded module. Cancelling again at the very end
    # guarantees no timer survives teardown.
    try:
        preferences.cancel_session_timer()
    except Exception:
        pass

    # 13. Reset transient module-global state (P1-4).
    #
    # _ACTIVE_APPLY_OP holds a strong reference to the live Apply Preset
    # operator. If the add-on is disabled while that dialog is open, the
    # reference keeps the operator instance (and its module) alive across
    # the unregister, and the next enable re-imports the module with the
    # stale instance still reachable. Dropping it here (together with the
    # session-dirty revision and the suppression counters, so a leaked
    # suppress cannot permanently silence session writes or the
    # use_project_prefs callback) guarantees no add-on-owned object is
    # pinned past teardown.
    _st = preferences._state
    _st._ACTIVE_APPLY_OP = None
    _st._session_dirty_rev = 0
    _st.reset_suppression()

    # 14. Drop the window-manager keys left by the import-overwrite
    #     dialog (P2-30). The import operator stores the pending payload
    #     on the WM so the confirm dialog can read it; if the add-on is
    #     disabled while the dialog is open, the keys survive and a later
    #     re-enable could surface a stale payload. Removing them here is
    #     the teardown counterpart of the clear in the dialog's own
    #     cancel/execute paths.
    try:
        wm = bpy.context.window_manager
        for key in ("xneko_pending_import_name", "xneko_pending_import_data"):
            if key in wm:
                del wm[key]
    except Exception:
        pass