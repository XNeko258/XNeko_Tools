"""Legacy (4.2-4.5) Shape Keys UI: panel replacement, rows and patches.

The tool replaces the built-in Shape Keys panel draw and draws
MESH_UL_shape_keys rows with the grip and select columns. It also adds
the Specials menu entries and the Property Editor F2/X keymap.
"""

import time

import bpy

from ....xneko_api import report_tool_error
from . import compat
from . import core
from . import state


# List height constants mirrored from core for existing imports.
_LIST_ROWS_BASE = core.LIST_ROWS_BASE
_RENAME_EXTRA_ROWS = core.RENAME_EXTRA_ROWS


def _remove_blocked_by_lock(obj, names=None):
    """Return the Remove-button lock state for ``names`` or the state."""
    return core.remove_blocked_by_lock(obj, names=names)


# =====================================================================
# draw_item patch for MESH_UL_shape_keys
# =====================================================================

_draw_item_patch_record = None


def _install_draw_item_patch():
    global _draw_item_patch_record
    if _draw_item_patch_record is not None:
        return
    list_cls = getattr(bpy.types, "MESH_UL_shape_keys", None)
    if list_cls is None:
        report_tool_error(
            "shape key plus row patch skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "MESH_UL_shape_keys",
                "effect": "the custom shape key rows were not installed",
            },
        )
        return
    if getattr(list_cls, "draw_item", None) is _draw_item_custom:
        return
    record = compat.install_attr_override(
        list_cls, "draw_item", _draw_item_custom
    )
    if record is None:
        report_tool_error(
            "shape key plus row patch skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "MESH_UL_shape_keys.draw_item",
                "effect": "the custom shape key rows were not installed",
            },
        )
        return
    _draw_item_patch_record = record


def _remove_draw_item_patch():
    global _draw_item_patch_record
    record = _draw_item_patch_record
    _draw_item_patch_record = None
    if record is not None:
        compat.restore_attr_override(record)


# ---------------------------------------------------------------------
# Per-draw selection snapshot
# ---------------------------------------------------------------------
#
# The snapshot is live only while template_list() runs; outside that
# window rows fall back to state.is_selected.
_sel_snapshot = {
    "live": False,
    "obj_ptr": 0,
    "active": -1,
    "names": frozenset(),
}


def _take_selection_snapshot(ob, names=None):
    """Return the template_list row snapshot.

    ``names`` supplies the selection; None reads it from the state.
    """
    try:
        obj_ptr = ob.as_pointer()
    except (AttributeError, ReferenceError):
        obj_ptr = 0
    if names is None:
        names = state.get_names(ob)
    return {
        "obj_ptr": obj_ptr,
        "active": ob.active_shape_key_index,
        "names": frozenset(names),
    }


def _row_is_selected(obj, index, key_block, selected_names):
    """Row selection: explicit set, then live snapshot, then the state."""
    if selected_names is not None:
        return key_block.name in selected_names
    snap = _sel_snapshot
    if snap["live"]:
        try:
            obj_ptr = obj.as_pointer()
        except (AttributeError, ReferenceError):
            obj_ptr = 0
        if (obj_ptr == snap["obj_ptr"]
                and obj.active_shape_key_index == snap["active"]):
            return key_block.name in snap["names"]
    return state.is_selected(obj, index)


