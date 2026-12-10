# core/discovery.py
# Tool discovery, source-location helpers, and version normalization (T10).
#
# This module owns the "find and read the tools" half of the framework:
# walking the tools/ package, importing each candidate module, reading
# its declarations into a ToolRecord, and running the compatibility
# judgement (core/compat.py) against the current environment. The
# discovery coordinator in core/diagnostics.py consumes the records
# this module produces.
#
# It deliberately does NOT import the preferences package (acceptance:
# discovery must not read preferences). The only preference-adjacent
# constant used, DEFAULT_CATEGORY, lives in core/state.py.

import ast
import importlib
import os
import pkgutil
import re

from . import compat
from .state import (
    _state,
    _TOOL_REGISTRY,
    _invalidate_tool_id_index,
    DISCOVERED,
    INCOMPATIBLE,
    ToolRecord,
)

__xneko_framework__ = True


# ============================================================
# Constants
# ============================================================
TOOL_ID_PATTERN = re.compile(r"^[a-z0-9_]+$")


# ============================================================
# Version normalization
# ============================================================
def normalize_version(v):
    """Coerce a version sequence to a 3-tuple of ints.

    ``None`` (or any falsy value) stays None; a non-int component or a
    non-iterable value raises (TypeError / ValueError) so the caller can
    decide how to treat a malformed declaration.
    """
    if not v:
        return None
    t = tuple(int(x) for x in tuple(v)[:3])
    return t + (0,) * (3 - len(t))


# ============================================================
# Tool id validation
# ============================================================
def is_valid_tool_id(tool_id):
    """Return True if tool_id is safe to use as a property name prefix."""
    if not tool_id or not isinstance(tool_id, str):
        return False
    return bool(TOOL_ID_PATTERN.match(tool_id))


def get_tool_id(module):
    """Return the explicit tool_id defined by the tool module."""
    return getattr(module, "tool_id", None)


# ============================================================
# Source-location helpers (AST)
# ============================================================
# Diagnostics parse whole module files with ast; with several broken
# tools each field triggers a separate _find_module_assignment call on
# the same file. Cache the parsed tree per (mtime_ns, size) fingerprint
# so a given file is parsed only once per change.
class _FingerprintCache:
    """Small bounded cache keyed by path with a (mtime_ns, size) stamp.

    On overflow the whole map is dropped and rebuilt lazily, which is
    cheap for diagnostics-only paths. ``get`` returns _CACHE_MISS when
    the key is absent or its stamp changed, so a cached None (a valid
    value for the group-icon cache) is not mistaken for a miss.
    """
    __slots__ = ("_data", "_max")

    def __init__(self, max_size=128):
        self._data = {}
        self._max = max_size

    def get(self, key, stamp):
        entry = self._data.get(key)
        if entry is not None and entry[0] == stamp:
            return entry[1]
        return _CACHE_MISS

    def put(self, key, stamp, value):
        if len(self._data) >= self._max:
            self._data.clear()
        self._data[key] = (stamp, value)

    def drop(self, key):
        self._data.pop(key, None)

    def clear_all(self):
        self._data.clear()


_CACHE_MISS = object()
_ast_cache = _FingerprintCache()


def _get_cached_ast(module_path):
    """Return an ast.Module for module_path, or None when unavailable.

    The parsed tree is cached keyed by (st_mtime_ns, st_size), so
    repeated lookups of an unchanged file hit the cache instead of
    re-reading and re-parsing. A file that is missing, unreadable, or
    fails to parse is not cached, so the next call retries it (P2-17:
    the previous behavior cached the failure, contradicting its own
    docstring).
    """
    if not module_path or not os.path.isfile(module_path):
        return None
    try:
        st = os.stat(module_path)
    except OSError:
        return None

    cache_key = (st.st_mtime_ns, st.st_size)
    tree = _ast_cache.get(module_path, cache_key)
    if tree is not _CACHE_MISS:
        return tree

    tree = None
    try:
        with open(module_path, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source, filename=module_path)
    except Exception:
        return None

    _ast_cache.put(module_path, cache_key, tree)
    return tree


