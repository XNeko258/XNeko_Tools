"""Selection state backends for Shape Key Plus.

Legacy (4.2-4.5) stores the selection as JSON in the Key property; native
(5.2+) uses ``ShapeKey.select``. ``reconcile_active()`` is the only place
turning a stale view into stored state. ``last_active_name`` anchors the
selection to a block name, so a changed index never clears it. Setters
persist through ``_commit()``; ``batch()`` only defers the write.
"""

import contextlib
import json

from ....xneko_api import report_tool_error

SELECTION_PROP = "xneko_skp_selection"
MAX_SELECTION_BYTES = 1 << 20
MAX_SELECTION_NAMES = 200000
_VERSION = 1
_corrupt_selection_reported = False


def _blocks_and_key(obj):
    data = getattr(obj, "data", None) if obj is not None else None
    if data is None:
        return [], None
    key = getattr(data, "shape_keys", None)
    if key is None:
        return [], None
    return key.key_blocks, key


def _native(blocks):
    return len(blocks) > 0 and hasattr(blocks[0], "select")


def uses_native_select(obj):
    """True when the object's shape keys expose the native select flag."""
    blocks, _key = _blocks_and_key(obj)
    return _native(blocks)


def _empty_state():
    return {
        "names": [],
        "anchor": "",
        "last_active": None,
        "last_active_name": "",
    }


def _name_at(blocks, index):
    """Block name at index, or "" when the index is not a row."""
    if isinstance(index, int) and 0 <= index < len(blocks):
        return blocks[index].name
    return ""


def _index_of(blocks, name):
    """Index of the named block, or -1 when it is not present."""
    if not name:
        return -1
    for index, kb in enumerate(blocks):
        if kb.name == name:
            return index
    return -1


def _view_stale(blocks, state, active):
    """True when the active row differs from the stored active row.

    The name anchor decides while its block exists; otherwise the stored
    index is compared with the active index.
    """
    stored = state["last_active_name"]
    if stored:
        target = _index_of(blocks, stored)
        if target >= 0:
            return target != active
    return state["last_active"] != active


def _sync_active_name(state, blocks):
    """Record the block name at last_active as the name anchor."""
    state["last_active_name"] = _name_at(blocks, state["last_active"])


def _collapse_to_active(state, blocks, active):
    """Replace the stored selection with the active row (old rule)."""
    live = {kb.name for kb in blocks}
    anchor = state["anchor"] if state["anchor"] in live else ""
    if 0 < active < len(blocks):
        name = blocks[active].name
        state["names"] = [name]
        state["anchor"] = name
    else:
        state["names"] = []
        state["anchor"] = anchor
    state["last_active"] = active
    state["last_active_name"] = _name_at(blocks, active)


def _reconcile_state(state, blocks, active):
    """Apply the lazy-view rule to state in place."""
    stored = state["last_active_name"]
    if not stored:
        if state["last_active"] != active:
            _collapse_to_active(state, blocks, active)
        state["last_active_name"] = _name_at(blocks, active)
        return
    target = _index_of(blocks, stored)
    if active >= 0 and target == active:
        state["last_active"] = active
        return
    _collapse_to_active(state, blocks, active)


def _reconcile_for_rename(state, blocks, active, old_to_new):
    """Reconcile when blocks already carry their new names.

    Returns True when the stored names and anchor still hold old names
    and must be remapped; False when the state now holds current names.
    """
    stored = state["last_active_name"]
    if stored:
        mapped = old_to_new.get(stored, stored)
        target = _index_of(blocks, mapped)
        if active >= 0 and target == active:
            state["last_active"] = active
            state["last_active_name"] = _name_at(blocks, active)
            return True
        _collapse_to_active(state, blocks, active)
        return False
    if state["last_active"] != active:
        _collapse_to_active(state, blocks, active)
        return False
    state["last_active_name"] = _name_at(blocks, active)
    return True


def _report_corrupt_selection():
    """Report the ignored selection property once per session."""
    global _corrupt_selection_reported
    if _corrupt_selection_reported:
        return
    _corrupt_selection_reported = True
    try:
        report_tool_error(
            "shape key plus selection property ignored, looks corrupted",
            extra={
                "tool_id": "shape_key_plus",
                "field": SELECTION_PROP,
                "effect": "the stored selection is treated as empty",
            },
        )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        # A failed diagnostic must not break selection reads.
        return


