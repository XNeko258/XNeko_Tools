"""Preview icon cache for addon preferences.

Blender's UILayout.operator() accepts an icon_value pointing to a
preview icon. This module loads image files lazily, caches their
previews by path, and hands back the integer icon_id for use in the UI.

Paths may be absolute, or relative to the plugin root directory
(e.g. "icons/patreon.png"). Missing or invalid files yield 0, which
Blender renders as "no icon" - callers should fall back to a text-
only button in that case.

API note: bpy.utils.previews was removed in Blender 4.3+ (and in
late 4.2 LTS builds); the supported replacement is each Image
datablock's own ``preview`` (an ImagePreview). In headless runs no
preview is generated and ``img.preview`` is None, so icon loading
returns 0 without raising - the real GUI generates the icon on first
access (T20).
"""

import os

import bpy


__xneko_framework__ = True


_PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)

# Cached Image datablocks by resolved path, plus their icon_ids.
_images = {}
_cache = {}


def _load_image(resolved):
    """Load an image datablock; return (img, icon_id).

    bpy.utils.previews (the old API) is gone on every supported
    version, so the image's own preview is used instead. The preview
    only exists when Blender generated it (GUI access); headless runs
    get 0, meaning "no icon", without raising.
    """
    try:
        img = bpy.data.images.load(resolved, check_existing=True)
    except Exception as e:
        print(f"[XNeko] failed to load image {resolved}: {e}")
        return None, 0
    try:
        preview = img.preview
        if preview is None:
            return img, 0
        return img, preview.icon_id
    except Exception as e:
        print(f"[XNeko] failed to load icon for {resolved}: {e}")
        return img, 0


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
    Both the internal cache key and the image key are bound to the
    normalized path from _resolve(), so relative/absolute or differently-
    cased spellings of the same file share one cache entry / image.
    """
    if not path:
        return 0
    resolved = _resolve(path)
    if not resolved:
        return 0
    if resolved in _cache:
        return _cache[resolved]

    if not os.path.isfile(resolved):
        print(f"[XNeko] icon not found: {resolved}")
        _cache[resolved] = 0
        return 0

    img, icon_id = _load_image(resolved)
    if img is not None:
        _images[resolved] = img
    _cache[resolved] = icon_id
    return icon_id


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
    """Release all loaded previews. Called on plugin unregister."""
    global _images, _cache
    for resolved in _images:
        img = _images[resolved]
        if img is None:
            continue
        try:
            bpy.data.images.remove(img)
        except Exception:
            pass
    _images = {}
    _cache = {}