# core/diagnostics.py
# Reporting channels, registration issues and their panel drawing, group
# icon resolution, the log directory, and the init / reset coordinators.
#
# The diagnostic helpers are defined here only; discovery, loader and
# panels import them. Imports point one way (state, discovery); the
# coordinators import discovery / panels inside the function body, which
# keeps the module graph acyclic.

import hashlib
import json
import os
import sys
import time

import bpy

from ..common import error_reports as _reports
from ..common import previews as _previews
from ..common.atomic_io import (
    _dir_writable_cache,
    probe_dir_writable as _is_dir_writable,
)
from .state import (
    _state,
    _TOOL_REGISTRY,
    _invalidate_tool_id_index,
)
from .discovery import (
    _find_module_assignment,
    _FingerprintCache,
    _CACHE_MISS,
    _ast_cache,
)

__xneko_framework__ = True

# Performance budget instrumentation: prints only when the debug env var
# is set and the budget is exceeded, so a hot path pays one
# perf_counter() call.
_PERF_ENV = os.environ.get("XNekoTools_DEBUG_PERF")
_PERF_BUDGET_INIT = 0.300  # seconds; discovery + registration (20 tools, 4.5 LTS)


# ============================================================
# Logging
# ============================================================
LOG_DIR_NAME = "logs"


def get_log_dir():
    # extension_path_user expects the top-level extension package name
    # (bl_ext.<repo>.<id>), while __package__ here is the core submodule.
    try:
        log_dir = bpy.utils.extension_path_user(
            __package__.rpartition(".")[0], path=LOG_DIR_NAME, create=True
        )
    except ValueError:
        # Legacy install: the package is not bl_ext.<repo>.<id>, so
        # extension_path_user has no extension to map it to.
        log_dir = None
    # The writability probe result is cached per directory, so the
    # create/remove pair runs at most once per folder per session.
    if log_dir is None or not _is_dir_writable(log_dir):
        log_dir = bpy.utils.user_resource(
            "CONFIG",
            path=os.path.join("xneko_tools", LOG_DIR_NAME),
            create=True,
        )
    return log_dir


def _clear_log_caches():
    _dir_writable_cache.clear()


# ============================================================
# Issue severity model
# ============================================================
# "error" = a tool is broken or lost, "advisory" = it works but the
# declaration could improve. severity_of() is the only judgement site and
# treats an unknown type as error, so a new type is never silently muted.
SEVERITY_ERROR = "error"
SEVERITY_ADVISORY = "advisory"

_ISSUE_SEVERITY = {
    "metadata_fallback": SEVERITY_ADVISORY,
    "tool_id_file_mismatch": SEVERITY_ADVISORY,
    "hosted_addon_prefs": SEVERITY_ADVISORY,
}

# Types that are always errors, whatever _ISSUE_SEVERITY says.
_ISSUE_ERROR_TYPES = frozenset((
    "import_failed",
    "invalid_tool_id",
    "invalid_declaration",
    "invalid_pref_prop",
    "collision",
    "load_failed",
))


def severity_of(issue):
    """Return SEVERITY_ERROR or SEVERITY_ADVISORY for an issue."""
    if issue.get("severity"):
        return issue["severity"]
    issue_type = issue.get("type", "")
    if issue_type in _ISSUE_ERROR_TYPES:
        return SEVERITY_ERROR
    return _ISSUE_SEVERITY.get(issue_type, SEVERITY_ERROR)


def _set_issue_severity(issue):
    """Stamp the declared severity onto an issue record."""
    issue["severity"] = severity_of(issue)
    return issue


# ============================================================
# Reporting (single definition site)
# ============================================================
# Both reporting helpers are defined here and imported by discovery,
# loader and panels. Failures the opt-in channel cannot cover (log write
# failures, top-level register/unregister) go to report_critical_error()
# from the code that owns them.
def _report_issue(label, extra=None, exc=None):
    """Report an issue record: one console line for errors, plus the
    opt-in reports channel. ``extra`` carries the issue dict itself
    (type / tool_id / file / line / error), so the console line and
    the report share the same fields."""
    if severity_of(extra or {}) == SEVERITY_ERROR:
        _print_error_line(label, extra)
    _reports.report_tool_error(label, exc=exc, extra=extra)


