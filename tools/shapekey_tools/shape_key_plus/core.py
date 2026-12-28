"""Shape Key Plus — operators, preference readers and lifecycle wiring.

This module owns the operators, reorder state and the on_load/on_unload
branch that installs the panel patch for the active UI branch.
"""

import contextlib
import time
from array import array

import bpy
from bpy.props import BoolProperty, IntProperty, StringProperty

try:
    import numpy as _np
except Exception:  # noqa: BLE001 - trimmed builds may not ship numpy
    _np = None

from ....xneko_api import get_tool_prefs
from . import compat
from . import state


def draw_preferences(layout, context, prefs):
    # The wheel settings tune the 4.x grip reorder only. 5.2+ reorders by
    # dragging rows in the native tree, so the whole block is left out
    # there: the properties still exist (presets keep loading), they just
    # have nothing to control on that branch.
    if compat.use_native_ui():
        note = layout.column(align=True)
        note.scale_y = 0.8
        note.label(
            text="Reordering uses the native tree drag on this version.",
            icon='INFO',
        )
        return

    col = layout.column(align=True)
    prefs.prop(col, "wheel_acceleration")

    accel_on = bool(getattr(prefs, "wheel_acceleration", False))

    grid = col.grid_flow(row_major=True, columns=2, align=True)
    grid.use_property_split = True

    # Base Step: occupies the first cell of the first row, always enabled.
    cell = grid.column()
    cell.use_property_split = True
    prefs.prop(cell, "scroll_step")

    # Empty cell so Base Step spans the whole row.
    grid.label(text="")

    # The remaining four settings are gated by the acceleration switch.
    for name in ("max_scroll_step", "accel_step",
                 "wheel_fast_ms", "wheel_slow_ms"):
        cell = grid.column()
        cell.use_property_split = True
        cell.active = accel_on
        prefs.prop(cell, name)


def _get_prefs():
    return get_tool_prefs("shape_key_plus")


def _pref(prefs, name, fallback):
    if prefs is None:
        return fallback
    try:
        return getattr(prefs, name)
    except AttributeError:
        return fallback


def _read_wheel_prefs():
    """Read the wheel-reorder preferences once for a drag session.

    Returns the step sizes, acceleration switch and timing thresholds.
    The drag modal uses the cached values so wheel events never touch
    the add-on preferences.
    """
    prefs = _get_prefs()
    scroll_step = max(1, int(_pref(prefs, "scroll_step", 1)))
    max_scroll_step = max(
        scroll_step, int(_pref(prefs, "max_scroll_step", scroll_step))
    )
    accel_step = max(1, int(_pref(prefs, "accel_step", 1)))
    fast_ms = int(_pref(prefs, "wheel_fast_ms", 150))
    slow_ms = int(_pref(prefs, "wheel_slow_ms", 400))
    return {
        "scroll_step": scroll_step,
        "max_scroll_step": max_scroll_step,
        "accel_step": accel_step,
        "wheel_acceleration": bool(
            _pref(prefs, "wheel_acceleration", False)
        ),
        "wheel_fast_dt": max(0.01, fast_ms / 1000.0),
        "wheel_slow_dt": max(0.02, slow_ms / 1000.0),
    }


# =====================================================================
# Transient UI state
# =====================================================================

# Shared between the modal operator and the UIList draw code.
_drag_state = {"active": False, "obj_name": "", "target": -1}


# Rename Tools block expand state. Module-level so it never ends up
# in the .blend file; it resets on Blender restart or plugin reload.
_rename_expand = False


def _toggle_rename_expand():
    global _rename_expand
    _rename_expand = not _rename_expand


# Shape keys list height, in rows.
#
# LIST_ROWS_BASE     -> visible rows while the More Tools block is collapsed
# RENAME_EXTRA_ROWS  -> extra rows added while it is open
#
# Both panels read the same numbers so the two branches look alike: the
# 4.x panel passes the value to template_list(rows=...), the 5.x panel
# turns it into a minimum height for the native tree, which has no rows
# argument of its own. Tune here once and both branches follow.
LIST_ROWS_BASE = 11
RENAME_EXTRA_ROWS = 11


def list_rows():
    """Rows the shape key list should be at least tall right now."""
    return LIST_ROWS_BASE + (
        RENAME_EXTRA_ROWS if _rename_expand else 0
    )


def _resolve_bulk_targets(obj):
    """Return the key blocks a bulk lock / mute action should touch.

    Two or more selected keys scope the action to the selection;
    otherwise every non-Basis key is targeted. Basis is never touched.
    """
    if not obj or not obj.data.shape_keys:
        return []

    key_blocks = obj.data.shape_keys.key_blocks
    if len(key_blocks) <= 1:
        return []

    state.reconcile_active(obj)
    sel = set(state.get_names(obj))
    if len(sel) >= 2:
        return [kb for kb in key_blocks[1:] if kb.name in sel]
    return list(key_blocks[1:])


def remove_blocked_by_lock(obj, names=None):
    """True when the current delete target is entirely locked.

    Blender raises on a locked key and the batch path fails when every
    target is locked. Read-only; ``names`` supplies a selection when
    already read.
    """
    if not obj or not obj.data.shape_keys:
        return False
    blocks = obj.data.shape_keys.key_blocks
    if not len(blocks):
        return False

    if names is None:
        names = state.get_names(obj)
    sel = set(names)
    sel.discard(blocks[0].name)   # Basis is never a batch target
    if len(sel) < 2:
        idx = obj.active_shape_key_index
        if idx < 0 or idx >= len(blocks):
            return False
        return bool(blocks[idx].lock_shape)

    targets = [kb for kb in blocks if kb.name in sel]
    return bool(targets) and all(kb.lock_shape for kb in targets)


def _in_edit_mode(obj):
    """True when the active object is in Edit Mode.

    Structural operators reject Edit Mode even when invoked from a
    script, matching the built-in panel.
    """
    return bool(obj and obj.mode == 'EDIT')


# =====================================================================
# Drag / reorder helpers (4.2-4.5 grip wheel reorder)
# =====================================================================


def _tag_properties_redraw(context):
    screen = getattr(context, "screen", None)
    if screen is None:
        wm = getattr(context, "window_manager", None)
        for window in getattr(wm, "windows", ()) or ():
            screen = getattr(window, "screen", None)
            if screen is not None:
                break
    if screen is None:
        return
    for area in getattr(screen, "areas", ()) or ():
        if area.type == 'PROPERTIES':
            area.tag_redraw()


def clamp_block_delta(indices, delta, max_index):
    """Clamp a block move so it stays inside rows 1..max_index."""
    if not indices:
        return 0
    delta = int(delta)
    if delta > 0:
        headroom = max(0, max_index - max(indices))
        return min(delta, headroom)
    if delta < 0:
        headroom = max(0, min(indices) - 1)
        return max(delta, -headroom)
    return 0


def _shape_key_move_step(context, obj, direction):
    """Run one native shape_key_move; True when the active row advanced."""
    previous = obj.active_shape_key_index
    with context.temp_override(object=obj, active_object=obj):
        result = bpy.ops.object.shape_key_move(type=direction)
    return ('FINISHED' in result
            and obj.active_shape_key_index != previous)


def _move_to_index(context, obj, target):
    """Move the active key block to ``target`` with the fewest steps.

    Returns True when the active row is ``target`` afterwards; a failed
    step restores the starting row and returns False.
    """
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return False
    try:
        target = int(target)
    except (TypeError, ValueError):
        return False
    if target < 0 or target >= len(blocks):
        return False
    start = obj.active_shape_key_index
    if start == target:
        return True
    if start < 0 or start >= len(blocks):
        return False

    suspended = None
    if state.uses_native_select(obj) and any(kb.select for kb in blocks):
        saved_names = state.get_names(obj)
        anchor_index = state.get_anchor(obj)
        anchor_name = ""
        if anchor_index is not None and 0 <= anchor_index < len(blocks):
            anchor_name = blocks[anchor_index].name
        state.clear(obj)
        suspended = (saved_names, anchor_name)

    moved = True
    try:
        if start < target:
            for _ in range(target - start):
                if not _shape_key_move_step(context, obj, 'DOWN'):
                    moved = False
                    break
        elif (start > 1
              and 1 + abs(target - 1) < start - target):
            if not _shape_key_move_step(context, obj, 'TOP'):
                moved = False
            while moved and obj.active_shape_key_index != target:
                direction = (
                    'UP' if obj.active_shape_key_index > target else 'DOWN'
                )
                if not _shape_key_move_step(context, obj, direction):
                    moved = False
        else:
            for _ in range(start - target):
                if not _shape_key_move_step(context, obj, 'UP'):
                    moved = False
                    break
        if not moved or obj.active_shape_key_index != target:
            _restore_shape_key_row(context, obj, start)
            return False
        return True
    finally:
        if suspended is not None:
            names, anchor_name = suspended
            state.set_names(obj, names, anchor=anchor_name)


def apply_block_move(obj, indices, delta, max_index, context=None,
                     report=None):
    """Move the selected keys as one contiguous block.

    The block is walked in the direction of travel so already-moved
    neighbours keep it together. Returns the applied delta, or 0 when
    clamped out or a native move fails.
    """
    if obj is None or getattr(obj, "data", None) is None:
        return 0
    shape_keys = getattr(obj.data, "shape_keys", None)
    if shape_keys is None:
        return 0
    blocks = shape_keys.key_blocks
    if not len(blocks):
        return 0
    if context is None:
        context = bpy.context

    try:
        max_index = min(int(max_index), len(blocks) - 1)
    except (TypeError, ValueError):
        max_index = len(blocks) - 1

    valid = sorted({
        int(i) for i in indices
        if isinstance(i, int) and 1 <= i <= max_index
    })
    if not valid:
        return 0

    delta = clamp_block_delta(valid, delta, max_index)
    if delta == 0:
        return 0

    if _in_edit_mode(obj):
        if report is not None:
            report({'INFO'},
                   "Reordering shape keys requires Object Mode")
        return 0
    reason = write_block_reason(obj)
    if reason:
        if report is not None:
            report({'ERROR'}, WRITE_BLOCK_MESSAGES[reason])
        return 0

    # 5.2+ ShapeKey.select flags make shape_key_move carry the whole
    # selected block along, so suspend them while stepping individual
    # keys; the selection is put back before returning.
    suspended = None
    if state.uses_native_select(obj) and any(kb.select for kb in blocks):
        saved_names = state.get_names(obj)
        anchor_index = state.get_anchor(obj)
        anchor_name = ""
        if anchor_index is not None and 0 <= anchor_index < len(blocks):
            anchor_name = blocks[anchor_index].name
        state.clear(obj)
        suspended = (saved_names, anchor_name)

    try:
        with undo_coalesced("Reorder Shape Keys"):
            count = len(valid)
            max_steps = (
                count * abs(delta) + count * (count - 1) // 2 + 4
            )
            steps = 0

            def move_one(direction):
                nonlocal steps
                if steps >= max_steps:
                    if report is not None:
                        report({'ERROR'},
                               "Reorder stopped: move step limit reached")
                    return False
                steps += 1
                if not _shape_key_move_step(context, obj, direction):
                    if report is not None:
                        report(
                            {'ERROR'},
                            "Reorder failed: shape key move did not complete",
                        )
                    return False
                return True

            if delta > 0:
                ceiling = max_index
                for rank, idx in enumerate(reversed(valid)):
                    obj.active_shape_key_index = idx
                    remaining = delta + rank
                    while (remaining > 0
                           and obj.active_shape_key_index < ceiling):
                        if not move_one('DOWN'):
                            return 0
                        remaining -= 1
                    ceiling = obj.active_shape_key_index - 1
            else:
                # Basis lives at index 0 and cannot be crossed, so the
                # block can never reach that slot.
                floor = 1
                for rank, idx in enumerate(valid):
                    obj.active_shape_key_index = idx
                    remaining = -delta + rank
                    while (remaining > 0
                           and obj.active_shape_key_index > floor):
                        if not move_one('UP'):
                            return 0
                        remaining -= 1
                    floor = obj.active_shape_key_index + 1
            state.set_last_active(obj, obj.active_shape_key_index)
        return delta
    finally:
        if suspended is not None:
            names, anchor_name = suspended
            state.set_names(obj, names, anchor=anchor_name)


