"""XNeko Tools — preference panel operators, preset IO and external links."""
import os
import json

import bpy
from bpy.props import (
    StringProperty, BoolProperty, CollectionProperty, IntProperty,
)
from bpy_extras.io_utils import ImportHelper

from .. import core
from ..common import prefs_io, preset_store, schema
from ..common import error_reports as _reports
from . import _state as _st
from . import _props

__xneko_framework__ = True


# ---------------- Link configuration ----------------
# Each entry: (label, url, icon, author)
#
# `icon` accepts three forms:
#   - Blender built-in icon name, e.g. "URL", "WORLD", "FILE_IMAGE"
#   - Image path relative to the plugin root, e.g. "icons/patreon.png"
#   - "" or None for no icon
LINKS = (
    # ("Patreon", "https://www.patreon.com/...", "icons/patreon.png", "XNeko"),
    ("Patreon", "https://www.patreon.com/c/XNeko_258",              "icons/Patreon.webp",   "XNeko"),
    ("X",       "https://x.com/XNeko_258",                          "icons/x.webp",         "XNeko"),
    ("Bluesky", "https://bsky.app/profile/xneko258.bsky.social",    "icons/bluesky.webp",   "XNeko"),
    ("Github",  "https://github.com/XNeko258",                      "icons/github.webp",    "XNeko"),

    ("Iwara",   "https://www.iwara.tv/profile/shaoqin",             "icons/iwara.webp",     "Shao qin"),
)


def _build_links_by_author():
    by_author = {}
    for label, url, icon, author in LINKS:
        by_author.setdefault(author, []).append((label, url, icon))
    return by_author


def _get_links_by_author():
    if _st._links_by_author_cache is None:
        _st._links_by_author_cache = _build_links_by_author()
    return _st._links_by_author_cache


# ==================================================
# Preset list cache
# ==================================================
def _get_preset_list():
    if _st._preset_cache is None:
        try:
            _st._preset_cache = preset_store.list_presets()
        except Exception as e:
            _reports.report_tool_error(
                "list_presets failed",
                exc=e,
                extra={"effect": "the preset list shows empty"},
            )
            _st._preset_cache = []
    return _st._preset_cache


# ==================================================
# Base operators
# ==================================================
class XNEKO_OT_set_active_category(bpy.types.Operator):
    bl_idname = "xneko.set_active_category"
    bl_label = "Set Active Category"
    bl_options = {'INTERNAL'}

    category: StringProperty()

    def execute(self, context):
        prefs = context.preferences.addons.get(_st.PACKAGE)
        if not prefs:
            return {'CANCELLED'}
        prefs.preferences.active_category = self.category
        return {'FINISHED'}


class XNEKO_OT_shift_tab_page(bpy.types.Operator):
    bl_idname = "xneko.shift_tab_page"
    bl_label = "Shift Tab Page"
    bl_options = {'INTERNAL'}

    delta: IntProperty()

    def execute(self, context):
        prefs = context.preferences.addons.get(_st.PACKAGE)
        if not prefs:
            return {'CANCELLED'}
        p = prefs.preferences
        new_page = p.tab_page + self.delta
        if new_page < 0:
            new_page = 0
        # Clamp the upper bound to the real page count. A stale
        # tab_page (groups removed, narrower window, hot reload) would
        # otherwise page past the last page into an empty slice.
        from . import _draw          # late import: _draw imports _operators
        page_count, _ = _draw._page_count_for(p, context)
        if new_page >= page_count:
            new_page = page_count - 1
        p.tab_page = new_page
        return {'FINISHED'}


# ==================================================
# One row in the Apply Preset dialog
# ==================================================
class XNEKO_ApplyPresetEntry(bpy.types.PropertyGroup):
    tool_id: StringProperty()
    short_id: StringProperty()
    display_name: StringProperty()
    detail: StringProperty()
    selected: BoolProperty(default=True)
    compatible: BoolProperty(default=True)
    currently_enabled: BoolProperty(default=False)
    target_enabled: BoolProperty(default=True)
    # The preset's tool is "untested" on this Blender (running above
    # the tested max). The Apply dialog shows a yellow warning next to
    # the row; the entry is still selectable.
    untested: BoolProperty(default=False)