def _draw_item_custom(self, context, layout, data, item, icon,
                      active_data, active_propname, index,
                      selected_names=None, anchor=None):
    """Draw one shape key row.

    ``selected_names`` is a pre-resolved selection set; when None the
    row uses the template_list snapshot and then state.is_selected.
    ``anchor`` is reserved and not read.
    """
    obj = active_data
    key_block = item

    is_drop_target = (
        core._drag_state["active"]
        and core._drag_state["obj_name"] == obj.name
        and core._drag_state["target"] == index
    )

    row = layout.row(align=True)

    # Basis is structural: no grip or select toggle. Empty placeholders
    # keep the name column aligned.
    if index == 0:
        selected = False
        placeholder = row.row(align=True)
        placeholder.enabled = False
        placeholder.label(text="", icon='BLANK1')
        placeholder.label(text="", icon='BLANK1')
    else:
        selected = _row_is_selected(obj, index, key_block, selected_names)
        # --- Column 1: reorder handle ---
        # Disabled in Edit Mode, like the built-in move buttons.
        drag_row = row.row(align=True)
        drag_row.enabled = obj.mode != 'EDIT'
        drag = drag_row.operator(
            "xneko.shape_key_drag",
            text="", icon='GRIP', emboss=False,
        )
        drag.source_index = index

        # --- Column 2: selection icon ---
        sel_icon = ('RESTRICT_SELECT_OFF' if selected
                    else 'RESTRICT_SELECT_ON')
        sel = row.operator(
            "xneko.shape_key_select",
            text="", icon=sel_icon, emboss=False,
        )
        sel.clicked_index = index

    # --- Original Blender content: name / value / mute / lock ---
    split = row.split(factor=0.66, align=False)

    name_cell = split.row()
    # Editable name field fills the column; the property widget
    # left-aligns its text.
    if is_drop_target:
        name_cell.alert = True
    name_cell.prop(key_block, "name", text="",
                   emboss=False, icon_value=icon)

    sub = split.row(align=True)
    sub.emboss = 'NONE_OR_STATUS'

    if key_block.mute or (
        obj.mode == 'EDIT'
        and not (obj.use_shape_key_edit_mode and obj.type == 'MESH')
    ):
        split.active = False

    if not item.id_data.use_relative:
        sub.prop(key_block, "frame", text="")
    elif index > 0:
        sub.prop(key_block, "value", text="")
        # Per-row 0/1 toggle. Independent from the multi-select set:
        # it always acts on this row's key only.
        toggle_icon = ('RADIOBUT_ON' if key_block.value > 0.0
                       else 'RADIOBUT_OFF')
        toggle = sub.operator(
            "xneko.shape_key_value_toggle",
            text="", icon=toggle_icon, emboss=False,
        )
        toggle.index = index
    else:
        sub.label(text="")

    sub.prop(key_block, "mute", text="", emboss=False)
    sub.prop(key_block, "lock_shape", text="", emboss=False)


# =====================================================================
# Shape Keys panel (full replacement, based on the built-in draw)
# =====================================================================

_original_panel_draw = None


_draw_error_logged = False


def _report_draw_error(exc):
    """Report a panel draw failure once per module session."""
    global _draw_error_logged
    if _draw_error_logged:
        return
    _draw_error_logged = True
    try:
        report_tool_error(
            "shape key plus panel draw failed",
            exc=exc,
            extra={
                "tool_id": "shape_key_plus",
                "field": "DATA_PT_shape_keys.draw",
                "effect": "the Shape Keys panel shows an error label "
                          "instead of its controls",
            },
        )
    except Exception:
        return


def _draw_shape_keys_panel_custom(self, context):
    """Replacement for DATA_PT_shape_keys.draw on the legacy branch.

    A failure shows one error label and reports the traceback once.
    """
    try:
        _draw_panel_body(self, context)
    except Exception as exc:
        # The snapshot window closes in its own finally; also clear it
        # here so a failure before that point can never leave it open.
        _sel_snapshot["live"] = False
        _report_draw_error(exc)
        try:
            self.layout.label(
                text="XNeko Tools: " + type(exc).__name__,
                icon='ERROR',
            )
        except Exception:
            return