def restore_drag_active(obj, active_index):
    """Restore only the active row after a cancelled wheel preview."""
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return
    if 0 <= int(active_index) < len(blocks):
        obj.active_shape_key_index = int(active_index)
    state.set_last_active(obj, obj.active_shape_key_index)


def restore_drag_snapshot(obj, active_index, names, anchor_index):
    """Restore active row and selection after a cancelled row drag."""
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return
    if 0 <= int(active_index) < len(blocks):
        obj.active_shape_key_index = int(active_index)
    state.set_names(
        obj, list(names), last_active=obj.active_shape_key_index,
    )
    if anchor_index is None:
        state.set_anchor(obj, None)
    else:
        state.set_anchor(obj, int(anchor_index))
    state.set_last_active(obj, obj.active_shape_key_index)


# =====================================================================
# Rename helpers (R / L suffix)
# =====================================================================


def _split_rl_suffix(name, r_suffix, l_suffix):
    """Split a shape key name into (base, side).

    ``side`` is 'R', 'L', or None. A tail matches only the configured
    suffix for that side; the returned base has trailing separators
    stripped.
    """
    stripped = name.rstrip()
    if not stripped:
        return stripped, None

    if r_suffix and stripped.endswith(r_suffix):
        return stripped[:-len(r_suffix)].rstrip('._ '), 'R'
    if l_suffix and stripped.endswith(l_suffix):
        return stripped[:-len(l_suffix)].rstrip('._ '), 'L'

    return stripped, None


def _rename_locked_to_suffix(obj, target_side, r_suffix, l_suffix):
    """Append the target suffix to every name that has no R/L tail.

    Targets are the selection, else the locked keys, else the active
    key. Names that already end in R or L are left unchanged.
    """
    if not obj or not obj.data.shape_keys:
        return {'CANCELLED'}

    key_blocks = obj.data.shape_keys.key_blocks

    state.reconcile_active(obj)
    sel = set(state.get_names(obj))
    if sel:
        targets = [kb for kb in key_blocks[1:] if kb.name in sel]
        if not targets:
            return {'CANCELLED'}
    else:
        locked_keys = [kb for kb in key_blocks[1:] if kb.lock_shape]
        if locked_keys:
            targets = locked_keys
        else:
            idx = obj.active_shape_key_index
            if idx <= 0 or idx >= len(key_blocks):
                return {'CANCELLED'}
            targets = [key_blocks[idx]]

    new_suffix = r_suffix if target_side == 'R' else l_suffix
    renamed = 0
    rename_map = {}
    for kb in targets:
        base, side = _split_rl_suffix(kb.name, r_suffix, l_suffix)
        if side is not None:
            # Already on R or L. Skip; Swap R/L is the tool for
            # changing sides.
            continue
        old_name = kb.name
        kb.name = f"{base}{new_suffix}"
        rename_map[old_name] = kb.name
        renamed += 1

    if renamed == 0:
        return {'CANCELLED'}
    state.rename_selected(obj, rename_map)
    return {'FINISHED'}


def _swap_locked_r_l_keys(obj, r_suffix, l_suffix):
    """Flip the R/L suffix of every locked shape key.

    A key ending in R becomes L and vice versa. Renames run in two
    passes (temporary names first) so two keys never collide. Drivers
    stay bound because Blender remaps the data path on each rename.
    """
    if not obj or not obj.data.shape_keys:
        return {'CANCELLED'}

    key_blocks = obj.data.shape_keys.key_blocks

    state.reconcile_active(obj)
    sel = set(state.get_names(obj))
    if sel:
        targets = []
        for kb in key_blocks[1:]:
            if kb.name not in sel:
                continue
            base, side = _split_rl_suffix(kb.name, r_suffix, l_suffix)
            if side in ('R', 'L'):
                targets.append((kb, base, side))
        # A selection made entirely of suffix-less keys has nothing
        # to flip. Bail out rather than silently switching to a
        # different target set the user did not ask for.
        if not targets:
            return {'CANCELLED'}
    else:
        locked_targets = []
        for kb in key_blocks[1:]:
            if not kb.lock_shape:
                continue
            base, side = _split_rl_suffix(kb.name, r_suffix, l_suffix)
            if side in ('R', 'L'):
                locked_targets.append((kb, base, side))

        if locked_targets:
            targets = locked_targets
        else:
            idx = obj.active_shape_key_index
            if idx <= 0 or idx >= len(key_blocks):
                return {'CANCELLED'}
            active = key_blocks[idx]
            base, side = _split_rl_suffix(active.name, r_suffix,
                                          l_suffix)
            if side not in ('R', 'L'):
                return {'CANCELLED'}
            targets = [(active, base, side)]

    # Pass 1: temporary names to avoid collisions.
    original_names = {kb: kb.name for kb, _base, _side in targets}
    try:
        for i, (kb, base, side) in enumerate(targets):
            kb.name = f"__rlswap_{i:02d}_{base}"

        # Pass 2: apply the flipped suffix.
        for kb, base, side in targets:
            new_suffix = l_suffix if side == 'R' else r_suffix
            kb.name = f"{base}{new_suffix}"
    except Exception:
        # Restore every recorded name before letting the error escape.
        for kb, name in original_names.items():
            try:
                kb.name = name
            except (RuntimeError, TypeError, ValueError):
                # A block that vanished cannot be renamed back.
                pass
        raise

    state.rename_selected(obj, {
        original_names[kb]: kb.name for kb, _base, _side in targets
    })

    return {'FINISHED'}


# =====================================================================
# Select operator
# =====================================================================

class XNEKO_OT_shape_key_select(bpy.types.Operator):
    bl_idname = "xneko.shape_key_select"
    bl_label = "Select Shape Key"
    bl_description = "Click to select. Shift for range, Ctrl for multi-select"
    # INTERNAL keeps this UI-only operator out of the F3 search. No
    # UNDO flag: the operator only touches the shape key selection
    # state and active_shape_key_index, so pushing an undo step here
    # would make Ctrl+Z step through selections before it reached the
    # user's last real edit.
    bl_options = {'INTERNAL'}

    clicked_index: IntProperty(default=-1)

    def invoke(self, context, event):
        obj = context.object
        if not obj or not obj.data.shape_keys:
            return {'CANCELLED'}

        blocks = obj.data.shape_keys.key_blocks
        if self.clicked_index < 0 or self.clicked_index >= len(blocks):
            return {'CANCELLED'}

        index = self.clicked_index
        name = blocks[index].name

        with state.batch(obj):
            state.reconcile_active(obj)
            if event.shift:
                anchor = state.get_anchor(obj)
                if anchor is None:
                    anchor = index
                state.select_range(obj, anchor, index)
            elif event.ctrl:
                state.toggle(obj, index)
                state.set_anchor(obj, index)
            else:
                if set(state.get_names(obj)) == {name}:
                    state.clear(obj)
                else:
                    state.select_only(obj, index)
                state.set_anchor(obj, index)

            obj.active_shape_key_index = index
            state.set_last_active(obj, index)
        return {'FINISHED'}


# =====================================================================
# Legacy row click / rename (4.2-4.5 custom list rows)
# =====================================================================

# Double-click bookkeeping for xneko.shape_key_row_click. Module-level
# transient state, reset on file load and unload.
_last_row_click = {"obj": "", "index": -1, "time": 0.0}


def _reset_last_row_click():
    _last_row_click["obj"] = ""
    _last_row_click["index"] = -1
    _last_row_click["time"] = 0.0


def _row_double_click_window(context):
    try:
        ms = float(context.preferences.inputs.mouse_double_click_time)
    except (AttributeError, TypeError, ValueError):
        ms = 500.0
    return max(0.0, ms / 1000.0) + 0.15


def _note_row_click(obj, index, now, window):
    """Record a row click; return True when it completes a double click."""
    last = _last_row_click
    is_double = (
        last["obj"] == obj.name
        and last["index"] == index
        and (now - last["time"]) <= window
    )
    last["obj"] = obj.name
    last["index"] = index
    last["time"] = now
    return is_double


def _obj_key_blocks(obj):
    data = getattr(obj, "data", None) if obj is not None else None
    if data is None:
        return None
    shape_keys = getattr(data, "shape_keys", None)
    if shape_keys is None:
        return None
    return shape_keys.key_blocks


def _shape_keys_readonly(obj):
    """True when the mesh or its Key datablock is linked read-only."""
    data = getattr(obj, "data", None) if obj is not None else None
    if data is None:
        return False
    if data.library is not None and data.override_library is None:
        return True
    shape_keys = getattr(data, "shape_keys", None)
    if shape_keys is not None:
        if (shape_keys.library is not None
                and shape_keys.override_library is None):
            return True
    return False


# One wording table for every write guard: the same reason always
# produces the same sentence, so the linked-data message cannot drift
# between operators.
WRITE_BLOCK_MESSAGES = {
    "no_object": "Select a mesh object",
    "no_data": "Select a mesh object",
    "linked": "Linked shape keys are read-only",
    "no_keys": "No shape keys on this object",
}


