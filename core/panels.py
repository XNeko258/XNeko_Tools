# core/panels.py
# Group panels, tool-panel mounting and the N-panel category refresh.
#
# This module owns every piece of panel logic: the dynamic group panel
# classes (creation / registration / unregistration), the attach pass
# that mounts tool panels onto their group, and the category-refresh
# pass. The registration-issue drawing helpers live in core/diagnostics.py
# and are imported here; nothing is defined in two places.
#
# Mount semantics: a delegated tool may declare tool_panel_mode (a
# module-level literal "mount" or "keep"); "keep" leaves every panel
# attribute as the author wrote it. Otherwise an author-declared
# bl_category / bl_parent_id / DEFAULT_CLOSED is kept as written; each
# of the three is only assigned when the class does not declare it.
# Group visibility is derived from the tool registry: a group panel is
# visible as soon as at least one tool in that group has status LOADED.
# There is deliberately no side counter: a tool that failed to load
# (status FAILED/UNLOADED) simply does not count, so one failed sibling
# never hides the group.
#
# The category-refresh implementation lives here (not in preferences):
# dependency direction stays core <- preferences. The configured
# panel_category is read from FrameworkState (written by the preferences
# module when the preference changes), never imported from preferences.

import bpy

from .state import (
    state,
    _TOOL_REGISTRY,
    _GROUP_PANELS,
    _GROUP_PANEL_CLASSES,
    PACKAGE,
    LOADED,
    DEFAULT_CATEGORY,
)
from .discovery import (
    find_class_line,
    _get_cached_ast,
    _static_name_value,
)
from .diagnostics import (
    _report_diagnostic,
    _set_issue_severity,
    draw_npanel_registration_warning,
    SEVERITY_ADVISORY,
)

__xneko_framework__ = True


# ============================================================
# Tool panel mount mode
# ============================================================
# A delegated tool (a callable register()) declares how its panels are
# hosted. "mount" (the default) moves every panel under the group
# panel: bl_category is forced onto the group's tab, bl_parent_id is
# filled, DEFAULT_CLOSED is added. "keep" leaves the author's panel
# attributes untouched. Plain tool modules (no register()) have no
# switch; the framework never overrides their panels either way.
TOOL_PANEL_MODE_MOUNT = "mount"
TOOL_PANEL_MODE_KEEP = "keep"
DEFAULT_TOOL_PANEL_MODE = TOOL_PANEL_MODE_MOUNT


# ============================================================
# Group panels
# ============================================================
# The group panel tables live in core/state.py (_GROUP_PANELS /
# _GROUP_PANEL_CLASSES); this module only creates and registers the
# classes against them. Visibility is derived from the registry -- no
# side counter.


def _group_has_loaded_tool(gid):
    """True when at least one tool in the group is currently loaded.

    The sole visibility rule for group panels: a group stays visible as
    long as it has a loaded tool, and disappears when it has none. A
    tool that failed to load (status FAILED/UNLOADED) does not count,
    so one failed sibling never hides a group that still runs.
    """
    for tool in _TOOL_REGISTRY.values():
        if tool["group_id"] == gid and tool["status"] == LOADED:
            return True
    return False


def _make_group_panel(group_id, display_name, category):
    safe = group_id.replace(".", "_").replace(" ", "_")
    bl_idname = f"VIEW3D_PT_xneko_grp_{safe}"

    def _poll(cls, context):
        return _group_has_loaded_tool(group_id)

    def _draw(self, ctx):
        # Group panels only carry tool sub-panels as children. The
        # one exception is the registration notice: it has to live
        # somewhere the user will actually open, and a group header is
        # that place. A healthy install draws nothing.
        draw_npanel_registration_warning(self.layout)

    cls = type(
        f"XNekoGroupPanel_{safe}",
        (bpy.types.Panel,),
        {
            "bl_label": display_name,
            "bl_idname": bl_idname,
            "bl_space_type": 'VIEW_3D',
            "bl_region_type": 'UI',
            "bl_category": category,
            "bl_options": {'DEFAULT_CLOSED'},
            "poll": classmethod(_poll),
            "draw": _draw,
        },
    )
    # Group panels are framework-owned: the category refresh moves them
    # onto a renamed tab, and the mark is what lets it tell them apart
    # from panels whose category is the author's own.
    setattr(cls, _FRAMEWORK_CATEGORY_MARK, True)
    return cls