# ==================================================
# Preset enumerator
# ==================================================
# Sentinel identifier for "no preset selected". Always present in
# _preset_items so EnumProperty never fails to resolve its current
# value. sanitize_name rejects any name starting with "__", so a
# user-supplied preset can never collide with this sentinel.
NONE_PRESET_ID = "__none__"


def _preset_items(self, context):
    items = [(NONE_PRESET_ID, "(No preset)", "No preset selected")]
    items += [(n, n, f"Preset: {n}") for n in _get_preset_list()]
    return items


def _apply_preset_select_all_update(self, context):
    """Flip every compatible Apply-dialog row from the select_all toggle.

    The callback lives on the operator's own select_all BoolProperty
    rather than on a button that invokes a sub-operator: running an
    operator from inside a dialog's draw closes the parent dialog and
    discards the user's selections. A property callback flips every
    compatible row in place without leaving the dialog.
    """
    if not hasattr(self, "entries"):
        return
    for row in self.entries:
        if row.compatible:
            row.selected = bool(self.select_all)


# ==================================================
# Apply result report
# ==================================================
# The post-apply dialog shows up to this many skip lines; the rest are
# folded into a single summary line and the full list stays available
# through the Copy button.
_APPLY_REPORT_MAX_LINES = 10


def _format_apply_report(applied, skipped):
    """Build the text of the post-apply dialog.

    ``skipped`` carries both the user's own deselections and every
    entry/field the preset could not apply. Deselected entries are a
    choice, not a result, so they are counted but never listed as a
    failure. Returns an empty string when nothing was refused.
    """
    refused = [
        (short, reason) for short, reason in skipped
        if reason != "Deselected"
    ]
    deselected = len(skipped) - len(refused)
    lines = [f"Applied {len(applied)} tool(s)."]
    if deselected:
        lines.append(f"Deselected by you: {deselected}.")
    if not refused:
        return "\n".join(lines)
    lines.append("")
    lines.append(f"Not applied ({len(refused)}):")
    for short, reason in refused[:_APPLY_REPORT_MAX_LINES]:
        lines.append(f"  - {short}: {reason}")
    extra = len(refused) - _APPLY_REPORT_MAX_LINES
    if extra > 0:
        lines.append(f"  - ... and {extra} more (see Copy Details)")
    return "\n".join(lines)


def _show_apply_report(applied, skipped):
    """Open the post-apply dialog when anything was refused.

    Returns True when a dialog was requested. A fully applied preset
    opens nothing; the caller keeps its info-line report only.
    """
    refused = [
        (short, reason) for short, reason in skipped
        if reason != "Deselected"
    ]
    if not refused:
        return False
    try:
        bpy.ops.xneko.apply_report(
            'INVOKE_DEFAULT',
            report_text=_format_apply_report(applied, skipped),
        )
    except Exception as e:
        _reports.report_tool_error(
            "apply report dialog failed",
            exc=e,
            extra={"effect": "the skip list was not shown"},
        )
    return True


class XNEKO_OT_apply_report(bpy.types.Operator):
    bl_idname = "xneko.apply_report"
    bl_label = "Preset Applied"
    bl_options = {'INTERNAL'}

    report_text: StringProperty()

    # Last text this dialog was invoked with; kept so an automated
    # probe can assert that the dialog appeared (or stayed away)
    # without a real window.
    last_report_text = ""

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=480)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.scale_y = 0.9
        for line in self.report_text.splitlines():
            col.label(text=line)
        if "Not applied" in self.report_text:
            col.separator()
            col.operator("xneko.apply_report_copy",
                         text="Copy Details", icon='COPYDOWN')

    def execute(self, context):
        type(self).last_report_text = self.report_text
        return {'FINISHED'}


class XNEKO_OT_apply_report_copy(bpy.types.Operator):
    bl_idname = "xneko.apply_report_copy"
    bl_label = "Copy Apply Report"
    bl_options = {'INTERNAL'}

    report_text: StringProperty()

    def execute(self, context):
        context.window_manager.clipboard = self.report_text
        self.report({'INFO'}, "Report copied to clipboard")
        return {'FINISHED'}


