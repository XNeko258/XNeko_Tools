"""Unified preview icon API for the add-on.

Wraps bpy.utils.previews so every caller (group icons, external link
icons) uses one entry point. The previews module is imported
explicitly: on some Blender versions (4.2, 5.3) it is not exposed as
a bpy.utils attribute, but it is always importable.

All functions are safe to call in headless runs: previews are created
and removed, but no actual icon image is generated there.
"""

import bpy
import bpy.utils.previews as _previews  # noqa: F401  (explicit import required)

__xneko_framework__ = True


def new_previews():
    """Create a preview collection; return None on failure."""
    try:
        return _previews.new()
    except Exception:
        return None


def remove_previews(previews):
    """Release a preview collection; never raises."""
    if previews is None:
        return
    try:
        _previews.remove(previews)
    except Exception:
        pass


def load_icon(previews, path, key=None, icon_type="IMAGE"):
    """Load an image file into the collection; return the preview or None.

    ``key`` defaults to the normalized path, so the same file maps to
    one preview entry. Returns None (never raises) when the file
    cannot be loaded.
    """
    if previews is None:
        return None
    if key is None:
        key = path
    try:
        return previews.load(key, path, icon_type)
    except Exception:
        return None
