"""Envelope validation for XNeko preset payloads.

A preset is a named snapshot of the tool set: one entry per tool with
its enable flag, the tool's declared Blender version bounds and its
preference values. The envelope gate only checks the type tag; tool
entries are judged individually when the preset is applied.
"""

__xneko_framework__ = True

FORMAT_TAG = "xneko_prefs"


def validate_payload(data):
    """Return True only for an XNeko preset dict.

    Allow-list check only: the payload must be a dict and carry the
    format tag. No version field is consulted; a leftover format version
    in an older file is ignored. Tool-level content is filtered entry
    by entry by prefs_io._classify; this is just the envelope gate.
    """
    if not isinstance(data, dict):
        return False
    if data.get("format") != FORMAT_TAG:
        return False
    return True