# ==================================================
# Preference IO operators
# ==================================================
class XNEKO_OT_export_prefs(bpy.types.Operator):
    bl_idname = "xneko.export_prefs"
    bl_label = "Export Preferences"
    bl_options = {'INTERNAL'}

    preset_name: StringProperty(
        name="Preset Name",
        description="Name to save this preset under",
        default="",
    )
    overwrite: BoolProperty(name="Overwrite", default=False)

    def invoke(self, context, event):
        if not self.preset_name:
            existing = set(_get_preset_list())
            name = "Preset"
            if name in existing:
                n = 2
                while f"Preset_{n}" in existing:
                    n += 1
                name = f"Preset_{n}"
            self.preset_name = name
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "preset_name")
        name = preset_store.sanitize_name(self.preset_name)
        if name:
            # preset_exists() stats the disk. The dialog redraws on
            # every event, so cache the answer per entered name and
            # only re-stat when the name actually changes.
            if getattr(self, "_exists_name", None) != name:
                self._exists_name = name
                self._exists_value = preset_store.preset_exists(name)
            if self._exists_value:
                box = layout.box()
                box.alert = True
                box.label(text=f"'{name}' already exists", icon='ERROR')
                box.prop(self, "overwrite")

    def execute(self, context):
        name = preset_store.sanitize_name(self.preset_name)
        if not name:
            self.report({'ERROR'}, "Name cannot be empty")
            return {'CANCELLED'}
        if preset_store.preset_exists(name) and not self.overwrite:
            self.report({'ERROR'}, "Preset exists; enable Overwrite")
            return {'CANCELLED'}
        # Never index addons[] directly -- the add-on can be missing
        # while an operator instance is still on the stack.
        addon = context.preferences.addons.get(_st.PACKAGE)
        if addon is None or addon.preferences is None:
            self.report({'ERROR'}, "XNeko Tools preferences unavailable")
            return {'CANCELLED'}
        prefs_obj = addon.preferences
        data = prefs_io.export_prefs(prefs_obj, core)
        try:
            preset_store.save_preset(name, data)
        except Exception as e:
            # A failed preset write is never retried and the export
            # dialog has closed, so the failure is named in the critical
            # channel (always on) before the operator reports it.
            _reports.report_critical_error(
                "preset write failed",
                exc=e,
                extra={
                    "preset": name,
                    "path": preset_store.get_preset_path(name),
                    "effect": "the preset was not saved",
                },
            )
            self.report({'ERROR'}, f"Preset '{name}' was not written: {e}")
            return {'CANCELLED'}
        _st._invalidate_preset_cache()
        self.report({'INFO'}, f"Saved preset '{name}'")
        return {'FINISHED'}


class XNEKO_OT_import_prefs(bpy.types.Operator, ImportHelper):
    bl_idname = "xneko.import_prefs"
    bl_label = "Import Preferences"
    bl_options = {'INTERNAL'}

    filter_glob: StringProperty(default="*.json", options={'HIDDEN'})
    filename_ext = ".json"

    def execute(self, context):
        try:
            data = prefs_io.load_from_file(self.filepath)
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}

        if data.get("format") != prefs_io.FORMAT_TAG:
            self.report({'ERROR'}, "Not an XNeko preferences file")
            return {'CANCELLED'}

        # Any file carrying the XNeko format tag is stored as-is; an old
        # format version inside it is kept and ignored by the reader.
        base = os.path.basename(self.filepath)
        target = base[:-5] if base.endswith(".json") else base
        target = preset_store.sanitize_name(target) or "Imported"

        if preset_store.preset_exists(target):
            wm = context.window_manager
            wm["xneko_pending_import_data"] = json.dumps(
                data, ensure_ascii=False
            )
            wm["xneko_pending_import_name"] = target
            bpy.ops.xneko.confirm_overwrite('INVOKE_DEFAULT')
            return {'FINISHED'}

        try:
            preset_store.save_preset(target, data)
        except Exception as e:
            self.report({'ERROR'}, f"Import was not written: {e}")
            return {'CANCELLED'}
        _st._invalidate_preset_cache()
        self.report({'INFO'}, f"Imported as '{target}'")
        return {'FINISHED'}