def _draw_panel_body(self, context):
    layout = self.layout
    ob = context.object
    if ob is None or ob.data is None:
        return
    key = ob.data.shape_keys

    if key is None:
        # No shape keys: delegate to the original panel draw.
        if _original_panel_draw is not None:
            _original_panel_draw(self, context)
        return

    kb = ob.active_shape_key

    enable_edit = ob.mode != 'EDIT'
    enable_edit_value = False
    enable_pin = False

    if enable_edit or (ob.use_shape_key_edit_mode and ob.type == 'MESH'):
        enable_pin = True
        if ob.show_only_shape_key is False:
            enable_edit_value = True

    # List height follows the expanded tools block.
    list_rows = core.list_rows()

    row = layout.row()
    # Publish the per-draw snapshot only while template_list() runs.
    names = state.selection_names(ob)
    _sel_snapshot.update(_take_selection_snapshot(ob, names))
    _sel_snapshot["live"] = True
    try:
        row.template_list(
            "SKP_UL_keys", "",
            key, "key_blocks",
            ob, "active_shape_key_index",
            rows=list_rows,
        )
    finally:
        _sel_snapshot["live"] = False

    col = row.column()

    # Structural buttons require Object Mode; the operators reject
    # Edit Mode separately.
    structure_enabled = not core._in_edit_mode(ob)
    relative_ok = bool(key.use_relative)

    # Add / Remove (grouped together)
    sub = col.column(align=True)
    add_row = sub.row()
    add_row.enabled = structure_enabled
    add_row.operator("xneko.shape_key_add_clean", icon='ADD', text="")

    # Disable Remove while every target is locked; the locked operator
    # explains why.
    locked = _remove_blocked_by_lock(ob, names=names)
    remove_row = sub.row()
    remove_row.enabled = structure_enabled and not locked
    if locked:
        remove_row.operator("xneko.shape_key_remove_locked",
                            icon='REMOVE', text="")
    else:
        remove_row.operator("xneko.shape_key_remove_custom",
                            icon='REMOVE', text="")

    col.separator()

    # Shape-key actions in panel order; Apply and Duplicate follow the
    # multi-selection, so they stay enabled when active is Basis.
    mix_group = col.column(align=True)
    new_row = mix_group.row()
    new_row.enabled = structure_enabled and relative_ok
    new_row.operator("xneko.shape_key_new_from_mix",
                     icon='NLA_PUSHDOWN', text="")

    basis_enabled = (
        structure_enabled
        and kb is not None
        and ob.active_shape_key_index > 0
        and len(key.key_blocks) > 1
    )

    # Make Basis needs a non-Basis active row.
    make_row = mix_group.row()
    make_row.enabled = basis_enabled and relative_ok
    make_row.operator("xneko.shape_key_make_basis",
                      icon='ARROW_LEFTRIGHT', text="")

    apply_row = mix_group.row()
    apply_row.enabled = (
        structure_enabled
        and core.can_apply_to_basis(ob, names=names)
        and relative_ok
    )
    apply_row.operator("xneko.shape_key_apply_to_basis",
                       icon='SHAPEKEY_DATA', text="")

    # Duplicate places each copy below its source; the core operator
    # picks the native or Python path.
    dup_row = mix_group.row()
    dup_row.enabled = (
        structure_enabled
        and core.can_duplicate(ob, names=names)
        and relative_ok
    )
    dup_row.operator("xneko.shape_key_duplicate",
                     icon='DUPLICATE', text="")

    col.separator()

    # Specials menu
    col.menu("MESH_MT_shape_key_context_menu",
             icon='DOWNARROW_HLT', text="")

    col.separator()

    # Move up / down.
    move_row = col.column(align=True)
    move_row.enabled = structure_enabled
    move_row.operator("object.shape_key_move",
                      icon='TRIA_UP', text="").type = 'UP'
    move_row.operator("object.shape_key_move",
                      icon='TRIA_DOWN', text="").type = 'DOWN'

    # Expanded state lives in a process-level flag and is not saved in
    # the .blend file. The toggle is an icon-only button.
    col.separator()
    col.operator(
        "xneko.shape_key_toggle_rename_tools",
        text="",
        icon=('TRIA_DOWN' if core._rename_expand else 'TRIA_RIGHT'),
        emboss=False,
    )

    if core._rename_expand:
        # Lock and unlock precede the rename tools.
        lock_col = col.column(align=True)
        lock_col.operator("xneko.shape_key_lock_all",
                          text="", icon='LOCKED')
        lock_col.operator("xneko.shape_key_unlock_all",
                          text="", icon='UNLOCKED')

        visibility_col = col.column(align=True)
        visibility_col.operator("xneko.shape_key_enable_all",
                                text="", icon='CHECKBOX_HLT')
        visibility_col.operator("xneko.shape_key_disable_all",
                                text="", icon='CHECKBOX_DEHLT')

        col.separator()

        rename_col = col.column(align=True)
        rename_col.operator("xneko.shape_key_rename_r",
                            text="", icon='EVENT_R')
        rename_col.operator("xneko.shape_key_rename_l",
                            text="", icon='EVENT_L')
        rename_col.operator("xneko.shape_key_swap_rl",
                            text="", icon='FILE_REFRESH')
        rename_col.operator("xneko.shape_key_rename_settings",
                            text="", icon='PREFERENCES')

    # Filter syntax hint, shown while the hint poll is active.
    if _hint_poll_active:
        hint_box = layout.box()
        hint_col = hint_box.column(align=True)
        hint_col.scale_y = 0.85
        hint_col.label(text="Catgirl * Wifu  =  Catgirl and Wifu")
        hint_col.label(text="Catgirl / Wifu  =  Catgirl or Wifu")

    # Reorder-mode hint, drawn only for the object that owns the
    # active drag.
    if core._drag_state["active"] and core._drag_state["obj_name"] == ob.name:
        box = layout.box()
        box.label(text="Reorder Mode", icon='TRIA_RIGHT')

        row = box.row(align=True)
        c = row.column(align=True)
        c.ui_units_x = 1.6
        c.label(text="", icon='MOUSE_MMB_SCROLL')
        row.label(text="Move")

        row = box.row(align=True)
        c = row.column(align=True)
        c.ui_units_x = 1.6
        c.label(text="", icon='EVENT_RETURN')
        c = row.column(align=True)
        c.ui_units_x = 1.6
        c.label(text="", icon='MOUSE_LMB')
        row.label(text="Confirm")

        row = box.row(align=True)
        c = row.column(align=True)
        c.ui_units_x = 1.6
        c.label(text="", icon='EVENT_ESC')
        c = row.column(align=True)
        c.ui_units_x = 1.6
        c.label(text="", icon='MOUSE_RMB')
        row.label(text="Cancel")

    split = layout.split(factor=0.4)
    row = split.row()
    row.enabled = enable_edit
    row.prop(key, "use_relative", text="Relative")

    row = split.row()
    row.alignment = 'RIGHT'

    sub = row.row(align=True)
    sub.label()
    subsub = sub.row(align=True)
    subsub.active = enable_pin
    subsub.prop(ob, "show_only_shape_key", text="",
                icon='SOLO_OFF', toggle=True)
    sub.prop(ob, "use_shape_key_edit_mode", text="")

    sub = row.row()
    if key.use_relative:
        sub.operator("object.shape_key_clear", icon='X', text="")
    else:
        sub.operator("object.shape_key_retime",
                     icon='RECOVER_LAST', text="")

    layout.use_property_split = True
    if key.use_relative:
        if kb is not None and ob.active_shape_key_index != 0:
            row = layout.row()
            row.active = enable_edit_value
            row.prop(kb, "value")

            col = layout.column()
            sub = col.column(align=True)
            sub.active = enable_edit_value
            sub.prop(kb, "slider_min", text="Range Min")
            sub.prop(kb, "slider_max", text="Max")

            col.prop_search(kb, "vertex_group",
                            ob, "vertex_groups", text="Vertex Group")
            col.prop_search(kb, "relative_key",
                            key, "key_blocks", text="Relative To")
    else:
        layout.prop(kb, "interpolation")
        row = layout.column()
        row.active = enable_edit_value
        row.prop(key, "eval_time")

    if ob.type == 'MESH':
        layout.prop(ob, "add_rest_position_attribute")


