"""Error reporting for XNeko Tools.

Two separate channels:

  * Tool-module errors -- user-controllable. Written to
    logs/reports/ only when 'Enable Error Reporting' is on in the
    addon preferences. Default: silent.

  * Addon critical errors -- always-on. Written to logs/critical/
    regardless of the user preference. Reserved for failures in
    the addon's own infrastructure (top-level register/unregister,
    dynamic preference class build, discovery pipeline itself) as
    opposed to failures inside a single tool module.

Both directories retain only the newest MAX_FILES entries, so the
log area cannot grow without bound.

This module is deliberately lightweight: no event streams, no
session files, no per-run overhead. It only runs when an error
actually occurs.
"""

import os
import sys
import datetime
from collections import deque

import bpy


__xneko_framework__ = True


# ------------------------------------------------------------
# Layout
# ------------------------------------------------------------
REPORTS_SUBDIR = "reports"
CRITICAL_SUBDIR = "critical"
MAX_FILES = 10

REPORT_PREFIX = "report_"
CRITICAL_PREFIX = "critical_"
FILE_SUFFIX = ".log"


# Deduplicates critical reports within a Blender session. Cleared
# by reset_dedup() (called from preferences.hot_reload_tools) so
# that the next discovery pass can log again if the same failure
# recurs.
_critical_dedup = set()


# Tool reports raised during addon registration cannot be written
# immediately: the XNekoPreferences class is not registered yet, so
# addon.preferences is unavailable and the user toggle cannot be
# read. Those reports are queued here and flushed by flush_pending()
# once preferences become available.
#
# Bounded so a pathological discovery pass (hundreds of broken
# tool modules) cannot grow the queue without limit. Oldest entries
# are dropped first. A deque with maxlen drops from the head in O(1)
# and caps the size in the same statement (P2-15).
_MAX_PENDING = 50
_pending_reports = deque(maxlen=_MAX_PENDING)


# ------------------------------------------------------------
# Directory helpers
# ------------------------------------------------------------
def _log_root():
    """Shared log root, defined in core.get_log_dir().

    Runs on the crash path (addon register/unregister teardown), where
    raising here would mask the original error. Never raises: on any
    failure it degrades to a console print and a CONFIG-based fallback
    directory, so the caller can still try to write the report (P0-2).
    """
    try:
        from .. import core
        return core.get_log_dir()
    except Exception as exc:
        print(
            f"[XNeko] error_reports: cannot resolve log root "
            f"({type(exc).__name__}: {exc}); using CONFIG fallback"
        )
        try:
            return bpy.utils.user_resource("CONFIG", "xneko_tools/logs")
        except Exception:
            return os.path.join(
                os.path.expanduser("~"), "xneko_tools_logs"
            )


def _ensure_dir(subdir):
    try:
        path = os.path.join(_log_root(), subdir)
    except Exception:
        path = os.path.join(
            os.path.expanduser("~"), "xneko_tools_logs", subdir
        )
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def user_reports_dir():
    return _ensure_dir(REPORTS_SUBDIR)


def critical_reports_dir():
    return _ensure_dir(CRITICAL_SUBDIR)


# ------------------------------------------------------------
# File listing / pruning
# ------------------------------------------------------------
def _list_files(folder, prefix):
    try:
        names = [
            n for n in os.listdir(folder)
            if n.startswith(prefix) and n.endswith(FILE_SUFFIX)
        ]
    except OSError:
        return []
    paths = [os.path.join(folder, n) for n in names]
    try:
        paths.sort(key=os.path.getmtime, reverse=True)
    except OSError:
        return paths
    return paths


def _prune(folder, prefix):
    paths = _list_files(folder, prefix)
    if len(paths) <= MAX_FILES:
        return
    for old in paths[MAX_FILES:]:
        try:
            os.remove(old)
        except OSError:
            pass


def list_user_reports():
    return _list_files(user_reports_dir(), REPORT_PREFIX)


