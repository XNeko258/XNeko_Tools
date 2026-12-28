"""UI compatibility helpers: capability probes and patch installers.

Tree views exist since 5.0 and ShapeKey.select since 5.2, so 5.0 and 5.1
use the legacy branch; a missing MESH_UL_shape_keys there is reported by
callers rather than guessed here. Draw patches are tracked by identity.
"""

import bpy

from ....xneko_api import report_tool_error


_UI_TARGETS = (
    "DATA_PT_shape_keys",
    "MESH_UL_shape_keys",
    "MESH_MT_shape_key_context_menu",
)

_missing_ui_targets_cache = None
_native_copy_noop_cache = None


def uses_tree_view():
    """True when the native shape key tree list exists (5.0+).

    The C-side tree layout has no stable Python probe, so the version
    boundary is the capability check.
    """
    return bpy.app.version >= (5, 0, 0)


def has_native_select():
    """True when ShapeKey carries the native multi-select flag (5.2+)."""
    shape_key = getattr(bpy.types, "ShapeKey", None)
    rna = getattr(shape_key, "bl_rna", None)
    if rna is None:
        return False
    return "select" in rna.properties


def use_native_ui():
    """True when the native tree and ShapeKey.select are both available."""
    return uses_tree_view() and has_native_select()


def missing_ui_targets():
    """Return names of patched UI classes absent from this build."""
    global _missing_ui_targets_cache
    if _missing_ui_targets_cache is None:
        _missing_ui_targets_cache = tuple(
            name for name in _UI_TARGETS
            if getattr(bpy.types, name, None) is None
        )
    return _missing_ui_targets_cache


def native_basis_copy_is_noop():
    """True when native shape_key_copy skips a Basis-only target.

    Build 5.3.1 is the no-op boundary; an isolated operator probe would
    need temporary data and context, so this version tuple is used.
    """
    global _native_copy_noop_cache
    if _native_copy_noop_cache is None:
        _native_copy_noop_cache = tuple(
            bpy.app.version[:3]
        ) == (5, 3, 1)
    return _native_copy_noop_cache


def has_operator(category, name):
    """True when ``bpy.ops.<category>.<name>`` is a real operator.

    The RNA type is queried because lazy attribute lookup creates
    wrappers for missing operators.
    """
    ops = getattr(bpy.ops, category, None)
    if ops is None:
        return False
    op = getattr(ops, name, None)
    if op is None:
        return False
    try:
        op.get_rna_type()
        return True
    except (AttributeError, KeyError, RuntimeError, TypeError):
        return False


def iter_action_fcurves(action, slot=None):
    """Yield the action's fcurves for ``slot``.

    Slotted actions store curves in a channelbag per slot; the legacy
    ``fcurves`` view is used only for actions without slots.
    """
    if action is None:
        return
    slots = getattr(action, "slots", None)
    if slots is not None and len(slots) > 0:
        layers = getattr(action, "layers", None)
        if slot is None or layers is None:
            return
        for layer in layers:
            for strip in layer.strips:
                bag = strip.channelbag(slot)
                if bag is not None:
                    for fc in bag.fcurves:
                        yield fc
        return
    for fc in getattr(action, "fcurves", ()) or ():
        yield fc


def _action_has_path(action, slot, data_path):
    for fc in iter_action_fcurves(action, slot):
        if fc.data_path == data_path:
            return True
    return False


def is_value_animated(shape_keys, data_path):
    """True when ``data_path`` is animated by the active action or NLA.

    Muted tracks, muted strips, and disabled NLA evaluation are skipped.
    """
    anim_data = getattr(shape_keys, "animation_data", None)
    if anim_data is None:
        return False
    action = getattr(anim_data, "action", None)
    if action is not None and _action_has_path(
        action, getattr(anim_data, "action_slot", None), data_path
    ):
        return True
    if not getattr(anim_data, "use_nla", True):
        return False
    for track in getattr(anim_data, "nla_tracks", ()) or ():
        if track.mute:
            continue
        for strip in track.strips:
            if strip.mute:
                continue
            strip_action = getattr(strip, "action", None)
            if strip_action is None:
                continue
            if _action_has_path(
                strip_action,
                getattr(strip, "action_slot", None),
                data_path,
            ):
                return True
    return False


def _own_draw_index(draw_funcs, panel_cls):
    """Return own draw index by qualname suffix, else first unowned entry."""
    suffix = panel_cls.__name__ + ".draw"
    for index, fn in enumerate(draw_funcs):
        if getattr(fn, "__qualname__", "").endswith(suffix):
            return index
    for index, fn in enumerate(draw_funcs):
        if getattr(fn, "_owner", None) is None:
            return index
    return None


def panel_draw_chain(cls):
    """Return module.qualname of each draw entry, or ("<plain>",)."""
    draw = getattr(cls, "draw", None)
    draw_funcs = getattr(draw, "_draw_funcs", None)
    if draw_funcs is None:
        return ("<plain>",)
    return tuple(
        "%s.%s" % (
            getattr(fn, "__module__", "?"),
            getattr(fn, "__qualname__", getattr(fn, "__name__", "?")),
        )
        for fn in draw_funcs
    )


