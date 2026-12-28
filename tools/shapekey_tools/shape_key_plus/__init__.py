from bpy.props import BoolProperty, IntProperty, StringProperty

from . import core
from . import panel_legacy

tool_id = "shape_key_plus"
tool_name = "Shape Key Plus"
tool_default_enabled = False
blender_version_min = (4, 2, 0)
contract_version = 1

preference_props = {
    "wheel_acceleration": BoolProperty(
        name="Wheel Acceleration",
        description=(
            "Roll the wheel fast to move further per notch; roll it "
            "slowly to fall back to Base Step. Off by default so a "
            "fast scroll never moves more rows than expected"
        ),
        default=False,
    ),
    "scroll_step": IntProperty(
        name="Base Step",
        description="Rows moved per wheel notch at normal speed",
        default=1,
        min=1, max=50,
        soft_min=1, soft_max=5,
    ),
    "max_scroll_step": IntProperty(
        name="Max Step",
        description=(
            "Maximum rows moved per wheel notch when rolling fast "
            "(requires Wheel Acceleration)"
        ),
        default=10,
        min=1, max=1000,
        soft_min=1, soft_max=20,
    ),
    "accel_step": IntProperty(
        name="Acceleration Step",
        description=(
            "How many rows the step size grows by per rapid wheel "
            "notch. Smaller values take longer to reach Max Step"
        ),
        default=1,
        min=1, max=200,
        soft_min=1, soft_max=5,
    ),
    "wheel_fast_ms": IntProperty(
        name="Fast Threshold (ms)",
        description=(
            "Intervals shorter than this are treated as fast scrolling "
            "and start ramping up the step size"
        ),
        default=150,
        min=10, max=2000,
        soft_min=50, soft_max=300,
    ),
    "wheel_slow_ms": IntProperty(
        name="Slow Threshold (ms)",
        description=(
            "Intervals longer than this reset the step size back to "
            "Base Step"
        ),
        default=400,
        min=20, max=5000,
        soft_min=150, soft_max=1000,
    ),
}

scene_props = {
    "xneko_shape_key_suffix_r": StringProperty(
        name="Rename to R",
        description=(
            "Suffix appended when renaming shape keys to the "
            "right side"
        ),
        default="_R",
    ),
    "xneko_shape_key_suffix_l": StringProperty(
        name="Rename to L",
        description=(
            "Suffix appended when renaming shape keys to the "
            "left side"
        ),
        default="_L",
    ),
}

draw_preferences = core.draw_preferences
classes = (panel_legacy.SKP_UL_keys,) + core.classes


def on_load(ctx):
    core.on_load(ctx)


def on_unload(ctx):
    core.on_unload(ctx)