def write_block_reason(obj, need_keys=True):
    """Return why `obj` cannot take a shape-key write ('' when it can).

    ``need_keys=False`` accepts an object that has no Key datablock yet,
    because Add Shape Key must be able to create the first Basis.
    """
    if obj is None:
        return "no_object"
    if getattr(obj, "type", None) != 'MESH':
        return "no_data"
    if getattr(obj, "data", None) is None:
        return "no_data"
    if _shape_keys_readonly(obj):
        return "linked"
    if need_keys and getattr(obj.data, "shape_keys", None) is None:
        return "no_keys"
    return ""


def can_write(obj, need_keys=True):
    """True when a shape-key write is allowed on `obj`."""
    return not write_block_reason(obj, need_keys)


def require_writable(obj, report, need_keys=True):
    """Report the block reason once and return False when blocked.

    Called before any selection reconciliation: the legacy backend
    writes the Key datablock, so a guard after it would raise first.
    """
    reason = write_block_reason(obj, need_keys)
    if not reason:
        return True
    if report is not None:
        report({'ERROR'}, WRITE_BLOCK_MESSAGES[reason])
    return False


def _resolve_rename_target(obj, index):
    blocks = _obj_key_blocks(obj)
    if blocks is None:
        return None, -1
    if index < 0:
        index = obj.active_shape_key_index
    if index < 0 or index >= len(blocks):
        return None, -1
    return blocks[index], index


def row_click(obj, index, *, ctrl=False, shift=False, alt=False):
    """Apply one list-row click to the shape key selection state.

    Plain selects only the row, Ctrl toggles, Shift extends from the
    anchor and Alt deselects. Basis only becomes active and clears the
    selection. Returns the operator result set.
    """
    blocks = _obj_key_blocks(obj)
    if blocks is None or index < 0 or index >= len(blocks):
        return {'CANCELLED'}

    with state.batch(obj):
        if index == 0:
            obj.active_shape_key_index = 0
            state.clear(obj)
            state.set_last_active(obj, 0)
            return {'FINISHED'}

        state.reconcile_active(obj)

        if alt:
            if state.is_selected(obj, index):
                state.toggle(obj, index)
        elif ctrl:
            state.toggle(obj, index)
            state.set_anchor(obj, index)
        elif shift:
            anchor = state.get_anchor(obj)
            if anchor is None:
                anchor = index
                state.set_anchor(obj, index)
            state.select_range(obj, anchor, index)
        else:
            state.select_only(obj, index)
            state.set_anchor(obj, index)

        obj.active_shape_key_index = index
        state.set_last_active(obj, index)
    return {'FINISHED'}


def prepare_row_context_menu(obj, index):
    """Make the right-clicked row active before showing its menu."""
    blocks = _obj_key_blocks(obj)
    if blocks is None or index < 0 or index >= len(blocks):
        return False
    if index == 0:
        row_click(obj, 0)
        return True
    with state.batch(obj):
        state.reconcile_active(obj)
        if not state.is_selected(obj, index):
            state.select_only(obj, index)
            state.set_anchor(obj, index)
        obj.active_shape_key_index = index
        state.set_last_active(obj, index)
    return True


def draw_row_context_menu(menu, context):
    """Popup menu aligned with 5.2's shape key tree context menu."""
    layout = menu.layout
    obj = getattr(context, "object", None)
    col = layout.column()
    col.enabled = obj is not None and obj.mode != 'EDIT'
    col.operator("xneko.shape_key_make_basis", text="Make Basis")
    col.operator("xneko.shape_key_apply_to_basis", text="Apply to Basis")
    col.operator(
        "xneko.shape_key_duplicate", icon='DUPLICATE', text="Duplicate"
    )
    col.separator()
    top = col.operator(
        "object.shape_key_move", icon='TRIA_UP_BAR',
        text="Move After Basis",
    )
    top.type = 'TOP'
    bottom = col.operator(
        "object.shape_key_move", icon='TRIA_DOWN_BAR',
        text="Move to Last",
    )
    bottom.type = 'BOTTOM'


def open_row_context_menu(context):
    window_manager = getattr(context, "window_manager", None)
    if window_manager is None:
        return None
    return window_manager.popup_menu(
        draw_row_context_menu, title="Shape Key"
    )


class XNEKO_OT_shape_key_row_click(bpy.types.Operator):
    bl_idname = "xneko.shape_key_row_click"
    bl_label = "Select Shape Key Row"
    bl_description = (
        "Click to select this shape key. Ctrl toggles, Shift selects a "
        "range, Alt deselects; double-click to rename"
    )
    bl_options = {'INTERNAL'}

    index: IntProperty(default=-1)

    def execute(self, context):
        return row_click(context.object, self.index)

    def invoke(self, context, event):
        obj = context.object
        blocks = _obj_key_blocks(obj)
        if (blocks is None or self.index < 0
                or self.index >= len(blocks)):
            return {'CANCELLED'}

        # Panel buttons activate on mouse release, so the click is
        # handled here; a modal opened from invoke would miss it.
        window = _row_double_click_window(context)
        is_double = _note_row_click(
            obj, self.index, time.monotonic(), window
        )
        if is_double:
            _reset_last_row_click()
            try:
                bpy.ops.xneko.shape_key_rename(
                    'INVOKE_DEFAULT', index=self.index
                )
            except RuntimeError as exc:
                self.report({'WARNING'}, str(exc))
                return {'CANCELLED'}
            return {'FINISHED'}
        return row_click(
            obj, self.index,
            ctrl=bool(getattr(event, "ctrl", False)),
            shift=bool(getattr(event, "shift", False)),
            alt=bool(getattr(event, "alt", False)),
        )


class XNEKO_OT_shape_key_rename(bpy.types.Operator):
    bl_idname = "xneko.shape_key_rename"
    bl_label = "Rename Shape Key"
    bl_description = "Rename the shape key"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty(default=-1)
    name: StringProperty(name="Name", default="")

    def invoke(self, context, event):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}
        kb, idx = _resolve_rename_target(obj, self.index)
        if kb is None:
            self.report({'ERROR'}, "No shape key to rename")
            return {'CANCELLED'}
        self.index = idx
        self.name = kb.name
        return context.window_manager.invoke_props_dialog(self, width=240)

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.prop(self, "name", text="Name")

        layout.separator()
        note = layout.column(align=True)
        note.scale_y = 0.8
        note.label(text="Empty names are rejected.", icon='INFO')
        note.label(text="A name already in use gets a .001 suffix.")

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}
        kb, _idx = _resolve_rename_target(obj, self.index)
        if kb is None:
            self.report({'ERROR'}, "No shape key to rename")
            return {'CANCELLED'}

        requested = self.name.strip()
        if not requested:
            self.report({'ERROR'}, "Shape key name cannot be empty")
            return {'CANCELLED'}

        old_name = kb.name
        try:
            kb.name = requested
        except (RuntimeError, TypeError, AttributeError) as exc:
            self.report({'ERROR'}, f"Rename failed: {exc}")
            return {'CANCELLED'}
        actual = kb.name
        state.rename_selected(obj, {old_name: actual})
        if actual != requested:
            self.report(
                {'INFO'},
                f"Name already in use, renamed to '{actual}'",
            )
        return {'FINISHED'}


# =====================================================================
# Custom remove operator (single / batch depending on selection size)
# =====================================================================

class XNEKO_OT_shape_key_remove_locked(bpy.types.Operator):
    """Placeholder operator shown while the delete target is locked.

    It carries a different bl_description so hovering the greyed-out
    button explains why it is disabled.
    """
    bl_idname = "xneko.shape_key_remove_locked"
    bl_label = "Remove Shape Key"
    bl_description = "Locked shape keys cannot be removed"
    bl_options = {'REGISTER'}

    def execute(self, context):
        self.report(
            {'WARNING'},
            "Locked shape keys cannot be removed",
        )
        return {'CANCELLED'}


class XNEKO_OT_shape_key_remove_custom(bpy.types.Operator):
    bl_idname = "xneko.shape_key_remove_custom"
    bl_label = "Remove Shape Key"
    bl_description = (
        "Remove the active shape key. If two or more keys are selected, "
        "remove all selected keys at once"
    )
    bl_options = {'REGISTER', 'UNDO'}

    all: BoolProperty(default=False)

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}

        # Structural edits require Object Mode. The button is greyed
        # out in Edit Mode, but a script can still invoke the operator
        # directly, so it is rejected here too.
        if _in_edit_mode(obj):
            self.report({'INFO'},
                        "Removing shape keys requires Object Mode")
            return {'CANCELLED'}

        if self.all:
            # "Remove all" delegates to the native operator.
            return bpy.ops.object.shape_key_remove(all=True)

        blocks = obj.data.shape_keys.key_blocks
        if not blocks:
            return {'CANCELLED'}

        state.reconcile_active(obj)
        sel = set(state.get_names(obj))
        sel.discard(blocks[0].name)   # Never touch Basis

        if len(sel) >= 2:
            # Batch delete: walk indices from highest to lowest so
            # the indices of the rows we still need to remove do
            # not shift. Locked keys are skipped, so a selection
            # that mixes locked and unlocked keys still deletes
            # the unlocked ones without tripping Blender's
            # RuntimeError.
            indices = [
                i for i, kb in enumerate(blocks)
                if kb.name in sel and not kb.lock_shape
            ]
            skipped = sum(
                1 for kb in blocks if kb.name in sel and kb.lock_shape
            )
            indices.sort(reverse=True)
            if not indices:
                self.report({'WARNING'},
                            "Locked shape keys cannot be removed")
                return {'CANCELLED'}

            # On 5.2+ the native remove operator deletes every key with
            # ShapeKey.select set, not just the active one. Clear the
            # flags so each loop iteration removes only its index.
            if state.uses_native_select(obj):
                state.clear(obj)
            wm = context.window_manager
            total = len(indices)
            done = 0
            failed = 0
            last_error = ""
            wm.progress_begin(0, total)
            try:
                with undo_coalesced("Remove Shape Keys"):
                    for n, i in enumerate(indices):
                        obj.active_shape_key_index = i
                        try:
                            bpy.ops.object.shape_key_remove()
                        except (RuntimeError, TypeError) as exc:
                            failed += 1
                            last_error = str(exc)
                        else:
                            done += 1
                        # Throttle progress updates to reduce redraws.
                        if (n & 3) == 0 or n == total - 1:
                            wm.progress_update(n + 1)
            finally:
                wm.progress_end()

            state.clear(obj)
            message = (
                "Remove Shape Keys: done=%d skipped=%d failed=%d"
                % (done, skipped, failed)
            )
            if failed and last_error:
                message += " (last error: %s)" % last_error
            self.report({'WARNING'} if failed else {'INFO'}, message)
            if done == 0 and failed:
                return {'CANCELLED'}
            return {'FINISHED'}

        # Single selection or none: only a locked target is intercepted
        # up front. Everything else goes to the native operator; a
        # RuntimeError is reported instead of aborting the click.
        idx = obj.active_shape_key_index
        if idx < 0 or idx >= len(blocks):
            return {'CANCELLED'}
        if blocks[idx].lock_shape:
            self.report({'WARNING'},
                        "Locked shape keys cannot be removed")
            return {'CANCELLED'}
        try:
            return bpy.ops.object.shape_key_remove(all=False)
        except RuntimeError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}