def list_critical_reports():
    return _list_files(critical_reports_dir(), CRITICAL_PREFIX)


def clear_user_reports():
    removed = 0
    for path in list_user_reports():
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def clear_critical_reports():
    removed = 0
    for path in list_critical_reports():
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def prune_all():
    """Trim both log directories to MAX_FILES unconditionally.

    _prune only runs when a file is written, so a directory that has
    never received a report was never constrained -- the "both
    directories retain only MAX_FILES" guarantee in the module docstring
    was false for empty dirs. Called once at addon registration so the
    cap holds even for directories that have only accumulated older
    files from a previous install (P2-27).
    """
    for dir_fn, prefix in (
        (user_reports_dir, REPORT_PREFIX),
        (critical_reports_dir, CRITICAL_PREFIX),
    ):
        try:
            _prune(dir_fn(), prefix)
        except Exception:
            pass


# ------------------------------------------------------------
# User preference
# ------------------------------------------------------------
# bpy.context.preferences.addons is keyed on the addon's top-level
# package name. That package is resolved once in preferences._state
# (PACKAGE) and shared across every addons.get() lookup, so there is
# a single source of truth instead of one rsplit algorithm per module
# (P1-7). The lookup itself -- "is the addon keyed, and does its
# XNekoPreferences instance exist" -- is preferences._state's
# get_prefs_or_none(), reused here rather than re-implemented.
def is_user_reporting_enabled():
    """Return the user's reporting preference.

    True  -- opt-in is on
    False -- opt-in is off
    None  -- preferences are not available yet (we are inside
             addon registration, before XNekoPreferences has been
             registered). Callers must queue rather than decide.
    """
    try:
        from ..preferences import _state as _st  # local: avoids a cycle
        prefs = _st.get_prefs_or_none()
        if prefs is None:
            return None
        return bool(getattr(prefs, "enable_error_report", False))
    except Exception:
        return None


# ------------------------------------------------------------
# Report writing
# ------------------------------------------------------------
def _plugin_version():
    try:
        from .. import bl_info
        return ".".join(str(v) for v in bl_info.get("version", (0, 0, 0)))
    except Exception:
        return "unknown"


def _write_report(folder, prefix, label, exc, extra, forced,
                  prune=True):
    """Write one report file. Returns the path, or None on failure.

    prune=False defers the directory scan: callers that write a batch
    (flush_pending) pass prune=False on each write and prune once after
    the loop, instead of paying a full-directory scan per file (P2-14).
    """
    import traceback

    now = datetime.datetime.now()
    stamp = now.strftime("%Y%m%d_%H%M%S")
    base = f"{prefix}{stamp}"
    path = os.path.join(folder, base + FILE_SUFFIX)
    n = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base}_{n}{FILE_SUFFIX}")
        n += 1

    tag = "CRITICAL" if forced else "TOOL"
    sep = "=" * 72
    sub = "-" * 9

    lines = []
    lines.append(sep)
    lines.append(f"[{tag}] {label}")
    lines.append(sep)
    lines.append("")

    src = extra or {}
    where = src.get("module") or src.get("file") or "-"

    lines.append(f"Where   : {where}")
    lines.append(f"When    : {now.isoformat(timespec='seconds')}")
    lines.append("")

    src_file = src.get("file")
    if src_file:
        lines.append("Source")
        lines.append(sub)
        lines.append(f"File   : {src_file}")
        src_line = src.get("line")
        if src_line:
            lines.append(f"Line   : {src_line}")
        src_field = src.get("field")
        if src_field:
            lines.append(f"Field  : {src_field}")
        lines.append("")

    if exc is not None:
        lines.append("Exception")
        lines.append(sub)
        lines.append(f"Type    : {type(exc).__name__}")
        lines.append(f"Message : {exc}")
        lines.append("")

        lines.append("Traceback")
        lines.append(sub)
        try:
            tb = "".join(traceback.format_exception(
                type(exc), exc, exc.__traceback__
            ))
            lines.append(tb.rstrip())
        except Exception:
            lines.append("(traceback unavailable)")
        lines.append("")

    elif extra:
        lines.append("Detail")
        lines.append(sub)
        for k in sorted(extra.keys()):
            if k in ("file", "module", "line", "field"):
                continue
            lines.append(f"{k:<8}: {extra[k]}")
        lines.append("")

    lines.append("Environment")
    lines.append(sub)
    lines.append(f"Plugin   : {_plugin_version()}")
    lines.append(
        f"Blender  : {'.'.join(str(v) for v in bpy.app.version)}"
    )
    lines.append(f"Python   : {sys.version.split()[0]}")
    lines.append(f"Platform : {sys.platform}")
    lines.append("")

    lines.append(f"Report   : {os.path.basename(path)}")
    lines.append(sep)

    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
    except Exception as write_err:
        print(f"[XNeko] failed to write report: {write_err}")
        return None

    if prune:
        _prune(folder, prefix)
    return path


