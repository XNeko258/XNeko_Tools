"""XNeko Tools — session persistence for tool toggles and per-tool prefs."""
import bpy

from .. import core
from ..common import prefs_io, session_store
from ..common import error_reports as _reports
from . import _state as _st

__xneko_framework__ = True


# ==================================================
# Session persistence
# --------------------------------------------------
# Tool enable flags and per-tool preference values are written to a
# session file whenever they change, and restored on plugin register.
# This makes the state survive Blender restarts without relying on
# the user explicitly saving preferences.
# ==================================================


def _push_suppress_session():
    _st._suppress_session_write += 1


def _pop_suppress_session():
    if _st._suppress_session_write > 0:
        _st._suppress_session_write -= 1


def _write_session():
    """Mark the session dirty; flush runs via a one-shot timer.

    bpy.app.timers.is_registered() is the only source of truth for
    "a flush is already pending". The previous version kept a second
    flag next to it, set on register and cleared only when the timer
    callback actually ran: if the callback never ran (Blender killed
    inside the 0.5s window, or the event loop stalled on an error) the
    flag stayed True after the timer was gone, and every later
    _write_session() returned at the guard below -- preference changes
    silently stopped being saved for the rest of the session.
    """
    if _st._suppress_session_write > 0:
        return
    _st._session_dirty_rev += 1
    if bpy.app.timers.is_registered(_flush_session_timer):
        return
    try:
        bpy.app.timers.register(_flush_session_timer, first_interval=0.5)
    except Exception as e:
        print(f"[XNeko] session timer unavailable, flushing now: {e}")
        _flush_session_now()


def cancel_session_timer():
    """Unregister the pending session timer. Safe to call any time.

    Called from the add-on unregister path before the module tree is
    torn down: a timer that survives the unregister would call back
    into a dead module and raise on attribute access.
    """
    if bpy.app.timers.is_registered(_flush_session_timer):
        try:
            bpy.app.timers.unregister(_flush_session_timer)
        except Exception:
            pass


def _flush_session_timer():
    if _st._session_dirty_rev:
        # Snapshot the revision before flushing. If a new change arrives
        # while the write is in flight, the revision moves forward and
        # the reset to 0 below is skipped, so the next timer pass still
        # sees a pending write (P2-25). flush_now is told not to clear
        # the revision itself; this callback owns that decision.
        rev = _st._session_dirty_rev
        _flush_session_now(clear_rev=False)
        if rev == _st._session_dirty_rev:
            _st._session_dirty_rev = 0
    return None


def _flush_session_now(clear_rev=True):
    """Force an immediate session write. Returns True on success.

    A failed write now leaves two traces: a Console line that names the
    destination file, and a critical report under logs/critical/, because
    the request is never retried and the next launch would otherwise
    start from an older snapshot without saying so.

    True is also returned when there is no preference store to read from:
    nothing existed to be lost, and callers should not report that as a
    failed write.

    A suppressed write (P2-35) returns True without touching the file:
    save_pre can fire while init_tool_toggles() or a batch import holds
    _suppress_session_write, and flushing there would persist a
    half-populated toggle set. Suppression means "the real state is not
    ready to write", not "ignore this flush", so the caller's "did it
    write" check must not read as a failure.

    clear_rev=True (default) resets _session_dirty_rev to 0 after a
    successful write, preserving the pre-revision behavior for direct
    callers (save_pre, teardown). clear_rev=False leaves the revision
    in place; the timer path uses this and clears it only when the
    revision did not move during the write (P2-25).
    """
    if _st._suppress_session_write > 0:
        return True
    prefs = _st.get_prefs_or_none()
    if prefs is None:
        # The add-on is disabled, or enabled but no XNekoPreferences
        # instance exists (e.g. the register pipeline failed before
        # install_preferences). There is nothing to export, so a normal
        # disable must not turn this into a bogus critical "session:
        # build data failed" report (P1-6).
        return True
    try:
        data = prefs_io.export_prefs(
            prefs, core, name="__session__",
        )
    except Exception as e:
        print(f"[XNeko] failed to build session data: {e}")
        _reports.report_critical_error(
            "session: build data failed",
            exc=e,
            extra={"effect": "tool states will not survive a restart"},
        )
        return False
    ok, err, path = session_store.save_session(data)
    if not ok:
        print(f"[XNeko] session write FAILED: {path}: {err!r}")
        _reports.report_critical_error(
            "session: write failed",
            exc=err,
            extra={
                "path": path,
                "effect": (
                    "tool enable flags and per-tool preferences will not "
                    "survive a Blender restart"
                ),
                "hint": (
                    "read-only attribute, a lock held by another process, "
                    "or a cloud-sync client holding the file"
                ),
            },
        )
    if ok and clear_rev:
        _st._session_dirty_rev = 0
    return ok


def apply_session_diff():
    """Apply the session file as a diff over the current tool states.

    Called at register time after init_tool_toggles(), and again on
    load_post when the loaded .blend carries no project preferences.
    Unlike the register path (which is followed by load_enabled_tools()),
    load_post has no later load pass, so this function must itself
    guarantee that every session-enabled tool is loaded (P2-31):
    import_prefs only drives a load when the toggle differs from the
    session value, which silently skips the "toggle already on but the
    module is not loaded" case.
    """
    data = session_store.load_session()
    if data is None:
        return
    p = _st.get_prefs_or_none()
    if p is None:
        return
    _push_suppress_session()
    try:
        prefs_io.import_prefs(p, core, data)
    except Exception as e:
        print(f"[XNeko] failed to apply session: {e}")
    finally:
        _pop_suppress_session()
    # P2-31: import_prefs only drives a load when the toggle differs from
    # the session value, which silently skips the "toggle already on but
    # the module is not loaded" case. This second pass guarantees every
    # session-enabled tool is loaded. T17: incompatible tools stay off
    # here -- the framework refuses to load them (set_tool_enabled
    # returns False), so "incompatible stays closed" holds even when a
    # stale session file enabled such a tool.
    for it in p.tool_toggles:
        if it.enabled:
            try:
                core.set_tool_enabled(it.tool_id, True)
            except Exception:
                pass