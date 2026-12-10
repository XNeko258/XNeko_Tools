# core/diagnostics.py
# Registration-issue collection, icon resolution, logging and the
# discovery entry point (T13).
#
# This module is the home of everything the framework needs to explain
# itself: the two reporting channels (_report_diagnostic, _report_issue),
# the registration-issue collector and its UI drawing helpers, the
# group-icon resolution chain (image file -> builtin icon -> text ->
# keyword fallback), the log directory probe, the plugin version string,
# and the initialization / state-reset coordinators that the add-on's
# register() path calls. After the T13 split this is the single
# definition site of the diagnostic helpers; the discovery, loader and
# panel modules import from here instead of redefining them.
#
# Dependencies point outwards only: state (bottom of the graph), and
# discovery (AST / source-location helpers used by the icon reader).
# The coordinator functions import discovery / panels lazily inside the
# function body, so the module graph stays acyclic.

import hashlib
import json
import os
import sys
import time

import bpy

from ..common import error_reports as _reports
from .state import (
    _state,
    _TOOL_REGISTRY,
    _invalidate_tool_id_index,
)
from .discovery import (
    _find_module_assignment,
    _FingerprintCache,
    _CACHE_MISS,
)

__xneko_framework__ = True

# Performance budget instrumentation (docs/PERFORMANCE_BUDGET.md). The
# timing reads are non-blocking: they only print when the debug env var
# is set AND the budget is exceeded, so the hot paths pay one
# perf_counter() subtraction and nothing else.
_PERF_ENV = os.environ.get("XNekoTools_DEBUG_PERF")
_PERF_BUDGET_INIT = 0.300  # seconds; discovery + registration (20 tools, 4.5 LTS)


# ============================================================
# Logging
# ============================================================
LOG_DIR_NAME = "logs"

_dir_writable_cache = {}


def _is_dir_writable(folder):
    """Best-effort check: can we create a file here? Cached per folder."""
    cached = _dir_writable_cache.get(folder)
    if cached is not None:
        return cached

    result = False
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".write_probe")
        with open(probe, "w") as handle:
            handle.write("")
        os.remove(probe)
        result = True
    except OSError:
        result = False

    _dir_writable_cache[folder] = result
    return result


def get_log_dir():
    addon_dir = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), LOG_DIR_NAME
    )
    if _is_dir_writable(addon_dir):
        return addon_dir

    return bpy.utils.user_resource(
        "CONFIG",
        path=os.path.join("xneko_tools", LOG_DIR_NAME),
        create=True,
    )


def _clear_log_caches():
    _dir_writable_cache.clear()


# ============================================================
# Reporting (single definition site, T13)
# ============================================================
# The two channels every framework diagnostic goes through. Discovery,
# loader and panels all import these two names from this module; nothing
# outside this module implements them anymore.
def _report_issue(line):
    print(line)


def _report_diagnostic(label, console=None, exc=None, extra=None):
    """Single entry for the two reporting channels.

    Console diagnostics and the tool-error file report were issued by
    two separate calls at every call site, which made it easy for a new
    diagnostic to send only one channel. This wraps both: ``console``
    is printed when given, ``label``/``exc``/``extra`` go through
    error_reports.report_tool_error (P2-17).
    """
    if console:
        print(console)
    _reports.report_tool_error(label, exc=exc, extra=extra)


# ============================================================
# Plugin version
# ============================================================
def get_plugin_version():
    try:
        from .. import bl_info
        return ".".join(str(v) for v in bl_info["version"])
    except Exception:
        return "0.0.0"


# ============================================================
# Registration-issue collection
# ============================================================
def collect_registration_issues():
    """Find tool-id collisions after discovery and remove every loser.

    Runs after discover_tools() has filled _TOOL_REGISTRY. Two tools
    that declare the same tool_id would otherwise answer the same
    get_tool_by_id() lookup, so all entries sharing a duplicated id are
    removed and reported through the console channel plus the
    registration-issue list (which the preferences and N panels draw).
    """
    by_id = {}
    for full_id, tool in _TOOL_REGISTRY.items():
        by_id.setdefault(tool["tool_id"], []).append((full_id, tool))

    collisions_to_remove = []

    for tool_id, entries in by_id.items():
        if len(entries) > 1:
            paths = [
                getattr(t["module"], "__file__", full_id)
                for full_id, t in entries
            ]
            _state.registration_issues.append({
                "type": "collision",
                "tool_id": tool_id,
                "paths": paths,
            })
            _report_issue(
                f"[XNeko] Tool id collision detected: '{tool_id}'. "
                f"All conflicting tools are disabled."
            )
            for path in paths:
                _report_issue(f"[XNeko]   {path}")
            for full_id, _ in entries:
                collisions_to_remove.append(full_id)

    for full_id in collisions_to_remove:
        _TOOL_REGISTRY.pop(full_id, None)
    if collisions_to_remove:
        _invalidate_tool_id_index()

    return list(_state.registration_issues)


