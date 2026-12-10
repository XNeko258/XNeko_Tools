"""工程内偏好（Project-file preferences）的读写与缓存失效。

载荷存放在每个 Scene 的 ID 自定义属性（PROJECT_KEY）中，随 .blend
一起保存；本模块只依赖 bpy 与 schema（payload 是纯 JSON 字符串，
不经导入导出模块，也不读取工具注册表）。

撤销/重做会整体交换 scene 自定义属性，因此注册一个 undo_post
处理器在每次撤销后使缓存失效，避免读到陈旧数据。
"""

import json

import bpy

from . import schema


__xneko_framework__ = True

PROJECT_KEY = "xneko_project_prefs"

# Read-path cache for get_project_data(). The data lives in .blend scene
# custom properties and is only refreshed when the scenes are mutated, so
# the preferences panel can query it every draw without re-walking every
# scene and re-parsing JSON. Cache is invalidated on every write path and
# on load_post (see _invalidate_project_data_cache). Kept (present, data)
# so the reader never needs to re-parse.
_project_data_cache = (False, None)
_project_data_valid = False
# Sentinel for throttling repeated parse-failure prints: the reader can be
# called every draw, and a permanently corrupt scene key would otherwise
# spam one line per frame. Only the first failure for a given message is
# printed; a change of message (e.g. the corrupt key was edited) prints
# again (P1-14).
_last_project_parse_error = None


def _invalidate_project_data_cache():
    """Drop the read-path project-data cache (call after any write/load)."""
    global _project_data_valid
    _project_data_valid = False


# ============================================================
# Project-file storage (Scene custom property)
# ============================================================
# The payload lives in the ID custom property of a scene. Every scene is
# stored in the .blend, but the active scene is a window property rather
# than a file property: bpy.context.scene follows whichever scene a
# window happens to show at that moment. Writing only there left the
# other scenes without the key and produced divergent copies across
# saves, so both sides now work on every scene instead of the active one.
def _all_scenes():
    """Return every scene in the file, active scene first.

    bpy.context.scene can be None inside handlers, so it is used only to
    order the result, never to decide which scenes are included.
    """
    scenes = list(bpy.data.scenes)
    active = bpy.context.scene
    if active is not None and active in scenes:
        scenes.remove(active)
        scenes.insert(0, active)
    return scenes


def get_project_data():
    """Return (data_dict_or_None, present_bool).

    The active scene wins when it carries the key, otherwise the first
    scene that does is used, so a file written by an older build still
    loads after the active scene changed.

    Results are cached (see _project_data_cache); the cache is
    invalidated by every write path and on load_post.
    """
    global _project_data_cache, _project_data_valid, \
        _last_project_parse_error
    if _project_data_valid:
        return _project_data_cache
    for scene in _all_scenes():
        raw = scene.get(PROJECT_KEY)
        if not raw:
            continue
        try:
            _project_data_cache = (json.loads(raw), True)
            _project_data_valid = True
            return _project_data_cache
        except Exception as e:
            # A corrupt project-prefs key must not be cached as "valid"
            # (P1-14): the next call re-reads, so a repaired key is picked
            # up without a restart. Print is throttled so a permanently
            # corrupt key does not spam one line per draw.
            msg = f"[XNeko] failed to parse project prefs: {e}"
            if msg != _last_project_parse_error:
                print(msg)
                _last_project_parse_error = msg
            _project_data_cache = (None, False)
            _project_data_valid = False
            return _project_data_cache
    _project_data_cache = (None, False)
    _project_data_valid = True
    return _project_data_cache


def set_project_data(data):
    """Write the payload to every scene. Returns the number written.

    Writing every scene is what keeps the copies identical: saving again
    with a different active scene can no longer leave an older copy
    behind, and a scene that refuses the write (a library override, for
    one) is reported instead of aborting the loop.
    """
    payload = None if data is None else json.dumps(data, ensure_ascii=False)
    written = 0
    for scene in _all_scenes():
        try:
            if payload is None:
                scene.pop(PROJECT_KEY, None)
            else:
                scene[PROJECT_KEY] = payload
            written += 1
        except Exception as e:
            print(
                f"[XNeko] failed to write project prefs to "
                f"scene '{scene.name}': {e}"
            )
    _invalidate_project_data_cache()
    return written


def clear_project_data():
    """Remove the payload from every scene. Returns the number cleared."""
    removed = 0
    for scene in _all_scenes():
        if scene.get(PROJECT_KEY) is None:
            continue
        try:
            scene.pop(PROJECT_KEY, None)
            removed += 1
        except Exception as e:
            print(
                f"[XNeko] failed to clear project prefs on "
                f"scene '{scene.name}': {e}"
            )
    _invalidate_project_data_cache()
    return removed


# ============================================================
# Undo lifecycle (P1-13)
# ============================================================
# The project-data cache (see get_project_data) is derived from a scene
# custom property. Undo/redo swaps scene custom properties back and
# forth, so the cached dict can go stale after Ctrl+Z even though no
# write path ran. Registering an undo_post handler that invalidates the
# cache keeps the reader honest. Registered alongside the load/save
# handlers in __init__._attach_handlers and auto-detached there by module
# match.
@bpy.app.handlers.persistent
def _on_undo_post(_dummy):
    try:
        _invalidate_project_data_cache()
    except Exception:
        # Never let the handler itself crash the undo step.
        pass