# =====================================================================
# Clean add (zero existing values so the new key starts from Basis)
# =====================================================================

class XNEKO_OT_shape_key_add_clean(bpy.types.Operator):
    bl_idname = "xneko.shape_key_add_clean"
    bl_label = "Add Shape Key"
    bl_description = (
        "Add a new shape key directly below the active key. Existing "
        "shape key values are temporarily zeroed so the new key "
        "starts from Basis instead of the current mix"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report, need_keys=False):
            return {'CANCELLED'}
        if not obj.data.shape_keys:
            # No shape keys yet: the native operator creates only Basis,
            # so there is nothing to reposition.
            return bpy.ops.object.shape_key_add()

        if _in_edit_mode(obj):
            return bpy.ops.object.shape_key_add()

        blocks = obj.data.shape_keys.key_blocks
        state.reconcile_active(obj)

        # shape_key_add appends at the bottom and makes the new key
        # active, so record the row it should land after first.
        insert_after = obj.active_shape_key_index
        if insert_after < 0 or insert_after >= len(blocks):
            insert_after = len(blocks) - 1
        target_index = insert_after + 1

        saved = [(kb, kb.value) for kb in blocks[1:]]

        with undo_coalesced("Add Shape Key"):
            # Skip the zero pass when every value is already zero.
            if not any(value for _, value in saved):
                result = bpy.ops.object.shape_key_add()
            else:
                for kb, _ in saved:
                    kb.value = 0.0
                try:
                    result = bpy.ops.object.shape_key_add()
                finally:
                    for kb, value in saved:
                        kb.value = value

            if 'FINISHED' not in result:
                return result

            if state.uses_native_select(obj):
                state.clear(obj)
            if obj.active_shape_key_index > target_index:
                _move_to_index(context, obj, target_index)

        new_active = obj.active_shape_key_index
        state.select_only(obj, new_active)
        state.set_anchor(obj, new_active)

        return result


# =====================================================================
# New shape from mix
# =====================================================================

class XNEKO_OT_shape_key_new_from_mix(bpy.types.Operator):
    bl_idname = "xneko.shape_key_new_from_mix"
    bl_label = "New Shape From Mix"
    bl_description = (
        "Create a new shape key from the mix of the currently selected "
        "shape keys and place it right below the active key. Only the "
        "selected keys are mixed, unlike the native New Combined which "
        "mixes all keys. With no selection, only the active key is mixed"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}

        if _in_edit_mode(obj):
            self.report({'INFO'},
                        "Creating shape keys requires Object Mode")
            return {'CANCELLED'}

        blocks = obj.data.shape_keys.key_blocks
        if not blocks:
            return {'CANCELLED'}

        active_index = obj.active_shape_key_index
        if active_index < 0 or active_index >= len(blocks):
            return {'CANCELLED'}

        # The new key goes into the slot right after the active key.
        target_index = active_index + 1

        # With nothing selected, mix only the active key.
        state.reconcile_active(obj)
        sel = set(state.get_names(obj))
        if not sel:
            sel = {blocks[active_index].name}

        # shape_key_add(from_mix=True) reads every live key value, so
        # zero the unselected ones and restore them afterwards.
        saved_values = []
        for kb in blocks[1:]:
            if kb.name in sel:
                continue
            saved_values.append((kb, kb.value))
            kb.value = 0.0

        try:
            with undo_coalesced("New Shape From Mix"):
                try:
                    bpy.ops.object.shape_key_add(from_mix=True)
                    if state.uses_native_select(obj):
                        state.clear(obj)
                    if obj.active_shape_key_index > target_index:
                        _move_to_index(context, obj, target_index)
                finally:
                    # Restore values before the coalesced block exits.
                    for kb, value in saved_values:
                        kb.value = value
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        # Mirror the new active key into our own selection state so the
        # next draw_item does not restore the pre-operation selection
        # and leave the delete button pointing at the wrong rows.
        new_active = obj.active_shape_key_index
        state.select_only(obj, new_active)
        state.set_anchor(obj, new_active)

        return {'FINISHED'}


# =====================================================================
# Basis operations (Make Basis / Apply to Basis / Duplicate)
# =====================================================================

def _push_named_undo(message):
    try:
        bpy.ops.ed.undo_push(message=message)
    except (RuntimeError, TypeError):
        pass


# Nesting depth of undo_coalesced(). Only the outermost block touches the
# preference and pushes the step, so a helper that is also called on its
# own cannot leave a second step behind.
_undo_depth = 0

# The preference value captured by the outermost undo_coalesced() block.
_undo_pref_saved = None


@contextlib.contextmanager
def undo_coalesced(message):
    """Run a multi-step write as a single undoable step.

    The outermost block disables the global undo preference, restores
    it on exit, and pushes one named step. Nested blocks join the
    outermost one. A raising body propagates without pushing a step.
    """
    global _undo_depth, _undo_pref_saved
    if _undo_depth:
        _undo_depth += 1
        try:
            yield
        finally:
            _undo_depth -= 1
        return

    edit = bpy.context.preferences.edit
    _undo_pref_saved = edit.use_global_undo
    _undo_depth += 1
    edit.use_global_undo = False
    try:
        yield
    finally:
        _undo_depth -= 1
        saved = _undo_pref_saved
        _undo_pref_saved = None
        if saved is not None:
            edit.use_global_undo = saved
    _push_named_undo(message)


def _restore_undo_pref():
    """Restore the saved global-undo preference when one was recorded."""
    global _undo_pref_saved
    saved = _undo_pref_saved
    _undo_pref_saved = None
    if saved is not None:
        bpy.context.preferences.edit.use_global_undo = saved


# ---------------------------------------------------------------------
# Coordinate buffers
# ---------------------------------------------------------------------
#
# Shape key coordinates are a flat run of float32 values, three per
# vertex. foreach_get / foreach_set copy the raw floats, so a numpy
# float32 array and an array('f') are interchangeable here. numpy runs
# the pass in C; array('f') keeps the memory flat without numpy.

_co_transfer = None
_duplicate_batch = False


def _co_buffer(count):
    """A zeroed float32 buffer holding `count` coordinate floats."""
    if _np is not None:
        return _np.zeros(count, dtype=_np.float32)
    return array('f', [0.0]) * count


def _shared_co_buffer(count):
    """A float32 scratch buffer for ``count`` coordinate floats.

    The buffer is allocated on first use and when ``count`` changes.
    """
    global _co_transfer
    buffer = _co_transfer
    if _np is not None:
        if buffer is None or buffer.shape[0] != count:
            buffer = _np.empty(count, dtype=_np.float32)
            _co_transfer = buffer
        return buffer
    if buffer is None or len(buffer) != count:
        buffer = array('f', [0.0]) * count
        _co_transfer = buffer
    return buffer


def _basis_poll(context, require_non_basis=True):
    obj = getattr(context, "object", None)
    if obj is None or obj.type != 'MESH' or obj.data is None:
        return False
    shape_keys = obj.data.shape_keys
    if shape_keys is None:
        return False
    blocks = shape_keys.key_blocks
    if require_non_basis:
        return 0 < obj.active_shape_key_index < len(blocks)
    return len(blocks) > 0


def selected_non_basis(obj, names=None):
    """Names of the selected keys, Basis excluded. Read-only.

    ``names`` supplies an already-read selection when given.
    """
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return []
    basis_name = blocks[0].name
    if names is None:
        names = state.get_names(obj)
    return [name for name in names if name != basis_name]


def can_apply_to_basis(obj, names=None):
    """True when Apply to Basis has something to work on."""
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return False
    if len(selected_non_basis(obj, names)) >= 2:
        return True
    return 0 < obj.active_shape_key_index < len(blocks)


def can_duplicate(obj, names=None):
    """True when Duplicate has something to copy.

    False when the target is Basis only and this build's native copy
    is a no-op there. ``names`` supplies an already-read selection.
    """
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return False
    selected = selected_non_basis(obj, names)
    if len(selected) >= 2:
        return True
    if not selected and obj.active_shape_key_index == 0:
        probe = getattr(compat, "native_basis_copy_is_noop", None)
        if (probe is not None and probe()
                and state.uses_native_select(obj)):
            return False
    index = obj.active_shape_key_index
    return 0 <= index < len(blocks)


def _restore_shape_key_row(context, obj, index):
    """Move the record being promoted back to its original row.

    Returns True when the active row is `index` again.
    """
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return False
    limit = len(blocks) + 1
    steps = 0
    while steps < limit and obj.active_shape_key_index != index:
        direction = 'DOWN' if obj.active_shape_key_index < index else 'UP'
        if not _shape_key_move_step(context, obj, direction):
            break
        steps += 1
    if obj.active_shape_key_index != index:
        try:
            obj.active_shape_key_index = index
        except (TypeError, ValueError):
            return False
    return obj.active_shape_key_index == index