_panel_patch_record = None


def _install_panel_patch():
    global _panel_patch_record, _original_panel_draw
    if _panel_patch_record is not None:
        return
    panel_cls = getattr(bpy.types, "DATA_PT_shape_keys", None)
    if panel_cls is None:
        report_tool_error(
            "shape key plus panel patch skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "DATA_PT_shape_keys",
                "effect": "the custom Shape Keys panel was not installed",
            },
        )
        return
    if panel_cls.draw is _draw_shape_keys_panel_custom:
        return
    record = compat.install_panel_draw(
        panel_cls, _draw_shape_keys_panel_custom
    )
    if record is None:
        report_tool_error(
            "shape key plus panel patch skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "DATA_PT_shape_keys.draw",
                "effect": "the custom Shape Keys panel was not installed",
            },
        )
        return
    _panel_patch_record = record
    _original_panel_draw = record["original"]


def _remove_panel_patch():
    global _panel_patch_record, _original_panel_draw
    record = _panel_patch_record
    _panel_patch_record = None
    _original_panel_draw = None
    if record is not None:
        compat.restore_panel_draw(record)


# =====================================================================
# Shape key list (custom UIList with a name filter)
# =====================================================================

# Last filter text seen by filter_items; drives the syntax hint.
_last_filter_text = ""

