"""XNeko Tools core package.

The package is a plain re-export facade with no attribute forwarding.
Each submodule owns one responsibility:

    state        registry, plugin state, constants (bottom of the graph)
    compat       version / capability compatibility judgement (pure)
    discovery    tool discovery, source-location helpers, version norms
    diagnostics  reporting channels, registration issues, icons, logging
    panels       group panels, tool-panel mounting, category refresh
    loader       tool load / unload / teardown / handler sweep

The package itself is a framework module: hot reload evicts every
non-framework module under the addon package (preferences/_props.py
``_drop_tool_submodules``), and without the marker the package would be
unloaded as if it were a tool. Every submodule carries the same marker.

The explicit re-exports below are the public contract: every name the
rest of the add-on reaches as ``core.<name>`` is spelled out here, so
``core`` has no fallback magic and dir()/completion is exactly the
surface that exists.
"""

from . import state
from . import compat
from . import discovery
from . import diagnostics
from . import panels
from . import loader

__xneko_framework__ = True


# ---- state: registry, plugin state, constants ----
from .state import (                                           # noqa: E402
    PACKAGE,
    DEFAULT_CATEGORY,
    DISCOVERED,
    INCOMPATIBLE,
    LOADED,
    FAILED,
    UNLOADED,
    TOOL_STATUSES,
    ToolRecord,
    FrameworkState,
    state,
    _state,
    _TOOL_REGISTRY,
    _GROUP_PANELS,
    _GROUP_PANEL_CLASSES,
    get_short_id,
    get_tool_by_id,
    _invalidate_tool_id_index,
)

# ---- compat: version / capability judgement (pure) ----
from .compat import (                                          # noqa: E402
    MIN_BLENDER,
    OFFICIAL_MINORS,
    OFFICIAL_VERSIONS,
    TESTED_MAX,
    KNOWN_BAD_UPPER,
    STATUS_COMPATIBLE,
    STATUS_INCOMPATIBLE,
    STATUS_UNTESTED,
    SUPPORT_OFFICIAL,
    SUPPORT_MINOR,
    SUPPORT_FUTURE,
    SUPPORT_UNSUPPORTED,
    CAPABILITY_KEYS,
    Environment,
    CompatibilityResult,
    CONTRACT_VERSION,
    check_compatibility,
    compat_status_of,
    probe_capability,
    probe_env,
    support_level,
)

# ---- discovery: tool discovery, source-location, version norms ----
from .discovery import (                                       # noqa: E402
    TOOL_ID_PATTERN,
    normalize_version,
    is_valid_tool_id,
    get_tool_id,
    _find_module_assignment,
    find_assignment_line,
    find_class_line,
    static_preference_props,
    clear_source_caches,
    discover_tools,
)

# ---- diagnostics: reporting, registration issues, icons, logging ----
from .diagnostics import (                                     # noqa: E402
    LOG_DIR_NAME,
    MAX_ICON_DIMENSION,
    IMAGE_EXTENSIONS,
    _dir_writable_cache,
    _is_dir_writable,
    get_log_dir,
    _report_issue,
    _report_diagnostic,
    severity_of,
    _set_issue_severity,
    SEVERITY_ERROR,
    SEVERITY_ADVISORY,
    get_plugin_version,
    collect_registration_issues,
    is_image_path,
    is_builtin_icon,
    load_group_icon_preview,
    _get_group_icon,
    resolve_group_icon,
    build_group_registry,
    draw_registration_issues,
    draw_advisory_issues,
    draw_npanel_registration_warning,
    _initialize_tools,
    refresh_source_caches,
    reset_framework_state,
)

# ---- panels: group panels, mounting, category refresh ----
from .panels import (                                          # noqa: E402
    _FRAMEWORK_CATEGORY_MARK,
    _make_group_panel,
    _live_panel_category,
    register_group_panels,
    unregister_group_panels,
    reset_panel_caches,
    _set_framework_category,
    _has_author_category,
    _defines_own_attr,
    _check_child_attrs,
    attach_panels_to_groups,
    _panel_is_registered,
    refresh_panel_category,
)

# ---- loader: load / unload / teardown / handler sweep ----
from .loader import (                                          # noqa: E402
    load_tool,
    unload_tool,
    set_tool_enabled,
    load_default_tools,
    unload_all_tools,
    _build_handler_index,
    _sweep_tool_handlers,
    _teardown_tool_registration,
    _release_tool_state,
    push_toggle_suppress,
    pop_toggle_suppress,
    is_toggle_suppressed,
    begin_idname_batch,
    end_idname_batch,
)