def make_basis_python(obj, context=None):
    """Promote the active shape key record to Basis (5.2 semantics).

    The active record keeps its name, value, vertex group, relative
    key, flags, sliders and drivers while moving to index 0; the old
    Basis moves into its slot and mesh vertices follow the new Basis.
    """
    if obj is None or obj.type != 'MESH' or obj.data is None:
        return False
    shape_keys = obj.data.shape_keys
    if shape_keys is None:
        return False
    blocks = shape_keys.key_blocks
    index = obj.active_shape_key_index
    if index <= 0 or index >= len(blocks):
        return False
    if context is None:
        context = bpy.context

    old_basis_name = blocks[0].name

    # ShapeKey.select flags make shape_key_move carry the whole selected
    # block along; suspend them while only the active record is moved.
    suspended = None
    if state.uses_native_select(obj) and any(kb.select for kb in blocks):
        saved_names = state.get_names(obj)
        anchor_index = state.get_anchor(obj)
        anchor_name = ""
        if anchor_index is not None and 0 <= anchor_index < len(blocks):
            anchor_name = blocks[anchor_index].name
        state.clear(obj)
        suspended = (saved_names, anchor_name)

    try:
        with undo_coalesced("Make Basis"):
            # shape_key_move(type='TOP') stops at index 1 on 4.2 and
            # 4.5 (directly above Basis), so one more UP finishes the
            # reorder: two native calls instead of one per row.
            if obj.active_shape_key_index > 1:
                _shape_key_move_step(context, obj, 'TOP')
            moved = True
            while obj.active_shape_key_index > 0:
                if not _shape_key_move_step(context, obj, 'UP'):
                    moved = False
                    break
            if obj.active_shape_key_index != 0:
                moved = False
            if not moved:
                # A failed move leaves the record between its old row
                # and the top; put it back so the order and the active
                # index match the pre-operation state again.
                _restore_shape_key_row(context, obj, index)
                return False

            blocks = shape_keys.key_blocks
            new_basis = blocks[0]
            old_basis = None
            for kb in blocks:
                if kb.name == old_basis_name:
                    old_basis = kb
                    break
            if old_basis is None:
                _restore_shape_key_row(context, obj, index)
                return False
            new_basis.relative_key = new_basis
            old_basis.relative_key = new_basis

            count = len(new_basis.data) * 3
            coords = _co_buffer(count)
            new_basis.data.foreach_get("co", coords)
            mesh = obj.data
            if len(mesh.vertices) == len(new_basis.data):
                mesh.vertices.foreach_set("co", coords)
                mesh.update()
            mesh.update_tag()
            obj.active_shape_key_index = 0
        return True
    finally:
        if suspended is not None:
            names, anchor_name = suspended
            state.set_names(obj, names, anchor=anchor_name)


# Set by tests to raise inside the apply write loop.
_FAIL_INJECT = None


def _apply_failure_text(done, skipped, failed):
    """Format the Apply to Basis failure report with the undo suffix."""
    edit = bpy.context.preferences.edit
    suffix = (
        "- press Ctrl+Z to restore"
        if edit.use_global_undo else "- undo is disabled"
    )
    return (
        "Apply to Basis: done=%d skipped=%d failed=%d %s"
        % (done, skipped, failed, suffix)
    )


def apply_to_basis_python(obj, report=None):
    """Bake selected (or active) shape keys into Basis.

    Returns ``(ok, skipped_locked)``. A failed write or delete pushes
    one named undo step so a single undo restores the prior data.
    ``report`` is an optional ``report(level, message)`` callable.
    """
    if obj is None or obj.type != 'MESH' or obj.data is None:
        return False, 0
    mesh = obj.data
    shape_keys = mesh.shape_keys
    if shape_keys is None:
        return False, 0
    blocks = shape_keys.key_blocks
    if not len(blocks):
        return False, 0
    active = obj.active_shape_key_index

    selected = set(state.get_names(obj, reconcile=True))
    selected.discard(blocks[0].name)
    if selected:
        targets = [kb for kb in blocks if kb.name in selected]
    elif 0 < active < len(blocks):
        targets = [blocks[active]]
    else:
        # No selection and the active row is Basis: nothing to bake.
        return False, 0

    skipped = sum(1 for kb in targets if kb.lock_shape)
    targets = [kb for kb in targets if not kb.lock_shape]
    if not targets:
        return False, skipped

    basis = blocks[0]
    count = len(basis.data) * 3
    target_names = [kb.name for kb in targets]
    target_name_set = set(target_names)
    if _np is not None:
        delta = _np.zeros(count, dtype=_np.float64)
        key_co = _np.empty(count, dtype=_np.float32)
        rel_co = _np.empty(count, dtype=_np.float32)
        work = _np.empty(count, dtype=_np.float64)
        for kb in targets:
            if kb.mute:
                continue
            value = float(kb.value)
            if value == 0.0:
                continue
            relative = kb.relative_key
            kb.data.foreach_get("co", key_co)
            relative.data.foreach_get("co", rel_co)
            # Accumulate in float64 in target order; the delta is
            # narrowed to float32 only when it is written to a block.
            work[:] = key_co
            work -= rel_co
            work *= value
            delta += work
        del rel_co
        coords = key_co
    else:
        delta = array('d', [0.0]) * count
        key_co = array('f', [0.0]) * count
        rel_co = array('f', [0.0]) * count
        for kb in targets:
            if kb.mute:
                continue
            value = float(kb.value)
            if value == 0.0:
                continue
            relative = kb.relative_key
            kb.data.foreach_get("co", key_co)
            relative.data.foreach_get("co", rel_co)
            for i, (key_value, rel_value) in enumerate(
                    zip(key_co, rel_co)):
                delta[i] += value * (key_value - rel_value)
        del rel_co
        coords = key_co

    done = 0
    failed = 0
    try:
        # Set by tests to raise inside the write loop.
        if _FAIL_INJECT == "write":
            raise RuntimeError("injected write failure")
        if _np is not None:
            for kb in blocks:
                if kb.name in target_name_set:
                    continue
                if len(kb.data) * 3 != count:
                    continue
                kb.data.foreach_get("co", coords)
                work[:] = coords
                work += delta
                coords[:] = work
                kb.data.foreach_set("co", coords)
            basis.data.foreach_get("co", coords)
        else:
            for kb in blocks:
                if kb.name in target_name_set:
                    continue
                if len(kb.data) * 3 != count:
                    continue
                kb.data.foreach_get("co", coords)
                for i, (coord, step) in enumerate(zip(coords, delta)):
                    coords[i] = coord + step
                kb.data.foreach_set("co", coords)
            basis.data.foreach_get("co", coords)

        if len(mesh.vertices) == len(basis.data):
            mesh.vertices.foreach_set("co", coords)
            mesh.update()

        anim_data = shape_keys.animation_data
        if anim_data is not None:
            prefixes = tuple(
                f'key_blocks["{name}"]' for name in target_names
            )
            for fcurve in list(anim_data.drivers):
                if getattr(fcurve, "data_path", "").startswith(prefixes):
                    try:
                        shape_keys.driver_remove(fcurve.data_path)
                    except (RuntimeError, TypeError):
                        pass

        for name in target_names:
            if name not in shape_keys.key_blocks:
                continue
            try:
                obj.shape_key_remove(key=shape_keys.key_blocks[name])
            except (RuntimeError, TypeError):
                failed += 1
            else:
                done += 1
    except Exception as exc:
        _push_named_undo("Apply to Basis")
        exc._apply_failure_counts = (done, skipped, failed)
        raise

    if failed:
        _push_named_undo("Apply to Basis")
        if report is not None:
            report(
                {'WARNING'},
                _apply_failure_text(done, skipped, failed),
            )
        mesh.update_tag()
        return False, skipped

    obj.active_shape_key_index = 0
    mesh.update_tag()
    return True, skipped


def _discard_created_key(obj, shape_keys, name):
    """Remove a copy that a failed duplicate started building."""
    block = shape_keys.key_blocks.get(name)
    if block is None:
        return
    try:
        obj.shape_key_remove(key=block)
    except (RuntimeError, TypeError):
        pass


def duplicate_python(obj, context=None):
    """Duplicate the active shape key the way native shape_key_copy does.

    The copy lands directly after its source, becomes active, and gets
    the source's coordinates and properties but no drivers. Relative
    key pointers are resolved by name after the copy is in place.
    """
    global _co_transfer
    try:
        if obj is None or obj.type != 'MESH' or obj.data is None:
            return False
        shape_keys = obj.data.shape_keys
        if shape_keys is None:
            return False
        blocks = shape_keys.key_blocks
        index = obj.active_shape_key_index
        if index < 0 or index >= len(blocks):
            return False
        if context is None:
            context = bpy.context

        # Inserting the copy shifts every key below it, so relative
        # keys are remapped by name rather than by index.
        relative_names = {
            kb.name: kb.relative_key.name for kb in blocks
        }
        source_name = blocks[index].name

        with undo_coalesced("Duplicate Shape Key"):
            new = obj.shape_key_add(name=source_name, from_mix=False)
            if new is None:
                return False
            new_name = new.name
            try:
                source = shape_keys.key_blocks[source_name]
                count = len(source.data) * 3
                coords = _shared_co_buffer(count)
                source.data.foreach_get("co", coords)
                new.data.foreach_set("co", coords)
                new.value = source.value
                new.slider_min = source.slider_min
                new.slider_max = source.slider_max
                new.mute = source.mute
                new.lock_shape = source.lock_shape
                new.vertex_group = source.vertex_group

                obj.active_shape_key_index = (
                    len(shape_keys.key_blocks) - 1
                )
                target_index = index + 1
                if (not _duplicate_batch
                        and not _move_to_index(
                            context, obj, target_index
                        )):
                    _discard_created_key(obj, shape_keys, new_name)
                    return False

                blocks = shape_keys.key_blocks
                source_relative = relative_names.get(source_name)
                for kb in blocks:
                    if kb.name == new_name:
                        target_name = source_relative
                    else:
                        target_name = relative_names.get(kb.name)
                    if not target_name:
                        continue
                    relative = blocks.get(target_name)
                    if relative is not None:
                        kb.relative_key = relative
            except Exception:
                # Drop the partial copy before re-raising.
                _discard_created_key(obj, shape_keys, new_name)
                raise
        return True
    finally:
        _co_transfer = None


class XNEKO_OT_shape_key_make_basis(bpy.types.Operator):
    bl_idname = "xneko.shape_key_make_basis"
    bl_label = "Make Basis"
    bl_description = (
        "Move the active shape key to the top and make it the new Basis"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _basis_poll(context)

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}
        shape_keys = obj.data.shape_keys
        blocks = shape_keys.key_blocks
        index = obj.active_shape_key_index
        if not blocks or index <= 0 or index >= len(blocks):
            return {'CANCELLED'}
        if compat.has_operator('object', 'shape_key_make_basis'):
            try:
                with context.temp_override(object=obj, active_object=obj):
                    result = bpy.ops.object.shape_key_make_basis()
            except RuntimeError as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            if 'FINISHED' in result:
                state.set_last_active(obj, obj.active_shape_key_index)
            return result
        if _in_edit_mode(obj):
            self.report({'INFO'},
                        "Making a shape key the basis requires Object Mode")
            return {'CANCELLED'}
        try:
            ok = make_basis_python(obj, context)
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, f"Make Basis failed: {exc}")
            return {'CANCELLED'}
        if not ok:
            self.report({'ERROR'}, "Make Basis failed")
            return {'CANCELLED'}
        state.clear(obj)
        state.set_anchor(obj, None)
        state.set_last_active(obj, 0)
        return {'FINISHED'}


