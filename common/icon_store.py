"""Preview icon cache for the preferences panel links.

Blender's UILayout.operator() accepts an icon_value pointing to a
preview icon. This module loads image files lazily, caches their
previews by path, and hands back the integer icon_id for use in the UI.

Paths may be absolute, or relative to the plugin root directory
(e.g. "icons/patreon.png"). Missing or invalid files yield 0, which
Blender renders as "no icon" - callers should fall back to a text-only
button in that case.

Preview icons are loaded through common.previews, the single entry
point shared with the group-icon path. Group icons keep their own
size limit in core/diagnostics; link icons are loaded as-is, matching
the add-on's shipped 256x256 brand icons.
"""

import os

import bpy

from . import error_reports as _reports
from . import previews as _previews

__xneko_framework__ = True


_PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)

# Cached icon_ids by resolved path; the preview collection lives in
# FrameworkState (core/state) so unregister releases it exactly once.
_cache = {}


def _load_icon_id(resolved):
    """Load an image into the preview collection; return icon_id or 0.

    Returns 0 (meaning "no icon") for any failure, including a file
    the decoder cannot read. The resolved path is the preview key, so
    a second load of the same file reuses the cached preview.
    """
    pcoll = None
    try:
        from ..core.state import _state
        pcoll = _state.get_previews()
    except Exception:
        pass
    if pcoll is None:
        return 0

    preview = _previews.load_icon(pcoll, resolved)
    if preview is None:
        return 0

    return preview.icon_id


def _resolve(path):
    """Resolve path to a normalized absolute path.

    ``os.path.normcase`` makes the result case-insensitive on Windows so
    the same icon given as different spellings/case (relative vs absolute,
    upper vs lower) maps to one canonical cache key / preview entry.
    """
    if not path:
        return ""
    if os.path.isabs(path):
        return os.path.normcase(path)
    return os.path.normcase(os.path.join(_PLUGIN_ROOT, path))


def get_icon_id(path):
    """Return the preview icon_id for an image, or 0 on failure.

    Loads the image on first call and caches the result. Never raises.
    Both the internal cache key and the preview key are bound to the
    normalized path from _resolve(), so relative/absolute or differently-
    cased spellings of the same file share one cache entry / preview.
    """
    if not path:
        return 0
    resolved = _resolve(path)
    if not resolved:
        return 0
    if resolved in _cache:
        return _cache[resolved]

    if not os.path.isfile(resolved):
        if resolved not in _cache:
            _reports.report_tool_error(
                "icon file not found",
                extra={"path": resolved},
            )
        _cache[resolved] = 0
        return 0

    _cache[resolved] = _load_icon_id(resolved)
    return _cache[resolved]


def is_image_path(value):
    """True if value looks like an image file path.

    The extension list is the single source of truth in core.IMAGE_EXTENSIONS;
    imported lazily here to avoid a registration-time circular import with core.
    """
    if not value or not isinstance(value, str):
        return False
    from .. import core
    return value.lower().endswith(core.IMAGE_EXTENSIONS)


def clear():
    """Release the shared preview collection. Called on plugin unregister.

    Only the preview collection is released; user Image datablocks and
    the registry state are never touched. The collection is owned by
    FrameworkState, and removing it is idempotent.
    """
    global _cache
    try:
        from ..core.state import _state
        _previews.remove_previews(_state.icon_previews)
        _state.icon_previews = None
    except Exception:
        pass
    _cache = {}