def report_tool_error(label, exc=None, extra=None):
    """Report an error originating inside a single tool module.

    Behavior depends on when the call happens:

      * Before preferences are registered (during addon discovery):
        the report is queued. flush_pending() writes it later.
      * After preferences exist and the toggle is on: written now.
      * After preferences exist and the toggle is off: discarded.
    """
    state = is_user_reporting_enabled()
    if state is None:
        # Preferences not ready. Queue and let register() flush. The
        # deque's maxlen drops the oldest entry for us (P2-15).
        _pending_reports.append((label, exc, extra))
        return None
    if not state:
        return None
    return _write_report(
        user_reports_dir(), REPORT_PREFIX, label, exc, extra,
        forced=False,
    )


def flush_pending():
    """Write any tool reports queued during addon registration.

    Called from the addon's register() after XNekoPreferences has
    been registered, so the user toggle is finally readable.

      * state is True  -- write the whole batch, then prune once.
      * state is False -- the toggle is off: drop the queue.
      * state is None  -- preferences are STILL unavailable (a failed
        install_preferences with no toggle). That is not the same as
        the user turning reporting off, so the queue is kept rather
        than discarded, and the caller is told (P1-18).
    """
    if not _pending_reports:
        return
    state = is_user_reporting_enabled()
    if state is None:
        print(
            f"[XNeko] keeping {len(_pending_reports)} pending tool "
            f"report(s): preferences are not available yet"
        )
        return
    if not state:
        n = len(_pending_reports)
        if n:
            print(
                f"[XNeko] discarding {n} pending tool report(s): "
                f"Enable Error Reporting is off"
            )
        _pending_reports.clear()
        return
    for label, exc, extra in _pending_reports:
        try:
            _write_report(
                user_reports_dir(), REPORT_PREFIX,
                label, exc, extra, forced=False, prune=False,
            )
        except Exception:
            pass
    # Batch written; prune once so N files cost one scan, not N (P2-14).
    _prune(user_reports_dir(), REPORT_PREFIX)
    _pending_reports.clear()


def report_critical_error(label, exc=None, extra=None):
    """Report an error inside the addon's own infrastructure.

    Always writes a report, regardless of user preference. Deduped
    per session on (label, exception_type).
    """
    key = (label, type(exc).__name__ if exc is not None else None)
    if key in _critical_dedup:
        return None

    path = _write_report(
        critical_reports_dir(), CRITICAL_PREFIX, label, exc, extra,
        forced=True,
    )
    # Dedup is only meaningful once a report actually landed: adding the
    # key before the write meant a failed write suppressed every later
    # attempt with the same (label, exception) for the whole session
    # (P1-17). Add only after the write succeeded.
    if path:
        _critical_dedup.add(key)
        print(f"[XNeko] critical error report: {path}")
    return path


def reset_dedup():
    """Allow the next discovery pass to re-log critical errors."""
    _critical_dedup.clear()