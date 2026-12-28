"""Native (5.2+) Shape Keys UI: buttons inside the panel's own column.

The panel draw is replaced with a copy of the native one that extends
the side column with the tool's buttons; the native property block is
delegated to bl_ui when available, with an inline fallback.
"""

import bpy

from ....xneko_api import report_tool_error
from . import compat
from . import core
from . import state

_record = None
_original_draw = None
_native_props_draw = None
_native_props_degraded = False
_native_props_error_logged = False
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


def _report_native_props_error(label, exc):
    """Report a bl_ui helper failure once per install."""
    global _native_props_error_logged
    if _native_props_error_logged:
        return
    _native_props_error_logged = True
    try:
        report_tool_error(
            label,
            exc=exc,
            extra={
                "tool_id": "shape_key_plus",
                "field": "bl_ui.properties_data_mesh."
                         "draw_shape_key_properties",
                "effect": "the value block falls back to the built-in copy",
            },
        )
    except Exception:
        return


def _resolve_native_props_draw():
    """Resolve and cache bl_ui's shape key property helper once."""
    global _native_props_draw, _native_props_degraded
    try:
        from bl_ui import properties_data_mesh as native
        draw = getattr(native, "draw_shape_key_properties", None)
    except Exception as exc:
        _native_props_draw = None
        _native_props_degraded = True
        _report_native_props_error(
            "shape key plus bl_ui property block unavailable", exc)
        return None
    _native_props_draw = draw
    _native_props_degraded = draw is None
    if draw is None:
        _report_native_props_error(
            "shape key plus bl_ui property block unavailable", None)
    return draw


def _draw_native_properties(context, layout):
    """Draw the native value / slider / vertex group block.

    The bl_ui helper is cached; a missing or failing helper degrades to
    the inline copy for the rest of the session.
    """
    global _native_props_degraded
    if not _native_props_degraded and _native_props_draw is None:
        _resolve_native_props_draw()
    if not _native_props_degraded and _native_props_draw is not None:
        try:
            _native_props_draw(context, layout)
            return
        except Exception as exc:
            _native_props_degraded = True
            _report_native_props_error(
                "shape key plus bl_ui property block failed", exc)

    # Inline fallback for the value block when bl_ui cannot draw it.
    ob = context.object
    key = ob.data.shape_keys
    kb = ob.active_shape_key
    enable_edit = ob.mode != 'EDIT'
    enable_edit_value = (
        (enable_edit or (ob.use_shape_key_edit_mode and ob.type == 'MESH'))
        and ob.show_only_shape_key is False
    )
    layout.use_property_split = True
    if key.use_relative:
        if ob.active_shape_key_index != 0:
            row = layout.row()
            row.active = enable_edit_value
            row.prop(kb, "value")
            col = layout.column()
            sub = col.column(align=True)
            sub.active = enable_edit_value
            sub.prop(kb, "slider_min", text="Range Min")
            sub.prop(kb, "slider_max", text="Max")
            col.prop_search(kb, "vertex_group", ob, "vertex_groups",
                            text="Vertex Group")
            col.prop_search(kb, "relative_key", key, "key_blocks",
                            text="Relative To")
    else:
        layout.prop(kb, "interpolation")
        row = layout.column()
        row.active = enable_edit_value
        row.prop(key, "eval_time")


