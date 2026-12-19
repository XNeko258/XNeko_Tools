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
import re
import sys
import datetime
from collections import deque

import bpy

from .atomic_io import probe_dir_writable

__xneko_framework__ = True


# ------------------------------------------------------------
# Layout
# ------------------------------------------------------------
REPORTS_SUBDIR = "reports"
CRITICAL_SUBDIR = "critical"
MAX_FILES = 30

REPORT_PREFIX = "report_"
CRITICAL_PREFIX = "critical_"
FILE_SUFFIX = ".log"


# Deduplicates critical reports within a Blender session. Cleared
# by reset_dedup() (called from preferences.hot_reload_tools) so that
# the next discovery pass can log again if the same failure recurs.
# The key is (label, exception type, extra fingerprint) so two reports
# sharing a label and exception type but naming different tools (the
# extra summary) are both written instead of the second being
# swallowed.
_critical_dedup = set()


def _extra_fingerprint(extra):
    """A stable string for the dedup key from the extra summary.

    Only the identity-bearing fields are folded in: tool_id and the
    free-form effect text. The same label raised by two different
    tools must produce two reports; the same tool failing twice with
    an identical message stays one report per session.
    """
    if not extra:
        return ""
    parts = []
    for key in ("tool_id", "tools", "group", "cls", "name"):
        value = extra.get(key)
        if value:
            parts.append(f"{key}={value}")
    if extra.get("effect"):
        parts.append(f"effect={extra['effect']}")
    return "|".join(parts)


# Tool reports raised during addon registration cannot be written
# immediately: the XNekoPreferences class is not registered yet, so
# addon.preferences is unavailable and the user toggle cannot be
# read. Those reports are queued here and flushed by flush_pending()
# once preferences become available.
#
# Bounded so a pathological discovery pass (hundreds of broken
# tool modules) cannot grow the queue without limit. Oldest entries
# are dropped first. A deque with maxlen drops from the head in O(1)
# and caps the size in the same statement.
_MAX_PENDING = 50
_pending_reports = deque(maxlen=_MAX_PENDING)


# ------------------------------------------------------------
# Directory helpers
# ------------------------------------------------------------
def _log_root():
    """Shared log root, defined in core.get_log_dir().

    Runs on the crash path (addon register/unregister teardown), where
    raising here would mask the original error. Never raises: on any
    failure it degrades to a console print and returns "" so callers
    know the report can only go to the console ("" never joins a path).
    """
    try:
        from .. import core
        return core.get_log_dir()
    except Exception as exc:
        print(
            f"[XNeko] error_reports: cannot resolve log root "
            f"({type(exc).__name__}: {exc}); report stays console-only"
        )
        return ""


