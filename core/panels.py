# core/panels.py
# Group panels, tool-panel mounting and the N-panel category refresh (T11).
#
# This module owns every piece of panel logic: the dynamic group panel
# classes (creation / registration / unregistration), the attach pass
# that re-parents tool panels onto their group and syncs bl_category,
# and the category-refresh pass with its per-panel rollback. The
# registration-issue drawing helpers live in core/diagnostics.py (T13)
# and are imported here; nothing is defined in two places.
#
# Group visibility is derived from the tool registry: a group panel is
# visible as soon as at least one tool in that group has status LOADED.
# There is deliberately no side counter (the old _GROUP_LOADED_COUNT was
# removed in T11): a tool that failed to load (status FAILED/UNLOADED)
# simply does not count, so one failed sibling never hides the group.
#
# The category-refresh implementation moved here from preferences/_panel.py
# (T11). Dependency direction stays core <- preferences: this module reads
# the configured panel_category out of the preference store at refresh
# time, and the preferences facade re-exports refresh_panel_category /
# _reset_panel_category_cache from here.

import os

import bpy

from .state import (
    _state,
    _TOOL_REGISTRY,
    _GROUP_PANELS,
    _GROUP_PANEL_CLASSES,
    PACKAGE,
    LOADED,
    DEFAULT_CATEGORY,
)
from .discovery import (
    find_class_line,
)
from .diagnostics import (
    _report_diagnostic,
    draw_npanel_registration_warning,
)
from ..common import error_reports as _reports

__xneko_framework__ = True


# ============================================================
# Group panels
# ============================================================
# The group panel tables live in core/state.py (_GROUP_PANELS /
# _GROUP_PANEL_CLASSES); this module only creates and registers the
# classes against them. Visibility is derived from the registry -- no
# side counter (T11).