def _draw_side_column(col, ob, key, kb, structure_enabled, names=None):
    """Draw the native side column plus the tool's buttons.

    ``names`` supplies the selection; when None the selection is read
    here once with state.selection_names.
    """
    if names is None:
        names = state.selection_names(ob)
    relative_ok = bool(key.use_relative)
    add_row = col.row()
    add_row.enabled = structure_enabled
    add_row.operator("xneko.shape_key_add_clean", icon='ADD', text="")

    # The remove button swaps to a placeholder while every target is
    # locked, so the greyed-out button explains itself on hover.
    locked = core.remove_blocked_by_lock(ob, names=names)
    remove_row = col.row()
    remove_row.enabled = structure_enabled and not locked
    if locked:
        remove_row.operator(
            "xneko.shape_key_remove_locked", icon='REMOVE', text="",
        )
    else:
        remove_row.operator(
            "xneko.shape_key_remove_custom", icon='REMOVE', text="",
        )

    basis_enabled = (
        structure_enabled
        and kb is not None
        and ob.active_shape_key_index > 0
        and len(key.key_blocks) > 1
    )

    # Tool buttons, in display order.
    col.separator()

    mix_row = col.row()
    mix_row.enabled = structure_enabled and relative_ok
    mix_row.operator("xneko.shape_key_new_from_mix",
                     icon='NLA_PUSHDOWN', text="")

    make_row = col.row()
    make_row.enabled = basis_enabled and relative_ok
    make_row.operator("xneko.shape_key_make_basis",
                      icon='ARROW_LEFTRIGHT', text="")

    # Apply and Duplicate use the shared selection helpers; Make Basis
    # uses the active row.
    apply_row = col.row()
    apply_row.enabled = (
        structure_enabled
        and core.can_apply_to_basis(ob, names=names)
        and relative_ok
    )
    apply_row.operator("xneko.shape_key_apply_to_basis",
                       icon='SHAPEKEY_DATA', text="")

    dup_row = col.row()
    dup_row.enabled = (
        structure_enabled
        and core.can_duplicate(ob, names=names)
        and relative_ok
    )
    dup_row.operator("xneko.shape_key_duplicate",
                     icon='DUPLICATE', text="")

    # Tree rows have no room for extra buttons; this column button
    # toggles the selected keys.
    toggle_row = col.row()
    toggle_row.enabled = structure_enabled and (
        bool(core.selected_non_basis(ob, names=names))
        or 0 < ob.active_shape_key_index < len(key.key_blocks)
    ) and relative_ok
    toggle_row.operator("xneko.shape_key_value_toggle",
                        icon='RADIOBUT_ON', text="")

    col.separator()
    col.menu("MESH_MT_shape_key_context_menu",
             icon='DOWNARROW_HLT', text="")

    if kb:
        col.separator()
        sub = col.column(align=True)
        sub.operator("object.shape_key_move",
                     icon='TRIA_UP', text="").type = 'UP'
        sub.operator("object.shape_key_move",
                     icon='TRIA_DOWN', text="").type = 'DOWN'

    col.separator()
    col.operator(
        "xneko.shape_key_toggle_rename_tools",
        text="",
        icon=('TRIA_DOWN' if core._rename_expand else 'TRIA_RIGHT'),
        emboss=False,
    )

    if core._rename_expand:
        tools = col.column(align=True)
        tools.operator("xneko.shape_key_lock_all",
                       text="", icon='LOCKED')
        tools.operator("xneko.shape_key_unlock_all",
                       text="", icon='UNLOCKED')
        tools.operator("xneko.shape_key_enable_all",
                       text="", icon='CHECKBOX_HLT')
        tools.operator("xneko.shape_key_disable_all",
                       text="", icon='CHECKBOX_DEHLT')
        tools.separator()
        tools.operator("xneko.shape_key_rename_r",
                       text="", icon='EVENT_R')
        tools.operator("xneko.shape_key_rename_l",
                       text="", icon='EVENT_L')
        tools.operator("xneko.shape_key_swap_rl",
                       text="", icon='FILE_REFRESH')
        tools.operator("xneko.shape_key_rename_settings",
                       text="", icon='PREFERENCES')


def _draw_shape_keys_panel_custom(self, context):
    """Replacement for DATA_PT_shape_keys.draw on the native branch.

    A failure shows one error label and reports the traceback once.
    """
    try:
        _draw_panel_body(self, context)
    except Exception as exc:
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
    ob = getattr(context, "object", None)
    if ob is None or getattr(ob, "data", None) is None:
        return
    key = ob.data.shape_keys
    if key is None:
        # No shape keys: delegate to the original draw.
        if _original_draw is not None:
            _original_draw(self, context)
        return

    kb = ob.active_shape_key
    enable_edit = ob.mode != 'EDIT'
    enable_pin = bool(
        enable_edit or (ob.use_shape_key_edit_mode and ob.type == 'MESH')
    )
    structure_enabled = enable_edit

    row = layout.row()
    # The native tree uses Blender's default row count.
    row.template_shape_key_tree()

    col = row.column(align=True)
    # Read the selection once for the side column.
    names = state.selection_names(ob)
    _draw_side_column(
        col, ob, key, kb, structure_enabled, names=names
    )

    if ob.type == 'MESH':
        row = layout.row(align=True)
        row.use_property_split = False
        row.alignment = 'LEFT'
        row.prop(ob, "add_rest_position_attribute")

    if kb:
        split = layout.split(factor=0.4)
        row = split.row()
        row.enabled = enable_edit
        row.prop(key, "use_relative")

        row = split.row()
        row.alignment = 'RIGHT'

        sub = row.row(align=True)
        sub.label()
        subsub = sub.row(align=True)
        subsub.active = enable_pin
        subsub.prop(ob, "show_only_shape_key", text="")
        sub.prop(ob, "use_shape_key_edit_mode", text="")

        sub = row.row()
        if key.use_relative:
            sub.operator("object.shape_key_clear", icon='X', text="")
        else:
            sub.operator("object.shape_key_retime",
                         icon='RECOVER_LAST', text="")

        _draw_native_properties(context, layout)


def install(ctx):
    """Swap DATA_PT_shape_keys.draw for the extended native column."""
    global _record, _original_draw, _native_props_error_logged
    if _record is not None:
        return
    _native_props_error_logged = False
    _resolve_native_props_draw()
    panel_cls = getattr(bpy.types, "DATA_PT_shape_keys", None)
    if panel_cls is None:
        report_tool_error(
            "shape key plus extra panel skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "DATA_PT_shape_keys",
                "effect": "the XNeko Tools shape key buttons were not added",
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
            "shape key plus extra panel skipped",
            extra={
                "tool_id": "shape_key_plus",
                "field": "DATA_PT_shape_keys.draw",
                "effect": "the XNeko Tools shape key buttons were not added",
            },
        )
        return
    _record = record
    _original_draw = record["original"]
    if ctx is not None:
        ctx.register_teardown(uninstall)


def uninstall():
    """Put the original draw back."""
    global _record, _original_draw, _native_props_draw
    global _native_props_degraded
    record = _record
    _record = None
    _original_draw = None
    _native_props_draw = None
    _native_props_degraded = False
    if record is not None:
        compat.restore_panel_draw(record)
