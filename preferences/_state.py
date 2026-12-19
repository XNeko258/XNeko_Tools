# preferences/_state.py
# Preferences-side view of core.state.FrameworkState.
#
# Consumers write `from . import _state as _st` and read or assign
# `_st.NAME`. No value is stored here: every name below is a descriptor
# forwarding to the one FrameworkState instance.
#
# Imports only core.state, keeping it at the bottom of the preferences
# dependency graph. The _invalidate_* helpers live here so _props can drop
# the draw caches without importing _draw, which would close a cycle.
__xneko_framework__ = True

# Re-bound from core.state so consumers can use _st.PACKAGE and
# _st.DEFAULT_CATEGORY without keeping a second copy.
from ..core.state import PACKAGE, DEFAULT_CATEGORY  # noqa: E402,F401
from ..core.state import state as _framework_state  # noqa: E402


def get_prefs_or_none():
    """Return the add-on preferences instance, or None.

    None covers both cases: the add-on is not in preferences.addons (not
    registered yet, or already gone), and the entry exists but its
    preferences is None (the dynamic class was never installed).

    bpy is imported locally so this module imports nothing at load time.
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


def _invalidate_preset_cache():
    _framework_state.preset_cache = None


def _invalidate_groups_cache():
    st = _framework_state
    st.groups_cache = None
    st.groups_cache_key = None
    st.groups_cache_rev += 1
    _invalidate_display_text_cache()


def _invalidate_display_text_cache():
    st = _framework_state
    st.display_text_cache.clear()
    st.tab_px_cache.clear()
    # Tab width depends on the UI scale; drop the stale cached scale here
    # so it is re-read on the next draw (see _get_ui_scale).
    st.ui_scale_cache = None


def reset_suppression():
    """Clear the suppression counter and the toggle-init flag.

    Hot reload calls it first to repair a leaked counter, and teardown
    calls it so nothing survives an unregister/re-enable cycle.
    """
    st = _framework_state
    st.suppress_panel_category_refresh = 0
    st.prefs_initialized = False


# ============================================================
# Forwarding module class
# ============================================================
# A plain module keeps attributes in its own dict, so `_st.X = v` would
# never reach the framework state. Replacing the module class with one
# whose properties forward reads and writes keeps the `_st.NAME` spelling
# while the state object stays the only storage. Names not listed here
# fall through to the module dict.
import sys as _sys  # noqa: E402
import types as _types  # noqa: E402


class _StateModule(_types.ModuleType):
    _links_by_author_cache = property(
        lambda self: _framework_state.links_by_author_cache,
        lambda self, v: setattr(_framework_state, "links_by_author_cache", v),
    )
    _preset_cache = property(
        lambda self: _framework_state.preset_cache,
        lambda self, v: setattr(_framework_state, "preset_cache", v),
    )
    _groups_cache = property(
        lambda self: _framework_state.groups_cache,
        lambda self, v: setattr(_framework_state, "groups_cache", v),
    )
    _groups_cache_key = property(
        lambda self: _framework_state.groups_cache_key,
        lambda self, v: setattr(_framework_state, "groups_cache_key", v),
    )
    _groups_cache_rev = property(
        lambda self: _framework_state.groups_cache_rev,
        lambda self, v: setattr(_framework_state, "groups_cache_rev", v),
    )
    _display_text_cache = property(
        lambda self: _framework_state.display_text_cache,
    )
    _ACTIVE_APPLY_OP = property(
        lambda self: _framework_state.active_apply_op,
        lambda self, v: setattr(_framework_state, "active_apply_op", v),
    )
    _pref_prefix_map = property(
        lambda self: _framework_state.pref_prefix_map,
    )
    _registered_pg_classes = property(
        lambda self: _framework_state.registered_pg_classes,
        lambda self, v: setattr(_framework_state, "registered_pg_classes", v),
    )
    _ui_scale_cache = property(
        lambda self: _framework_state.ui_scale_cache,
        lambda self, v: setattr(_framework_state, "ui_scale_cache", v),
    )
    _usable_width_key = property(
        lambda self: _framework_state.usable_width_key,
        lambda self, v: setattr(_framework_state, "usable_width_key", v),
    )
    _usable_width_value = property(
        lambda self: _framework_state.usable_width_value,
        lambda self, v: setattr(_framework_state, "usable_width_value", v),
    )
    _tab_px_cache = property(
        lambda self: _framework_state.tab_px_cache,
    )
    _suppress_panel_category_refresh = property(
        lambda self: _framework_state.suppress_panel_category_refresh,
        lambda self, v: setattr(
            _framework_state, "suppress_panel_category_refresh", v,
        ),
    )
    XNekoPreferences = property(
        lambda self: _framework_state.preferences_cls,
        lambda self, v: setattr(_framework_state, "preferences_cls", v),
    )
    _cached_prefs_obj = property(
        lambda self: _framework_state.cached_prefs_obj,
        lambda self, v: setattr(_framework_state, "cached_prefs_obj", v),
    )
    _prefs_initialized = property(
        lambda self: _framework_state.prefs_initialized,
        lambda self, v: setattr(_framework_state, "prefs_initialized", v),
    )
    _toggle_in_progress = property(
        lambda self: _framework_state.toggle_in_progress,
        lambda self, v: setattr(_framework_state, "toggle_in_progress", v),
    )


_sys.modules[__name__].__class__ = _StateModule
