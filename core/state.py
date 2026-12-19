# core/state.py
# Registry, records and every mutable global the add-on shares.
#
# All of it lives on one FrameworkState instance; the module-level names
# below are views onto that object, so importers and reset() see the same
# values. Nothing here imports from core, which keeps this module at the
# bottom of the dependency graph.
import bpy

from ..common import previews as _previews

__xneko_framework__ = True


# ============================================================
# Package constants
# ============================================================
# Add-on package name as preferences.addons keys it: "XNeko_Tools", or
# "bl_ext.user_default.XNeko_Tools" when installed as an extension.
# rsplit keeps the repository part out of the key.
PACKAGE = __package__.rsplit(".", 1)[0]

DEFAULT_CATEGORY = "XNeko Tools"


# ============================================================
# Tool state machine
# ============================================================
# The one status a tool record carries at a time.
DISCOVERED = "discovered"        # seen by discovery, not yet compatible-checked
INCOMPATIBLE = "incompatible"    # discovered but fails the version/compat check
LOADED = "loaded"                # registered and running
FAILED = "failed"                # load was attempted and rolled back
UNLOADED = "unloaded"            # loaded before, now unloaded and idle

TOOL_STATUSES = (
    DISCOVERED,
    INCOMPATIBLE,
    LOADED,
    FAILED,
    UNLOADED,
)


# ============================================================
# Tool record
# ============================================================
# Declared tool metadata plus the fields the load pipeline writes back.
# __slots__ keeps records small and turns a misspelled attribute write
# into a TypeError.
class ToolRecord:
    __slots__ = (
        "module_name",
        "tool_id",
        "module",
        "group_id",
        "group_path",
        "display_name",
        "enabled_by_default",
        "classes",
        "preference_props",
        "draw_preferences",
        "scene_props",
        "on_load",
        "on_unload",
        "version_min",
        "version_max",
        "compatible",
        "incompatible_reason",
        # Compatibility verdict from compat.check_compatibility().
        # "compatible" also covers an untested tool: it loads, only the UI
        # warns. The defaults repeat compat's constants as literals so this
        # module needs no compat import.
        "compat_status",
        "support_level",
        "loaded",
        "status",
        # Declared compatibility contract, checked at discovery time.
        "contract_version",
        "required_capabilities",
        # Written by the load pipeline, not declared by the tool.
        "_pref_pg_cls",
        "_pref_pg_attr",
        "_loaded_scene_props",
        "unregister_failures",
        # Per-tool resource ledger (core/loader.ToolContext).
        "ctx",
    )

    def __init__(self, **fields):
        self.module_name = None
        self.tool_id = None
        self.module = None
        self.group_id = ""
        self.group_path = ""
        self.display_name = ""
        self.enabled_by_default = True
        self.classes = ()
        self.preference_props = {}
        self.draw_preferences = None
        self.scene_props = {}
        self.on_load = None
        self.on_unload = None
        self.version_min = None
        self.version_max = None
        self.compatible = True
        self.incompatible_reason = ""
        self.compat_status = "compatible"
        self.support_level = "official"
        self.loaded = False
        self.status = DISCOVERED
        self.contract_version = None
        self.required_capabilities = ()
        self._pref_pg_cls = None
        self._pref_pg_attr = None
        self._loaded_scene_props = None
        self.unregister_failures = []
        self.ctx = None
        for key, value in fields.items():
            if key not in self.__slots__:
                raise TypeError(
                    f"ToolRecord has no field {key!r}"
                )
            setattr(self, key, value)

    # ---- dict-style access, so call sites may use either form ----
    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def __setitem__(self, key, value):
        setattr(self, key, value)

    def __contains__(self, key):
        return key in self.__slots__

    def get(self, key, default=None):
        return getattr(self, key, default)

    def keys(self):
        return self.__slots__

    def items(self):
        return [(key, getattr(self, key)) for key in self.__slots__]

    def values(self):
        return [getattr(self, key) for key in self.__slots__]