def _ensure_dir(subdir):
    root = _log_root()
    if not root:
        # No usable log root (Blender user dir unavailable). The caller
        # must degrade to console-only: an empty string would make
        # os.path.join(root, subdir) land in the process working
        # directory, so return "" explicitly.
        return ""
    path = os.path.join(root, subdir)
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
    """Trim both log directories to MAX_FILES.

    _prune only runs when a file is written, so a directory that has
    never received a report is otherwise never constrained. Called once
    at addon registration so the cap also holds for directories that
    only contain files left by an earlier install.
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
# a single source of truth instead of one rsplit algorithm per module.
# The lookup itself -- "is the addon keyed, and does its XNekoPreferences
# instance exist" -- is preferences._state's get_prefs_or_none(), reused
# here rather than re-implemented.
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

    An empty folder means no usable log root exists: the event is
    console-only, nothing is written, and None is returned. prune=False
    defers the directory scan: callers that write a batch
    (flush_pending) pass prune=False on each write and prune once after
    the loop, instead of paying a full-directory scan per file.
    """
    import traceback

    if not folder:
        return None
    # The probe result is cached per directory, so this create/remove
    # pair runs once per folder per session.
    if not probe_dir_writable(folder):
        print(
            f"[XNeko] report directory not writable, report skipped: "
            f"{folder}"
        )
        return None

    now = datetime.datetime.now()
    stamp = now.strftime("%Y%m%d_%H%M%S")
    tool_id = (extra or {}).get("tool_id") or "unknown"
    # Sanitize the id for the file name: a tool_id is [a-z0-9_] by
    # contract, but a report may come from a hosted add-on whose id is
    # derived from a module path.
    safe_id = re.sub(r"[^A-Za-z0-9_]", "_", tool_id)
    base = f"{prefix}{safe_id}_{stamp}"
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
    lines.append(
        f"[{tag}] {label} tool={tool_id} "
        f"blender={'.'.join(str(v) for v in bpy.app.version)} "
        f"ver={_plugin_version()}"
    )
    lines.append(sep)
    lines.append("")

    src = extra or {}
    where = src.get("module") or src.get("file") or "-"

    lines.append(f"Where   : {_sanitize(where)}")
    lines.append(f"When    : {now.isoformat(timespec='seconds')}")
    lines.append("")

    src_file = src.get("file")
    if src_file:
        lines.append("Source")
        lines.append(sub)
        lines.append(f"File   : {_sanitize(src_file)}")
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
        lines.append(f"Message : {_sanitize(str(exc))}")
        lines.append("")

        lines.append("Traceback")
        lines.append(sub)
        try:
            tb = "".join(traceback.format_exception(
                type(exc), exc, exc.__traceback__
            ))
            lines.append(_sanitize(tb.rstrip()))
        except Exception:
            lines.append("(traceback unavailable)")
        lines.append("")

    elif extra:
        lines.append("Detail")
        lines.append(sub)
        for k in sorted(extra.keys()):
            if k in ("file", "module", "line", "field"):
                continue
            lines.append(f"{k:<8}: {_sanitize(str(extra[k]))}")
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


def _sanitize(value):
    """Strip path-bearing fields that would leak the local filesystem.

    Both replacements are global, so a value is scrubbed no matter how
    many times it repeats. Unresolvable roots (home dir, add-on dir)
    are replaced before any path separator, so even a relative path
    cannot name a user.
    """
    if not value:
        return value
    try:
        home = os.path.expanduser("~")
        if home:
            value = value.replace(home, "<user>")
    except Exception:
        pass
    try:
        addon_dir = os.path.dirname(os.path.abspath(__file__))
        # Replace the add-on root (the parent of this common/ module),
        # not just the module's own directory.
        addon_root = os.path.dirname(addon_dir)
        value = value.replace(addon_root, "<addon>")
    except Exception:
        pass
    return value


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
        # deque's maxlen drops the oldest entry for us.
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
        than discarded, and the caller is told.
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
        # The toggle is off: the queued reports were never requested,
        # so dropping them needs no console note.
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
    # Batch written; prune once so N files cost one scan, not N.
    _prune(user_reports_dir(), REPORT_PREFIX)
    _pending_reports.clear()


def report_critical_error(label, exc=None, extra=None):
    """Report an error inside the addon's own infrastructure.

    Always writes a report, regardless of user preference. Deduped
    per session on (label, exception type, extra fingerprint).
    """
    key = (
        label,
        type(exc).__name__ if exc is not None else None,
        _extra_fingerprint(extra),
    )
    if key in _critical_dedup:
        return None

    path = _write_report(
        critical_reports_dir(), CRITICAL_PREFIX, label, exc, extra,
        forced=True,
    )
    # Dedup is only meaningful once a report actually landed: adding the
    # key before the write meant a failed write suppressed every later
    # attempt with the same (label, exception) for the whole session.
    # Add only after the write succeeded.
    if path:
        _critical_dedup.add(key)
    return path


def reset_dedup():
    """Allow the next discovery pass to re-log critical errors."""
    _critical_dedup.clear()