# ---------------------------------------------------------------------
# Batched writes
# ---------------------------------------------------------------------
#
# A batch keeps the decoded selection for one Key datablock in memory and
# writes it back once, when the outermost with-block for that datablock
# exits. Every setter reads through _read_state() and commits through
# _commit(); outside a batch _commit() unconditionally writes the state.
# The native backend persists the same JSON fields on clear / set_names /
# set_anchor / set_last_active / rename_selected.
_batch_stack = []


def _batch_frame(key):
    """The open batch frame for ``key``, or None."""
    if key is None or not _batch_stack:
        return None
    try:
        ptr = key.as_pointer()
    except (AttributeError, ReferenceError):
        # A freed Key datablock has no open frame.
        return None
    for frame in reversed(_batch_stack):
        if frame["ptr"] == ptr:
            return frame
    return None


def _state_mark(state):
    """Compare-able fingerprint of the fields that get persisted."""
    return (
        tuple(state["names"]),
        state["anchor"],
        state["last_active"],
        state["last_active_name"],
    )


def _flush_state(frame):
    """Write one closed batch frame; a removed Key datablock is ignored."""
    try:
        _write_state(frame["key"], frame["state"])
    except (AttributeError, OSError, ReferenceError, RuntimeError,
            TypeError, ValueError):
        # A removed or read-only Key datablock must not abort batch exit.
        return


@contextlib.contextmanager
def batch(obj):
    """Collect the selection writes of one Key datablock into one write.

    Nested calls on the same datablock reuse the open frame; setters for
    another object take the immediate path. A batch whose final state
    equals its starting state writes nothing.
    """
    blocks, key = _blocks_and_key(obj)
    if key is None or not len(blocks):
        yield
        return
    try:
        ptr = key.as_pointer()
    except (AttributeError, ReferenceError):
        # A freed Key datablock cannot be batched.
        yield
        return
    frame = _batch_frame(key)
    created = frame is None
    if created:
        data = _read_state(key)
        frame = {
            "key": key,
            "ptr": ptr,
            "state": data,
            "mark": _state_mark(data),
        }
        _batch_stack.append(frame)
    try:
        yield
    finally:
        if created:
            try:
                _batch_stack.remove(frame)
            except ValueError:
                # The frame was already dropped by another exit path.
                pass
            if _state_mark(frame["state"]) != frame["mark"]:
                # The Key datablock may be gone (undo, file load) before
                # the block exits; _flush_state ignores that case.
                _flush_state(frame)


def _commit(key, state):
    """Persist a change now, or leave it in the open batch frame."""
    if _batch_frame(key) is not None:
        return
    _write_state(key, state)


def _read_state(key):
    frame = _batch_frame(key)
    if frame is not None:
        return frame["state"]
    state = _empty_state()
    if key is None:
        return state
    try:
        raw = key.get(SELECTION_PROP)
    except (AttributeError, RuntimeError, TypeError):
        # A stale Key reference reads as an empty state.
        return state
    if not isinstance(raw, str) or not raw:
        return state
    if len(raw) > MAX_SELECTION_BYTES:
        _report_corrupt_selection()
        return state
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        # Malformed JSON reads as an empty state.
        return state
    if not isinstance(decoded, dict):
        return state
    names = decoded.get("names")
    if isinstance(names, list):
        if len(names) > MAX_SELECTION_NAMES:
            _report_corrupt_selection()
            return _empty_state()
        state["names"] = [name for name in names if isinstance(name, str)]
    anchor = decoded.get("anchor")
    if isinstance(anchor, str):
        state["anchor"] = anchor
    last_active = decoded.get("last_active")
    if isinstance(last_active, int) and not isinstance(last_active, bool):
        state["last_active"] = last_active
    active_name = decoded.get("last_active_name")
    if isinstance(active_name, str):
        state["last_active_name"] = active_name
    return state


def _write_state(key, state):
    if key is None:
        return
    payload = {
        "v": _VERSION,
        "names": list(state["names"]),
        "anchor": state["anchor"] or "",
        "last_active": state["last_active"],
        "last_active_name": state["last_active_name"] or "",
    }
    try:
        key[SELECTION_PROP] = json.dumps(payload)
    except (AttributeError, TypeError, RuntimeError):
        # Read-only linked Key data: keep the operation alive, the
        # selection simply cannot be persisted there.
        pass