def install_panel_draw(panel_cls, new_draw):
    """Swap the panel's own draw while keeping Panel.append wrappers.

    Returns a record for restore_panel_draw(), or None when there is no
    draw function to replace.
    """
    current = getattr(panel_cls, "draw", None)
    if current is None:
        return None
    draw_funcs = getattr(current, "_draw_funcs", None)
    if draw_funcs is not None:
        index = _own_draw_index(draw_funcs, panel_cls)
        if index is None:
            return None
        record = {
            "panel_cls": panel_cls,
            "draw_funcs": draw_funcs,
            "index": index,
            "original": draw_funcs[index],
            "installed": new_draw,
        }
        draw_funcs[index] = new_draw
        return record
    record = {
        "panel_cls": panel_cls,
        "draw_funcs": None,
        "index": None,
        "original": current,
        "installed": new_draw,
    }
    panel_cls.draw = new_draw
    return record


def restore_panel_draw(record):
    """Restore the draw captured by install_panel_draw() when still ours.

    Returns True after restoring the original draw ahead of remaining
    callbacks, and False when another patch owns the draw or removal fails.
    """
    if not record:
        return False
    installed = record.get("installed")
    draw_funcs = record.get("draw_funcs")
    if draw_funcs is not None:
        index = record.get("index")
        if (index is not None and index < len(draw_funcs)
                and draw_funcs[index] is installed):
            draw_funcs[index] = record["original"]
            return True
        for i, fn in enumerate(draw_funcs):
            if fn is installed:
                draw_funcs[i] = record["original"]
                return True
        return False
    panel_cls = record.get("panel_cls")
    original = record.get("original")
    if panel_cls is None or installed is None or original is None:
        return False
    draw = getattr(panel_cls, "draw", None)
    if draw is installed:
        panel_cls.draw = original
        return True
    chain = getattr(draw, "_draw_funcs", None)
    if not chain or not any(fn is installed for fn in chain):
        return False
    remaining = [fn for fn in chain if fn is not installed]
    try:
        panel_cls.remove(installed)
    except Exception as exc:
        # Any removal failure leaves ownership to the other caller.
        report_tool_error(
            "shape key plus panel restore failed",
            exc=exc,
            extra={
                "tool_id": "shape_key_plus",
                "field": "panel draw chain",
                "effect": "the panel draw patch was left in place",
            },
        )
        return False
    current = getattr(
        getattr(panel_cls, "draw", None), "_draw_funcs", None
    )
    if current is not None and any(
        fn is installed for fn in current
    ):
        return False
    if not remaining:
        panel_cls.draw = original
        return True
    if any(fn is original for fn in remaining):
        return True
    panel_cls.draw = original
    for fn in remaining:
        panel_cls.append(fn)
    return True


def install_attr_override(cls, attr, new_fn):
    """Replace ``cls.<attr>``; returns a record for restore_attr_override()."""
    if cls is None or not hasattr(cls, attr):
        return None
    record = {
        "cls": cls,
        "attr": attr,
        "original": getattr(cls, attr),
        "installed": new_fn,
    }
    setattr(cls, attr, new_fn)
    return record


def restore_attr_override(record):
    """Restore ``cls.<attr>`` unless someone replaced our override."""
    if not record:
        return False
    cls = record["cls"]
    attr = record["attr"]
    if getattr(cls, attr, None) is not record["installed"]:
        return False
    setattr(cls, attr, record["original"])
    return True


def append_panel_draw(panel_cls, draw_fn):
    """Append a draw callback through ``Panel.append``.

    Returns a record for remove_panel_draw(), or None when the panel has
    no draw function. An already appended callback is not added again.
    """
    if panel_cls is None or draw_fn is None:
        return None
    draw = getattr(panel_cls, "draw", None)
    if draw is None:
        return None
    draw_funcs = getattr(draw, "_draw_funcs", None)
    original = draw_funcs[0] if draw_funcs else draw
    already = draw_funcs is not None and any(
        fn is draw_fn for fn in draw_funcs
    )
    if not already:
        panel_cls.append(draw_fn)
    return {
        "panel_cls": panel_cls,
        "draw_fn": draw_fn,
        "original": original,
    }


def remove_panel_draw(record):
    """Remove the callback captured by append_panel_draw().

    Returns True when removed; the original draw is put back once no
    appended callback remains.
    """
    if not record:
        return False
    panel_cls = record.get("panel_cls")
    draw_fn = record.get("draw_fn")
    if panel_cls is None or draw_fn is None:
        return False
    draw = getattr(panel_cls, "draw", None)
    draw_funcs = getattr(draw, "_draw_funcs", None)
    if draw_funcs is None or not any(fn is draw_fn for fn in draw_funcs):
        return False
    panel_cls.remove(draw_fn)
    original = record.get("original")
    if (original is not None
            and len(draw_funcs) == 1
            and draw_funcs[0] is original):
        panel_cls.draw = original
    return True


def append_menu_draw(menu_cls, draw_fn):
    """Append a draw callback to a menu through ``Menu.append``."""
    return append_panel_draw(menu_cls, draw_fn)


def remove_menu_draw(record):
    """Remove the callback captured by append_menu_draw()."""
    return remove_panel_draw(record)
