"""XNeko Tools — preferences facade (re-exports the public contract)."""
__xneko_framework__ = True

# State layer: only from-import the immutable constant. Mutable state
# (XNekoPreferences etc.) goes through the module __getattr__ below, or
# a from-import would freeze the import-time None snapshot.
from ._state import PACKAGE                                        # noqa: F401
from . import _state as _state

# Session
from ._session import (                                            # noqa: F401
    _push_suppress_session,
    _pop_suppress_session,
    _write_session,
    cancel_session_timer,
    _flush_session_timer,
    _flush_session_now,
    apply_session_diff,
)

# Props / namespace / toggles / handlers
from ._props import (                                              # noqa: F401
    XNekoToolToggle,
    _ToolPrefNamespace,
    get_tool_prefs,
    _on_toggle,
    _on_use_project_prefs_toggle,
    init_tool_toggles,
    load_enabled_tools,
    clear_tool_toggles,
    _on_load_post,
    _on_save_pre,
)

# Operators / presets
from ._operators import (                                          # noqa: F401
    NONE_PRESET_ID,
    XNEKO_ApplyPresetEntry,
    iter_preference_operators,
    _PREFERENCE_OPERATOR_CLASSES,
)

# Draw
from ._draw import _draw_preferences                               # noqa: F401

# Panel category
# The refresh implementation moved to core/panels.py in T11; the
# preference facade keeps forwarding the two names so existing callers
# (__init__.py lifecycle, hot reload) do not change. There is no
# _panel module anymore -- a single implementation, owned by the panel
# module.
from ..core.panels import (                                  # noqa: F401
    refresh_panel_category,
    _reset_panel_category_cache,
)

# Lifecycle
from ._lifecycle import (                                          # noqa: F401
    build_preferences_class,
    install_preferences,
    uninstall_preferences,
    register_tool_preference_classes,
    unregister_tool_preference_classes,
    hot_reload_tools,
)


def __getattr__(name):
    """Forward mutable state (e.g. XNekoPreferences) by live value.

    These are reassigned during install/uninstall; a from-import would
    freeze the import-time None snapshot on the facade. Module-level
    __getattr__ always reads the current value from _state.
    """
    if name.startswith("__"):
        raise AttributeError(name)
    try:
        return getattr(_state, name)
    except AttributeError:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        ) from None


def __dir__():
    """Expose every forwardable name so dir() is honest.

    P0-15: the facade only had __getattr__ with no __dir__, so
    dir(preferences) omitted XNekoPreferences / _build_generation and
    every other symbol that is only reachable through forwarding. The
    union of this module's own globals and _state's names is exactly
    the set getattr(this_module, name) can satisfy.
    """
    return sorted(set(globals()) | set(dir(_state)))