def _group_has_loaded_tool(gid):
    """True when at least one tool in the group is currently loaded.

    The sole visibility rule for group panels: a group stays visible as
    long as it has a loaded tool, and disappears when it has none. A
    tool that failed to load (status FAILED/UNLOADED) does not count,
    so one failed sibling never hides a group that still runs (T11
    acceptance).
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

    return type(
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


def _live_panel_category():
    """Return the configured N-panel category, or the add-on default.

    Group panels are created before preferences.refresh_panel_category()
    has run for the first time, so a hard-coded default here would put
    every group on the add-on's default tab at startup and force a
    second full rebuild to correct it. Reading the value at creation
    time makes the first pass correct on its own.

    Falls back to "XNeko Tools" whenever the preferences are not
    reachable yet (early register, teardown, or a --background start
    that never builds a full preference store).
    """
    try:
        from ..preferences import _state as _st  # local: avoids a cycle
        addon = bpy.context.preferences.addons.get(_st.PACKAGE)
        if addon is not None:
            value = getattr(addon.preferences, "panel_category", "")
            value = (value or "").strip()
            if value:
                return value
    except Exception:
        pass
    return DEFAULT_CATEGORY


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
                f"[XNeko] group panel {gid} failed: {e}",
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
# enable/disable) do not spam logs with the same warning. Cleared in
# reset_panel_caches() so a hot reload reports current issues again.
_reported_child_attr_issues = set()


# (tool_id, group_id) pairs already reported as having no group panel.
# A hot reload or a toggle cycle re-runs attach for the same tool, and a
# repeated report adds nothing the first one did not say.
_reported_missing_group = set()


def _iter_tool_panels(tool):
    """Yield (cls, bl_idname) for every Panel class in a tool."""
    for cls in tool.get("classes", ()):
        if isinstance(cls, type) and issubclass(cls, bpy.types.Panel):
            yield cls, getattr(cls, "bl_idname", None)


# The framework-owned category mark. Written onto the class itself by
# _set_framework_category(), so "did the framework, not the author,
# choose bl_category" is answered by a marker that travels with the
# class instead of by membership in a side table (P1-21).
#
# A side table had a lifetime problem: teardown cleared it, and the
# same class objects were then attached again (a register rollback
# that re-runs the pipeline, an in-place refresh) with the framework's
# bl_category still sitting in cls.__dict__ -- _has_author_category()
# mistook that value for the author's own line and reported a phantom
# "hard-coded bl_category replaced". A marker on the class survives
# exactly as long as the class does, which is the correct lifetime:
# it dies with the class and needs no teardown step at all.
_FRAMEWORK_CATEGORY_MARK = "_xneko_framework_category"


def reset_panel_caches():
    """Drop per-session panel bookkeeping that must not outlive the add-on.

    The framework-owned category marker lives on the classes
    themselves and dies with them, so it needs no clearing here.
    _reported_child_attr_issues / _reported_missing_group /
    _reported_category_overrides are cleared so a hot reload or a new
    discovery pass reports current issues again.

    The icon caches moved to core/diagnostics.py in T13 and are
    cleared by diagnostics._clear_icon_caches() (called alongside this
    from _initialize_tools / reset_framework_state).
    """
    _reported_child_attr_issues.clear()
    _reported_missing_group.clear()
    _reported_category_overrides.clear()


def _set_framework_category(cls, value):
    """Assign bl_category and record the class as framework-owned."""
    cls.bl_category = value
    # setattr, not cls.__dict__[...]: a class __dict__ is a read-only
    # mappingproxy, and RNA classes accept plain Python attributes on
    # the class object (P1-21).
    setattr(cls, _FRAMEWORK_CATEGORY_MARK, True)


def _has_author_category(cls):
    """True when the author, not this framework, set bl_category.

    A class whose only bl_category came from _set_framework_category()
    counts as unset, so the framework stays free to update it later.

    This is a reporting predicate, not a policy switch: the framework
    overrides an author value either way, and uses this only to decide
    whether the override is worth telling the author about.
    """
    if cls.__dict__.get(_FRAMEWORK_CATEGORY_MARK):
        return False
    return _defines_own_attr(cls, "bl_category")


# (tool_id, class_name) pairs whose hard-coded bl_category was already
# reported as replaced. attach runs again on every toggle, and a repeat
# of the same notice adds nothing. Cleared per discovery pass.
_reported_category_overrides = set()


def _report_category_override(cls, tool_id, author_value, applied_value):
    """Report once that a tool's own bl_category was replaced.

    The N-panel category is one add-on-wide setting. A tool panel that
    keeps an author-supplied value lands on a different tab than its
    own group as soon as the user renames the category, so the value is
    replaced at mount time. Replacing it silently would leave the
    author maintaining a line that has no effect, so the first
    replacement per class is reported through the tool error channel.
    """
    cls_name = getattr(cls, "__name__", repr(cls))
    key = (tool_id, cls_name)
    if key in _reported_category_overrides:
        return
    _reported_category_overrides.add(key)
    _report_diagnostic(
        "hard-coded bl_category replaced by the panel category setting",
        extra={
            "tool_id": tool_id,
            "cls": cls_name,
            "author_value": author_value,
            "applied": applied_value,
            "effect": (
                "the panel follows the add-on's N Panel Category; the "
                "bl_category line in the tool source has no effect"
            ),
        },
    )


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


def _sync_child_category(cls, parent_cls, tool_id="?", applied_category=None):
    """Align a child panel's bl_category to its group's category.

    Blender files a child panel under its parent, so a child whose
    category differs from the parent's is either dropped from the
    sidebar or filed under a tab of its own (the exact behaviour is
    version-dependent; see the branch report). Either way the fix is
    the same: the child follows the parent, always. An author-supplied
    value is reported once instead of being honoured.

    ``applied_category`` is the category the framework decided for the
    whole group. It is passed in explicitly rather than re-read from
    ``parent_cls`` because a tool may declare its child panels before
    the parent in the classes tuple: in a single pass the parent's
    bl_category is then still the pre-framework value when the child is
    processed, and the child gets synced to the wrong tab (P0-6). With
    the target supplied by the caller the sync is order-independent;
    ``parent_cls`` is still used for the space/region consistency check.
    """
    if applied_category is None:
        applied_category = getattr(
            parent_cls, "bl_category", DEFAULT_CATEGORY
        )
    author_value = (
        getattr(cls, "bl_category", None)
        if _has_author_category(cls) else None
    )
    _set_framework_category(cls, applied_category)
    if author_value is not None and author_value != applied_category:
        _report_category_override(
            cls, tool_id, author_value, applied_category,
        )


def _check_child_attrs(cls, parent_cls, tool_id):
    """Report (do not modify) mismatched space/region on a child."""
    for attr in ("bl_space_type", "bl_region_type"):
        child_val = getattr(cls, attr, None)
        parent_val = getattr(parent_cls, attr, None)
        if child_val is not None and parent_val is not None \
                and child_val != parent_val:
            key = (tool_id, cls.__name__, attr)
            if key in _reported_child_attr_issues:
                continue
            _reported_child_attr_issues.add(key)
            _report_diagnostic(
                f"child panel {attr} mismatch",
                extra={
                    "tool_id": tool_id,
                    "cls": cls.__name__,
                    "child": child_val,
                    "parent": parent_val,
                    "effect": "child panel may not display",
                },
            )


def attach_panels_to_groups(tool=None):
    tools = _TOOL_REGISTRY.values() if tool is None else (tool,)

    for t in tools:
        gid = t["group_id"]
        tool_id = t.get("tool_id", "?")
        group_panel = _GROUP_PANELS.get(gid)
        if group_panel is None:
            # No group panel to hang the tool panels under: they stay
            # top-level and Blender files them under its default tab.
            # This used to return silently, which made it the only panel
            # failure in this module with no trace at all.
            key = (tool_id, gid)
            if key not in _reported_missing_group:
                _reported_missing_group.add(key)
                _report_diagnostic(
                    "group panel missing; tool panels detached",
                    extra={
                        "tool_id": tool_id,
                        "group": gid,
                        "effect": (
                            "tool panels appear under Blender's default "
                            "tab instead of the group"
                        ),
                    },
                )
            continue

        # A group panel that is no longer registered (a category-refresh
        # pass that lost it, an unregister that failed) is not a valid
        # parent. Mounting the tool panels under its bl_parent_id would
        # point them at a panel Blender no longer knows, dropping them
        # from the sidebar too. Leave them top-level instead and say so
        # once (P1-5).
        group_registered = bool(
            getattr(group_panel, "is_registered", False)
        )
        if not group_registered:
            key = (tool_id, gid)
            if key not in _reported_missing_group:
                _reported_missing_group.add(key)
                _report_diagnostic(
                    "group panel not registered; tool panels detached",
                    extra={
                        "tool_id": tool_id,
                        "group": gid,
                        "effect": (
                            "tool panels appear under Blender's default "
                            "tab instead of the group until the panel is "
                            "rebuilt"
                        ),
                    },
                )
            continue

        parent_id = group_panel.bl_idname

        # The category every panel in this tool follows: the group's.
        # Read once so the child-sync pass and the top-level pass cannot
        # disagree on it, and so a child declared before its parent still
        # lands on the final value instead of the parent's stale one
        # (P0-6).
        applied_category = getattr(
            group_panel, "bl_category", DEFAULT_CATEGORY
        )

        # Built once per tool, in a single pass over the classes
        # (P2-2): _collect_tool_panel_ids() and panel_by_id used to be
        # two separate traversals of the same tuple.
        panel_by_id = {
            bid: cls for cls, bid in _iter_tool_panels(t) if bid
        }
        tool_panel_ids = set(panel_by_id)

        # Pass 1 -- top-level panels: re-parent to the group and stamp
        # the category. A child declared before its parent is *not*
        # touched here; its bl_parent_id points inside the tool, so it
        # is handled in pass 2 after every top-level parent has its
        # final category (P0-6).
        for cls in t["classes"]:
            try:
                if not isinstance(cls, type) or not issubclass(cls, bpy.types.Panel):
                    continue

                existing_parent = getattr(cls, "bl_parent_id", "") or ""

                # Tool-internal child: leave for pass 2.
                if existing_parent and existing_parent in tool_panel_ids:
                    continue

                # --- Unresolved bl_parent_id: report and fall back ---
                #
                # Covers both typos (the class does not exist) and
                # cross-addon parents (the parent lives outside this
                # tool). Both are treated the same way: the panel is
                # re-parented to the group so it is still reachable,
                # and the issue is reported so the author can fix it.
                #
                # A parent equal to the group's own id is excluded:
                # attach runs again on every toggle, and by then the
                # framework already wrote that value. Reporting it
                # would flag the framework's own work as an author
                # error, once per startup per tool panel (F-01).
                if existing_parent and existing_parent != parent_id:
                    _report_diagnostic(
                        "panel bl_parent_id does not resolve",
                        extra={
                            "tool_id": tool_id,
                            "cls": cls.__name__,
                            "bl_parent_id": existing_parent,
                            "effect": "falling back to group panel",
                        },
                    )

                # --- Tool top-level panel: framework takes over ---
                cls.bl_parent_id = parent_id

                # The framework owns this value. A tool may declare its
                # own bl_category; keeping it would strand the panel on
                # a tab of its own the moment the user renames the
                # category, so it is replaced here -- at mount time,
                # which is the one place every load path shares:
                # startup, the preference toggle, preset import,
                # project-preferences restore and hot reload all end up
                # in attach before register_class is reached. The
                # author's value is reported once, not dropped
                # silently.
                author_value = (
                    getattr(cls, "bl_category", None)
                    if _has_author_category(cls) else None
                )
                _set_framework_category(cls, applied_category)
                if author_value is not None \
                        and author_value != applied_category:
                    _report_category_override(
                        cls, tool_id, author_value, applied_category,
                    )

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
                    f"[XNeko] attach panel {cls_name} in "
                    f"{tool_id} failed: {e}",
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

        # Pass 2 -- tool-internal children: hand over control. Every
        # top-level parent now carries the final group category from
        # pass 1, so syncing the children here is order-independent
        # (P0-6). bl_parent_id and bl_options are left untouched.
        for cls in t["classes"]:
            try:
                if not isinstance(cls, type) or not issubclass(cls, bpy.types.Panel):
                    continue

                existing_parent = getattr(cls, "bl_parent_id", "") or ""
                if not (existing_parent and existing_parent in tool_panel_ids):
                    continue

                parent_panel = panel_by_id.get(existing_parent)
                if parent_panel is not None:
                    _sync_child_category(
                        cls, parent_panel, tool_id,
                        applied_category=applied_category,
                    )
                    _check_child_attrs(cls, parent_panel, tool_id)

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
                    f"[XNeko] attach child panel {cls_name} in "
                    f"{tool_id} failed: {e}",
                    "child panel attach to parent failed",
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
# Panel category refresh (with rollback)
# ============================================================
# The refresh implementation moved here from preferences/_panel.py in
# T11. The cached last-applied category lives here too, so the panel
# module owns both the state and the pass that advances it.

_last_category = None


def _reset_panel_category_cache():
    global _last_category
    _last_category = None


def _panel_is_registered(cls):
    """True if cls is currently registered as an RNA class.

    ``is_registered`` is the direct answer: it is an attribute of every
    RNA subclass, and Blender's own bpy.utils.load_scripts() uses it to
    report classes left unregistered at shutdown.

    The previous implementation walked Panel.__mro__ and tested
    ``cls in base.__subclasses__()``. __subclasses__() returns direct
    subclasses only, so a panel declared on top of a shared base --

        class _Base(bpy.types.Panel): ...
        class MyPanel(_Base): ...

    -- was reported as unregistered: _Base is a direct subclass of Panel,
    MyPanel is not, and _Base is not on Panel.__mro__. Those panels were
    then skipped by refresh_panel_category() and silently kept the old
    category for the rest of the session.

    getattr keeps this working if a future build drops the attribute.

    When is_registered is absent, bl_rna is the fallback: every
    registered RNA class has a populated bl_rna, and an unregistered
    one does not (a class that was never registered has no RNA
    definition at all).
    """
    registered = getattr(cls, "is_registered", None)
    if registered is not None:
        return bool(registered)
    try:
        return bool(cls.bl_rna)
    except Exception:
        return False


def _retry_with_old_category(cls, old_category):
    """Second attempt at registering cls, reverting the category first.

    Reverting only helps when the category is what registration choked
    on. Blender rejects the whole class for many other reasons -- a
    bl_parent_id whose parent is gone, a mismatched bl_region_type, a
    duplicate bl_idname -- and in those cases retrying at the old
    category is guaranteed to fail too, so the retry is kept only as a
    cheap last chance and its failure is reported with both messages
    instead of being swallowed into a bare panel name.

    Returns (ok, error_or_None).
    """
    try:
        _set_framework_category(cls, old_category)
    except Exception as e:
        return False, f"revert failed: {e}"
    try:
        bpy.utils.register_class(cls)
        return True, None
    except Exception as e:
        return False, e


def refresh_panel_category(force=False):
    """Re-apply the N-panel category to every registered panel.

    This is the correction pass, not the mount path:
    attach_panels_to_groups() now sets the category on every tool
    panel before register_class is reached, so a panel that loads
    later -- toggle, preset import, project restore, hot reload -- is
    already on the right tab. What is left for this function is a panel
    that went stale while registered, and the user renaming the
    category.

    Only panels Blender currently knows about are touched. A panel that
    is not registered is skipped: unregistering it again would raise,
    and registering it here would double-register it when its owning
    tool loads later.

    A panel that still carries an author-supplied bl_category is
    adopted here as well, through _set_framework_category(). The
    category is one add-on-wide setting, and honouring a per-tool value
    would put that panel on a different tab than its own group. After
    the assignment the class reports as framework-owned, so the next
    attach pass treats the value as its own to set rather than as
    author intent.

    A panel that fails both the new-category register and the rollback
    retry is reported to the critical channel rather than printed. It is
    no longer on screen, and the console line is the only trace the user
    would otherwise have.

    Returns the list of panels that were lost (failed to re-register), so
    a caller -- e.g. the framework's group-panel mount path -- can decide
    not to hang tool panels under a parent that no longer exists (P1-5).
    The list is empty on a fully successful pass.
    """
    global _last_category
    prefs = bpy.context.preferences.addons.get(PACKAGE)
    if not prefs:
        return []

    new_category = (
        prefs.preferences.panel_category or DEFAULT_CATEGORY
    ).strip() or DEFAULT_CATEGORY

    if not force and new_category == _last_category:
        return []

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

            # Every tool panel follows the global category. Child
            # panels must match their parent or Blender drops them,
            # so per-panel bl_category is not honored here.
            if cls in seen:
                continue
            seen.add(cls)
            all_panels.append(cls)

    if not all_panels:
        return []

    old_categories = {
        cls: getattr(cls, "bl_category", DEFAULT_CATEGORY)
        for cls in all_panels
    }

    live = [cls for cls in all_panels if _panel_is_registered(cls)]

    # Per panel: unregister, set, register, roll back that one panel if
    # it refuses. The old shape did all three passes over the whole set,
    # which left every panel unregistered at once: an exception between
    # the passes (a read-only bl_category, for one) took them all off
    # screen instead of just the class that caused it.
    #
    # A panel already on the target category is left alone. Since the
    # group panels are created with the configured category and attach
    # mounts every tool panel on it, a correct startup now reaches here
    # with nothing to do -- the earlier shape rebuilt every panel twice
    # per launch to arrive at the value it already had.
    applied = 0
    kept = 0
    lost = []
    for cls in live:
        cls_name = getattr(cls, "__name__", repr(cls))
        old_category = old_categories[cls]

        if old_category == new_category:
            kept += 1
            continue

        try:
            bpy.utils.unregister_class(cls)
        except Exception as e:
            # Still registered, still working: leave it on the old tab.
            lost.append(f"{cls_name}: unregister failed: {e}")
            continue

        _set_framework_category(cls, new_category)
        try:
            bpy.utils.register_class(cls)
            applied += 1
            continue
        except Exception as first:
            ok, second = _retry_with_old_category(cls, old_category)
            if ok:
                applied += 1
                continue
            lost.append(f"{cls_name}: {first} / retry: {second}")

    if lost:
        _reports.report_critical_error(
            "panel category refresh lost panels",
            extra={
                "category": new_category,
                "applied": applied,
                "unchanged": kept,
                "panels": "; ".join(lost),
                "effect": (
                    "the listed panels are not registered and will not "
                    "reappear until the add-on is reloaded"
                ),
            },
        )

    # The cache is advanced only after a completed pass. It used to be
    # written before any work was done: a pass that fell into the
    # rollback path left the cache claiming a category the panels never
    # received, and the next call with the same value returned early --
    # the panels stayed where they were until Blender restarted.
    _last_category = new_category
    return lost