# ============================================================
# Group-icon resolution (group headers and preference tabs)
# ============================================================
MAX_ICON_DIMENSION = 64

IMAGE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".bmp", ".tga", ".tif", ".tiff", ".webp",
)


def is_image_path(value):
    if not value or not isinstance(value, str):
        return False
    return value.lower().endswith(IMAGE_EXTENSIONS)


_builtin_icon_cache = None


def _get_builtin_icons():
    global _builtin_icon_cache
    if _builtin_icon_cache is not None:
        return _builtin_icon_cache
    enum_items = None
    try:
        enum_items = (
            bpy.types.UILayout.bl_rna.functions["label"]
            .parameters["icon"].enum_items
        )
    except Exception:
        enum_items = None
    if enum_items is None:
        try:
            enum_items = bpy.types.UILayout.bl_rna.properties["icon"].enum_items
        except Exception:
            enum_items = None
    if enum_items is None:
        # Do not cache the failure. Introspection can fail while the UI
        # RNA is still being registered (early add-on registration), and
        # a cached empty set would then mark every built-in icon name as
        # invalid for the rest of the session, degrading group headers to
        # raw text with no log line. Returning an empty set for this call
        # only leaves the next call free to succeed.
        return frozenset()
    try:
        _builtin_icon_cache = frozenset(
            item.identifier for item in enum_items
        )
    except Exception:
        return frozenset()
    return _builtin_icon_cache


def is_builtin_icon(name):
    if not name or not isinstance(name, str):
        return False
    return name in _get_builtin_icons()


def load_group_icon_preview(group_name, group_path, icon_value):
    if not is_image_path(icon_value):
        return None

    image_path = icon_value
    if not os.path.isabs(image_path):
        image_path = os.path.join(group_path, image_path)

    if not os.path.exists(image_path):
        return None

    previews = _state.get_previews()
    # The key carries a digest of the resolved image path, not the group
    # name alone. Group ids are flat single segments (dir_parts[1:]), so
    # the name-only key cannot collide today; the real failure is
    # staleness: a group whose declared icon file changes keeps handing
    # back the preview loaded for the old file, because the hit below
    # short-circuits the reload.
    digest = hashlib.md5(
        image_path.replace(os.sep, "/").lower().encode("utf-8")
    ).hexdigest()[:12]
    key = f"xneko_group_{group_name}_{digest}"
    if key in previews:
        return key

    try:
        preview = previews.load(key, image_path, "IMAGE")
    except Exception:
        return None

    # The Preview object reports the decoded image size, so the
    # dimensions can be checked without a second decode via
    # bpy.data.images.load() (P2-3).
    try:
        width, height = preview.image_size
    except Exception:
        return None

    if width <= 0 or height <= 0:
        return None

    if width > MAX_ICON_DIMENSION or height > MAX_ICON_DIMENSION:
        return None

    return key


# Bounded group-icon declaration cache. Shares the _FingerprintCache
# implementation with the AST cache (P2-17); the group count is
# naturally small, so on overflow the whole map is dropped and
# rebuilt lazily, which is cheap for a discovery path.
_group_icon_decl_cache = _FingerprintCache()


def _read_group_icon_decl(init_file):
    """Read `group_icon = "..."` from a file without executing it.

    Result is cached by (mtime_ns, size) so repeated discovery passes
    skip the file read and AST parse unless the file actually changed.
    """
    if not init_file or not os.path.isfile(init_file):
        return None
    try:
        st = os.stat(init_file)
    except OSError:
        return None

    cache_key = (st.st_mtime_ns, st.st_size)
    value = _group_icon_decl_cache.get(init_file, cache_key)
    if value is not _CACHE_MISS:
        return value

    value = None
    try:
        _line, value = _find_module_assignment(
            init_file, "group_icon", module_scope_only=True,
        )
    except Exception:
        value = None

    _group_icon_decl_cache.put(init_file, cache_key, value)
    return value