# The hint hides when the cursor leaves the Properties area; a time
# cap covers a cursor parked inside the panel.
_hint_poll_active = False
_filter_hint_until = 0.0

# Seconds between mouse-position checks while the hint is on screen.
_HINT_POLL_INTERVAL = 0.2

# Hard cap on how long the hint can stay visible, in seconds.
_HINT_MAX_DURATION = 8.0


def _mouse_in_properties():
    """True if the cursor is currently inside any Properties area."""
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        # No window manager: report the cursor as elsewhere.
        return False
    for window in wm.windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != 'PROPERTIES':
                continue
            for region in area.regions:
                # region.mouse_x / mouse_y are relative to that
                # region, so the cursor is inside it when both fall
                # within its width and height.
                if (0 <= region.mouse_x < region.width
                        and 0 <= region.mouse_y < region.height):
                    return True
    return False


def _redraw_properties():
    """Tag every Properties area for redraw."""
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type == 'PROPERTIES':
                area.tag_redraw()


def _hint_poll():
    """Hide the hint once the cursor leaves or the cap expires."""
    global _hint_poll_active
    if not _last_filter_text:
        _hint_poll_active = False
        return None
    if (_mouse_in_properties()
            and time.time() < _filter_hint_until):
        # Returning a float reschedules the timer.
        return _HINT_POLL_INTERVAL

    # Cursor is gone (or the cap expired): redraw so the hint
    # disappears on the next panel draw.
    _hint_poll_active = False
    _redraw_properties()
    return None


def _start_hint_poll():
    """Start the mouse-position poll if it is not already running."""
    global _hint_poll_active, _filter_hint_until
    _filter_hint_until = time.time() + _HINT_MAX_DURATION
    if _hint_poll_active and bpy.app.timers.is_registered(_hint_poll):
        return
    _hint_poll_active = True
    try:
        bpy.app.timers.register(
            _hint_poll,
            first_interval=_HINT_POLL_INTERVAL,
        )
    except Exception as exc:
        _hint_poll_active = False
        report_tool_error(
            "shape key plus hint poll timer register failed",
            exc=exc,
            extra={
                "tool_id": "shape_key_plus",
                "effect": "the filter syntax hint stays visible",
            },
        )


def _stop_hint_poll():
    """Cancel the poll and hide the hint immediately."""
    global _hint_poll_active
    _hint_poll_active = False
    try:
        if bpy.app.timers.is_registered(_hint_poll):
            bpy.app.timers.unregister(_hint_poll)
    except (RuntimeError, TypeError):
        pass