class XNEKO_OT_confirm_overwrite(bpy.types.Operator):
    bl_idname = "xneko.confirm_overwrite"
    bl_label = "Preset Already Exists"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        name = context.window_manager.get("xneko_pending_import_name", "")
        box = self.layout.box()
        box.alert = True
        box.label(text=f"'{name}' already exists", icon='ERROR')
        self.layout.label(text="Overwrite it?")

    def execute(self, context):
        wm = context.window_manager
        name = wm.get("xneko_pending_import_name", "")
        raw = wm.get("xneko_pending_import_data", "")
        if not name or not raw:
            return {'CANCELLED'}
        try:
            data = json.loads(raw)
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        try:
            preset_store.save_preset(name, data)
        except Exception as e:
            wm["xneko_pending_import_name"] = ""
            wm["xneko_pending_import_data"] = ""
            self.report({'ERROR'}, f"Preset '{name}' was not overwritten: {e}")
            return {'CANCELLED'}
        _st._invalidate_preset_cache()
        wm["xneko_pending_import_name"] = ""
        wm["xneko_pending_import_data"] = ""
        self.report({'INFO'}, f"Overwritten '{name}'")
        return {'FINISHED'}

    def cancel(self, context):
        wm = context.window_manager
        wm["xneko_pending_import_name"] = ""
        wm["xneko_pending_import_data"] = ""


def _resolve_prefs(context):
    """Return (prefs, reason) for the add-on preferences instance.

    Blender keys `preferences.addons` by the name the add-on was enabled
    under, while the dynamic prefs class is keyed by _st.PACKAGE. A copy
    imported under a different name (an extension install next to a
    scripts/addons copy) misses a direct .get(); fall back to a suffix
    match so the operator still finds the live instance, and return the
    actual key list when it cannot.
    """
    prefs_root = getattr(context, "preferences", None)
    addons = getattr(prefs_root, "addons", None)
    if addons is None:
        # Some invocations (popups, timers, dialogs) hand over a context
        # without `preferences`; bpy.context still has it.
        addons = getattr(getattr(bpy.context, "preferences", None),
                         "addons", None)
    if addons is None:
        return None, "preferences.addons unreachable"
    entry = addons.get(_st.PACKAGE)
    if entry is not None and entry.preferences is not None:
        return entry.preferences, ""
    for key in list(addons.keys()):
        if key == _st.PACKAGE or key.endswith("." + _st.PACKAGE) \
                or key.endswith(_st.PACKAGE):
            found = addons.get(key)
            if found is not None and found.preferences is not None:
                return found.preferences, ""
    return None, f"package={_st.PACKAGE!r} keys={list(addons.keys())[:8]}"