class XNEKO_OT_shape_key_apply_to_basis(bpy.types.Operator):
    bl_idname = "xneko.shape_key_apply_to_basis"
    bl_label = "Apply to Basis"
    bl_description = (
        "Apply every selected shape key (or the active key when fewer "
        "than two are selected) to the Basis, then remove them"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        if obj is None or obj.type != 'MESH' or obj.data is None:
            return False
        if obj.data.shape_keys is None:
            return False
        # A multi-selection alone is enough: the active row may well be
        # Basis while the user picked the keys to bake.
        return can_apply_to_basis(obj)

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}
        shape_keys = obj.data.shape_keys
        blocks = shape_keys.key_blocks
        index = obj.active_shape_key_index
        if not blocks:
            return {'CANCELLED'}
        # A multi-selection has to go through the tool's own path: the
        # native operator bakes the whole mix into Basis and would
        # ignore which keys the user picked.
        selected = set(state.get_names(obj, reconcile=True))
        selected.discard(blocks[0].name)
        multi = len(selected) >= 2
        # Without a multi-selection the active row is the target, so a
        # Basis row (or a stale index) means there is nothing to apply.
        if not multi and (index <= 0 or index >= len(blocks)):
            return {'CANCELLED'}

        if not multi and compat.has_operator(
                'object', 'shape_key_apply_to_basis'):
            try:
                with context.temp_override(object=obj, active_object=obj):
                    result = bpy.ops.object.shape_key_apply_to_basis()
            except RuntimeError as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            if 'FINISHED' in result:
                state.set_last_active(obj, obj.active_shape_key_index)
            return result
        if _in_edit_mode(obj):
            self.report({'INFO'},
                        "Applying shape keys requires Object Mode")
            return {'CANCELLED'}
        deferred = []

        def _defer_report(level, message):
            deferred.append((level, message))

        try:
            ok, skipped = apply_to_basis_python(
                obj, report=_defer_report
            )
        except Exception as exc:  # noqa: BLE001
            self.report({'WARNING'}, f"Apply to Basis failed: {exc}")
            counts = getattr(exc, "_apply_failure_counts", None)
            if counts is not None:
                self.report({'WARNING'}, _apply_failure_text(*counts))
            return {'CANCELLED'}
        if not ok:
            if skipped:
                self.report({'WARNING'},
                            "Locked shape keys cannot be applied to Basis")
            for level, message in deferred:
                self.report(level, message)
            return {'CANCELLED'}
        if skipped:
            self.report({'INFO'},
                        f"Skipped {skipped} locked shape key(s)")
        state.clear(obj)
        state.set_anchor(obj, None)
        state.set_last_active(obj, 0)
        return {'FINISHED'}


def _reorder_blocks(context, obj, names):
    """Reorder the shape key blocks to the names in ``names``.

    ``names`` lists every block including Basis first. Returns True
    when the final order matches; a failed move returns False.
    """
    blocks = _obj_key_blocks(obj)
    if blocks is None or not len(blocks):
        return False
    if not names or len(names) != len(blocks):
        return False
    if blocks[0].name != names[0]:
        return False
    shape_keys = obj.data.shape_keys
    for name in reversed(names[1:]):
        blocks = shape_keys.key_blocks
        index = blocks.find(name)
        if index < 0:
            return False
        if index == 1:
            continue
        obj.active_shape_key_index = index
        if not _move_to_index(context, obj, 1):
            return False
    blocks = shape_keys.key_blocks
    return [kb.name for kb in blocks] == list(names)


def duplicate_selected(obj, context=None):
    """Duplicate every selected key, each copy right below its source.

    Steps run bottom-up. Uses native ``object.shape_key_copy`` when
    available, else duplicate_python(); the selection is cleared first.
    Returns the new key names in creation order.
    """
    global _co_transfer, _duplicate_batch
    try:
        if obj is None or obj.type != 'MESH' or obj.data is None:
            return []
        shape_keys = obj.data.shape_keys
        if shape_keys is None:
            return []
        if context is None:
            context = bpy.context

        blocks = shape_keys.key_blocks
        if not len(blocks):
            return []
        saved_names = list(state.get_names(obj, reconcile=True))
        saved_anchor = state.get_anchor(obj)
        saved_active = obj.active_shape_key_index
        selected = set(saved_names)
        selected.discard(blocks[0].name)
        indices = [i for i, kb in enumerate(blocks) if kb.name in selected]
        if not indices:
            return []

        native = compat.has_operator('object', 'shape_key_copy')
        original_order = [kb.name for kb in blocks]
        native_select = state.uses_native_select(obj)
        state.clear(obj)

        new_names = []
        copy_sources = {}
        ok = True
        ordered = sorted(indices, reverse=True)
        wm = getattr(context, "window_manager", None)
        tracked = wm is not None and len(ordered) > 50
        span = len(ordered) if native else len(ordered) * 2
        if tracked:
            wm.progress_begin(0, span)
        try:
            with undo_coalesced("Duplicate Shape Keys"):
                with context.temp_override(
                        object=obj, active_object=obj):
                    if native:
                        for n, index in enumerate(ordered):
                            blocks = shape_keys.key_blocks
                            if index >= len(blocks):
                                continue
                            obj.active_shape_key_index = index
                            try:
                                result = bpy.ops.object.shape_key_copy()
                                ok = 'FINISHED' in result
                            except Exception:
                                # A failed copy counts as an
                                # unsuccessful step.
                                ok = False
                            if not ok:
                                break
                            blocks = shape_keys.key_blocks
                            active = obj.active_shape_key_index
                            if 0 <= active < len(blocks):
                                block = blocks[active]
                                new_names.append(block.name)
                                if native_select and block.select:
                                    block.select = False
                            if tracked and ((n & 3) == 0
                                            or n == len(ordered) - 1):
                                wm.progress_update(n + 1)
                    else:
                        _duplicate_batch = True
                        try:
                            for n, index in enumerate(ordered):
                                blocks = shape_keys.key_blocks
                                if index >= len(blocks):
                                    continue
                                obj.active_shape_key_index = index
                                source_name = blocks[index].name
                                try:
                                    ok = duplicate_python(
                                        obj, context
                                    )
                                except Exception:
                                    # A failed copy counts as an
                                    # unsuccessful step.
                                    ok = False
                                if not ok:
                                    break
                                blocks = shape_keys.key_blocks
                                active = obj.active_shape_key_index
                                if 0 <= active < len(blocks):
                                    new_name = blocks[active].name
                                    new_names.append(new_name)
                                    copy_sources[source_name] = (
                                        new_name
                                    )
                                if tracked and ((n & 3) == 0
                                                or n == len(ordered) - 1):
                                    wm.progress_update(n + 1)
                        finally:
                            _duplicate_batch = False
                        if ok and not new_names:
                            ok = False
                        if ok:
                            desired = []
                            for name in original_order:
                                desired.append(name)
                                copy_name = copy_sources.get(name)
                                if copy_name is not None:
                                    desired.append(copy_name)
                            ok = _reorder_blocks(
                                context, obj, desired
                            )
                            if ok:
                                blocks = shape_keys.key_blocks
                                active = blocks.find(new_names[-1])
                                if active < 0:
                                    ok = False
                                else:
                                    obj.active_shape_key_index = active
                            if tracked:
                                wm.progress_update(span)
                if not ok:
                    # A half-built batch is worse than none: remove the
                    # copies created so far (newest first), then put the
                    # selection and the active row back the way they
                    # were.
                    for name in reversed(new_names):
                        _discard_created_key(obj, shape_keys, name)
                    try:
                        obj.active_shape_key_index = min(
                            saved_active,
                            max(0, len(shape_keys.key_blocks) - 1),
                        )
                    except (TypeError, ValueError):
                        pass
                    state.set_names(
                        obj, saved_names,
                        last_active=obj.active_shape_key_index,
                    )
                    state.set_anchor(obj, saved_anchor)
                    new_names = []
        finally:
            if tracked:
                wm.progress_end()
        return new_names
    finally:
        _co_transfer = None


class XNEKO_OT_shape_key_duplicate(bpy.types.Operator):
    bl_idname = "xneko.shape_key_duplicate"
    bl_label = "Duplicate"
    bl_description = (
        "Duplicate the selected shape keys, each copy right below its "
        "source. With fewer than two keys selected, duplicates the "
        "active key only"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        if obj is None or obj.mode == 'EDIT':
            return False
        return _basis_poll(context, require_non_basis=False)

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}
        shape_keys = obj.data.shape_keys
        if shape_keys is None or not len(shape_keys.key_blocks):
            return {'CANCELLED'}

        # Two or more selected keys take the tool's own path: it walks
        # the selection. The native copy only ever acts on the active
        # key, so a multi-selection could not be honoured through it.
        blocks = shape_keys.key_blocks
        selected = set(state.get_names(obj, reconcile=True))
        selected.discard(blocks[0].name)
        if len(selected) >= 2:
            if _in_edit_mode(obj):
                self.report({'INFO'},
                            "Duplicating shape keys requires Object Mode")
                return {'CANCELLED'}
            try:
                new_names = duplicate_selected(obj, context)
            except Exception as exc:  # noqa: BLE001
                self.report({'ERROR'}, f"Duplicate failed: {exc}")
                return {'CANCELLED'}
            if not new_names:
                self.report({'ERROR'}, "Duplicate failed")
                return {'CANCELLED'}
            state.set_names(obj, new_names,
                            anchor=new_names[-1])
            active = obj.active_shape_key_index
            state.set_last_active(obj, active)
            return {'FINISHED'}

        if compat.has_operator('object', 'shape_key_copy'):
            if _in_edit_mode(obj):
                return {'CANCELLED'}
            try:
                with context.temp_override(object=obj, active_object=obj):
                    result = bpy.ops.object.shape_key_copy()
            except RuntimeError as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        else:
            if _in_edit_mode(obj):
                self.report({'INFO'},
                            "Duplicating shape keys requires Object Mode")
                return {'CANCELLED'}
            try:
                ok = duplicate_python(obj, context)
            except Exception as exc:  # noqa: BLE001
                self.report({'ERROR'}, f"Duplicate failed: {exc}")
                return {'CANCELLED'}
            if not ok:
                self.report({'ERROR'}, "Duplicate failed")
                return {'CANCELLED'}
            result = {'FINISHED'}
        if 'FINISHED' in result:
            if not state.uses_native_select(obj):
                new_active = obj.active_shape_key_index
                state.select_only(obj, new_active)
                state.set_anchor(obj, new_active)
            else:
                state.set_last_active(obj, obj.active_shape_key_index)
        return result