def _report_diagnostic(label, exc=None, extra=None):
    """Route a diagnostic to the opt-in reports channel.

    ``label``/``exc``/``extra`` go through
    error_reports.report_tool_error(), which is the single trace for
    these events. Console output is driven by severity: an error issue
    prints one locatable line, advisories stay silent, and the
    traceback never reaches the console (it goes to the report file
    only).
    """
    severity = severity_of(extra or {})
    if extra and extra.get("type") and severity == SEVERITY_ERROR:
        _print_error_line(label, extra)
    _reports.report_tool_error(label, exc=exc, extra=extra)


def _print_error_line(label, extra):
    """Print the one-line console record for an error issue."""
    try:
        issue_type = extra.get("type") or label
        tool_id = extra.get("tool_id") or extra.get("module") or "?"
        path = extra.get("file") or ""
        line = extra.get("line")
        loc = ""
        if path:
            loc = str(path)
            if line:
                loc += f":{line}"
        elif extra.get("paths"):
            loc = str(extra["paths"][0])
        error = extra.get("error") or label
        if loc:
            print(f"[XNeko] {issue_type}: {tool_id} - {loc} - {error}")
        else:
            print(f"[XNeko] {issue_type}: {tool_id} - {error}")
    except Exception:
        print(f"[XNeko] {label}")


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
            _set_issue_severity(_state.registration_issues[-1])
            _report_issue(
                "tool id collision detected",
                extra={
                    "tool_id": tool_id,
                    "paths": ", ".join(paths),
                    "effect": "all conflicting tools are disabled",
                },
            )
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
    # name alone: a cache hit below short-circuits the reload, so a
    # name-only key would keep handing back the preview of a file whose
    # path changed.
    digest = hashlib.md5(
        image_path.replace(os.sep, "/").lower().encode("utf-8")
    ).hexdigest()[:12]
    key = f"xneko_group_{group_name}_{digest}"
    if key in previews:
        return key

    preview = _previews.load_icon(previews, image_path, key=key)
    if preview is None:
        return None

    # The Preview object reports the decoded image size, so the
    # dimensions can be checked without a second decode via
    # bpy.data.images.load().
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
# implementation with the AST cache; the group count is naturally
# small, so on overflow the whole map is dropped and rebuilt lazily,
# which is cheap for a discovery path.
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

    # The red box carries errors only; advisory issues are listed in
    # the Diagnostics section (draw_advisory_issues), so a healthy
    # dynamic-metadata tool never paints the preferences red.
    error_issues = [i for i in issues if severity_of(i) == SEVERITY_ERROR]
    if error_issues:
        _draw_error_issues(box, error_issues)

    advisory_issues = [
        i for i in issues if severity_of(i) == SEVERITY_ADVISORY
    ]
    if advisory_issues:
        draw_advisory_issues(box, advisory_issues)


def _draw_error_issues(box, issues):
    box.alert = True
    box.label(text="Tool registration issues detected:", icon="ERROR")
    box.label(text="Each row names the tool and the reason it failed.")

    # Cap the per-row listing: a corrupted registry can produce an
    # unbounded issue list, and every entry above is one more UI row in
    # a preferences box that is already a wall of red.
    MAX_ISSUE_ROWS = 10
    for issue in issues[:MAX_ISSUE_ROWS]:
        issue_type = issue.get("type", "")

        if issue_type == "invalid_tool_id":
            box.label(text=f"Invalid tool_id: {issue['tool_id']}")
        elif issue_type == "import_failed":
            error = issue.get("error", "unknown error")
            location = _issue_location(issue)
            box.label(text=f"Import failed: {error}")
            if location:
                box.label(text=f"    at {location}")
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
        elif issue_type == "collision":
            box.label(
                text=f"Tool id collision: {issue.get('tool_id', '?')}"
            )
        elif issue_type == "load_failed":
            error = issue.get("error", "")
            label = f"Failed to load: {issue.get('tool_id', '?')}"
            if error:
                label += f" - {error}"
            box.label(text=label)
        # The three advisory types (tool_id_file_mismatch,
        # metadata_fallback, hosted_addon_prefs) never reach this red
        # box: draw_registration_issues routes them to
        # draw_advisory_issues, which owns their rows.
        else:
            # Name the unknown type instead of showing a generic
            # "Tool id collision", which would be misleading.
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


