"""XNeko Tools — preference panel drawing and tab-pager layout math."""

import os
import time

import bpy

from .. import core
from ..common import icon_store
from . import _state as _st
from . import _props
from . import _operators

__xneko_framework__ = True

# Performance budget instrumentation (docs/PERFORMANCE_BUDGET.md): the
# panel draw is timed only when XNekoTools_DEBUG_PERF is set, so the
# per-frame draw path pays nothing on a normal session.
_PERF_ENV = os.environ.get("XNekoTools_DEBUG_PERF")
_PERF_BUDGET_DRAW = 0.002  # seconds; single preference-panel draw


# Per-status hint text, kept here so the draw path and the regression
# probe cannot drift. The untested line names the tested maximum; the
# minor line is one short note.
def _untested_hint():
    return (
        f"Tested up to Blender "
        f"{core.TESTED_MAX[0]}.{core.TESTED_MAX[1]}.{core.TESTED_MAX[2]}"
    )


def _minor_hint():
    return "Minor support: loads on this version, not in the release gate"


def _incompatible_hint(tool):
    return tool.get("incompatible_reason", "Incompatible")


def _needs_hint(tool):
    """One-line "needs ..." summary for an incompatible tool row.

    Mirrors the requirement the incompatible_reason names: a version
    bound becomes ``needs X.Y+``, a capability becomes
    ``needs capability 'x'``. Empty when the reason names neither, so a
    contract-version mismatch renders no misleading hint. The faint
    label sits at the end of the toggle row (plan A).
    """
    reason = tool.get("incompatible_reason", "")
    if "requires capability" in reason:
        start = reason.find("'")
        end = reason.rfind("'")
        if start >= 0 and end > start:
            cap = reason[start + 1:end]
            return f"needs capability '{cap}'"
    version_min = tool.get("version_min")
    if version_min:
        return f"needs {version_min[0]}.{version_min[1]}+"
    return ""


# Cached group layout for _draw_preferences. Rebuilt only when the toggle
# set changes, so panel redraws in a session with 500 tools do not rebuild
# it (or re-measure tab widths) every frame.
# Group id used for a tool module that sits directly in tools/ (no group
# folder). Kept as a constant so the tab label and the lookups agree.
_ROOT_GROUP_ID = "(root)"


class _GroupsLayout:
    """Derived layout for the tools tab area, computed once per toggle-set
    change and cached in _st._groups_cache.

    ``groups``       gid -> [toggle items], in toggle order
    ``display_text`` gid -> rendered tab label (cached here so the per-tab
                    loop does not re-derive/retitle a group every frame)
    ``prefix``       gid -> icon text-prefix (cached here so the per-tab
                    loop does not re-look-up registered_groups every frame)
    ``tab_px``       gid -> estimated pixel width of the tab
    ``widest_tab_px`` max of tab_px, used to size TABS_PER_PAGE
    """

    __slots__ = ("groups", "display_text", "prefix", "tab_px", "widest_tab_px")

    def __init__(self, groups, display_text, prefix, tab_px, widest_tab_px):
        self.groups = groups
        self.display_text = display_text
        self.prefix = prefix
        self.tab_px = tab_px
        self.widest_tab_px = widest_tab_px


def _get_groups(prefs_obj):
    # Cheap cache key: collection length plus a revision bumped on every
    # toggle-set mutation, so the lookup is O(1) per draw instead of
    # rebuilding a tool_id tuple. Both mutation entry points
    # (init_tool_toggles, clear_tool_toggles) route through
    # _st._invalidate_groups_cache, which bumps the revision.
    key = (len(prefs_obj.tool_toggles), _st._groups_cache_rev)
    if _st._groups_cache_key == key and _st._groups_cache is not None:
        return _st._groups_cache

    groups = {}
    for item in prefs_obj.tool_toggles:
        tool = core._TOOL_REGISTRY.get(item.full_id)
        if tool is None:
            # A row that names no registered tool (a leftover from an
            # older install, or an id the registry lost) belongs to no
            # group. Bucketing it under the root group would add a
            # phantom "(Root)" tab holding a row that cannot be toggled,
            # so the row is skipped; the next sync drops it.
            continue
        gid = tool["group_id"]
        groups.setdefault(gid or _ROOT_GROUP_ID, []).append(item)

    # Compute display text / prefix / tab width for every group in the
    # same pass, so the per-frame draw loop only reads them back.
    display_text = {}
    prefix = {}
    tab_px = {}
    widest_tab_px = 1
    for gid in groups:
        dt = _get_display_text(gid)
        pr = _group_tab_prefix(gid)
        display_text[gid] = dt
        prefix[gid] = pr
        w = _estimate_tab_px(dt, pr)
        tab_px[gid] = w
        if w > widest_tab_px:
            widest_tab_px = w

    layout = _GroupsLayout(groups, display_text, prefix, tab_px, widest_tab_px)
    _st._groups_cache = layout
    _st._groups_cache_key = key
    return layout