def _live_panel_category():
    """Return the configured N-panel category, or the add-on default.

    Group panels are created before preferences.refresh_panel_category()
    has run for the first time, so a hard-coded default here would put
    every group on the add-on's default tab at startup and force a
    second full rebuild to correct it. The configured value lives on
    FrameworkState (written by the refresh pass and the preferences
    update callback); when nothing has been written yet, the live
    preference store is read once and cached back into the state, so
    the first group-panel pass is correct on its own.

    Falls back to "XNeko Tools" whenever the preferences are not
    reachable yet (early register, teardown, or a --background start
    that never builds a full preference store).
    """
    value = (state.panel_category or "").strip()
    if not value:
        try:
            addon = bpy.context.preferences.addons.get(PACKAGE)
            if addon is not None:
                value = (
                    getattr(addon.preferences, "panel_category", "")
                    or ""
                ).strip()
                if value:
                    state.panel_category = value
        except Exception:
            pass
    return value or DEFAULT_CATEGORY


def register_group_panels(category=None):
    if not category:
        category = _live_panel_category()
    unregister_group_panels()

    groups = {}
    for tool in _TOOL_REGISTRY.values():
        gid = tool["group_id"]
        if gid:
            groups.setdefault(
                gid,
                gid.replace(".", " / ").replace("_", " ").title(),
            )

    for gid, display in groups.items():
        cls = _make_group_panel(gid, display, category)
        _GROUP_PANELS[gid] = cls
        _GROUP_PANEL_CLASSES.append(cls)
        try:
            bpy.utils.register_class(cls)
        except Exception as e:
            # Remove the entry that was just appended, by identity.
            # pop() happened to be the same object while the append and
            # the register stay adjacent; a future insert anywhere in
            # between would silently drop an unrelated panel instead.
            _GROUP_PANELS.pop(gid, None)
            try:
                _GROUP_PANEL_CLASSES.remove(cls)
            except ValueError:
                pass
            _report_diagnostic(
                "group panel registration failed",
                exc=e,
                extra={"group": gid},
            )