_GROUP_ICON_MAP = (
    ("shapekey",   "SHAPEKEY_DATA"),
    ("bone",       "BONE_DATA"),
    ("armature",   "ARMATURE_DATA"),
    ("pose",       "POSE_HLT"),
    ("rig",        "ARMATURE_DATA"),
    ("constraint", "CONSTRAINT"),
    ("vertex",     "GROUP_VERTEX"),
    ("mesh",       "MESH_DATA"),
    ("uv",         "UV"),
    ("modifier",   "MODIFIER"),
    ("sculpt",     "SCULPTMODE_HLT"),
    ("object",     "OBJECT_DATA"),
    ("collection", "OUTLINER_COLLECTION"),
    ("scene",      "SCENE_DATA"),
    ("world",      "WORLD_DATA"),
    ("camera",     "CAMERA_DATA"),
    ("light",      "LIGHT"),
    ("material",   "MATERIAL"),
    ("texture",    "TEXTURE_DATA"),
    ("node",       "NODETREE"),
    ("shader",     "NODE_MATERIAL"),
    ("animation",  "ANIM_DATA"),
    ("anim",       "ANIM_DATA"),
    ("keyframe",   "KEYFRAME_HLT"),
    ("driver",     "DRIVER"),
    ("curve",      "CURVE_DATA"),
    ("image",      "IMAGE_DATA"),
    ("text",       "TEXT"),
    ("particle",   "PARTICLE_DATA"),
    ("physics",    "PHYSICS"),
    ("hair",       "HAIR"),
    ("grease",     "GREASEPENCIL"),
    ("asset",      "ASSET_MANAGER"),
    ("library",    "LIBRARY_DATA_DIRECT"),
    ("file",       "FILE"),
)


def _get_group_icon(group_id):
    """Return a Blender icon name for the given category id."""
    key = group_id.lower().replace(" ", "_").replace("-", "_")
    # Match on whole underscore-delimited tokens, not raw substrings:
    # "text" is a substring of "texture", so substring matching would
    # let a texture category be mis-labelled with the TEXT icon.
    tokens = set(key.split("_"))
    for token, icon in _GROUP_ICON_MAP:
        if token in tokens:
            return icon
    return "FILE_FOLDER"


def resolve_group_icon(group_name, group_path):
    init_file = os.path.join(group_path, "__init__.py")
    raw_value = _read_group_icon_decl(init_file)

    if not raw_value:
        return {"type": "builtin", "value": _get_group_icon(group_name)}

    preview_key = load_group_icon_preview(group_name, group_path, raw_value)
    if preview_key:
        return {"type": "image", "value": preview_key}

    if is_builtin_icon(raw_value):
        return {"type": "builtin", "value": raw_value}

    return {"type": "text", "value": raw_value}


def build_group_registry(groups, registered_groups):
    for group_name, group_path in groups.items():
        icon_info = resolve_group_icon(group_name, group_path)
        registered_groups[group_name] = {
            "path": group_path,
            "icon": icon_info,
        }


def _clear_icon_caches():
    _group_icon_decl_cache.clear_all()
    global _builtin_icon_cache
    _builtin_icon_cache = None