class XNEKO_OT_apply_preset(bpy.types.Operator):
    bl_idname = "xneko.apply_preset"
    bl_label = "Apply Preset"
    bl_options = {'INTERNAL'}

    preset_name: StringProperty()

    entries: CollectionProperty(type=XNEKO_ApplyPresetEntry)

    _preview_data = None

    # "Select all / none" in the Apply dialog is a Bool property on
    # this operator, not a separate operator. A sub-operator invoked
    # from inside a dialog's draw closes the parent dialog and discards
    # whatever the user had ticked. The property's update callback flips
    # every compatible row in one pass instead.
    select_all: BoolProperty(
        name="Select All / None",
        default=False,
        update=_apply_preset_select_all_update,
    )

    def invoke(self, context, event):
        if not self.preset_name:
            self.report({'ERROR'}, "No preset selected")
            return {'CANCELLED'}
        try:
            data = preset_store.load_preset(self.preset_name)
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}

        if data.get("format") != prefs_io.FORMAT_TAG:
            self.report({'ERROR'}, "Not an XNeko preferences file")
            return {'CANCELLED'}

        self._preview_data = data
        if not self._build_entries(context, data):
            self._preview_data = None
            detail = getattr(self, "_build_error", "")
            self.report(
                {'ERROR'},
                "XNeko Tools preferences unavailable"
                + (f" [{detail}]" if detail else ""),
            )
            return {'CANCELLED'}
        _st._ACTIVE_APPLY_OP = self
        try:
            return context.window_manager.invoke_props_dialog(self, width=520)
        except Exception:
            # If the dialog fails to open, do not leave a dangling global
            # reference to this (possibly recycled) operator behind. Match
            # the cleanup already done in execute() and cancel().
            _st._ACTIVE_APPLY_OP = None
            raise

    def _build_entries(self, context, data):
        self.entries.clear()

        # .get() instead of a direct key lookup -- the add-on entry can
        # be absent (unregister mid-flight, failed install).
        prefs_obj, why = _resolve_prefs(context)
        if prefs_obj is None:
            self._build_error = why
            return False
        current = {it.full_id: it.enabled for it in prefs_obj.tool_toggles}
        short_to_full = _props._full_id_map()

        # Two payload shapes (see prefs_io._classify): the current one
        # lists enabled tools under "tools" and disabled ones in a flat
        # "disabled" array; the older one nests every tool under "tools"
        # with an "enabled" flag. Fold both into one id -> target map so
        # the dialog rows match what the importer will do.
        targets = {}
        for short_id, saved in (data.get("tools") or {}).items():
            if not isinstance(saved, dict):
                continue
            targets[short_id] = bool(saved.get("enabled", True))
        for short_id in (data.get("disabled") or []):
            if isinstance(short_id, str):
                targets[short_id] = False

        for short_id, target in targets.items():
            row = self.entries.add()
            row.short_id = short_id
            row.target_enabled = target

            full_id = short_to_full.get(short_id)
            tool = core._TOOL_REGISTRY.get(full_id) if full_id else None

            if tool is None:
                row.tool_id = short_id
                row.display_name = short_id
                row.detail = "Not installed"
                row.compatible = False
                row.selected = False
                continue

            row.tool_id = full_id
            row.display_name = tool["display_name"]
            row.currently_enabled = bool(current.get(full_id, False))

            if not tool.get("compatible", True):
                row.detail = tool.get("incompatible_reason", "Incompatible")
                row.compatible = False
                row.selected = False
            else:
                row.compatible = True
                row.selected = True
                # Untested tools are still selectable in the Apply
                # dialog; the flag only drives the yellow per-row warning.
                row.untested = bool(tool.get("compat_status") == "untested")

        # The caller treats a falsy result as "preferences unavailable" and
        # cancels the dialog, so the success path has to say so explicitly:
        # falling off the end returned None and made every Apply click fail.
        return True

    def draw(self, context):
        layout = self.layout
        data = self._preview_data
        if data is None:
            layout.label(text="No data", icon='ERROR')
            return

        meta = layout.box()
        meta.label(text=f"Preset: {data.get('name', '?')}", icon='PRESET')
        row = meta.row()
        row.label(text=f"Plugin: {data.get('plugin_version', '?')}")
        row.label(text="Blender: "
                        f"{prefs_io.format_blender_version(data.get('blender_version'))}")

        layout.separator()

        header = layout.row(align=True)
        header.label(text="Select modules to apply:")
        # Toggle all rows through the operator's own select_all
        # BoolProperty instead of a sub-operator. Running an operator
        # from a dialog draw closes the parent dialog; a property update
        # callback flips the rows in place.
        header.prop(self, "select_all", text="Select all")

        box = layout.box()
        for row in self.entries:
            if not row.compatible:
                r = box.row()
                r.enabled = False
                r.label(
                    text=f"{row.display_name}  ({row.detail})",
                    icon='ERROR',
                )
                continue

            r = box.row(align=True)
            r.prop(row, "selected", text="")

            if row.currently_enabled == row.target_enabled:
                tag = "(no change)"
            elif row.target_enabled:
                tag = "\u2192 enable"
            else:
                tag = "\u2192 disable"
            r.label(text=f"{row.display_name}   {tag}")

            # Untested preset entry -- yellow warning next to the row.
            if row.untested:
                note = box.row()
                note.alert = True
                note.label(
                    text=f"Tested up to Blender "
                         f"{core.TESTED_MAX[0]}.{core.TESTED_MAX[1]}."
                         f"{core.TESTED_MAX[2]}; this version is untested",
                    icon='ERROR',
                )

    def execute(self, context):
        data = self._preview_data
        self._preview_data = None
        _st._ACTIVE_APPLY_OP = None

        if data is None:
            # Blender does not guarantee that execute() receives the same
            # operator instance that ran invoke(): the Python attribute
            # holding the payload is lost when it does not, and a silent
            # CANCELLED looks exactly like a broken button. Reload the
            # preset by name instead, and say so when that fails too.
            try:
                data = preset_store.load_preset(self.preset_name)
            except Exception as exc:
                self.select_all = False
                self.report({'ERROR'}, f"Cannot load preset: {exc}")
                return {'CANCELLED'}
            if not isinstance(data, dict) or data.get("format") != prefs_io.FORMAT_TAG:
                self.select_all = False
                self.report({'ERROR'}, "Not an XNeko preferences file")
                return {'CANCELLED'}
            # The dialog's rows describe which entries are ticked; without
            # them every entry would be reported as Deselected.
            if not len(self.entries) and not self._build_entries(context, data):
                self.select_all = False
                self.report({'ERROR'}, "XNeko Tools preferences unavailable")
                return {'CANCELLED'}

        # .get() instead of a direct key lookup -- the add-on entry can
        # be absent if the add-on was disabled while the Apply dialog
        # was open.
        prefs_obj, why = _resolve_prefs(context)
        if prefs_obj is None:
            self.report(
                {'ERROR'},
                f"XNeko Tools preferences unavailable ({why})",
            )
            return {'CANCELLED'}

        # The tick boxes are authoritative: only checked, compatible
        # entries are handed to the importer. Filtering here and again
        # inside import_prefs() would let the two disagree; import_prefs()
        # owns the "Deselected" bookkeeping because a script caller can
        # use it without a dialog, where every entry is applied.
        selected_short = {
            row.short_id
            for row in self.entries
            if row.compatible and row.selected
        }

        # Reset only after the checked rows have been read: assigning the
        # property fires _apply_preset_select_all_update, which clears
        # `selected` on every row, so resetting first applies nothing.
        self.select_all = False

        applied_list, skipped_list, field_skips, unreadable = (
            prefs_io.import_prefs(
                prefs_obj, core, data, only_tools=selected_short,
            )
        )

        _props._redraw_view3d(context)

        # Report what actually happened, not what was iterated over.
        # The skipped list mixes two different outcomes, so counting it
        # as one number would tell the user "4 skipped" whether they
        # unticked four entries themselves or four entries refused to
        # load. Unticked entries are a choice and stay silent; anything
        # the importer refused is a result and is named. A dialog opens
        # only when something was refused; a fully applied preset stays
        # quiet apart from the info line.
        refused = [
            (short, reason) for short, reason in skipped_list
            if reason != "Deselected"
        ]
        if refused:
            self.report(
                {'INFO'},
                f"Applied {len(applied_list)}, "
                f"skipped {len(skipped_list)} "
                f"({', '.join(sorted({r for _s, r in refused}))})",
            )
            _show_apply_report(applied_list, skipped_list)
        else:
            self.report(
                {'INFO'},
                f"Applied {len(applied_list)}, "
                f"skipped {len(skipped_list)}",
            )
        return {'FINISHED'}

    def cancel(self, context):
        _st._ACTIVE_APPLY_OP = None
        self._preview_data = None
        self.select_all = False