# =====================================================================
# Per-row value toggle
# =====================================================================

class XNEKO_OT_shape_key_value_toggle(bpy.types.Operator):
    bl_idname = "xneko.shape_key_value_toggle"
    bl_label = "Toggle Shape Key Value"
    bl_description = (
        "Toggle the value between 0.0 and 1.0. With an index the row's "
        "key is toggled; without one every selected key is toggled (or "
        "the active key when fewer than two are selected). If a value "
        "is already animated, a keyframe is inserted on the current "
        "frame so the change sticks"
    )
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty(default=-1)

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "object", None)
        if obj is None or obj.mode == 'EDIT':
            return False
        return _basis_poll(context, require_non_basis=False)

    def execute(self, context):
        obj = context.object
        if not require_writable(obj, self.report):
            return {'CANCELLED'}

        shape_keys = obj.data.shape_keys
        blocks = shape_keys.key_blocks
        if not len(blocks):
            return {'CANCELLED'}

        # A row click passes its index; the 5.x side button passes none
        # and works off the selection instead, which is the only way to
        # reach several keys from a tree row Blender draws itself.
        if 0 < self.index < len(blocks):
            targets = [blocks[self.index]]
        else:
            names = selected_non_basis(obj)
            if names:
                targets = [kb for kb in blocks if kb.name in names]
            else:
                index = obj.active_shape_key_index
                if index <= 0 or index >= len(blocks):
                    return {'CANCELLED'}
                targets = [blocks[index]]

        for key_block in targets:
            key_block.value = 0.0 if key_block.value > 0.0 else 1.0
            # Only insert a keyframe when the path is already animated,
            # so a static key does not suddenly pick up an fcurve.
            data_path = key_block.path_from_id("value")
            if compat.is_value_animated(shape_keys, data_path):
                shape_keys.keyframe_insert(
                    data_path=data_path,
                    frame=context.scene.frame_current,
                )

        return {'FINISHED'}


# =====================================================================
# Property Editor F2 / X hotkey wrappers (legacy 4.x UI only)
# =====================================================================

def shape_key_properties_poll(context):
    """Shared poll for the 4.x F2/X hotkeys in the Shape Keys panel.

    Restricted to the Properties editor, its Object Data context, and a
    mesh that actually has shape keys, so the keys never steal F2/X
    from any other editor, tab or data type.
    """
    space = getattr(context, "space_data", None)
    if space is None:
        return False
    if getattr(space, "type", None) != 'PROPERTIES':
        return False
    if getattr(space, "context", None) != 'DATA':
        return False
    obj = getattr(context, "object", None)
    if obj is None:
        return False
    if getattr(obj, "type", None) != 'MESH':
        return False
    data = getattr(obj, "data", None)
    return data is not None and getattr(data, "shape_keys", None) is not None


class XNEKO_OT_shape_key_hotkey_rename(bpy.types.Operator):
    bl_idname = "xneko.shape_key_hotkey_rename"
    bl_label = "Rename Shape Key"
    bl_description = (
        "Rename the active shape key (F2 in the Properties Object Data "
        "shape keys panel)"
    )
    bl_options = {'INTERNAL'}

    index: IntProperty(default=-1)
    name: StringProperty(name="Name", default="")

    @classmethod
    def poll(cls, context):
        return shape_key_properties_poll(context)

    def _target_index(self, context):
        if self.index >= 0:
            return self.index
        obj = getattr(context, "object", None)
        data = getattr(obj, "data", None) if obj is not None else None
        if data is None or data.shape_keys is None:
            return -1
        return obj.active_shape_key_index

    def invoke(self, context, event):
        index = self._target_index(context)
        if index < 0:
            return {'CANCELLED'}
        return bpy.ops.xneko.shape_key_rename(
            'INVOKE_DEFAULT', index=index
        )

    def execute(self, context):
        index = self._target_index(context)
        if index < 0:
            return {'CANCELLED'}
        try:
            return bpy.ops.xneko.shape_key_rename(
                index=index, name=self.name
            )
        except RuntimeError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}


class XNEKO_OT_shape_key_hotkey_delete(bpy.types.Operator):
    bl_idname = "xneko.shape_key_hotkey_delete"
    bl_label = "Remove Shape Key"
    bl_description = (
        "Remove the active shape key (X in the Properties Object Data "
        "shape keys panel); removes every selected key when two or "
        "more are selected"
    )
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return shape_key_properties_poll(context)

    def execute(self, context):
        try:
            return bpy.ops.xneko.shape_key_remove_custom()
        except RuntimeError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}


# =====================================================================
# Rename tools
# =====================================================================