def _legacy_view(obj, blocks, state):
    """Read-only effective (name_set, anchor_name) without writing."""
    live = {kb.name for kb in blocks}
    anchor = state["anchor"] if state["anchor"] in live else ""
    active = obj.active_shape_key_index
    if _view_stale(blocks, state, active):
        if 0 < active < len(blocks):
            return {blocks[active].name}, blocks[active].name
        return set(), anchor
    return {name for name in state["names"] if name in live}, anchor


def selection_names(obj):
    """Return the selected names as a tuple without writing or reconciling.

    Matches get_names(obj) without reconciliation and returns () when
    the data cannot be read.
    """
    try:
        blocks, key = _blocks_and_key(obj)
        if not len(blocks):
            return ()
        if _native(blocks):
            return tuple(kb.name for kb in blocks if kb.select)
        names, _anchor = _legacy_view(obj, blocks, _read_state(key))
        return tuple(kb.name for kb in blocks if kb.name in names)
    except (AttributeError, IndexError, KeyError, ReferenceError,
            RuntimeError, TypeError, ValueError):
        # A broken or freed datablock must read as an empty selection.
        return ()


def get_names(obj, reconcile=False):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return []
    if reconcile:
        reconcile_active(obj)
    if _native(blocks):
        return [kb.name for kb in blocks if kb.select]
    names, _anchor = _legacy_view(obj, blocks, _read_state(key))
    return [kb.name for kb in blocks if kb.name in names]


def is_selected(obj, index):
    blocks, key = _blocks_and_key(obj)
    if index < 0 or index >= len(blocks):
        return False
    block = blocks[index]
    if _native(blocks):
        return bool(block.select)
    state = _read_state(key)
    active = obj.active_shape_key_index
    if _view_stale(blocks, state, active):
        return 0 < active == index
    return block.name in state["names"]


def selected_indices(obj):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return []
    if _native(blocks):
        return [i for i, kb in enumerate(blocks) if kb.select]
    names, _anchor = _legacy_view(obj, blocks, _read_state(key))
    return [i for i, kb in enumerate(blocks) if kb.name in names]


def reconcile_active(obj):
    """Commit the lazy active view into the stored state (4.x).

    A block-name anchor keeps the selection when only the active index
    moved. The native backend maintains its own selection and is
    untouched.
    """
    blocks, key = _blocks_and_key(obj)
    if not len(blocks) or _native(blocks):
        return
    state = _read_state(key)
    before = _state_mark(state)
    _reconcile_state(state, blocks, obj.active_shape_key_index)
    if _state_mark(state) != before:
        _commit(key, state)


def note_active_changed(obj):
    """Record the current active row as known without changing names.

    A later reconcile treats that row as the same row and keeps the
    stored selection instead of collapsing it.
    """
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return
    state = _read_state(key)
    active = obj.active_shape_key_index
    name = _name_at(blocks, active)
    if state["last_active"] == active and state["last_active_name"] == name:
        return
    state["last_active"] = active
    state["last_active_name"] = name
    _commit(key, state)


def set_names(obj, names, anchor=None, last_active=None):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return
    reconcile_active(obj)
    live = {kb.name for kb in blocks}
    wanted = {name for name in names if isinstance(name, str) and name in live}
    state = _read_state(key)
    if _native(blocks):
        for kb in blocks:
            kb.select = kb.name in wanted
        state["names"] = []
    else:
        state["names"] = [kb.name for kb in blocks if kb.name in wanted]
    if anchor is not None:
        state["anchor"] = anchor if anchor in live else ""
    elif state["anchor"] not in live:
        state["anchor"] = ""
    state["last_active"] = (
        obj.active_shape_key_index if last_active is None else int(last_active)
    )
    _sync_active_name(state, blocks)
    _commit(key, state)


def set_last_active(obj, index):
    """Record the active index without re-selecting anything."""
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return
    state = _read_state(key)
    state["last_active"] = int(index)
    _sync_active_name(state, blocks)
    _commit(key, state)