def _get_display_text(gid):
    cached = _st._display_text_cache.get(gid)
    if cached is not None:
        return cached
    text = gid.replace(".", " / ").replace("_", " ").title()
    _st._display_text_cache[gid] = text
    return text


def _row_label(item, tool):
    """Label for one tool row.

    The registry is the authority: a row's stored display_name is a cache
    written at sync time, so a row restored from an older preferences
    store can still carry a stale (or another tool's) name for one
    redraw. The stored value is only the fallback for a row whose tool is
    not in the registry at all.
    """
    if tool is not None:
        name = tool.get("display_name")
        if name:
            return name
    return item.display_name


def _group_tab_prefix(gid):
    """Return the text prefix rendered before a group's tab label.

    Only a group whose icon resolves to the ``text`` type carries a
    prefix (the raw icon value plus a trailing space). Kept as one
    helper so the width estimator and the tab renderer agree on the
    exact string -- a mismatch would make the estimated tab width
    diverge from the rendered one and skew the page budget.
    """
    group_data = core._state.registered_groups.get(gid)
    icon_info = group_data["icon"] if group_data else None
    if icon_info is not None and icon_info["type"] == "text":
        return f"{icon_info['value']} "
    return ""


# ==================================================
# UI scale helpers
# ==================================================
# Tab-width / usable-width layout constants (magic-number cleanups).
_TAB_CHAR_PX = 8              # per-character estimate for a tab
_TAB_BASE_PX = 38             # fixed padding added to every tab
_USABLE_WIDTH_MIN = 150       # floor for usable panel width
_USABLE_WIDTH_GUTTER = 130    # subtracted from the PREFERENCES area width
_USABLE_WIDTH_FALLBACK = 900  # fallback when window width is unavailable
_TAB_PX_CACHE_MAX = 512        # hard cap for the per-tab-width cache


def _get_ui_scale():
    # A falsy cached value (0.0 in headless --factory-startup) must not be
    # trusted: it collapses every tab-width estimate to 0. Only a truthy
    # positive scale is accepted; otherwise fall back to 1.0.
    if _st._ui_scale_cache:
        return _st._ui_scale_cache
    try:
        value = bpy.context.preferences.system.ui_scale
        _st._ui_scale_cache = value if value else 1.0
    except Exception:
        _st._ui_scale_cache = 1.0
    return _st._ui_scale_cache


def _get_usable_width(context):
    try:
        screen = context.screen
        if screen is not None:
            for area in screen.areas:
                if area.type == 'PREFERENCES':
                    width = area.width
                    break
            else:
                width = None
            if width is None and screen.areas:
                width = screen.areas[0].width
        else:
            width = None
    except Exception:
        width = None

    if not width:
        try:
            width = context.window.width
        except Exception:
            width = _USABLE_WIDTH_FALLBACK

    # Cache by the two inputs that drive the result (window + the chosen
    # area width), so a stable layout is not re-walked every draw.
    try:
        key = (context.window.width, width)
    except Exception:
        key = None
    if _st._usable_width_key is not None and _st._usable_width_key == key:
        return _st._usable_width_value
    _st._usable_width_key = key
    _st._usable_width_value = max(_USABLE_WIDTH_MIN, width - _USABLE_WIDTH_GUTTER)
    return _st._usable_width_value