# ============================================================
# Registration-issue drawing helpers
# ============================================================
def draw_registration_issues(self, layout):
    issues = _state.registration_issues
    if not issues and getattr(self, "registration_issues", ""):
        try:
            issues = json.loads(self.registration_issues)
        except Exception:
            issues = []

    if not issues:
        return

    box = layout.box()
    box.alert = True
    box.label(text="Tool registration issues detected:", icon="ERROR")
    box.label(
        text="Resolve by giving each tool a unique tool_id "
             "that matches its file name."
    )

    # Cap the per-row listing: a corrupted registry can produce an
    # unbounded issue list, and every entry above is one more UI row in
    # a preferences box that is already a wall of red (P2-6).
    MAX_ISSUE_ROWS = 10
    for issue in issues[:MAX_ISSUE_ROWS]:
        issue_type = issue.get("type", "")

        if issue_type == "missing_tool_id":
            box.label(text="Missing required tool_id:")
        elif issue_type == "invalid_tool_id":
            box.label(text=f"Invalid tool_id: {issue['tool_id']}")
        elif issue_type == "import_failed":
            box.label(
                text=f"Import failed: {issue.get('error', 'unknown error')}"
            )
        elif issue_type == "invalid_declaration":
            box.label(
                text=f"Invalid tool declaration: "
                     f"{issue.get('error', 'unknown error')}"
            )
        elif issue_type == "invalid_pref_prop":
            box.label(
                text=f"Invalid preference prop: "
                     f"{issue.get('error', 'unknown error')}"
            )
        elif issue_type == "tool_id_file_mismatch":
            box.label(
                text=f"tool_id / file name mismatch: "
                     f"{issue.get('tool_id', '?')}"
            )
        elif issue_type == "collision":
            box.label(
                text=f"Tool id collision: {issue.get('tool_id', '?')}"
            )
        elif issue_type == "load_failed":
            box.label(
                text=f"Failed to load: {issue.get('tool_id', '?')}"
            )
        else:
            # Unknown issue types used to be rendered as "Tool id
            # collision", which is misleading when the type is actually
            # something else (P2-17).
            box.label(
                text=f"Unknown issue type "
                     f"'{issue.get('type', '?')}': "
                     f"{issue.get('tool_id', '?')}"
            )

    hidden = len(issues) - MAX_ISSUE_ROWS
    if hidden > 0:
        box.label(
            text=f"and {hidden} more issue(s) not shown",
            icon="INFO",
        )


def draw_npanel_registration_warning(layout):
    """Append a compact registration-issue notice to the N panel.

    Called from the group panel draw every time a group is open, so it
    must stay cheap: one length check on a list that holds only issues
    and is empty on a healthy install. A per-row listing lives in the
    add-on preferences (draw_registration_issues); the N panel only
    needs to say that something is wrong and where to look.
    """
    if not _state.registration_issues:
        return

    box = layout.box()
    box.alert = True
    box.label(
        text=f"{len(_state.registration_issues)} tool registration issue(s).",
        icon="ERROR",
    )
    box.label(text="See add-on preferences for details.")


# ============================================================
# Initialization / rescan / state reset
# ============================================================
# The add-on register() path and the hot-reload path both call these
# two coordinators. They delegate into discovery / panels / state and
# own the ordering; the owned modules clear their own caches.
def _initialize_tools():
    from . import panels
    from .discovery import discover_tools

    _t0 = time.perf_counter()
    panels.reset_panel_caches()
    _clear_icon_caches()
    package_name = __package__.rpartition(".")[0] or __package__
    module = sys.modules.get(package_name) if package_name else None
    if module is None:
        _state.registered_groups.clear()
        _state.registration_issues.append({
            "type": "import_failed",
            "tool_id": "",
            "paths": [str(package_name)],
            "error": "addon package not in sys.modules",
        })
        _report_issue(
            f"[XNeko] {package_name} not found in sys.modules; "
            f"skipping discovery"
        )
        return list(_state.registration_issues)

    package_path = module.__path__
    _state.reset_registration()
    discover_tools(package_name, package_path)
    issues = collect_registration_issues()

    groups = {}
    for tool in _TOOL_REGISTRY.values():
        gid = tool["group_id"]
        if gid and gid not in groups:
            groups[gid] = tool["group_path"]
    build_group_registry(groups, _state.registered_groups)

    if _PERF_ENV:
        _dt = time.perf_counter() - _t0
        if _dt > _PERF_BUDGET_INIT:
            print(
                f"[XNeko] perf: initialize_tools "
                f"{_dt * 1000:.1f}ms "
                f"(budget {_PERF_BUDGET_INIT * 1000:.0f}ms)"
            )

    return issues


def reset_framework_state():
    """Drop per-session bookkeeping that must not outlive the add-on.

    Spans every module that keeps process-level caches (P1-20): the
    AST cache in discovery, the directory-writability probe cache and
    the icon caches here, and the panel module's report-dedup sets
    must not hand the next enable stale entries from the previous
    session. Each module clears its own state; this function only calls
    the owners.
    """
    from . import panels
    from .discovery import clear_source_caches

    clear_source_caches()
    _clear_log_caches()
    _clear_icon_caches()
    panels.reset_panel_caches()
