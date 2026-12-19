# core/discovery.py
# Tool discovery, source-location helpers, and version normalization.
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

    def refresh(self):
        """Drop every entry whose stamp no longer matches its file.

        Re-stats each cached file (one stat call per file) and removes
        entries whose (mtime_ns, size) changed; a missing file is
        dropped too. Returns the number of entries dropped.
        """
        dropped = 0
        for key, (stamp, _value) in list(self._data.items()):
            try:
                st = os.stat(key)
            except OSError:
                del self._data[key]
                dropped += 1
                continue
            if (st.st_mtime_ns, st.st_size) != stamp:
                del self._data[key]
                dropped += 1
        return dropped

    def clear_all(self):
        self._data.clear()


_CACHE_MISS = object()
_ast_cache = _FingerprintCache()


def _get_cached_ast(module_path):
    """Return an ast.Module for module_path, or None when unavailable.

    The parsed tree is cached keyed by (st_mtime_ns, st_size), so
    repeated lookups of an unchanged file hit the cache instead of
    re-reading and re-parsing. A file that is missing, unreadable, or
    fails to parse is not cached, so the next call retries it.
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

    so both call sites agree on which spelling counts.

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


# ============================================================
# Static metadata read (AST; no import)
# ============================================================
# Discovery reads the tool's declared metadata from the module source
# instead of importing the module, so a disabled tool is never executed
# and never enters sys.modules. Every field is read as a module-scope
# literal; a field that cannot be read statically marks the tool for a
# fallback import (see _read_module_metadata).
_STATIC_METADATA_FIELDS = (
    "tool_id",
    "tool_name",
    "tool_default_enabled",
    "blender_version_min",
    "blender_version_max",
    "contract_version",
    "required_capabilities",
)


def _ast_literal_value(node):
    """Return the literal value of an AST expression, or None.

    Handles constants (str/int/bool/None), tuples, lists, dicts, sets
    and negative numbers. Anything else -- calls, f-strings (JoinedStr),
    names, comprehensions -- is dynamic and reads as None so the caller
    can fall back to import.
    """
    if isinstance(node, ast.JoinedStr):
        return None
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


def _static_name_assigned(tree, name):
    """True when `name` is assigned at module scope (any value kind).

    Unlike _static_name_value (which only reports literal values), this
    answers "does the module declare this name at all". It lets the
    metadata reader distinguish an undeclared tool_name (fine: the
    filename-derived default is used, no fallback) from a declared but
    non-literal tool_name (the value must be read from the imported
    module, so discovery falls back to import).
    """
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return True
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) \
                    and node.target.id == name:
                return True
    return False


def _static_name_value(tree, name):
    """Return (literal_value, found) for a module-scope `name` assignment.

    Only plain module-level ``name = <literal>`` and
    ``name: T = <literal>`` count. A value assigned inside a function
    or a class body, or assigned a non-literal expression (a call, an
    f-string, a name), is treated as absent: the caller falls back to
    import rather than guess. ``found`` is True only when the value
    itself was read as a literal.
    """
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    value = _ast_literal_value(node.value)
                    return value, value is not None
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) \
                    and node.target.id == name:
                value = _ast_literal_value(node.value)
                return value, value is not None
    return None, False


def _init_declares_tool_id(init_file):
    """True when a package's __init__.py statically declares a tool_id.

    Distinguishes a tool package (rainbow_noodle: its __init__.py is the
    tool module and its siblings are helpers, not candidates) from a
    group package (bone_tools: a container whose files are the tools).
    Reads only the AST; no import, so a disabled tool stays unimported.
    """
    tree = _get_cached_ast(init_file)
    if tree is None:
        return False
    value, found = _static_name_value(tree, "tool_id")
    return found and isinstance(value, str) and bool(value)


def _init_declares_register(init_file):
    """True when a package's __init__.py defines a module-level register().

    A finished standalone add-on ships as a package (__init__.py plus
    operator/panel modules) and its entry point is register(). Treating
    such a package as the tool itself is what lets it be hosted with no
    metadata edit: the framework calls that register() in delegated mode.

    Without this test the walk would descend into the package and
    treat every helper module as a separate tool: the parent's
    register() registers the same classes again, which fails
    permanently.

    Group packages (tools/bone_tools/) never define register(): their
    __init__.py is a marker that may carry group_icon, so the two kinds
    are distinguishable without asking the author for anything.
    """
    tree = _get_cached_ast(init_file)
    if tree is None:
        return False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "register":
            return True
    return False


def _hosts_whole_package(init_file):
    """True when this package is itself the tool, not a group folder.

    Either signal is enough:
      * a literal tool_id -- the author declared "this package is a tool"
        and static discovery works for it;
      * a module-level register() -- the package is a standard add-on,
        hosted as one tool through its own entry point.
    """
    return (
        _init_declares_tool_id(init_file)
        or _init_declares_register(init_file)
    )


def _static_bl_info_name(tree):
    """Return bl_info["name"] from the source, or None.

    A standard add-on already carries the name its author chose in
    bl_info, which is a dict literal, so the display name can be read
    without a second declaration (tool_name) and without importing the
    module. Nothing else from bl_info is used: Blender's own metadata
    wins wherever it exists.
    """
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Name) or target.id != "bl_info":
                continue
            try:
                value = ast.literal_eval(node.value)
            except Exception:
                return None
            if isinstance(value, dict):
                name = value.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
            return None
    return None


def _static_bl_info_blender(tree):
    """Return bl_info["blender"] from the source, or None.

    The version-floor counterpart of _static_bl_info_name(): a hosted
    add-on that writes its floor in bl_info["blender"] keeps that floor
    once hosted, without importing the module. A module-level
    blender_version_min still wins when both exist; the value is read
    raw here and normalized by the caller (a malformed declaration
    follows the same path as a malformed module-level one).
    """
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Name) or target.id != "bl_info":
                continue
            try:
                value = ast.literal_eval(node.value)
            except Exception:
                return None
            if isinstance(value, dict):
                blender = value.get("blender")
                if isinstance(blender, (tuple, list)) and blender:
                    return tuple(blender)
            return None
    return None


def _bl_info_blender_of(module):
    """Live-module counterpart of _static_bl_info_blender(), fallback path."""
    try:
        bl_info = getattr(module, "bl_info", None)
    except Exception:
        return None
    if isinstance(bl_info, dict):
        blender = bl_info.get("blender")
        if isinstance(blender, (tuple, list)) and blender:
            return tuple(blender)
    return None


def _bl_info_name_of(module):
    """Live-module counterpart of _static_bl_info_name(), fallback path."""
    try:
        bl_info = getattr(module, "bl_info", None)
    except Exception:
        return None
    if isinstance(bl_info, dict):
        name = bl_info.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _display_name(meta, short):
    """Display name precedence: tool_name, bl_info["name"], file name.

    A hosted add-on keeps the name it already had; a tool that declares
    tool_name still wins, and a bare module still degrades to its file
    name in Title Case.
    """
    for key in ("tool_name", "bl_info_name"):
        name = meta.get(key)
        if isinstance(name, str) and name.strip():
            return name.strip()
    return short.replace("_", " ").title()


def _static_module_metadata(module_path, module_name):
    """Return the module's declared metadata from AST, or None.

    Reads tool_id / tool_name / tool_default_enabled / version bounds /
    classes-presence / register-presence without importing the module.
    Returns None when the source cannot be read or parsed, or when a
    key field (tool_id) is not statically readable -- callers then
    import the module (fallback path) and read the metadata from the
    live module.

    The classes field only needs a presence answer: a module that
    assigns ``classes = (...anything...)`` declares classes. The actual
    class objects are only obtainable from the imported module, and
    load_tool() refills tool["classes"] on import anyway.
    """
    tree = _get_cached_ast(module_path)
    if tree is None:
        return None

    result = {}
    for field in _STATIC_METADATA_FIELDS:
        value, found = _static_name_value(tree, field)
        if found:
            result[field] = value
        elif field in ("tool_name",) and _static_name_assigned(tree, field):
            # The name is declared but not as a literal (a call, an
            # f-string, a concatenation): its real value only exists on
            # the imported module, so discovery falls back to import.
            result[field] = _DYNAMIC
        else:
            result[field] = _MISSING

    has_classes = False
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = (
                node.targets if isinstance(node, ast.Assign)
                else [node.target]
            )
            for target in targets:
                if isinstance(target, ast.Name) and target.id == "classes":
                    has_classes = True
                    break
            if has_classes:
                break
    result["has_classes"] = has_classes

    has_register = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "register":
            has_register = True
            break
    result["has_register"] = has_register

    result["bl_info_name"] = _static_bl_info_name(tree)
    result["bl_info_blender"] = _static_bl_info_blender(tree)

    # Version-floor precedence (task F06): a module-level
    # blender_version_min wins; a hosted add-on that writes its floor
    # in bl_info["blender"] is honored only when no module-level
    # declaration exists. The merged value stays in the
    # blender_version_min key so discover_tools' normalizer and the
    # compatibility judgement are unchanged.
    if result.get("blender_version_min") is _MISSING:
        result["blender_version_min"] = result.get("bl_info_blender")

    tool_id = result.get("tool_id")
    if tool_id is _MISSING or not isinstance(tool_id, str) \
            or not tool_id:
        return None
    # A tool_name declared as a non-literal (a call, an f-string, a
    # concatenation) cannot be trusted from the source; fall back to
    # importing the module so the live value is read. This is also the
    # acceptance path for dynamic metadata: the tool stays discoverable
    # and a notice is recorded. An undeclared tool_name (_MISSING) is
    # fine -- the filename-derived default is used -- and is not a
    # fallback reason.
    if result.get("tool_name") is _DYNAMIC:
        return None
    return result


# Sentinel for "field not statically readable". A module may legitimately
# declare a field as None (e.g. tool_default_enabled = None reads as
# falsy), so the absence marker must be distinct from None.
_MISSING = object()

# Sentinel for "field declared but not as a literal". Its real value
# exists only on the imported module, so discovery falls back to import.
_DYNAMIC = object()


def _record_invalid_contract_field(
        module_name, module_path, tool_id, field, value, expected):
    """Record an invalid_declaration issue for a contract field.

    A malformed contract_version / required_capabilities declaration is
    an authoring error: the tool is treated as undeclared for that field
    and every other tool is unaffected. The issue is an error so the
    preferences red box names the failing tool.
    """
    from .diagnostics import _report_issue, _set_issue_severity
    issue = {
        "type": "invalid_declaration",
        "tool_id": tool_id,
        "paths": [module_path or module_name],
        "error": (
            f"invalid {field} declaration {value!r}; {expected}; "
            f"field treated as undeclared"
        ),
    }
    _set_issue_severity(issue)
    _state.registration_issues.append(issue)
    _report_issue(
        "invalid tool contract declaration",
        extra={
            "type": "invalid_declaration",
            "module": module_name,
            "tool_id": tool_id,
            "file": module_path or module_name,
            "field": field,
            "value": repr(value),
            "effect": (
                f"{field} treated as undeclared; tool still discoverable"
            ),
        },
    )


def _read_module_metadata(module_name, module_path):
    """Read a candidate module's metadata, importing it when needed.

    Returns (metadata_dict, used_import, error). The static path never
    executes the module; the fallback path imports it (once) and reads
    the live attributes, which is how tools whose metadata is computed
    at runtime (e.g. ``tool_name = f(...)``) stay discoverable. When
    the fallback import itself raises, the exception is returned as
    ``error`` so the caller can locate and report it.
    """
    meta = _static_module_metadata(module_path, module_name)
    if meta is not None:
        return meta, False, None

    # Static read failed: record a notice through the reports channel
    # (the task-05 two-channel classification owns the reporting; the
    # notice is a tool-level report, not a bare print).
    from .diagnostics import _report_diagnostic, _set_issue_severity
    _report_diagnostic(
        "tool metadata not statically readable; imported module",
        extra={
            "module": module_name,
            "file": module_path,
            "effect": (
                "dynamic metadata is supported via the fallback import; "
                "module-level literals are faster at startup"
            ),
        },
    )

    try:
        module = importlib.import_module(module_name)
    except Exception as e:
        return None, True, e
    classes = getattr(module, "classes", ()) or ()
    has_register = callable(getattr(module, "register", None))
    tool_id = get_tool_id(module)

    # The fallback also leaves a durable registration issue, the same
    # shape missing_tool_id / load_failed use, so the preference panel
    # keeps a red row even when the reports log has rotated away.
    # Only a real tool records one: a group package also reaches this
    # branch (no tool_id in its __init__.py) and a healthy install must
    # stay free of red rows.
    if isinstance(tool_id, str) and tool_id:
        _state.registration_issues.append({
            "type": "metadata_fallback",
            "tool_id": tool_id,
            "paths": [module_path],
        })
        _set_issue_severity(_state.registration_issues[-1])

    # Version-floor precedence (task F06): a module-level
    # blender_version_min wins; a hosted add-on that writes its floor
    # in bl_info["blender"] is honored only when no module-level
    # declaration exists.
    module_min = getattr(module, "blender_version_min", None)
    bl_info_min = _bl_info_blender_of(module)
    meta = {
        "tool_id": tool_id,
        "tool_name": getattr(module, "tool_name", None),
        "tool_default_enabled": getattr(
            module, "tool_default_enabled", True),
        "blender_version_min": (
            module_min if module_min is not None else bl_info_min
        ),
        "blender_version_max": getattr(
            module, "blender_version_max", None),
        "contract_version": getattr(module, "contract_version", None),
        "required_capabilities": getattr(
            module, "required_capabilities", ()),
        "has_classes": bool(classes),
        "has_register": has_register,
        "bl_info_name": _bl_info_name_of(module),
        "bl_info_blender": bl_info_min,
    }
    return meta, True, None


def _locate_import_failure(exc, tools_root):
    """Return (file, lineno) of the deepest frame inside tools_root."""
    failed_file = None
    failed_line = None
    tb = getattr(exc, "__traceback__", None)
    while tb is not None:
        fname = tb.tb_frame.f_code.co_filename
        if os.path.isfile(fname) and tools_root in fname:
            failed_file = fname
            failed_line = tb.tb_lineno
        tb = tb.tb_next
    return failed_file, failed_line


def static_preference_props(module_path):
    """Rebuild the module's preference_props dict from AST, or None.

    The G5 static parse: a disabled tool must not be imported at
    startup, yet its preference PG needs the declared property objects.
    Every tool in this add-on declares preference_props as a module-level
    dict whose values are bpy.props.XxxProperty(...) calls, so the dict
    can be rebuilt without executing the module.

    Returns a dict {local_name: bpy.props factory callable} when every
    value is a statically rebuildable call, or None when any value is
    not (a lambda, a name reference like items=THEMES, an f-string, ...).
    The caller then decides: import the module (allowed for enabled
    tools) or leave the tool without a PG (disabled tools).

    A property call is rebuildable when:
      * the function is a plain Name / Attribute resolved to bpy.props
        (e.g. ``BoolProperty`` or ``bpy.props.BoolProperty``), and
      * every keyword argument is a literal or a plain module-level name
        bound to a literal (e.g. ``items=THEMES`` where THEMES is a
        module-level tuple literal), and no positional args carry a
        function reference.

    ``update=`` / ``poll=`` callables cannot be recreated statically; a
    preference_props that uses them is not rebuildable and reads None.
    """
    if not module_path or not os.path.isfile(module_path):
        return None
    tree = _get_cached_ast(module_path)
    if tree is None:
        return None

    # Module-level name -> literal value (for items=THEMES references).
    module_names = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            value = _ast_literal_value(node.value)
            if value is not None or node.value is not None:
                module_names[target.id] = value

    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if not (isinstance(target, ast.Name)
                    and target.id == "preference_props"):
                continue
            if not isinstance(node.value, ast.Dict):
                return None
            return _rebuild_prop_dict(node.value, module_names)
    return None


def _rebuild_prop_dict(dict_node, module_names):
    """Rebuild a preference_props dict literal into {name: factory}."""
    import bpy.props as _bpy_props

    out = {}
    for key_node, value_node in zip(dict_node.keys, dict_node.values):
        if not (isinstance(key_node, ast.Constant)
                and isinstance(key_node.value, str)):
            return None
        key = key_node.value

        # The factory call: BoolProperty(...) or bpy.props.BoolProperty(...)
        if not isinstance(value_node, ast.Call):
            return None
        func = value_node.func
        if isinstance(func, ast.Name):
            factory_name = func.id
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            factory_name = func.attr
        else:
            return None
        factory = getattr(_bpy_props, factory_name, None)
        if not callable(factory):
            return None

        # Every positional / keyword arg must be a literal or a plain
        # module-level name bound to a literal. A callable (update=,
        # poll=) cannot be recreated statically.
        kwargs = {}
        try:
            for arg in value_node.args:
                if arg is not None:
                    return None
            for kw in value_node.keywords:
                if kw.arg is None:
                    return None
                val = _literal_or_module_name(kw.value, module_names)
                if val is _STATIC_UNRESOLVABLE:
                    return None
                kwargs[kw.arg] = val
        except Exception:
            return None

        try:
            out[key] = factory(**kwargs)
        except Exception:
            return None
    return out


_STATIC_UNRESOLVABLE = object()


def _literal_or_module_name(node, module_names):
    """Return the literal value of an AST expression or a module-level
    name reference, or _STATIC_UNRESOLVABLE."""
    if isinstance(node, ast.Name):
        if node.id in module_names:
            return module_names[node.id]
        return _STATIC_UNRESOLVABLE
    value = _ast_literal_value(node)
    if value is None:
        return _STATIC_UNRESOLVABLE
    return value


def clear_source_caches():
    """Force-drop the whole AST cache (tests / teardown use this).

    Discovery itself calls refresh_source_caches() so unchanged files
    keep their parsed tree; this is the optional full clear.
    """
    _ast_cache.clear_all()


# ============================================================
# Discovery
# ============================================================
def discover_tools(package_name, package_path):
    """Walk the tools/ subtree and rebuild _TOOL_REGISTRY.

    Each candidate is walked, read and recorded with the same skip
    rules; the compatibility judgement runs through
    compat.check_compatibility() and its result is written into the
    record's compatible / incompatible_reason / status fields.
    """
    # The reporting helpers live in core/diagnostics.py; imported
    # here because diagnostics imports this module at module level for
    # the AST helpers, so a module-level import would be a cycle.
    from .diagnostics import (
        _report_diagnostic, _report_issue, _set_issue_severity,
    )

    # load_failed / collision issues survive a rediscovery so the
    # preferences red box keeps naming a failing tool across a hot
    # reload; the next successful load of the tool clears its failure.
    kept = [
        i for i in _state.registration_issues
        if i.get("type") in ("load_failed", "collision")
    ]
    _state.registration_issues.clear()
    _state.registration_issues.extend(kept)
    new_registry = {}

    if not package_path:
        _state.registration_issues.append({
            "type": "import_failed",
            "tool_id": "",
            "paths": [package_name],
            "error": "package __path__ is empty; no tools discovered",
        })
        _set_issue_severity(_state.registration_issues[-1])
        _report_issue(
            "package __path__ is empty",
            extra={
                "type": "import_failed",
                "package": package_name,
                "effect": "no tools discovered; registry cleared",
            },
        )
        _TOOL_REGISTRY.clear()
        _invalidate_tool_id_index()
        return

    # Discovery walks only tools/. Walking the whole add-on root would
    # import common/ and preferences/ too, and any module there that
    # happened to expose a truthy `classes` would be mistaken for a tool.
    tools_root = os.path.join(package_path[0], "tools")
    if not os.path.isdir(tools_root):
        _state.registration_issues.append({
            "type": "import_failed",
            "tool_id": "",
            "paths": [tools_root],
            "error": "tools directory not found; no tools discovered",
        })
        _set_issue_severity(_state.registration_issues[-1])
        _report_issue(
            "tools directory not found",
            extra={
                "type": "import_failed",
                "path": tools_root,
                "effect": "no tools discovered; registry cleared",
            },
        )
        _TOOL_REGISTRY.clear()
        _invalidate_tool_id_index()
        return

    prefix = f"{package_name}.tools."
    env = compat.probe_env()

    # Walk the filesystem directly instead of using walk_packages:
    # walk_packages imports every package it descends into, which would
    # put a package-style tool (e.g. rainbow_noodle) into sys.modules at
    # discovery time even when it is disabled. The acceptance for static
    # discovery is that a disabled tool is never imported, so the walk
    # must not execute anything.
    candidates = []

    def _walk_dir(directory, rel_dir):
        entries = sorted(os.listdir(directory))
        for entry in entries:
            if entry.startswith("_") or entry == "__pycache__":
                continue
            path = os.path.join(directory, entry)
            if os.path.isdir(path):
                rel = f"{rel_dir}.{entry}" if rel_dir else entry
                init_file = os.path.join(path, "__init__.py")
                # A directory with __init__.py is a package and a
                # candidate itself. A package that declares tool_id in
                # its __init__.py is a tool package (e.g. rainbow_noodle):
                # its submodules are helpers and are NOT walked, because
                # importing them would also import the parent tool module,
                # defeating static discovery. A group package (bone_tools)
                # has no tool_id, so its files are the tools and are walked.
                if os.path.isfile(init_file):
                    candidates.append((f"{prefix}{rel}", init_file))
                    if _hosts_whole_package(init_file):
                        # The package is the tool; its siblings are
                        # helpers. Without this a finished add-on would
                        # be split into one row per module.
                        if not _init_declares_tool_id(init_file):
                            _report_diagnostic(
                                "hosted add-on package has no literal tool_id",
                                extra={
                                    "module": f"{prefix}{rel}",
                                    "file": init_file,
                                    "hint": (
                                        "hosted as one tool through its "
                                        "register(); add a literal tool_id to "
                                        "make discovery static and the preset "
                                        "key stable"
                                    ),
                                },
                            )
                    else:
                        _walk_dir(path, rel)
                else:
                    _walk_dir(path, rel)
            elif entry.endswith(".py"):
                rel = f"{rel_dir}.{entry[:-3]}" if rel_dir else entry[:-3]
                candidates.append((f"{prefix}{rel}", path))

    _walk_dir(tools_root, "")

    # Tool ids seen earlier in this walk, explicit or derived. A derived
    # id that collides with one of these gets the group prefix (the
    # registry-wide collision check still runs afterwards, so a derived
    # id colliding with an explicit id from a later module is handled
    # there).
    used_ids = set()

    for module_name, module_path in candidates:
        short = module_name.rsplit(".", 1)[-1]
        if short.startswith("_"):
            continue

        # Static metadata read: no import, so a disabled tool never
        # executes and never enters sys.modules. A module whose source
        # cannot be read, or whose tool_id is not a static literal,
        # falls back to a real import below; a tool is only lost when
        # the fallback import itself raises.
        meta, _used_import, import_error = _read_module_metadata(
            module_name, module_path,
        )
        if import_error is not None:
            # The issue record carries the file/line of the frame inside
            # the tool module that raised, so the red box and the console
            # line point at the tool code, not at the import machinery.
            failed_file, failed_line = _locate_import_failure(
                import_error, tools_root,
            )
            _state.registration_issues.append({
                "type": "import_failed",
                "tool_id": "",
                "paths": [module_name],
                "file": failed_file or module_path,
                "line": failed_line,
                "error": str(import_error),
            })
            _set_issue_severity(_state.registration_issues[-1])
            _report_issue(
                "tool module import failed",
                extra={
                    "type": "import_failed",
                    "tool_id": "",
                    "paths": [module_name],
                    "file": failed_file or module_path,
                    "line": failed_line,
                    "error": str(import_error),
                },
                exc=import_error,
            )
            continue

        if meta is None:
            continue

        # classes may be empty -- a tool with only preferences (or
        # only hooks) is valid. A callable register() counts as a tool
        # declaration too (dual-mode: a standard add-on module may
        # declare no classes and no tool_id and still be loadable
        # through its register() entry point). The gate is: a module
        # with neither classes nor tool_id nor register (a package
        # __init__.py, a helper module) is skipped.
        classes = meta.get("has_classes")
        tool_id = meta.get("tool_id")
        has_register = meta.get("has_register")
        if not classes and not tool_id and not has_register:
            continue

        # The static path has no module object; the fallback path left
        # the imported module in sys.modules (load_tool reuses it), so
        # the record is created module-less either way. The record's
        # module / classes / preference_props / scene_props / hooks are
        # refilled by load_tool() on first load.
        #
        # tool_id derivation: a standard add-on is not expected to know
        # about tool_id. The module short name is used instead (a
        # package tool contributes its package name, e.g.
        # tools/mesh_tools/clean_groups.py -> clean_groups). The
        # derived id must still pass the [a-z0-9_]+ gate; an invalid
        # module name is reported as invalid_tool_id, not silently
        # dropped. A collision with a tool_id seen earlier in this walk
        # gets the group name prefixed (node_tools_rainbow_noodle);
        # another collision falls through to the registry-wide
        # collision rule (both tools are removed and reported).
        if not tool_id:
            tool_id = short
            if tool_id in used_ids:
                group_prefix = (
                    module_name[len(prefix):]
                    .rsplit(".", 1)[0]
                    .replace(".", "_")
                )
                tool_id = f"{group_prefix}_{tool_id}"
        if not is_valid_tool_id(tool_id):
            _state.registration_issues.append({
                "type": "invalid_tool_id",
                "tool_id": tool_id,
                "paths": [module_path or module_name],
            })
            _set_issue_severity(_state.registration_issues[-1])
            _report_issue(
                "invalid tool_id declared",
                extra={
                    "type": "invalid_tool_id",
                    "module": module_name,
                    "tool_id": tool_id,
                    "file": module_path or module_name,
                    "effect": (
                        "only lowercase letters, digits and underscores "
                        "are allowed; tool skipped"
                    ),
                },
            )
            continue
        used_ids.add(tool_id)

        rel = module_name[len(prefix):]
        rel_parts = rel.split(".")
        dir_parts = rel_parts[:-1]

        # dir_parts excludes the module itself, so the group id is the
        # tool's parent folder path under tools/: the package
        # "node_tools.rainbow_noodle" yields "node_tools", and a module
        # sitting directly in tools/ yields "".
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
        # tool as invalid instead of recording it as version-incompatible.
        # Normalization happens inside the guarded record build below so
        # a bad version field cannot abort the discovery loop.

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
                    meta.get("blender_version_min")
                )
            except (TypeError, ValueError):
                # A malformed version field must not drop the tool: the
                # record is built with None bounds and the compatibility
                # judgement below marks it "version incompatible" with
                # the reason.
                min_v = None
            current_field = "version_max"
            try:
                max_v = normalize_version(
                    meta.get("blender_version_max")
                )
            except (TypeError, ValueError):
                max_v = None

            # The compatibility contract fields. A malformed declaration
            # is recorded as an error issue and treated as undeclared,
            # so the tool stays discoverable and every other tool is
            # unaffected.
            contract_version = meta.get("contract_version")
            if contract_version is _MISSING:
                contract_version = None
            elif contract_version is not None \
                    and type(contract_version) is not int:
                _record_invalid_contract_field(
                    module_name, module_path, tool_id,
                    "contract_version", contract_version,
                    "must be an int or None",
                )
                contract_version = None

            required_capabilities = meta.get("required_capabilities")
            if required_capabilities is _MISSING:
                required_capabilities = ()
            elif not isinstance(required_capabilities, tuple) \
                    or not all(
                        isinstance(cap, str)
                        for cap in required_capabilities
                    ):
                _record_invalid_contract_field(
                    module_name, module_path, tool_id,
                    "required_capabilities", required_capabilities,
                    "must be a tuple of strings",
                )
                required_capabilities = ()

            new_registry[module_name] = ToolRecord(
                module_name=module_name,
                tool_id=tool_id,
                module=None,
                group_id=group_id,
                group_path=group_path,
                display_name=_display_name(meta, short),
                enabled_by_default=bool(
                    meta.get("tool_default_enabled", True)
                ),
                classes=(),
                preference_props={},
                draw_preferences=None,
                scene_props={},
                on_load=None,
                on_unload=None,

                # Persisted version bounds (module-independent). These
                # are the normalized 3-tuples computed above, so a
                # malformed declaration is recorded as None here and the
                # tool stays discoverable as incompatible.
                version_min=list(min_v) if min_v else None,
                version_max=list(max_v) if max_v else None,

                contract_version=contract_version,
                required_capabilities=required_capabilities,
            )

            tool = new_registry[module_name]
            result = compat.check_compatibility(env, tool)
            # "compatible" means "may load" (is_compatible OR untested).
            # The status/support_level travel verbatim so the UI can
            # distinguish incompatible (red, disabled) from untested
            # (yellow warning) from fully compatible.
            tool["compatible"] = result.can_load
            tool["incompatible_reason"] = result.reason
            tool["compat_status"] = result.status
            tool["support_level"] = result.support_level
            tool["status"] = (
                INCOMPATIBLE if not result.can_load else DISCOVERED
            )
            if not result.can_load:
                _report_diagnostic(
                    "tool incompatible with this Blender",
                    extra={
                        "module": module_name,
                        "tool_id": tool_id,
                        "reason": result.reason,
                    },
                )

            # ---- Tool id / file name convention check ----
            # Advisory lint, not a key-identity guard: tool_id is the
            # only identity, resolved through the tool_id index, so a
            # tool whose tool_id differs from its module file name still
            # has exactly one identity. Keeping them equal is still worth
            # warning about: tools/ is browsed by file name, and a
            # mismatch makes the preset key hard to find.
            if short != tool_id:
                _state.registration_issues.append({
                    "type": "tool_id_file_mismatch",
                    "tool_id": tool_id,
                    "paths": [module_path or module_name],
                    "error": (
                        f"tool_id '{tool_id}' differs from module "
                        f"file name '{short}'; the two are expected "
                        f"to match for readability; key identity is "
                        f"unaffected"
                    ),
                })
                _set_issue_severity(_state.registration_issues[-1])
                _report_issue(
                    "tool_id differs from module file name",
                    extra={
                        "type": "tool_id_file_mismatch",
                        "module": module_name,
                        "tool_id": tool_id,
                        "file_name": short,
                        "effect": "advisory; key identity is unaffected",
                    },
                )
        except Exception as e:
            # Roll back any half-written entry, then record the issue
            # and move on to the next module.
            new_registry.pop(module_name, None)
            _state.registration_issues.append({
                "type": "invalid_declaration",
                "tool_id": tool_id,
                "paths": [module_path or module_name],
                "error": str(e),
            })
            _set_issue_severity(_state.registration_issues[-1])
            # Locate the exact line the user wrote for this field.
            line = find_assignment_line(module_path, current_field)
            _report_diagnostic(
                "tool declaration parse failed",
                exc=e,
                extra={
                    "module": module_name,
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