class XNEKO_OT_apply_preset_select_all(bpy.types.Operator):
    bl_idname = "xneko.apply_preset_select_all"
    bl_label = "Select All / None"
    bl_options = {'INTERNAL'}

    state: BoolProperty()

    def execute(self, context):
        op = _st._ACTIVE_APPLY_OP
        if op is None or not hasattr(op, "entries"):
            return {'CANCELLED'}
        for row in op.entries:
            if row.compatible:
                row.selected = self.state
        return {'FINISHED'}


class XNEKO_OT_delete_preset(bpy.types.Operator):
    bl_idname = "xneko.delete_preset"
    bl_label = "Delete Preset"
    bl_options = {'INTERNAL'}

    preset_name: StringProperty()

    def invoke(self, context, event):
        if not self.preset_name:
            return {'CANCELLED'}
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        if not self.preset_name:
            return {'CANCELLED'}
        try:
            # delete_preset enforces storage-layer sanitisation and may
            # raise ValueError for a name that sanitises to nothing;
            # surface both failure kinds as an ERROR report.
            preset_store.delete_preset(self.preset_name)
        except Exception as e:
            self.report({'ERROR'}, f"Cannot delete preset: {e}")
            return {'CANCELLED'}
        _st._invalidate_preset_cache()
        self.report({'INFO'}, f"Deleted '{self.preset_name}'")
        return {'FINISHED'}


class XNEKO_OT_refresh_presets(bpy.types.Operator):
    bl_idname = "xneko.refresh_presets"
    bl_label = "Refresh Presets"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        _st._invalidate_preset_cache()
        return {'FINISHED'}