class XNEKO_OT_shape_key_lock_all(bpy.types.Operator):
    bl_idname = "xneko.shape_key_lock_all"
    bl_label = "Lock Shape Keys"
    bl_description = (
        "Lock the selected shape keys, or every shape key when "
        "fewer than two are selected. Basis is never locked"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        targets = _resolve_bulk_targets(context.object)
        if not targets:
            return {'CANCELLED'}

        for kb in targets:
            kb.lock_shape = True
        return {'FINISHED'}


class XNEKO_OT_shape_key_unlock_all(bpy.types.Operator):
    bl_idname = "xneko.shape_key_unlock_all"
    bl_label = "Unlock Shape Keys"
    bl_description = (
        "Unlock the selected shape keys, or every shape key when "
        "fewer than two are selected"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        targets = _resolve_bulk_targets(context.object)
        if not targets:
            return {'CANCELLED'}

        for kb in targets:
            kb.lock_shape = False
        return {'FINISHED'}


class XNEKO_OT_shape_key_enable_all(bpy.types.Operator):
    bl_idname = "xneko.shape_key_enable_all"
    bl_label = "Enable Shape Keys"
    bl_description = (
        "Unmute the selected shape keys, or every shape key when "
        "fewer than two are selected. Basis is never affected"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        targets = _resolve_bulk_targets(context.object)
        if not targets:
            return {'CANCELLED'}

        for kb in targets:
            kb.mute = False
        return {'FINISHED'}


class XNEKO_OT_shape_key_disable_all(bpy.types.Operator):
    bl_idname = "xneko.shape_key_disable_all"
    bl_label = "Disable Shape Keys"
    bl_description = (
        "Mute the selected shape keys, or every shape key when "
        "fewer than two are selected. Basis is never affected"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        targets = _resolve_bulk_targets(context.object)
        if not targets:
            return {'CANCELLED'}

        for kb in targets:
            kb.mute = True
        return {'FINISHED'}


class XNEKO_OT_shape_key_rename_r(bpy.types.Operator):
    bl_idname = "xneko.shape_key_rename_r"
    bl_label = "Rename to R"
    bl_description = (
        "Append the configured R suffix to every target name that "
        "has no R or L suffix yet. Targets are the selection if any, "
        "otherwise the locked keys, otherwise the active key. Use "
        "Swap R/L to change the side of keys that already have one"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        scene = context.scene
        return _rename_locked_to_suffix(
            context.object, 'R',
            scene.xneko_shape_key_suffix_r,
            scene.xneko_shape_key_suffix_l,
        )


class XNEKO_OT_shape_key_rename_l(bpy.types.Operator):
    bl_idname = "xneko.shape_key_rename_l"
    bl_label = "Rename to L"
    bl_description = (
        "Append the configured L suffix to every target name that "
        "has no R or L suffix yet. Targets are the selection if any, "
        "otherwise the locked keys, otherwise the active key. Use "
        "Swap R/L to change the side of keys that already have one"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        scene = context.scene
        return _rename_locked_to_suffix(
            context.object, 'L',
            scene.xneko_shape_key_suffix_r,
            scene.xneko_shape_key_suffix_l,
        )


class XNEKO_OT_shape_key_swap_rl(bpy.types.Operator):
    bl_idname = "xneko.shape_key_swap_rl"
    bl_label = "Swap R/L"
    bl_description = (
        "Flip the configured R suffix to L, and L to R, on every "
        "target key that carries one of them. Targets are the "
        "selection if any, otherwise the locked keys, otherwise the "
        "active key. Drivers follow their keys across the rename"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if not require_writable(context.object, self.report):
            return {'CANCELLED'}
        scene = context.scene
        return _swap_locked_r_l_keys(
            context.object,
            scene.xneko_shape_key_suffix_r,
            scene.xneko_shape_key_suffix_l,
        )


class XNEKO_OT_shape_key_toggle_rename_tools(bpy.types.Operator):
    bl_idname = "xneko.shape_key_toggle_rename_tools"
    bl_label = "More Tools"
    bl_description = (
        "Expand or collapse the additional tools section "
        "(rename, lock, unlock)"
    )
    bl_options = {'INTERNAL'}

    def execute(self, context):
        _toggle_rename_expand()
        return {'FINISHED'}


class XNEKO_OT_shape_key_rename_settings(bpy.types.Operator):
    bl_idname = "xneko.shape_key_rename_settings"
    bl_label = "R/L Naming Pair"
    bl_description = (
        "Configure the suffixes used by Rename to R and Rename to L"
    )
    bl_options = {'REGISTER', 'UNDO'}

    # Buffers for the dialog. Editing Scene properties directly from
    # a props dialog can silently drop the last edit when the user
    # clicks OK without letting the field lose focus first, so the
    # values are held here and committed in execute().
    suffix_r: bpy.props.StringProperty(name="Rename to R")
    suffix_l: bpy.props.StringProperty(name="Rename to L")

    def invoke(self, context, event):
        scene = context.scene
        self.suffix_r = scene.xneko_shape_key_suffix_r
        self.suffix_l = scene.xneko_shape_key_suffix_l
        return context.window_manager.invoke_props_dialog(self, width=240)

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.prop(self, "suffix_r", text="R Suffix")
        col.prop(self, "suffix_l", text="L Suffix")

        layout.separator()
        note = layout.column(align=True)
        note.scale_y = 0.8
        note.label(text="Suffixes used by Rename R/L and Swap.",
                   icon='INFO')
        note.label(text="Changing them does not rename saved keys.")

    def execute(self, context):
        # Reject configurations that would make the rename tools
        # behave unpredictably:
        #   * an empty suffix would append nothing, so the button
        #     would silently do nothing on a suffix-less key;
        #   * identical R and L suffixes make "which side is this?"
        #     undecidable, and _split_rl_suffix would always answer
        #     'R' because that check runs first.
        if not self.suffix_r or not self.suffix_l:
            self.report({'ERROR'}, "Suffixes cannot be empty")
            return {'CANCELLED'}
        if self.suffix_r == self.suffix_l:
            self.report({'ERROR'}, "R and L suffixes must differ")
            return {'CANCELLED'}

        scene = context.scene
        scene.xneko_shape_key_suffix_r = self.suffix_r
        scene.xneko_shape_key_suffix_l = self.suffix_l
        return {'FINISHED'}


# =====================================================================
# Reorder operator
# =====================================================================

def _finish_drag_exit(op, context, cancelled, report=None):
    """Single exit for the legacy wheel-reorder modal.

    Restores the active row and selection on cancel, clears the modal
    flag, resets the drag state and tags the Properties editor for a
    redraw. ``report`` is an optional (level, message) pair.
    """
    if report is not None:
        op.report(report[0], report[1])
    if cancelled:
        obj = bpy.data.objects.get(getattr(op, "_obj_name", ""))
        if obj is not None:
            op._restore_cancelled(obj)
    op._modal_active = False
    op._end_drag(context)
    return {'CANCELLED'} if cancelled else {'FINISHED'}


class XNEKO_OT_shape_key_drag(bpy.types.Operator):
    bl_idname = "xneko.shape_key_drag"
    bl_label = "Reorder Shape Key"
    bl_description = (
        "Click to enter reorder mode, then use the mouse wheel to move "
        "the current selection up or down. Left-click or Enter confirms, "
        "right-click or Esc cancels"
    )
    # UNDO so a finished drag is tagged as one user action. The block of
    # moves inside apply_block_move() runs with the global undo switch
    # off and pushes a single named step on the way out, so one Ctrl+Z
    # restores the pre-drag order instead of walking back row by row.
    bl_options = {'REGISTER', 'UNDO'}

    source_index: IntProperty(default=-1)

    @classmethod
    def poll(cls, context):
        """Stay inert on the native branch.

        Native 5.2+ trees reorder rows themselves; invoke() also
        cancels so a stale keymap or script cannot run this mode.
        """
        if compat.use_native_ui():
            return False
        obj = getattr(context, "object", None)
        if obj is None or obj.mode == 'EDIT':
            return False
        data = getattr(obj, "data", None)
        return getattr(data, "shape_keys", None) is not None

    def invoke(self, context, event):
        if compat.use_native_ui():
            return {'CANCELLED'}

        obj = context.object
        if not obj or not obj.data.shape_keys:
            return {'CANCELLED'}

        if _in_edit_mode(obj):
            self.report({'INFO'},
                        "Reordering shape keys requires Object Mode")
            return {'CANCELLED'}

        blocks = obj.data.shape_keys.key_blocks
        if self.source_index < 0 or self.source_index >= len(blocks):
            return {'CANCELLED'}

        self._original_active = obj.active_shape_key_index
        state.reconcile_active(obj)
        self._selection_snapshot = list(state.get_names(obj))
        self._anchor_snapshot = state.get_anchor(obj)
        self._selection_changed = False

        clicked_name = blocks[self.source_index].name
        if clicked_name not in self._selection_snapshot:
            state.select_only(obj, self.source_index)
            state.set_anchor(obj, self.source_index)
            self._selection_changed = True

        self._obj_name = obj.name
        self._initial_index = self.source_index
        self._target_index = self.source_index

        # Cache this round's preferences so wheel events never re-read
        # them from the add-on preferences each notch.
        wheel = _read_wheel_prefs()
        self._scroll_step = wheel["scroll_step"]
        self._max_scroll_step = wheel["max_scroll_step"]
        self._accel_step = wheel["accel_step"]
        self._wheel_acceleration = wheel["wheel_acceleration"]
        self._wheel_fast_dt = wheel["wheel_fast_dt"]
        self._wheel_slow_dt = wheel["wheel_slow_dt"]
        self._last_wheel_time = 0.0
        self._current_step = self._scroll_step

        _tag_properties_redraw(context)
        context.window_manager.modal_handler_add(self)
        self._modal_active = True

        _drag_state["active"] = True
        _drag_state["obj_name"] = obj.name
        _drag_state["target"] = self.source_index

        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        obj = bpy.data.objects.get(self._obj_name)
        if not obj or not obj.data.shape_keys:
            return _finish_drag_exit(self, context, True)

        max_index = len(obj.data.shape_keys.key_blocks) - 1

        if event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'}:
            base = self._scroll_step
            max_step = self._max_scroll_step

            if self._wheel_acceleration:
                now = time.time()
                dt = now - self._last_wheel_time
                self._last_wheel_time = now

                if dt < self._wheel_fast_dt:
                    self._current_step = min(
                        self._current_step + self._accel_step, max_step)
                elif dt >= self._wheel_slow_dt:
                    self._current_step = base
            else:
                self._current_step = base

            step = self._current_step
            direction = -1 if event.type == 'WHEELUPMOUSE' else 1
            new_target = max(
                0, min(max_index,
                       self._target_index + direction * step))

            if new_target != self._target_index:
                self._target_index = new_target
                _drag_state["active"] = True
                _drag_state["obj_name"] = obj.name
                _drag_state["target"] = new_target
                obj.active_shape_key_index = new_target
                # Follow the active index without touching the selection
                # set: the commit below moves the whole selected block.
                state.set_last_active(obj, new_target)
                _tag_properties_redraw(context)
            return {'RUNNING_MODAL'}

        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            return self._finish_commit(context, obj)

        if event.type in {'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
            return self._finish_commit(context, obj)

        if event.type in {'RIGHTMOUSE', 'ESC'}:
            return _finish_drag_exit(self, context, True)

        return {'RUNNING_MODAL'}

    def _finish_commit(self, context, obj):
        try:
            self._commit_drag(context, obj)
        except Exception as exc:
            return _finish_drag_exit(
                self, context, True, ({'ERROR'}, str(exc))
            )
        return _finish_drag_exit(self, context, False)

    def _finish(self, context, cancelled, report=None):
        """Single exit for every path out of the modal."""
        return _finish_drag_exit(self, context, cancelled, report)

    def cancel(self, context):
        if not getattr(self, "_modal_active", False):
            return
        _finish_drag_exit(self, context, True)

    def _restore_cancelled(self, obj):
        if not obj or not obj.data.shape_keys:
            return
        blocks = obj.data.shape_keys.key_blocks
        if not len(blocks):
            return
        if self._selection_changed:
            restore_drag_snapshot(
                obj, self._original_active,
                self._selection_snapshot, self._anchor_snapshot,
            )
        elif obj.active_shape_key_index != self._original_active:
            restore_drag_active(obj, self._original_active)

    def _end_drag(self, context):
        _reset_drag_state()
        _tag_properties_redraw(context)

    def _commit_drag(self, context, obj):
        blocks = obj.data.shape_keys.key_blocks
        max_index = len(blocks) - 1

        sel = set(state.get_names(obj))
        sel.discard(blocks[0].name)   # Basis cannot be moved
        if not sel:
            return

        selected_indices = [
            i for i, kb in enumerate(blocks) if kb.name in sel
        ]

        delta = self._target_index - self._initial_index
        applied = apply_block_move(
            obj, selected_indices, delta, max_index,
            context, report=self.report,
        )
        if applied == 0:
            return

        # The helper pushes the named "Reorder Shape Keys" step so the
        # move shows up as one landmark in the Undo History popup.
        new_active = max(
            0, min(max_index, self._initial_index + applied)
        )
        obj.active_shape_key_index = new_active
        state.clear(obj)

    @staticmethod
    def _move_by_delta(obj, indices, delta, max_index):
        """Compatibility entry used by the bench probe."""
        return apply_block_move(obj, indices, delta, max_index, bpy.context)


# =====================================================================
# Registration
# =====================================================================

classes = (
    XNEKO_OT_shape_key_select,
    XNEKO_OT_shape_key_row_click,
    XNEKO_OT_shape_key_rename,
    XNEKO_OT_shape_key_remove_custom,
    XNEKO_OT_shape_key_remove_locked,
    XNEKO_OT_shape_key_add_clean,
    XNEKO_OT_shape_key_new_from_mix,
    XNEKO_OT_shape_key_make_basis,
    XNEKO_OT_shape_key_apply_to_basis,
    XNEKO_OT_shape_key_duplicate,
    XNEKO_OT_shape_key_value_toggle,
    XNEKO_OT_shape_key_toggle_rename_tools,
    XNEKO_OT_shape_key_lock_all,
    XNEKO_OT_shape_key_unlock_all,
    XNEKO_OT_shape_key_enable_all,  
    XNEKO_OT_shape_key_disable_all, 
    XNEKO_OT_shape_key_rename_r,
    XNEKO_OT_shape_key_rename_l,
    XNEKO_OT_shape_key_swap_rl,
    XNEKO_OT_shape_key_rename_settings,
    XNEKO_OT_shape_key_drag,
    XNEKO_OT_shape_key_hotkey_rename,
    XNEKO_OT_shape_key_hotkey_delete,
)


# Panel-branch hooks captured in on_load. Teardown must not import the
# panel modules: after unload the package is gone from sys.modules, and
# a relative import would load it again just to call a no-op teardown.
_panel_uninstall = None
_file_transients_reset = None


def _reset_drag_state():
    _drag_state["active"] = False
    _drag_state["obj_name"] = ""
    _drag_state["target"] = -1


@bpy.app.handlers.persistent
def _on_load_post(dummy):
    """Reset per-file transient state after a .blend is loaded."""
    global _undo_depth
    _undo_depth = 0
    _restore_undo_pref()
    _reset_drag_state()
    _reset_last_row_click()
    if _file_transients_reset is not None:
        _file_transients_reset()


def _restore_ui():
    """Restore UI patches and clear transient state.

    Idempotent: registered as a ctx teardown and also called from
    on_unload so an on_load failure before the teardown registration
    still cleans up.
    """
    global _panel_uninstall, _file_transients_reset, _undo_depth
    uninstall = _panel_uninstall
    _panel_uninstall = None
    _file_transients_reset = None
    if uninstall is not None:
        uninstall()
    _undo_depth = 0
    _restore_undo_pref()
    _reset_drag_state()
    _reset_last_row_click()


def on_load(ctx):
    global _panel_uninstall, _file_transients_reset
    from . import panel_legacy
    _file_transients_reset = panel_legacy.reset_transients
    if compat.use_native_ui():
        from . import panel_modern
        _panel_uninstall = panel_modern.uninstall
        panel_modern.install(ctx)
    else:
        _panel_uninstall = panel_legacy.uninstall
        panel_legacy.install(ctx)
    ctx.register_app_handler(bpy.app.handlers.load_post, _on_load_post)
    ctx.register_teardown(_restore_ui)


def on_unload(ctx):
    _restore_ui()