def _issue_location(issue):
    """Return the 'file:line' location for an issue, or ''."""
    path = issue.get("file") or ""
    if not path and issue.get("paths"):
        path = issue["paths"][0]
    line = issue.get("line")
    if not path:
        return ""
    if line:
        return f"{path}:{line}"
    return path


def draw_advisory_issues(layout, issues=None):
    """Draw the advisory issue summary (one count row + expandable list).

    Advisories do not paint anything red; they live in the
    Diagnostics section so a normal install stays quiet while the
    information is still one click away.
    """
    if issues is None:
        issues = [
            i for i in _state.registration_issues
            if severity_of(i) == SEVERITY_ADVISORY
        ]
    if not issues:
        return

    box = layout.box()
    box.label(
        text=f"{len(issues)} advisory notice(s) (tools still work):",
        icon="INFO",
    )
    for issue in issues[:20]:
        issue_type = issue.get("type", "?")
        tool_id = issue.get("tool_id", "?")
        if issue_type == "metadata_fallback":
            box.label(
                text=f"Non-literal metadata, loaded by import: {tool_id}"
            )
            box.label(
                text="Declare the metadata as module-level literals."
            )
        elif issue_type == "tool_id_file_mismatch":
            error = issue.get("error", "")
            label = f"tool_id / file name mismatch: {tool_id}"
            if error:
                label += f" - {error}"
            box.label(text=label)
        elif issue_type == "hosted_addon_prefs":
            box.label(
                text=f"Hosted add-on preferences unreachable: {tool_id}"
            )
            box.label(
                text="Move them into preference_props "
                     "(read them through xneko_api)."
            )
        else:
            box.label(text=f"{issue_type}: {tool_id}")
    hidden = len(issues) - 20
    if hidden > 0:
        box.label(
            text=f"and {hidden} more advisory notice(s)",
            icon="INFO",
        )


def draw_npanel_registration_warning(layout):
    """Append a compact registration-issue notice to the N panel.

    Called from the group panel draw every time a group is open, so it
    must stay cheap: one length check on a list that holds only issues
    and is empty on a healthy install. Only errors trigger the red
    bar; advisory-only issues keep the N panel clean. A per-row
    listing lives in the add-on preferences (draw_registration_issues);
    the N panel only needs to say that something is wrong and where to
    look.
    """
    issues = _state.registration_issues
    if not issues:
        return
    error_count = sum(
        1 for i in issues if severity_of(i) == SEVERITY_ERROR
    )
    if not error_count:
        return

    box = layout.box()
    box.alert = True
    box.label(
        text=f"{error_count} tool registration error(s).",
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
        _set_issue_severity(_state.registration_issues[-1])
        _report_issue(
            "addon package not in sys.modules",
            extra={
                "type": "import_failed",
                "package": package_name,
                "effect": "skipping discovery",
            },
        )
        return list(_state.registration_issues)

    package_path = module.__path__
    _state.reset_registration()
    # Drop only the AST entries whose source file changed on disk, so
    # the discovery pass below re-parses changed files and keeps
    # unchanged trees cached (mtime-based incremental invalidation).
    refresh_source_caches()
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

    # Startup summary: printed on every init, not only over budget, so
    # logs carry one line to grep for version / tool / group / issue
    # counts after every enable or hot reload.
    print(
        f"[XNeko] init summary: blender "
        f"{'.'.join(str(v) for v in bpy.app.version[:2])}, "
        f"tools {len(_TOOL_REGISTRY)}, "
        f"groups {len(_state.registered_groups)}, "
        f"issues {len(issues)}, "
        f"{time.perf_counter() - _t0:.1f}s"
    )

    return issues


def refresh_source_caches():
    """Drop the AST cache entries whose source file changed on disk.

    The cache stores each file's (mtime_ns, size) stamp, so an
    incremental sweep only re-reads files whose stamp no longer
    matches; unchanged files keep their parsed tree across discovery
    passes. Returns the number of entries dropped.
    """
    return _ast_cache.refresh()


def reset_framework_state():
    """Drop per-session bookkeeping that must not outlive the add-on.

    Spans every module that keeps process-level caches: the AST cache in
    discovery, the directory-writability probe cache and the icon caches
    here, and the panel module's report-dedup sets. Each module clears
    its own state; this function only calls the owners.
    """
    from . import panels
    from .discovery import clear_source_caches

    clear_source_caches()
    _clear_log_caches()
    _clear_icon_caches()
    panels.reset_panel_caches()