def select_only(obj, index):
    blocks, key = _blocks_and_key(obj)
    if index < 0 or index >= len(blocks):
        return
    reconcile_active(obj)
    if _native(blocks):
        name = blocks[index].name
        for kb in blocks:
            kb.select = kb.name == name
        return
    state = _read_state(key)
    state["names"] = [blocks[index].name]
    state["last_active"] = obj.active_shape_key_index
    _sync_active_name(state, blocks)
    _commit(key, state)


def toggle(obj, index):
    blocks, key = _blocks_and_key(obj)
    if index < 0 or index >= len(blocks):
        return
    reconcile_active(obj)
    name = blocks[index].name
    if _native(blocks):
        blocks[index].select = not blocks[index].select
        return
    state = _read_state(key)
    live = {kb.name for kb in blocks}
    names = {n for n in state["names"] if n in live}
    if name in names:
        names.discard(name)
    else:
        names.add(name)
    state["names"] = [kb.name for kb in blocks if kb.name in names]
    state["last_active"] = obj.active_shape_key_index
    _sync_active_name(state, blocks)
    _commit(key, state)


def select_range(obj, from_index, to_index):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return
    lo = max(0, min(from_index, to_index))
    hi = min(len(blocks) - 1, max(from_index, to_index))
    if lo > hi:
        return
    reconcile_active(obj)
    if _native(blocks):
        for i in range(lo, hi + 1):
            blocks[i].select = True
        return
    state = _read_state(key)
    live = {kb.name for kb in blocks}
    names = {n for n in state["names"] if n in live}
    names.update(blocks[i].name for i in range(lo, hi + 1))
    state["names"] = [kb.name for kb in blocks if kb.name in names]
    state["last_active"] = obj.active_shape_key_index
    _sync_active_name(state, blocks)
    _commit(key, state)


def clear(obj):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return
    if _native(blocks):
        for kb in blocks:
            kb.select = False
    state = _read_state(key)
    state["names"] = []
    state["last_active"] = obj.active_shape_key_index
    _sync_active_name(state, blocks)
    _commit(key, state)


def get_anchor(obj):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return None
    state = _read_state(key)
    live = {kb.name for kb in blocks}
    anchor_name = state["anchor"] if state["anchor"] in live else ""
    if not _native(blocks):
        active = obj.active_shape_key_index
        if _view_stale(blocks, state, active) and 0 < active < len(blocks):
            return active
    if not anchor_name:
        return None
    for i, kb in enumerate(blocks):
        if kb.name == anchor_name:
            return i
    return None


def set_anchor(obj, index):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks):
        return
    state = _read_state(key)
    if index is None or index < 0 or index >= len(blocks):
        state["anchor"] = ""
    else:
        state["anchor"] = blocks[index].name
    _sync_active_name(state, blocks)
    _commit(key, state)


def _remap_names_and_anchor(state, blocks, old_to_new):
    """Remap the stored names and anchor through old_to_new."""
    live = {kb.name for kb in blocks}
    mapped = {old_to_new.get(name, name) for name in state["names"]}
    state["names"] = [kb.name for kb in blocks if kb.name in mapped]
    anchor = old_to_new.get(state["anchor"], state["anchor"])
    state["anchor"] = anchor if anchor in live else ""


def _remap_active_name(state, blocks, old_to_new):
    """Remap last_active_name and clear it when its block is gone."""
    live = {kb.name for kb in blocks}
    name = state["last_active_name"]
    if not name:
        name = _name_at(blocks, state["last_active"])
    name = old_to_new.get(name, name)
    state["last_active_name"] = name if name in live else ""


def rename_selected(obj, old_to_new):
    blocks, key = _blocks_and_key(obj)
    if not len(blocks) or not old_to_new:
        return
    state = _read_state(key)
    if _native(blocks):
        state["names"] = []
        _remap_names_and_anchor(state, blocks, old_to_new)
        _remap_active_name(state, blocks, old_to_new)
    else:
        stored = state["last_active_name"]
        kept = _reconcile_for_rename(
            state, blocks, obj.active_shape_key_index, old_to_new
        )
        if kept:
            _remap_names_and_anchor(state, blocks, old_to_new)
        elif stored:
            live = {kb.name for kb in blocks}
            mapped = old_to_new.get(stored, stored)
            if mapped not in live:
                state["last_active_name"] = ""
    _commit(key, state)