def _find_module_assignment(
        module_path, var_name, module_scope_only=False):
    """Return (lineno, value) for the `var_name` declaration in module_path.

    The single answer to "what does this module statically declare", used
    by find_assignment_line() for diagnostics and by
    _read_group_icon_decl() for group icons. Recognizes both

        var_name = "x"
        var_name: str = "x"

    so the two call sites can no longer disagree about which spelling
    counts.

    module_scope_only decides how deep to look. Diagnostics default to
    the whole tree, because a report is still useful when the line it
    points at sits inside an `if`/`try` block. A reader that wants the
    declared value must pass True: with the whole tree, an unrelated
    local variable of the same name inside a function would satisfy the
    lookup and be mistaken for the module-level declaration.

    `value` is the literal when the right-hand side is a constant,
    otherwise None. Returns (None, None) when the file is unreadable,
    has a syntax error, or the name is never assigned.
    """
    if not module_path or not os.path.isfile(module_path):
        return None, None
    tree = _get_cached_ast(module_path)
    if tree is None:
        return None, None

    nodes = tree.body if module_scope_only else ast.walk(tree)
    for node in nodes:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = (
            node.targets if isinstance(node, ast.Assign)
            else [node.target]
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id == var_name:
                value = (
                    node.value.value
                    if isinstance(node.value, ast.Constant)
                    else None
                )
                return node.lineno, value
    return None, None


def find_assignment_line(module_path, var_name):
    """Return the line number of the `var_name` declaration.

    Thin wrapper over _find_module_assignment() so diagnostics and the
    group-icon reader share one definition of "declared". Best effort:
    returns None if the file is unreadable, has a syntax error, or the
    assignment cannot be located.
    """
    line, _value = _find_module_assignment(module_path, var_name)
    return line


def find_class_line(module_path, class_name):
    """Return the line of `class class_name:` in module_path."""
    if not module_path or not os.path.isfile(module_path):
        return None
    tree = _get_cached_ast(module_path)
    if tree is None:
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node.lineno
    return None


def clear_source_caches():
    """Drop the AST cache (called on hot reload / teardown)."""
    _ast_cache.clear_all()


# ============================================================
# Discovery
# ============================================================
def discover_tools(package_name, package_path):
    """Walk the tools/ subtree and rebuild _TOOL_REGISTRY.

    Behavior is the direct move of the former single-module discovery
    loop (T10 step 2): same walk, same issue records, same skip rules.
    The only change is that the compatibility judgement now runs through
    compat.check_compatibility() and the result is written into the
    record's compatible / incompatible_reason / status fields.
    """
    # The reporting helpers live in core/diagnostics.py (T13); imported
    # here because diagnostics imports this module at module level for
    # the AST helpers, so a module-level import would be a cycle.
    from .diagnostics import _report_diagnostic, _report_issue

    _state.registration_issues.clear()
    new_registry = {}

    if not package_path:
        _state.registration_issues.append({
            "type": "import_failed",
            "tool_id": "",
            "paths": [package_name],
            "error": "package __path__ is empty; no tools discovered",
        })
        _report_issue(
            f"[XNeko] package __path__ is empty for {package_name}; "
            f"skipping discovery"
        )
        _TOOL_REGISTRY.clear()
        _invalidate_tool_id_index()
        return

    # Discovery walks only tools/ (P2-1). Walking the whole add-on root
    # used to import common/ and preferences/ too, and any module there
    # that happened to expose a truthy `classes` was mistaken for a tool.
    tools_root = os.path.join(package_path[0], "tools")
    if not os.path.isdir(tools_root):
        _state.registration_issues.append({
            "type": "import_failed",
            "tool_id": "",
            "paths": [tools_root],
            "error": "tools directory not found; no tools discovered",
        })
        _report_issue(
            f"[XNeko] tools directory not found: {tools_root}; "
            f"skipping discovery"
        )
        _TOOL_REGISTRY.clear()
        _invalidate_tool_id_index()
        return

    prefix = f"{package_name}.tools."
    for info in pkgutil.walk_packages([tools_root], prefix=prefix):
        short = info.name.rsplit(".", 1)[-1]
        if short.startswith("_"):
            continue

        try:
            module = importlib.import_module(info.name)
        except Exception as e:
            _state.registration_issues.append({
                "type": "import_failed",
                "tool_id": "",
                "paths": [info.name],
                "error": str(e),
            })

            # Extract the failing frame inside the tool module from
            # the import traceback, so the report can point at it.
            failed_file = None
            failed_line = None
            tb = getattr(e, "__traceback__", None)
            while tb is not None:
                fname = tb.tb_frame.f_code.co_filename
                if os.path.isfile(fname) and tools_root in fname:
                    failed_file = fname
                    failed_line = tb.tb_lineno
                tb = tb.tb_next

            _report_diagnostic(
                f"[XNeko] import failed {info.name}: {e}",
                "tool module import failed",
                exc=e,
                extra={
                    "module": info.name,
                    "file": failed_file or info.name,
                    "line": failed_line,
                },
            )
            continue

        # T16: classes may be empty -- a tool with only preferences (or
        # only hooks) is valid. The gate is now "declares nothing at
        # all": a module with neither classes nor tool_id (a package
        # __init__.py, a helper module) is skipped exactly as before.
        classes = getattr(module, "classes", None)
        if not classes:
            classes = ()

        tool_id = get_tool_id(module)
        if not classes and not tool_id:
            continue
        module_path = getattr(module, "__file__", info.name)

        if not tool_id:
            _state.registration_issues.append({
                "type": "missing_tool_id",
                "tool_id": "",
                "paths": [module_path],
            })
            _report_issue(
                f"[XNeko] Module missing required tool_id: {module_path}. "
                f"Skipped."
            )
            continue

        if not is_valid_tool_id(tool_id):
            _state.registration_issues.append({
                "type": "invalid_tool_id",
                "tool_id": tool_id,
                "paths": [module_path],
            })
            _report_issue(
                f"[XNeko] Invalid tool_id: '{tool_id}' in {module_path}. "
                f"Only lowercase letters, digits, and underscores are "
                f"allowed. Skipped."
            )
            continue

        rel = info.name[len(prefix):]
        rel_parts = rel.split(".")
        dir_parts = rel_parts[:-1]

        # With the walk rooted at tools/, dir_parts no longer carries a
        # leading "tools" segment: "node_tools.rainbow_noodle" yields
        # group_id "node_tools.rainbow_noodle" directly (P2-1).
        group_id = ".".join(dir_parts)

        if dir_parts:
            group_path = os.path.join(tools_root, *dir_parts)
        else:
            group_path = tools_root

        # Version bounds are cached on the tool record so they survive
        # tool unload (which sets module to None). The value stored is
        # the normalize_version() result (a 3-tuple of ints or None),
        # never a raw slice of the module attribute: a malformed
        # declaration such as blender_version_min = 4 would make the
        # raw list(min_v[:3]) raise TypeError here, dropping the whole
        # tool as invalid instead of recording it as version-incompatible
        # (P1-8). Normalization happens inside the guarded record build
        # below so a bad version field cannot abort the discovery loop.

        # ---- Build the tool record inside a try/except ----
        # Rationale: user-authored tool modules are untrusted. A single
        # malformed declaration (e.g. `classes = MyClass` instead of
        # `classes = (MyClass,)`) would otherwise raise here and abort
        # the whole addon registration. Isolating this block means one
        # bad tool is skipped while every other tool still loads.
        #
        # current_field tracks which declaration is being coerced so
        # the report can name it and locate the source line via AST.
        current_field = "?"
        min_v = None
        max_v = None

        try:
            current_field = "version_min"
            try:
                min_v = normalize_version(
                    getattr(module, "blender_version_min", None)
                )
            except (TypeError, ValueError):
                # A malformed version field must not drop the tool: the
                # record is built with None bounds and the compatibility
                # judgement below marks it "version incompatible" with
                # the reason (P1-8).
                min_v = None
            current_field = "version_max"
            try:
                max_v = normalize_version(
                    getattr(module, "blender_version_max", None)
                )
            except (TypeError, ValueError):
                max_v = None

            current_field = "classes"
            classes_seq = tuple(classes)

            current_field = "preference_classes"
            pref_classes_seq = tuple(
                getattr(module, "preference_classes", ())
            )

            current_field = "preference_props"
            pref_props_dict = dict(
                getattr(module, "preference_props", {})
            )

            current_field = "scene_props"
            scene_props_dict = dict(
                getattr(module, "scene_props", {})
            )

            # T10: the tool's declared contract. Malformed values are
            # treated as "declare nothing" (contract_version -> None,
            # required_capabilities -> ()) so the tool stays discoverable
            # and the judgement reports it; a bad declaration must never
            # abort the discovery loop.
            current_field = "contract_version"
            contract_version = getattr(module, "contract_version", None)
            try:
                if contract_version is not None:
                    contract_version = int(contract_version)
            except (TypeError, ValueError):
                contract_version = None

            current_field = "required_capabilities"
            raw_caps = getattr(module, "required_capabilities", ())
            try:
                required_caps = tuple(raw_caps)
            except TypeError:
                required_caps = ()

            new_registry[info.name] = ToolRecord(
                module_name=info.name,
                tool_id=tool_id,
                module=module,
                group_id=group_id,
                group_path=group_path,
                display_name=getattr(
                    module, "tool_name", short.replace("_", " ").title()
                ),
                enabled_by_default=getattr(
                    module, "tool_default_enabled", True
                ),
                classes=classes_seq,
                preference_classes=pref_classes_seq,
                preference_props=pref_props_dict,
                preferences_in_addon=getattr(
                    module, "preferences_in_addon", True
                ),
                draw_preferences=getattr(
                    module, "draw_preferences", None
                ),
                scene_props=scene_props_dict,
                on_load=getattr(module, "on_load", None),
                on_unload=getattr(module, "on_unload", None),

                # Persisted version bounds (module-independent). These
                # are the normalized 3-tuples computed above, so a
                # malformed declaration is recorded as None here and the
                # tool stays discoverable as incompatible (P1-8).
                version_min=list(min_v) if min_v else None,
                version_max=list(max_v) if max_v else None,

                contract_version=contract_version,
                required_capabilities=required_caps,
            )

            tool = new_registry[info.name]
            result = compat.check_compatibility(
                compat.probe_env(), tool
            )
            # T17: "compatible" means "may load" (is_compatible OR
            # untested). The status/support_level travel verbatim so the
            # UI can distinguish incompatible (red, disabled) from
            # untested (yellow warning) from fully compatible.
            tool["compatible"] = result.can_load
            tool["incompatible_reason"] = result.reason
            tool["compat_status"] = result.status
            tool["support_level"] = result.support_level
            tool["status"] = (
                INCOMPATIBLE if not result.can_load else DISCOVERED
            )
            if not result.can_load:
                print(f"[XNeko] {info.name}: {result.reason}")

            # ---- Tool id / file name convention check ----
            # Advisory lint, not a key-identity guard: get_short_id() no
            # longer derives a short id from the file name, so a tool
            # whose tool_id differs from its module file name still has
            # exactly one identity. Keeping them equal is still worth
            # warning about: tools/ is browsed by file name, and a
            # mismatch makes the preset key hard to find.
            if short != tool_id:
                _state.registration_issues.append({
                    "type": "tool_id_file_mismatch",
                    "tool_id": tool_id,
                    "paths": [module_path],
                    "error": (
                        f"tool_id '{tool_id}' differs from module "
                        f"file name '{short}'; the two are expected "
                        f"to match for readability, they no longer "
                        f"affect key identity"
                    ),
                })
                _report_issue(
                    f"[XNeko] {info.name}: tool_id '{tool_id}' "
                    f"does not match file name '{short}'"
                )
        except Exception as e:
            # Roll back any half-written entry, then record the issue
            # and move on to the next module.
            new_registry.pop(info.name, None)
            _state.registration_issues.append({
                "type": "invalid_declaration",
                "tool_id": tool_id,
                "paths": [module_path],
                "error": str(e),
            })
            # Locate the exact line the user wrote for this field.
            line = find_assignment_line(module_path, current_field)
            _report_diagnostic(
                f"[XNeko] Failed to build tool record for "
                f"{module_path}: {e}",
                f"tool declaration parse failed: {current_field}: {e}",
                exc=e,
                extra={
                    "module": info.name,
                    "tool_id": tool_id,
                    "file": module_path,
                    "field": current_field,
                    "line": line,
                },
            )
            continue

    _TOOL_REGISTRY.clear()
    _TOOL_REGISTRY.update(new_registry)
    _invalidate_tool_id_index()