def _get_filter_matcher(text):
    """Return a predicate `name -> bool`, or None when there is no filter.

    The syntax is `A * B` (and) and `A / B` (or); AND binds tighter.
    Operators need a space on each side and terms are case-insensitive.
    """
    if not text or not text.strip():
        return None

    # Split on AND first so it binds tighter than OR.
    and_groups = []
    for and_part in text.split(" * "):
        or_group = [
            needle.strip().lower()
            for needle in and_part.split(" / ")
            if needle.strip()
        ]
        if or_group:
            and_groups.append(or_group)

    if not and_groups:
        return None

    def match(name):
        low = name.lower()
        for or_group in and_groups:
            if not any(needle in low for needle in or_group):
                return False
        return True

    return match


def _current_filter_text(ui_list):
    """Return the active search text for the shape key list.

    Only the native UIList search bar feeds this; 4.2 has no bar, so
    every row is shown there.
    """
    return getattr(ui_list, "filter_name", "") or ""


class SKP_UL_keys(bpy.types.UIList):
    """Shape key list with the native Blender 4.5 filter bar.

    The class name is the UIList bl_idname, so it must stay globally
    unique. Rows delegate to ``_draw_item_custom``.
    """

    def draw_item(self, context, layout, data, item, icon,
                  active_data, active_propname, index):
        _draw_item_custom(self, context, layout, data, item, icon,
                          active_data, active_propname, index)

    def filter_items(self, context, data, propname):
        global _last_filter_text
        items = getattr(data, propname)
        flags = [self.bitflag_filter_item] * len(items)

        text = _current_filter_text(self)

        # Restart the hint poll only when the filter text changes.
        if text != _last_filter_text:
            _last_filter_text = text
            if text:
                _start_hint_poll()
            else:
                _stop_hint_poll()

        matcher = _get_filter_matcher(text)
        if matcher is None:
            return flags, []

        for i, kb in enumerate(items):
            if not matcher(kb.name):
                flags[i] = 0

        return flags, []


def reset_transients():
    """Reset the per-file transient state.

    Called from load_post and uninstall; repeated calls are harmless.
    The rename-tools expansion and patch records are kept.
    """
    global _last_filter_text, _filter_hint_until, _hint_poll_active
    _last_filter_text = ""
    _filter_hint_until = 0.0
    _hint_poll_active = False
    _sel_snapshot["live"] = False
    try:
        if bpy.app.timers.is_registered(_hint_poll):
            bpy.app.timers.unregister(_hint_poll)
    except (RuntimeError, TypeError):
        pass
    reset_drag = getattr(core, "_reset_drag_state", None)
    if reset_drag is not None:
        reset_drag()
    reset_click = getattr(core, "_reset_last_row_click", None)
    if reset_click is not None:
        reset_click()


_specials_menu_record = None


def _specials_menu_draw(self, context):
    """Menu.append callback adding the 4.x basis entries."""
    obj = getattr(context, "object", None)
    key = None
    if obj is not None and getattr(obj, "data", None) is not None:
        key = obj.data.shape_keys
    relative_ok = bool(key is not None and key.use_relative)
    col = self.layout.column()
    col.enabled = (
        obj is not None and obj.mode != 'EDIT' and relative_ok
    )
    col.separator()
    col.operator("xneko.shape_key_make_basis", text="Make Basis")
    col.operator("xneko.shape_key_apply_to_basis", text="Apply to Basis")
    # Duplicate has its own button in the panel column.


def _install_specials_menu():
    global _specials_menu_record
    if _specials_menu_record is not None:
        return
    menu_cls = getattr(bpy.types, "MESH_MT_shape_key_context_menu", None)
    if menu_cls is None:
        report_tool_error(
            "shape key plus specials menu skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "MESH_MT_shape_key_context_menu",
                "effect": "Make Basis / Apply to Basis were not added to "
                          "the Shape Key Specials menu",
            },
        )
        return
    record = compat.append_menu_draw(menu_cls, _specials_menu_draw)
    if record is None:
        report_tool_error(
            "shape key plus specials menu skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "MESH_MT_shape_key_context_menu.draw",
                "effect": "Make Basis / Apply to Basis were not added to "
                          "the Shape Key Specials menu",
            },
        )
        return
    _specials_menu_record = record


