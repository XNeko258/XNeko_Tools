"""XNeko Tools — the single, stable entry point for tools.

Tools import only from this module (never from ``core``, ``preferences``
or ``common`` directly). The facade forwards to the owning modules and
holds no state of its own: preferences are resolved on every call, so
the addon can be installed / uninstalled / hot-reloaded underneath a
loaded tool without this module ever caching a stale reference.

The lazily re-exported ``ToolContext`` exists for type annotations and
documentation only; T16 implements it and imports it here.
"""
__xneko_framework__ = True


def get_tool_prefs(tool_id):
    """Return the tool's preference namespace, or None if unavailable."""
    from .preferences import get_tool_prefs as _get
    return _get(tool_id)


def report_tool_error(label, exc=None, extra=None):
    """Report an error from inside a tool module (user-opt-in channel)."""
    from .common.error_reports import report_tool_error as _report
    return _report(label, exc=exc, extra=extra)


def report_critical_error(label, exc=None, extra=None):
    """Report an infrastructure error (always-on channel)."""
    from .common.error_reports import report_critical_error as _report
    return _report(label, exc=exc, extra=extra)


# ToolContext (T16) is re-exported lazily so tool modules can import it
# without the facade dragging its implementation into the startup chain.
# The import only resolves on first access; until then the name is
# absent and __getattr__ fails in the standard AttributeError way
# instead of leaking an ImportError.
def __getattr__(name):
    if name == "ToolContext":
        from .core import loader as _loader
        try:
            return _loader.ToolContext
        except AttributeError:
            raise AttributeError(name)
    if name == "PACKAGE":
        from . import core
        return core.PACKAGE
    raise AttributeError(name)


def __dir__():
    # The lazily resolved names above are real attrs of this module
    # (getattr can satisfy them), so dir() must list them too (T08
    # established the honest-__dir__ convention on the core facade).
    return sorted(set(globals()) | {"ToolContext", "PACKAGE"})