def _char_width_units(ch):
    """Per-glyph width units used for font-free tab estimation.

    CJK / fullwidth glyphs are roughly twice as wide as ASCII in the UI
    font, so a flat per-character count under-sizes them and lets a
    Chinese or wide-glyph tab overflow the row. Weighting those ranges
    at 2 units keeps the estimate close to the rendered width without
    depending on a font being available (the draw path runs headless in
    regression, where blf may have no UI font loaded).
    """
    o = ord(ch)
    if (0x1100 <= o <= 0x11FF      # Hangul Jamo
            or 0x2E80 <= o <= 0xA4CF  # CJK Radicals .. Yi
            or 0xAC00 <= o <= 0xD7A3  # Hangul Syllables
            or 0xF900 <= o <= 0xFAFF  # CJK Compatibility Ideographs
            or 0xFE30 <= o <= 0xFE4F  # CJK Compatibility Forms
            or 0xFF00 <= o <= 0xFF60  # Fullwidth Forms
            or 0xFFE0 <= o <= 0xFFE6):  # Fullwidth signs
        return 2
    return 1


def _estimate_tab_px(display_text, prefix=""):
    scale = _get_ui_scale()
    key = (display_text, prefix, scale)
    cached = _st._tab_px_cache.get(key)
    if cached is not None:
        return cached
    units = sum(_char_width_units(ch) for ch in display_text + prefix)
    value = int((units * _TAB_CHAR_PX + _TAB_BASE_PX) * scale)
    # Bound the cache in case a single group cycle produces a
    # pathological number of distinct tab texts. The normal lifecycle
    # already clears it via _invalidate_display_text_cache; this cap is
    # a defensive floor for misbehaving group data.
    if len(_st._tab_px_cache) >= _TAB_PX_CACHE_MAX:
        _st._tab_px_cache.clear()
    _st._tab_px_cache[key] = value
    return value