def _remove_specials_menu():
    global _specials_menu_record
    record = _specials_menu_record
    _specials_menu_record = None
    if record is not None:
        compat.remove_menu_draw(record)


_PROPERTY_KEYMAP_NAME = "Property Editor"
_hotkey_keymap = None
_hotkey_created_keymap = False
_hotkey_items = []


def _install_hotkeys(ctx):
    """Register the 4.x F2/X wrappers in the Property Editor keymap."""
    global _hotkey_keymap, _hotkey_created_keymap, _hotkey_items
    if ctx is None or _hotkey_keymap is not None:
        return
    wm = getattr(bpy.context, "window_manager", None)
    keyconfig = getattr(
        getattr(wm, "keyconfigs", None), "addon", None
    )
    if keyconfig is None:
        return
    keymap = None
    created = False
    items = []
    try:
        keymap = keyconfig.keymaps.get(_PROPERTY_KEYMAP_NAME)
        if keymap is None:
            keymap = keyconfig.keymaps.new(
                name=_PROPERTY_KEYMAP_NAME, space_type='PROPERTIES'
            )
            created = True
        for op_id, key_type in (
            ("xneko.shape_key_hotkey_rename", 'F2'),
            ("xneko.shape_key_hotkey_delete", 'X'),
        ):
            items.append(keymap.keymap_items.new(op_id, key_type, 'PRESS'))
    except Exception as exc:
        for item in items:
            try:
                keymap.keymap_items.remove(item)
            except (RuntimeError, TypeError):
                pass
        if created and keymap is not None:
            try:
                keyconfig.keymaps.remove(keymap)
            except (RuntimeError, TypeError):
                pass
        report_tool_error(
            "shape key plus hotkey keymap skipped",
            exc=exc,
            extra={
                "tool_id": "shape_key_plus",
                "field": "Property Editor keymap",
                "effect": "F2/X hotkeys in the Shape Keys panel were not "
                          "installed; double-click and the Remove button "
                          "still work",
            },
        )
        return
    _hotkey_keymap = keymap
    _hotkey_created_keymap = created
    _hotkey_items = list(items)
    for item in items:
        ctx.register_keymap(keymap, item)


def _remove_hotkeys():
    """Remove the F2/X keymap items (and the keymap when we made it)."""
    global _hotkey_keymap, _hotkey_created_keymap, _hotkey_items
    keymap = _hotkey_keymap
    created = _hotkey_created_keymap
    items = _hotkey_items
    _hotkey_keymap = None
    _hotkey_created_keymap = False
    _hotkey_items = []
    if keymap is None:
        return
    for item in items:
        try:
            keymap.keymap_items.remove(item)
        except (RuntimeError, TypeError):
            pass
    if created:
        wm = getattr(bpy.context, "window_manager", None)
        keyconfig = getattr(
            getattr(wm, "keyconfigs", None), "addon", None
        )
        if keyconfig is not None:
            try:
                keyconfig.keymaps.remove(keymap)
            except (RuntimeError, TypeError):
                pass


def install(ctx):
    """Install the legacy panel, list patches, Specials and hotkeys."""
    _install_panel_patch()
    _install_draw_item_patch()
    _install_specials_menu()
    _install_hotkeys(ctx)
    if ctx is not None:
        ctx.register_teardown(_stop_hint_poll)
        ctx.register_teardown(uninstall)


def uninstall():
    """Restore the native panel/list/menu/hotkeys and clear hint state."""
    _remove_draw_item_patch()
    _remove_panel_patch()
    _remove_specials_menu()
    _remove_hotkeys()
    reset_transients()


classes = (SKP_UL_keys,)