# ============================================================
# Framework state (single mutable object)
# ============================================================
# Holds every mutable global that must survive enable / hot reload /
# disable; reset() clears it in one call. preferences._state writes the
# preferences-owned fields, core modules only read them. The panel
# category lives here so core/panels.py never imports preferences.
class FrameworkState:
    def __init__(self):
        # ---- tool registry and group-panel tables (core-owned) ----
        self.tool_registry = {}
        self.tool_id_index = None
        self.group_panels = {}
        self.group_panel_classes = []

        # ---- plugin state (groups / issues / previews) ----
        self.registered_groups = {}
        self.registration_issues = []
        self.icon_previews = None

        # ---- preferences-side caches and counters ----
        self.links_by_author_cache = None
        self.preset_cache = None
        self.groups_cache = None
        self.groups_cache_key = None
        self.groups_cache_rev = 0
        self.display_text_cache = {}
        self.active_apply_op = None
        self.pref_prefix_map = {}
        self.registered_pg_classes = []
        self.ui_scale_cache = None
        self.usable_width_key = None
        self.usable_width_value = 0
        self.tab_px_cache = {}
        self.suppress_panel_category_refresh = 0

        # ---- dynamic preferences class / instance ----
        self.preferences_cls = None
        self.cached_prefs_obj = None
        self.prefs_initialized = False
        self.toggle_in_progress = False

        # ---- core/loader.py toggle suppression counter ----
        self.suppress_toggle_load = 0

        # ---- core/panels.py report dedup set ----
        self.reported_child_attr_issues = set()

        # ---- core/loader.py idname ownership cache ----
        # {rna_root_name: {bl_idname: class}} for classes other add-ons
        # registered. Valid for one load batch only.
        self.idname_owners = None
        self.idname_batch_depth = 0

        # ---- core/loader.py scene-prop ownership registry ----
        # {scene_prop_name: full_id}: blocks a second tool from silently
        # taking a name, and scopes unload to the owning tool.
        self.scene_props_owners = {}

        # ---- configured N-panel category (written by preferences) ----
        self.panel_category = ""

    def get_previews(self):
        if self.icon_previews is None:
            self.icon_previews = _previews.new_previews()
        return self.icon_previews

    def release_previews(self):
        if self.icon_previews is not None:
            _previews.remove_previews(self.icon_previews)
            self.icon_previews = None

    def invalidate_tool_id_index(self):
        """Drop the cached tool_id -> tool index; rebuilt on next use."""
        self.tool_id_index = None

    def reset(self):
        """Clear every field and release previews. Idempotent."""
        self.release_previews()
        self.registered_groups.clear()
        self.registration_issues.clear()
        self.tool_registry.clear()
        self.group_panels.clear()
        self.group_panel_classes.clear()
        self.tool_id_index = None
        self.links_by_author_cache = None
        self.preset_cache = None
        self.groups_cache = None
        self.groups_cache_key = None
        self.groups_cache_rev = 0
        self.display_text_cache.clear()
        self.active_apply_op = None
        self.pref_prefix_map.clear()
        self.registered_pg_classes.clear()
        self.ui_scale_cache = None
        self.usable_width_key = None
        self.usable_width_value = 0
        self.tab_px_cache.clear()
        self.suppress_panel_category_refresh = 0
        self.preferences_cls = None
        self.cached_prefs_obj = None
        self.prefs_initialized = False
        self.toggle_in_progress = False
        self.suppress_toggle_load = 0
        self.reported_child_attr_issues.clear()
        self.idname_owners = None
        self.idname_batch_depth = 0
        self.scene_props_owners.clear()
        self.panel_category = ""


state = FrameworkState()


# ============================================================
# Module-level accessors (forward to `state`)
# ============================================================
# Read-write views on the objects state owns. reset() clears them in
# place instead of rebinding, so an importer of _TOOL_REGISTRY sees the
# cleared registry.
def _reset_registration():
    state.registered_groups.clear()
    # load_failed / collision survive a rediscovery so the panel keeps
    # naming the failing tool; a later successful load clears its own.
    kept = [
        i for i in state.registration_issues
        if i.get("type") in ("load_failed", "collision")
    ]
    state.registration_issues.clear()
    state.registration_issues.extend(kept)


def _clear_plugin_state():
    state.release_previews()
    state.registered_groups.clear()
    state.registration_issues.clear()

_state = type("_PluginStateView", (), {
    "registered_groups": property(lambda self: state.registered_groups),
    "registration_issues": property(lambda self: state.registration_issues),
    "icon_previews": property(
        lambda self: state.icon_previews,
        lambda self, value: setattr(state, "icon_previews", value),
    ),
    "get_previews": lambda self: state.get_previews(),
    "reset_registration": lambda self: _reset_registration(),
    "clear": lambda self: _clear_plugin_state(),
})()


_TOOL_REGISTRY = state.tool_registry
_GROUP_PANELS = state.group_panels
_GROUP_PANEL_CLASSES = state.group_panel_classes


# ============================================================
# Short-id helpers
# ============================================================
def get_short_id(full_id):
    """Return the declared tool_id for a full module id, or None.

    None means "not a registered tool". The id is never guessed from the
    module path, which would invent a key for a tool that does not exist.
    """
    tool = state.tool_registry.get(full_id)
    if tool is None:
        return None
    return tool.get("tool_id") or None


def _invalidate_tool_id_index():
    state.invalidate_tool_id_index()


def get_tool_by_id(tool_id):
    """Return the tool record for a short tool_id, or None.

    O(1) via a lazily built reverse index; code that changes the registry
    calls _invalidate_tool_id_index().
    """
    if state.tool_id_index is None:
        state.tool_id_index = {
            tool.get("tool_id"): tool
            for tool in state.tool_registry.values()
            if tool.get("tool_id")
        }
    return state.tool_id_index.get(tool_id)