class XNEKO_OT_rescan_tools(bpy.types.Operator):
    bl_idname = "xneko.rescan_tools"
    bl_label = "Hot Reload Tools"
    bl_description = (
        "Unload every tool, re-read the tools/ folder from disk, "
        "and rebuild the preferences class. Use this after editing "
        "a tool's .py file instead of restarting Blender"
    )
    bl_options = {'INTERNAL'}

    def execute(self, context):
        from . import _lifecycle          # Late import to avoid a cycle with _lifecycle

        # Without a window there is no event loop, so a deferred timer
        # would never run; do the whole reload synchronously.
        try:
            has_window = context.window is not None
        except Exception:
            has_window = False
        if not has_window:
            ok, msg = _lifecycle.hot_reload_tools()
            if ok:
                self.report({'INFO'}, msg)
                return {'FINISHED'}
            self.report({'ERROR'}, msg)
            return {'CANCELLED'}

        # The quick half runs synchronously so the UI is free for the
        # event loop within one click; the heavy half is deferred into
        # a one-shot timer (begin_hot_reload owns the re-entry guard).
        ok, msg = _lifecycle.begin_hot_reload()
        if ok:
            self.report({'INFO'}, msg)
            return {'FINISHED'}
        self.report({'ERROR'}, msg)
        return {'CANCELLED'}


class XNEKO_OT_open_user_reports_folder(bpy.types.Operator):
    bl_idname = "xneko.open_user_reports_folder"
    bl_label = "Open Tool Reports"
    bl_description = "Open the folder holding tool-module error reports"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        path = _reports.user_reports_dir()
        try:
            os.makedirs(path, exist_ok=True)
        except Exception as e:
            self.report({'ERROR'}, f"Cannot create folder: {e}")
            return {'CANCELLED'}
        bpy.ops.wm.path_open(filepath=path)
        return {'FINISHED'}


class XNEKO_OT_open_critical_reports_folder(bpy.types.Operator):
    bl_idname = "xneko.open_critical_reports_folder"
    bl_label = "Open Critical Reports"
    bl_description = "Open the folder holding critical error reports"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        path = _reports.critical_reports_dir()
        try:
            os.makedirs(path, exist_ok=True)
        except Exception as e:
            self.report({'ERROR'}, f"Cannot create folder: {e}")
            return {'CANCELLED'}
        bpy.ops.wm.path_open(filepath=path)
        return {'FINISHED'}


class XNEKO_OT_clear_user_reports(bpy.types.Operator):
    bl_idname = "xneko.clear_user_reports"
    bl_label = "Clear Tool Reports"
    bl_description = "Delete all tool-module error reports"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        removed = _reports.clear_user_reports()
        self.report({'INFO'}, f"Removed {removed} report(s)")
        return {'FINISHED'}


class XNEKO_OT_clear_critical_reports(bpy.types.Operator):
    bl_idname = "xneko.clear_critical_reports"
    bl_label = "Clear Critical Reports"
    bl_description = "Delete all critical error reports"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        removed = _reports.clear_critical_reports()
        self.report({'INFO'}, f"Removed {removed} critical report(s)")
        return {'FINISHED'}


# Explicit registry of the Operators this module owns.
#
# A __module__ scan was used before; it works only while every class
# here is defined in this file. Classes produced at run time with
# type() inherit __module__ from the calling frame, so moving a
# definition into a factory would silently drop it from this list and
# leave an operator unregistered with no error anywhere.
_PREFERENCE_OPERATOR_CLASSES = (
    XNEKO_OT_set_active_category,
    XNEKO_OT_shift_tab_page,
    XNEKO_OT_export_prefs,
    XNEKO_OT_import_prefs,
    XNEKO_OT_confirm_overwrite,
    XNEKO_OT_apply_preset,
    XNEKO_OT_apply_preset_select_all,
    XNEKO_OT_apply_report,
    XNEKO_OT_apply_report_copy,
    XNEKO_OT_delete_preset,
    XNEKO_OT_refresh_presets,
    XNEKO_OT_rescan_tools,
    XNEKO_OT_open_user_reports_folder,
    XNEKO_OT_open_critical_reports_folder,
    XNEKO_OT_clear_user_reports,
    XNEKO_OT_clear_critical_reports,
)


def iter_preference_operators():
    """Yield every Operator class this module owns."""
    for cls in _PREFERENCE_OPERATOR_CLASSES:
        if isinstance(cls, type) and issubclass(cls, bpy.types.Operator):
            yield cls