def unregister_group_panels():
    for cls in reversed(_GROUP_PANEL_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _GROUP_PANELS.clear()
    _GROUP_PANEL_CLASSES.clear()


# Tracks (tool_id, class_name, attr_name) tuples that already produced
# a child-panel mismatch report, so repeated attach passes (tool
# enable/disable) do not spam logs with the same warning. Lives on
# FrameworkState; cleared by reset() so a hot reload reports current
# issues again.
def _reported_child_attr_issues():
    return state.reported_child_attr_issues


def _iter_tool_panels(tool):
    """Yield (cls, bl_idname) for every Panel class in a tool."""
    for cls in tool.get("classes", ()):
        if isinstance(cls, type) and issubclass(cls, bpy.types.Panel):
            yield cls, getattr(cls, "bl_idname", None)


# The framework-owned category mark. Written onto the class itself by
# _set_framework_category() (and on group panels at creation), so "did
# the framework, not the author, choose bl_category" is answered by a
# marker that travels with the class instead of by membership in a side
# table. A marker on the class survives exactly as long as the class
# does, which is the correct lifetime: it dies with the class and needs
# no teardown step at all.
_FRAMEWORK_CATEGORY_MARK = "_xneko_framework_category"


def reset_panel_caches():
    """Drop per-session panel bookkeeping that must not outlive the add-on.

    The framework-owned category marker lives on the classes
    themselves and dies with them, so it needs no clearing here.
    The child-attr report dedup set lives on FrameworkState and is
    cleared by state.reset(); this call keeps the name for callers
    that only want the panel half of the reset.

    The icon caches live in core/diagnostics.py and are cleared by
    diagnostics._clear_icon_caches() (called alongside this from
    _initialize_tools / reset_framework_state).
    """
    state.reported_child_attr_issues.clear()


def _set_framework_category(cls, value):
    """Assign bl_category and record the class as framework-owned.

    The mark is what distinguishes a value the framework chose (the
    group's category, following the panel category setting) from one
    the author declared: only marked panels follow a renamed category.
    """
    cls.bl_category = value
    # setattr, not cls.__dict__[...]: a class __dict__ is a read-only
    # mappingproxy, and RNA classes accept plain Python attributes on
    # the class object.
    setattr(cls, _FRAMEWORK_CATEGORY_MARK, True)


def _has_author_category(cls):
    """True when the author, not this framework, set bl_category.

    A class whose only bl_category came from _set_framework_category()
    counts as unset, so the framework stays free to fill the default in.
    """
    if cls.__dict__.get(_FRAMEWORK_CATEGORY_MARK):
        return False
    return _defines_own_attr(cls, "bl_category")


def _defines_own_attr(cls, attr_name):
    """True if attr_name appears anywhere in cls.__dict__ up the MRO.

    Checks the MRO up to (but not including) bpy.types.Panel, so an
    inherited or mixin-supplied bl_category counts as "defined".

    This answers "does the attribute exist", NOT "did the author mean
    it to win". A class the framework assigned bl_category to in an
    earlier pass still carries the name in its own __dict__, and the
    value found there may be the framework's, not the author's.
    Use _has_author_category() when the question is authorship.
    """
    for klass in cls.__mro__:
        if klass is bpy.types.Panel:
            return False
        if attr_name in klass.__dict__:
            return True
    return False


def _tool_panel_mode_of(tool):
    """Return the declared tool_panel_mode, or the mount default.

    The value must be a module-level literal in the tool's source,
    read through the same AST helper discovery uses for metadata: a
    non-literal declaration (a call, an f-string) counts as undeclared
    and mount applies. The decision reads the source, not the module
    object, so a runtime assignment to tool_panel_mode is ignored.

    An invalid value (anything outside mount / keep) records an
    advisory issue and falls back to mount, so a typo never removes a
    tool's panel entry point silently.
    """
    mod = tool.get("module")
    path = getattr(mod, "__file__", None)
    if not path:
        return DEFAULT_TOOL_PANEL_MODE
    tree = _get_cached_ast(path)
    if tree is None:
        return DEFAULT_TOOL_PANEL_MODE
    value, found = _static_name_value(tree, "tool_panel_mode")
    if not found:
        return DEFAULT_TOOL_PANEL_MODE
    if value in (TOOL_PANEL_MODE_MOUNT, TOOL_PANEL_MODE_KEEP):
        return value
    issue = {
        "type": "invalid_tool_panel_mode",
        "tool_id": tool.get("tool_id") or "?",
        "paths": [path],
        "severity": SEVERITY_ADVISORY,
        "error": (
            f"tool_panel_mode={value!r}; valid values are "
            f"{TOOL_PANEL_MODE_MOUNT!r} and {TOOL_PANEL_MODE_KEEP!r}"
        ),
    }
    _set_issue_severity(issue)
    if not any(
        i.get("type") == issue["type"]
        and i.get("tool_id") == issue["tool_id"]
        for i in state.registration_issues
    ):
        state.registration_issues.append(issue)
    _report_diagnostic(
        "invalid tool_panel_mode; falling back to mount",
        extra={
            "tool_id": tool.get("tool_id") or "?",
            "file": path,
            "tool_panel_mode": value,
            "valid": (
                f"{TOOL_PANEL_MODE_MOUNT!r} or "
                f"{TOOL_PANEL_MODE_KEEP!r}"
            ),
            "severity": SEVERITY_ADVISORY,
            "effect": "panels are mounted (default behavior)",
        },
    )
    return DEFAULT_TOOL_PANEL_MODE


def _check_child_attrs(cls, parent_cls, tool_id):
    """Report (do not modify) mismatched space/region on a child."""
    reported = _reported_child_attr_issues()
    for attr in ("bl_space_type", "bl_region_type"):
        child_val = getattr(cls, attr, None)
        parent_val = getattr(parent_cls, attr, None)
        if child_val is not None and parent_val is not None \
                and child_val != parent_val:
            key = (tool_id, cls.__name__, attr)
            if key in reported:
                continue
            reported.add(key)
            _report_diagnostic(
                "child panel attr mismatch",
                extra={
                    "tool_id": tool_id,
                    "cls": cls.__name__,
                    "attr": attr,
                    "child": child_val,
                    "parent": parent_val,
                    "effect": "child panel may not display",
                },
            )


def attach_panels_to_groups(tool=None):
    """Mount tool panels onto their group.

    One pass over the classes, independent of declaration order. A panel
    without bl_parent_id is mounted under the group panel, and
    DEFAULT_CLOSED is filled in when missing.

    Ownership of bl_category follows the mount mode:
      - delegated tools (a callable register()): the author-declared
        tool_panel_mode decides. mount (the default) forces every panel
        onto the group's category, so a standard add-on's panels land on
        the tab its directory implies; the class carries the
        framework-owned mark and follows a renamed category. A
        bl_parent_id declared inside the tool is kept, so a tool-internal
        child stays under its declared parent. keep leaves every panel
        attribute as the author wrote it (except the group-panel mount
        for a panel with no declared parent, which is the user's only
        entry point).
      - plain tool modules (no register()): author-declared values are
        kept as written; the framework never overrides a declared
        category.

    A bl_parent_id that resolves to no known panel (a typo or a
    cross-addon parent) is kept as declared and reported.
    """
    tools = _TOOL_REGISTRY.values() if tool is None else (tool,)

    for t in tools:
        gid = t["group_id"]
        tool_id = t.get("tool_id", "?")
        group_panel = _GROUP_PANELS.get(gid)
        if group_panel is None:
            # No group panel: the tool panels keep what they declared
            # and Blender files them under their own tabs.
            continue

        # A group panel that is no longer registered is not a valid
        # parent: mounting under it would point the tool panels at a
        # panel Blender no longer knows. Leave them as declared.
        if not bool(getattr(group_panel, "is_registered", False)):
            continue

        parent_id = group_panel.bl_idname

        # The default category for this tool's panels: the group's.
        # Read once so every panel of the tool lands on the same value
        # regardless of declaration order.
        applied_category = getattr(
            group_panel, "bl_category", DEFAULT_CATEGORY
        )

        panel_by_id = {
            bid: cls for cls, bid in _iter_tool_panels(t) if bid
        }
        tool_panel_ids = set(panel_by_id)

        # A standard add-on registers its own panels inside register();
        # the framework cannot see the classes it registered separately,
        # so the mount decision applies to the classes it declared.
        mod = t.get("module")
        delegated = bool(mod) and callable(getattr(mod, "register", None))

        keep = False
        if delegated:
            mode = _tool_panel_mode_of(t)
            keep = mode == TOOL_PANEL_MODE_KEEP

        for cls in t["classes"]:
            try:
                if not isinstance(cls, type) or not issubclass(cls, bpy.types.Panel):
                    continue

                existing_parent = getattr(cls, "bl_parent_id", "") or ""
                if existing_parent:
                    if existing_parent in tool_panel_ids:
                        # Tool-internal child: keep the declared parent.
                        parent_panel = panel_by_id.get(existing_parent)
                        if parent_panel is not None:
                            _check_child_attrs(cls, parent_panel, tool_id)
                    elif existing_parent != parent_id:
                        # Unresolved parent (a typo or a cross-addon
                        # parent): kept as declared and reported. A
                        # parent equal to the group's own id is the
                        # framework's earlier mount; attach runs again
                        # on every toggle, so it is not an author error.
                        _report_diagnostic(
                            "panel bl_parent_id does not resolve",
                            extra={
                                "tool_id": tool_id,
                                "cls": cls.__name__,
                                "bl_parent_id": existing_parent,
                                "effect": (
                                    "kept as declared; the panel may "
                                    "not display"
                                ),
                            },
                        )
                else:
                    # Mounted panels without an author parent hang off
                    # the group panel, which is the user's only entry
                    # point: the group panel's poll shows it only while
                    # at least one tool in the group is LOADED, so a
                    # panel left standalone would disappear entirely.
                    cls.bl_parent_id = parent_id

                # Hosted mount: every panel lands on the group's tab so
                # a tool is found where its directory says it lives.
                # The framework mark makes the panel follow a renamed
                # category, like the group panels. Author categories
                # survive only in standalone mode, where the framework
                # never touches the class.
                if delegated:
                    if keep:
                        continue
                    _set_framework_category(cls, applied_category)
                elif not _has_author_category(cls):
                    _set_framework_category(cls, applied_category)

                existing = set(getattr(cls, "bl_options", None) or set())
                if 'DEFAULT_CLOSED' not in existing:
                    cls.bl_options = existing | {'DEFAULT_CLOSED'}

            except Exception as e:
                cls_name = getattr(cls, "__name__", repr(cls))

                mod = t.get("module")
                mod_file = (
                    getattr(mod, "__file__", None) if mod else None
                )
                line = None
                if mod_file:
                    line = find_class_line(mod_file, cls_name)

                _report_diagnostic(
                    "panel attach to group failed",
                    exc=e,
                    extra={
                        "tool_id": tool_id,
                        "cls": cls_name,
                        "file": mod_file,
                        "field": f"class {cls_name}",
                        "line": line,
                    },
                )


# ============================================================
# Panel category refresh
# ============================================================
# No last-applied cache: every call re-checks the registered panels
# against the configured category, which keeps the pass cheap (a
# per-panel attribute comparison) and removes the stale-cache failure
# mode entirely.


def _panel_is_registered(cls):
    """True if cls is currently registered as an RNA class.

    Delegates to core.loader, the single answer for the whole add-on. The
    __subclasses__ walk is deliberately not used: it reports direct
    subclasses only, so a panel declared on top of a shared base would be
    missed and keep the wrong category.
    """
    from .loader import _class_is_registered as _impl

    return _impl(cls)


def refresh_panel_category():
    """Re-apply the configured N-panel category to framework-owned panels.

    Only panels the framework mounted (marked framework-owned) follow
    the setting; an author-declared bl_category is kept as written.
    This moves the group panels and the default-mounted tool panels
    onto a renamed tab, and leaves declared independent panels where
    the author put them.

    Only panels Blender currently knows about are touched. A panel that
    is not registered is skipped: unregistering it again would raise,
    and registering it here would double-register it when its owning
    tool loads later.

    Returns the list of panels that were lost (failed to re-register).
    The list is empty on a fully successful pass.
    """
    prefs = bpy.context.preferences.addons.get(PACKAGE)
    if not prefs:
        return []

    new_category = (
        prefs.preferences.panel_category or DEFAULT_CATEGORY
    ).strip() or DEFAULT_CATEGORY
    state.panel_category = new_category

    all_panels = []
    seen = set()

    for cls in _GROUP_PANEL_CLASSES:
        if isinstance(cls, type) and cls not in seen:
            seen.add(cls)
            all_panels.append(cls)

    for tool in _TOOL_REGISTRY.values():
        if not tool["loaded"]:
            continue

        for cls in tool["classes"]:
            if not (isinstance(cls, type)
                    and issubclass(cls, bpy.types.Panel)):
                continue
            if cls in seen:
                continue
            seen.add(cls)
            all_panels.append(cls)

    if not all_panels:
        return []

    live = [cls for cls in all_panels if _panel_is_registered(cls)]

    # Per panel: unregister, set, register. A panel already on the
    # target category is left alone; an author-declared category is
    # never touched.
    applied = 0
    kept = 0
    lost = []
    for cls in live:
        cls_name = getattr(cls, "__name__", repr(cls))

        if not cls.__dict__.get(_FRAMEWORK_CATEGORY_MARK):
            kept += 1
            continue
        if getattr(cls, "bl_category", DEFAULT_CATEGORY) == new_category:
            kept += 1
            continue

        try:
            bpy.utils.unregister_class(cls)
        except Exception as e:
            # The class is still registered and still works; leave it on
            # its current tab.
            lost.append(f"{cls_name}: unregister failed: {e}")
            continue

        cls.bl_category = new_category
        try:
            bpy.utils.register_class(cls)
            applied += 1
        except Exception as e:
            lost.append(f"{cls_name}: {e}")

    return lost

