# core/state.py
# Sole owner of the plugin's registry and runtime state (T09).
#
# Everything mutable that the rest of the add-on shares lives here:
# the tool registry, the group-panel tables, the plugin state object,
# and the constants other modules must agree on. Other modules import
# FROM this module; nothing here imports framework modules, so it sits
# at the bottom of the dependency graph.
#
# Group-panel visibility is NOT stored here: it is derived from the
# registry (a group with a loaded tool is visible), so the side counter
# that used to live here was removed in T11.
#
# The tool records are ToolRecord objects that deliberately keep a
# dict-style access layer (get / keys / items / __getitem__ /
# __setitem__ / __contains__), so the not-yet-migrated call sites in
# core and preferences/ keep working unchanged. That shim is a
# transition measure, not the target: later tasks move call sites onto
# attribute access, and the shim goes away with them.
import bpy

__xneko_framework__ = True


# ============================================================
# Package constants
# ============================================================
# Add-on package name, e.g. "XNeko_Tools" or
# "bl_ext.user_default.XNeko_Tools". For an extension install the
# package of this module is "bl_ext.user_default.XNeko_Tools.core" and
# the key that bpy.context.preferences.addons uses is the package
# itself, never "bl_ext": rsplit (not split) keeps that true.
PACKAGE = __package__.rsplit(".", 1)[0]

# Default N-panel sidebar category. Hoisted from preferences/_state.py
# so a rename stays a one-line change.
DEFAULT_CATEGORY = "XNeko Tools"


# ============================================================
# Tool state machine (T09: the vocabulary T10+ builds on)
# ============================================================
# Every tool record carries exactly one status, chosen from this set.
# The values are plain strings so record["status"] == "loaded"
# comparisons keep working; the names are the contract downstream
# tasks rely on, so they must not be renamed casually.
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
# Fields mirror the legacy 24-key registry dict one for one (T09 step
# 3), plus status / incompatible_reason and the private fields the
# load pipeline writes back into records. __slots__ keeps records
# small and makes typo'd attribute writes fail loudly instead of
# silently creating stray attributes.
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
        "preference_classes",
        "preference_props",
        "preferences_in_addon",
        "draw_preferences",
        "scene_props",
        "on_load",
        "on_unload",
        "version_min",
        "version_max",
        "compatible",
        "incompatible_reason",
        # T17: the compatibility result carried verbatim from
        # compat.check_compatibility() (status / support_level) plus the
        # can-load flag. "compatible" is True for both STATUS_COMPATIBLE
        # and STATUS_UNTESTED: an untested tool must still be loadable,
        # only the UI warns about it. The defaults are literal strings to
        # keep this module free of a compat import (dependency graph
        # bottom); the values are the compat constants spelled here.
        "compat_status",
        "support_level",
        "loaded",
        "status",
        # T10: the tool's declared compatibility contract. contract_version
        # is compared against compat.CONTRACT_VERSION at discovery time;
        # required_capabilities are the closed capability keys from
        # compat.CAPABILITY_KEYS the tool needs to run.
        "contract_version",
        "required_capabilities",
        # Written by the load pipeline; not part of the declared tool.
        "_pref_pg_cls",
        "_pref_pg_attr",
        "_loaded_scene_props",
        "unregister_failures",
        # T16: per-tool resource ledger (core/loader.ToolContext). Created
        # on load, cleaned up before teardown, None while unloaded.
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
        self.preference_classes = ()
        self.preference_props = {}
        self.preferences_in_addon = True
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
        self.ctx = None
        for key, value in fields.items():
            if key not in self.__slots__:
                raise TypeError(
                    f"ToolRecord has no field {key!r}"
                )
            setattr(self, key, value)

    # ---- dict-style shim (transitional; see module docstring) ----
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
# Plugin state
# ============================================================
class PluginState:
    def __init__(self):
        self.registered_groups = {}
        self.registration_issues = []
        self.icon_previews = None

    def reset_registration(self):
        self.registered_groups.clear()
        self.registration_issues = []

    def clear(self):
        if self.icon_previews is not None:
            try:
                bpy.utils.previews.remove(self.icon_previews)
            except Exception:
                pass
            self.icon_previews = None

        self.registered_groups.clear()
        self.registration_issues = []

    def get_previews(self):
        if self.icon_previews is None:
            self.icon_previews = bpy.utils.previews.new()
        return self.icon_previews


_state = PluginState()


# ============================================================
# Registries
# ============================================================
# The tool registry: full module name -> ToolRecord. Sole owner of
# every registered tool.
_TOOL_REGISTRY = {}

# Group panel tables. _GROUP_PANELS maps group_id -> registered panel
# class; _GROUP_PANEL_CLASSES keeps the registration order for clean
# unregistration. The classes themselves are created and registered by
# core/panels.py (T11); this module only owns the tables.
_GROUP_PANELS = {}
_GROUP_PANEL_CLASSES = []


# ============================================================
# Short-id helpers
# ============================================================
def get_short_id(full_id):
    """Single source of truth for full_id -> short_id.

    Returns None when the id is not a registered tool. There is
    deliberately no name-guessing fallback: the previous one returned
    ``full_id.rsplit(".", 1)[-1]``, which only agrees with the declared
    tool_id while every module happens to be named after its tool_id.
    Nothing enforces that, so an unregistered id used to resolve to a
    second, silent identity for the same tool. A caller that needs a
    key for an unknown id now gets None and must decide what to do,
    instead of writing a plausible-looking wrong key into a preset.

    In practice every in-tree caller iterates _TOOL_REGISTRY, so the
    registry branch always hits and None is never returned.
    """
    tool = _TOOL_REGISTRY.get(full_id)
    if tool is None:
        return None
    return tool.get("tool_id") or None


# _TOOL_REGISTRY is keyed by full module name. Public accessors such
# as preferences.get_tool_prefs() look tools up by their short tool_id,
# which would otherwise be a linear scan over _TOOL_REGISTRY.values()
# on every call. This lazy reverse index maps tool_id -> tool so those
# lookups are O(1). It is invalidated whenever the registry structure
# changes (discovery, collision removal, external registration,
# unload-all clear) and rebuilt lazily on the next get_tool_by_id().
_TOOL_ID_INDEX = None


def _invalidate_tool_id_index():
    """Drop the cached tool_id -> tool index.

    Call after any structural change to _TOOL_REGISTRY (adding,
    removing, or replacing entries). The index is rebuilt lazily on
    the next get_tool_by_id(), so invalidation is cheap and there is
    no risk of a stale mapping.
    """
    global _TOOL_ID_INDEX
    _TOOL_ID_INDEX = None


def get_tool_by_id(tool_id):
    """Return the registered tool record for a short tool_id, or None.

    O(1) lookup backed by a lazily-built reverse index. The index is
    kept consistent by _invalidate_tool_id_index() at every structural
    registry change.
    """
    global _TOOL_ID_INDEX
    if _TOOL_ID_INDEX is None:
        _TOOL_ID_INDEX = {
            tool.get("tool_id"): tool
            for tool in _TOOL_REGISTRY.values()
            if tool.get("tool_id")
        }
    return _TOOL_ID_INDEX.get(tool_id)