def _page_count_for(prefs_obj, context):
    """Number of tab pages for the current group layout.

    Shared by the draw path (which clamps read-only) and the
    shift_tab_page operator (which clamps the stored value), so the
    page budget can never drift between the two.

    Returns (page_count, tabs_per_page); tabs_per_page is the number of
    group tabs that fit on one page, which the draw path also needs to
    slice the visible group list.
    """
    gl = _get_groups(prefs_obj)
    groups = gl.groups
    if not groups:
        return 1, 1
    total = len(groups)
    usable_px = _get_usable_width(context)
    tabs_per_page = max(1, usable_px // gl.widest_tab_px)
    if tabs_per_page > total:
        tabs_per_page = total
    page_count = max(1, (total + tabs_per_page - 1) // tabs_per_page)
    return page_count, tabs_per_page


# ==================================================
# Addon preferences draw function
# ==================================================
def _draw_preferences(self, context):
    _t0 = time.perf_counter()
    layout = self.layout

    core.draw_registration_issues(self, layout)

    layout.prop(self, "panel_category")

    row = layout.row(align=True)
    row.operator("xneko.rescan_tools", icon='FILE_REFRESH')

    # ---------- Presets (collapsible) ----------
    layout.separator()

    header = layout.row(align=True)
    arrow = (
        'TRIA_DOWN' if self.presets_section_expanded
        else 'TRIA_RIGHT'
    )
    header.prop(
        self, "presets_section_expanded",
        text="", icon=arrow, emboss=False,
    )
    header.label(text="Presets:", icon='PRESET')

    if self.presets_section_expanded:
        # Resolve a possibly-stale selected_preset for display without
        # writing it back (draw must be read-only): if the stored
        # preset vanished (deleted from disk, or from an older install),
        # fall back to the sentinel for rendering and operator args. The
        # actual normalization lives in the property's update callback so
        # the stored value self-heals on the next assignment instead of
        # being fixed here during a redraw.
        resolved_preset = self.selected_preset
        if (resolved_preset
                and resolved_preset != _operators.NONE_PRESET_ID
                and resolved_preset not in _operators._get_preset_list()):
            resolved_preset = _operators.NONE_PRESET_ID

        row = layout.row(align=True)
        row.prop(self, "selected_preset", text="")

        has_preset = bool(
            resolved_preset
            and resolved_preset != _operators.NONE_PRESET_ID
        )

        sub = row.row(align=True)
        sub.scale_x = 0.45
        sub.enabled = has_preset
        sub.operator(
            "xneko.apply_preset", text="Apply", icon='CHECKMARK',
        ).preset_name = resolved_preset
        sub.operator(
            "xneko.delete_preset", text="Delete", icon='TRASH',
        ).preset_name = resolved_preset

        row = layout.row(align=True)
        row.operator("xneko.export_prefs", text="Export", icon='EXPORT')
        row.operator("xneko.import_prefs", text="Import", icon='IMPORT')
        row.operator("xneko.refresh_presets", text="", icon='FILE_REFRESH')

    # ---------- Tools (collapsible) ----------
    layout.separator()

    header = layout.row(align=True)
    arrow = 'TRIA_DOWN' if self.tools_section_expanded else 'TRIA_RIGHT'
    header.prop(
        self, "tools_section_expanded",
        text="", icon=arrow, emboss=False,
    )
    header.label(text="Tools:")

    if self.tools_section_expanded:
        gl = _get_groups(self)
        groups = gl.groups

        if not groups:
            layout.label(text="No tools found", icon='INFO')
        else:
            # Resolve the active group for display without writing it
            # back (draw must be read-only): a stored category that no
            # longer exists (tools removed, group renamed) falls back to
            # the first group for this redraw. The stored value self-heals
            # on the next user tab click via set_active_category.
            active_gid = self.active_category
            if active_gid not in groups:
                active_gid = list(groups.keys())[0]

            all_gids = list(groups.keys())
            total = len(all_gids)

            # Tab widths and prefixes are computed once during the group
            # cache build, so this per-frame loop never re-measures them
            # or re-looks-up the group registry per tab.
            # Page count and per-page tab budget come from the shared
            # _page_count_for() so draw and shift_tab_page cannot drift.
            page_count, TABS_PER_PAGE = _page_count_for(self, context)
            # Clamp the current page for this redraw only; the stored
            # value is left alone so draw stays read-only. The property
            # self-heals when the user shifts pages.
            page = self.tab_page
            if page >= page_count:
                page = page_count - 1
            if page < 0:
                page = 0

            start = page * TABS_PER_PAGE
            end = min(start + TABS_PER_PAGE, total)
            visible_gids = all_gids[start:end]

            tab_row = layout.row(align=True)

            left = tab_row.row(align=True)
            left.enabled = page > 0
            left.operator(
                "xneko.shift_tab_page", text="", icon='TRIA_LEFT',
            ).delta = -1

            for gid in visible_gids:
                display = gl.display_text[gid]
                is_active = (active_gid == gid)

                prefix = gl.prefix[gid]
                group_data = core._state.registered_groups.get(gid)
                icon_info = group_data["icon"] if group_data else None

                if icon_info is None:
                    icon_name = core._get_group_icon(gid)
                elif icon_info["type"] == "builtin":
                    icon_name = icon_info["value"]
                else:
                    icon_name = "FILE_FOLDER"

                tab_row.operator(
                    "xneko.set_active_category",
                    text=f"{prefix}{display}",
                    icon=icon_name,
                    depress=is_active,
                ).category = gid

            right = tab_row.row(align=True)
            right.enabled = page < page_count - 1
            right.operator(
                "xneko.shift_tab_page", text="", icon='TRIA_RIGHT',
            ).delta = 1

            main_box = layout.box()
            for item in groups[active_gid]:
                tool = core._TOOL_REGISTRY.get(item.full_id)

                if tool and not tool.get("compatible", True):
                    row = main_box.row(align=True)
                    row.enabled = False
                    row.label(text="", icon='BLANK1')
                    row.prop(item, "enabled", text=_row_label(item, tool))
                    row.label(text=_needs_hint(tool))
                    warn = main_box.row()
                    warn.alert = True
                    warn.label(text=_incompatible_hint(tool), icon='ERROR')
                    continue

                has_props = bool(tool.get("preference_props")) if tool else False
                has_draw = callable(tool.get("draw_preferences")) if tool else False
                # A tool whose preference PG failed to register
                # (degraded) still reports preference_props, but
                # _make_tool_namespace() returns None for it -- the
                # expand arrow would render and do nothing when clicked.
                # Requiring _pref_pg_attr makes the arrow disappear for
                # degraded tools instead of dead-linking.
                can_expand = (
                    tool is not None
                    and item.enabled
                    and bool(tool.get("_pref_pg_attr"))
                    and (has_props or has_draw)
                )

                row = main_box.row(align=True)
                if can_expand:
                    arrow = 'TRIA_DOWN' if item.expanded else 'TRIA_RIGHT'
                    row.prop(item, "expanded", text="", icon=arrow, emboss=False)
                else:
                    row.label(text="", icon='BLANK1')
                row.prop(item, "enabled", text=_row_label(item, tool))

                # Status hint under the tool row. Untested (running above
                # the tested max) gets a yellow "tested up to X" warning;
                # a minor support version gets one small note. Incompatible
                # tools are already handled above.
                if tool is not None:
                    status = tool.get("compat_status")
                    if status == "untested":
                        note = main_box.row()
                        note.alert = True
                        note.label(
                            text=_untested_hint(),
                            icon='ERROR',
                        )
                        note2 = main_box.row()
                        note2.alert = True
                        note2.label(text="This version is untested",
                                    icon='ERROR')
                    elif tool.get("support_level") == "minor":
                        note = main_box.row()
                        note.label(
                            text=_minor_hint(),
                            icon='INFO',
                        )

                if not can_expand or not item.expanded:
                    continue

                ns = _props._make_tool_namespace(tool)
                if ns is None:
                    continue

                sub_box = main_box.box()
                if has_draw:
                    try:
                        tool["draw_preferences"](sub_box, context, ns)
                    except Exception as e:
                        sub_box.label(text=f"Prefs error: {e}", icon='ERROR')
                else:
                    for name in tool["preference_props"]:
                        ns.prop(sub_box, name)

    # ---------- Diagnostics (collapsible) ----------
    layout.separator()

    header = layout.row(align=True)
    arrow = (
        'TRIA_DOWN' if self.diagnostics_section_expanded
        else 'TRIA_RIGHT'
    )
    header.prop(
        self, "diagnostics_section_expanded",
        text="", icon=arrow, emboss=False,
    )
    header.label(text="Diagnostics:", icon='TEXT')

    if self.diagnostics_section_expanded:
        box = layout.box()

        # ---- Advisory registration notices (outside the red box) ----
        core.draw_advisory_issues(box)

        # ---- Optional: tool-module reports ----
        box.separator()
        box.prop(self, "enable_error_report")

        user_row = box.row(align=True)
        user_row.operator(
            "xneko.open_user_reports_folder",
            text="Open Tool Reports", icon='FILE_FOLDER',
        )
        user_row.operator(
            "xneko.clear_user_reports", text="Clear", icon='TRASH',
        )

        # ---- Forced: critical reports ----
        box.separator()

        crit_note = box.row()
        crit_note.enabled = False
        crit_note.label(
            text="Critical errors are always logged.",
            icon='ERROR',
        )

        crit_row = box.row(align=True)
        crit_row.operator(
            "xneko.open_critical_reports_folder",
            text="Open Critical Reports", icon='FILE_FOLDER',
        )
        crit_row.operator(
            "xneko.clear_critical_reports", text="Clear", icon='TRASH',
        )

    # ---------- Links (collapsible) ----------
    layout.separator()

    header = layout.row(align=True)
    arrow = 'TRIA_DOWN' if self.links_section_expanded else 'TRIA_RIGHT'
    header.prop(
        self, "links_section_expanded",
        text="", icon=arrow, emboss=False,
    )
    header.label(text="Links:", icon='BOOKMARKS')

    if self.links_section_expanded:
        for author, items in _operators._get_links_by_author().items():
            box = layout.box()
            box.label(text=author, icon='USER')
            grid = box.grid_flow(row_major=True, columns=2, even_columns=True)
            for label, url, icon in items:
                # Image path -> icon_value (preview icon_id)
                if icon_store.is_image_path(icon):
                    icon_id = icon_store.get_icon_id(icon)
                    if icon_id:
                        grid.operator(
                            "wm.url_open", text=label, icon_value=icon_id,
                        ).url = url
                    else:
                        # Image failed to load; fall back to no icon.
                        grid.operator(
                            "wm.url_open", text=label,
                        ).url = url
                # Built-in icon name
                elif icon:
                    grid.operator(
                        "wm.url_open", text=label, icon=icon,
                    ).url = url
                # No icon
                else:
                    grid.operator(
                        "wm.url_open", text=label,
                    ).url = url

    # Performance budget (docs/PERFORMANCE_BUDGET.md): only when the env
    # var is set; the draw path otherwise pays one perf_counter() pair.
    if _PERF_ENV:
        _dt = time.perf_counter() - _t0
        if _dt > _PERF_BUDGET_DRAW:
            print(
                f"[XNeko] perf: draw_preferences "
                f"{_dt * 1000:.1f}ms "
                f"(budget {_PERF_BUDGET_DRAW * 1000:.0f}ms)"
            )
