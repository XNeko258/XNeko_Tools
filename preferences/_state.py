# preferences/_state.py
# Home of all shared mutable module-level state + the _invalidate_* helpers.
# Consumers use `from . import _state as _st` and read/write `_st.NAME`.
#
# This module imports nothing: it sits at the bottom of the dependency
# graph (_state <- _session/_panel <- _props <- _operators <- _draw
# <- _lifecycle <- __init__). The _invalidate_* helpers live here rather
# than in _draw so that _props can drop the draw caches without importing
# _draw, which would close a cycle (_props -> _draw -> _props).
__xneko_framework__ = True

# Add-on package name and the default N-panel category. Sole owner is
# core/state.py (T09); these names are re-bound here so existing
# consumers keep their `_st.PACKAGE` / `_st.DEFAULT_CATEGORY` imports
# without a second copy of the values drifting.
from ..core.state import PACKAGE, DEFAULT_CATEGORY  # noqa: E402,F401


def get_prefs_or_none():
    """Return the addon preferences instance, or None if unavailable.

    Single point of truth for "is the XNekoPreferences instance usable".
    Three previously-divergent spellings across the codebase (P1-9) now
    all route through this one lookup:

      * addons.get(PACKAGE) may return None before/after registration
      * the returned Addon.preferences may be None when the dynamic
        XNekoPreferences class was never installed (failed pipeline)

    Uses a function-local import to keep this module import-free at
    module scope (it sits at the bottom of the dependency graph).
    """
    import bpy

    try:
        addon = bpy.context.preferences.addons.get(PACKAGE)
    except Exception:
        return None
    if addon is None:
        return None
    prefs = addon.preferences
    if prefs is None:
        return None
    return prefs


# Author -> [(label, url, icon), ...] cache.
_links_by_author_cache = None


# ==================================================
# Preset list cache
# ==================================================
_preset_cache = None


def _invalidate_preset_cache():
    global _preset_cache
    _preset_cache = None


# Cached group layout for _draw_preferences: an opaque _draw._GroupsLayout
# (groups map + per-gid display text / prefix / measured tab width + the
# widest tab width). Rebuilt only when the toggle set changes, so panel
# redraws in a session with 500 tools do not rebuild it (or re-measure tab
# widths) every frame. P2-7 folds the width/prefix pass into this one build.
_groups_cache = None

# Cheap cache key for _groups_cache: (len(tool_toggles), revision). The
# revision is bumped on every toggle-set mutation (P2-8), so the key check
# never has to rebuild a full tool_id tuple per draw -- the O(n) tuple is
# dropped in favour of an O(1) length + counter.
_groups_cache_key = None
_groups_cache_rev = 0


def _invalidate_groups_cache():
    global _groups_cache, _groups_cache_key, _groups_cache_rev
    _groups_cache = None
    _groups_cache_key = None
    _groups_cache_rev += 1
    _invalidate_display_text_cache()


_display_text_cache = {}


def _invalidate_display_text_cache():
    global _ui_scale_cache
    _display_text_cache.clear()
    _tab_px_cache.clear()
    # Tab width depends on the UI scale; drop the stale cached scale here
    # so it is re-read on the next draw (see _get_ui_scale).
    _ui_scale_cache = None


# ==================================================
# Module-level state for the Apply Preset dialog
# ==================================================
#
# Holds the currently open Apply Preset operator instance so the
# "Select All / None" helper operator can reach its entry rows. This
# is safe only while at most one Apply dialog is in flight; the dialog
# is opened through invoke_props_dialog(), which blocks until the user
# closes it, so no second Apply dialog can start before the first is
# finished. Keep that invariant if the dialog is ever made non-modal:
# two live dialogs would fight over this single reference.
_ACTIVE_APPLY_OP = None


# ==================================================
# Session persistence
# --------------------------------------------------
# Tool enable flags and per-tool preference values are written to a
# session file whenever they change, and restored on plugin register.
# This makes the state survive Blender restarts without relying on
# the user explicitly saving preferences.
# ==================================================
_suppress_session_write = 0

# Monotonic revision counter for "there are unsaved session changes".
# Replaces the old boolean _session_dirty. Every _write_session() bumps
# it; a flush only clears it back to 0 when nothing changed while the
# write was in flight (the timer/flush paths compare the revision they
# started with). Keeps a single source of truth alongside the timer's
# registered state instead of two independent booleans (P2-25).
_session_dirty_rev = 0


# ==================================================
# Helpers
# ==================================================
# full_id -> short RNA attribute name (_make_pref_attr), registered
# per-tool PropertyGroup classes, and the generation counter that keeps
# their class names unique across rebuilds.
_pref_prefix_map = {}
_registered_pg_classes = []
_build_generation = 0

# Ledger of tool-owned preference_classes that actually registered
# (P1-2). register_tool_preference_classes() appends only on success;
# unregister_tool_preference_classes() iterates this list, never the
# declared classes on the tool records, so teardown cannot unregister a
# class that this session did not register.
_registered_tool_pref_classes = []


# ==================================================
# UI scale helpers
# ==================================================
# (layout constants _TAB_CHAR_PX / _TAB_BASE_PX / _USABLE_WIDTH_MIN /
# _USABLE_WIDTH_GUTTER / _USABLE_WIDTH_FALLBACK live in _draw.py.)
_ui_scale_cache = None
_usable_width_key = None
_usable_width_value = 0
_tab_px_cache = {}


# ==================================================
# Toggle / handler callbacks
# ==================================================
# Suppresses _on_use_project_prefs_toggle while hot_reload_tools
# restores the UI snapshot. Without this, restoring a saved
# use_project_prefs=True would immediately re-import the .blend's
# stored prefs, only for tool_snapshot to overwrite them one step
# later. The checkbox state is restored; the actual apply is left
# to the next .blend load or an explicit user toggle.
_suppress_project_prefs_apply = 0

# Suppresses the panel_category update callback while hot_reload_tools
# restores the UI snapshot (P2-10). Restoring panel_category otherwise
# fires a force refresh before the tool panels exist, so the reload would
# rebuild panels twice -- once prematurely, once after the tools load.
# The single force pass at the end of the reload reads the restored value
# and is the only refresh that happens.
_suppress_panel_category_refresh = 0


def reset_suppression():
    """Reset every suppression counter to zero (P1-22).

    _suppress_session_write has no push/pop pair that guarantees a reset
    (a leaked push leaves session writes permanently silenced with no UI
    sign). Hot reload is the one path that can repair that without a
    restart, so it clears every counter before starting. Teardown uses
    the same call so the counters cannot leak across an
    unregister/re-enable cycle either.
    """
    global _suppress_session_write, _suppress_project_prefs_apply, \
        _suppress_panel_category_refresh
    _suppress_session_write = 0
    _suppress_project_prefs_apply = 0
    _suppress_panel_category_refresh = 0


# ==================================================
# Dynamic preferences class builder
# ==================================================
XNekoPreferences = None


_cached_prefs_obj = None


# ==================================================
# Callbacks
# ==================================================
_toggle_in_progress = False


# ==================================================
# Panel category refresh (with rollback)
# ==================================================
# The refresh implementation and its _last_category cache moved to
# core/panels.py in T11; the preferences facade re-exports
# refresh_panel_category / _reset_panel_category_cache from there.