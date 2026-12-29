# core/compat.py
# Version and capability compatibility checks.
#
# This module decides "can this tool run on this Blender" from a pure
# environment description. It does NOT import bpy at module level: the
# decision functions take an Environment object built by the caller
# (the discovery pipeline reads bpy.app.version itself), so the whole
# judgement is unit-testable without Blender, and the capability keys
# stay a closed set validated here rather than free-form strings.
#
# Nothing here reads the preferences package (acceptance: discovery
# must not depend on preferences), and the only caller-facing entry is
# check_compatibility() returning a result object.

__xneko_framework__ = True


# ============================================================
# Version floor and support matrix (CONVENTIONS 3.2)
# ============================================================
# Hard floor: below this the add-on refuses to load.
MIN_BLENDER = (4, 2, 0)

# Officially supported release lines, expressed as (major, minor).
# Compared by major.minor ONLY, so every patch of 4.2 / 4.5 / 5.2 / 5.3
# is official -- 4.2.23, 4.5.17, 5.2.5 and 5.3.1 are all "official", not
# "minor". A full-triple comparison would misclassify every real install,
# since no installed version is ever x.y.0.
OFFICIAL_MINORS = (
    (4, 2),
    (4, 5),
    (5, 2),
    (5, 3),
)

# Same set as 3-tuples, for callers that print a version string.
OFFICIAL_VERSIONS = tuple(minor + (0,) for minor in OFFICIAL_MINORS)

_OFFICIAL_MINOR_SET = frozenset(OFFICIAL_MINORS)

# Highest official line. A running version with a HIGHER minor than this
# is "future": allowed to load, flagged untested. A version below it that
# is not itself official (4.3, 4.4, 5.0, 5.1) is "minor"/secondary.
TESTED_MAX = (5, 3, 0)

# Versions known to be broken beyond the floor (none today). When set,
# a running version at or above this is refused regardless of the
# tested-max bound. Kept as a module global so a future Blender that
# breaks the add-on can be blacklisted in one line.
KNOWN_BAD_UPPER = None


# ============================================================
# Compatibility status values
# ============================================================
# Status is stored on ToolRecord.status; the names join the state
# machine values as the vocabulary downstream code relies on.
STATUS_COMPATIBLE = "compatible"
STATUS_INCOMPATIBLE = "incompatible"
STATUS_UNTESTED = "untested"

SUPPORT_OFFICIAL = "official"
SUPPORT_MINOR = "minor"
SUPPORT_FUTURE = "future"
SUPPORT_UNSUPPORTED = "unsupported"

# ============================================================
# Capability keys: a CLOSED set
# ============================================================
# Each key names one Blender API whose availability a tool can declare
# via `required_capabilities`. The set is closed on purpose: an unknown
# key is an authoring error and must be caught at discovery time, not
# silently treated as "always available". Extending the set is a
# framework change, not a tool-author change.
CAPABILITY_KEYS = frozenset({
    # bpy_extras.anim_utils.action_ensure_channelbag_for_slot (5.0+)
    "slotted_actions",
    # GPv3 is the default grease pencil on 5.0+. Below that the v3 API
    # sits under grease_pencils_v3 with different names, so a tool that
    # needs 5.x-style attribute access must require this key.
    "grease_pencil_v3",
    # Scene.compositing_node_group (5.0+); 4.5 exposes scene.node_tree.
    "compositor_node_group",
    # NODES modifier inputs as RNA properties (5.2+). Below that they are
    # reached through modifier["Socket_N"] id-properties.
    "gn_modifier_rna_inputs",
    # SequenceEditor.strips (4.5+); 4.2 exposes .sequences instead.
    "vse_strips",
})

# The probes back the version thresholds; they are the documentation of
# what each key means in API terms, exercised by the capability probe
# on the real matrix. Keys that cannot be probed by attribute existence
# (grease_pencil_v3: 4.2 and 5.2 both expose bpy.data.grease_pencils
# with different types; gn_modifier_rna_inputs: no stable attribute)
# fall back to the version threshold and are marked here.
def probe_capability(key):
    """Return True when the running Blender has the capability.

    ``key`` must be in CAPABILITY_KEYS; anything else raises ValueError
    (closed set, no string matching).
    """
    if key not in CAPABILITY_KEYS:
        raise ValueError(f"unknown capability key: {key!r}")
    import bpy  # local: module stays pure for unit tests

    if key == "slotted_actions":
        try:
            from bpy_extras import anim_utils
            return hasattr(
                anim_utils, "action_ensure_channelbag_for_slot"
            )
        except Exception:
            return False
    if key == "grease_pencil_v3":
        # No stable attribute probe: 4.2 and 5.2 both expose
        # bpy.data.grease_pencils (legacy vs v3). Version threshold.
        return _bpy_version() >= (5, 0, 0)
    if key == "compositor_node_group":
        return _rna_has(bpy.types.Scene, "compositing_node_group")
    if key == "gn_modifier_rna_inputs":
        return _bpy_version() >= (5, 2, 0)
    if key == "vse_strips":
        return _rna_has(bpy.types.SequenceEditor, "strips")
    raise ValueError(key)  # pragma: no cover - set membership checked above


# ============================================================
# Environment: the pure description a judgement runs against
# ============================================================
class Environment:
    """Everything a compatibility decision may depend on.

    ``blender_version`` is a 3-tuple of ints. ``capabilities`` maps the
    closed capability keys to booleans; it is validated on construction
    so a wrong key fails early and loudly.
    """

    __slots__ = ("blender_version", "capabilities")

    def __init__(self, blender_version, capabilities=None):
        self.blender_version = tuple(int(x) for x in blender_version[:3])
        if capabilities is None:
            # A pure Environment carries no capabilities: discovery calls
            # probe_env() to fill them from the running Blender. Keeping
            # bpy out of __init__ is what lets pure tests construct an
            # Environment in plain Python.
            self.capabilities = {}
        else:
            unknown = set(capabilities) - CAPABILITY_KEYS
            if unknown:
                raise ValueError(
                    f"unknown capability key(s): "
                    f"{', '.join(sorted(unknown))}"
                )
            self.capabilities = dict(capabilities)

    def has_capability(self, key):
        if key not in CAPABILITY_KEYS:
            raise ValueError(f"unknown capability key: {key!r}")
        return self.capabilities.get(key, False)

    def version_string(self):
        return ".".join(str(v) for v in self.blender_version)


def probe_env():
    """Build the Environment of the running Blender (bpy read here)."""
    version = _bpy_version()
    return Environment(
        version,
        {key: probe_capability(key) for key in CAPABILITY_KEYS},
    )


def _bpy_version():
    import bpy
    return tuple(bpy.app.version)[:3]


def _rna_has(owner, name):
    try:
        return name in owner.bl_rna.properties
    except Exception:
        return False


# ============================================================
# Support level
# ============================================================
def support_level(blender_version):
    """Classify a version into official / minor / future / unsupported.

    The official set is matched on (major, minor): 4.2.23 is 4.2.x and
    therefore official, exactly like 4.5.17, 5.2.5 and 5.3.1. "minor" is
    any line between the floor and the highest official line that is not
    itself official (4.3, 4.4, 5.0, 5.1). Anything above the highest
    official line (5.4 and later) is "future".
    """
    version = tuple(int(x) for x in blender_version[:3])
    minor = version[:2]
    if version < MIN_BLENDER:
        return SUPPORT_UNSUPPORTED
    if minor in _OFFICIAL_MINOR_SET:
        return SUPPORT_OFFICIAL
    if minor <= TESTED_MAX[:2]:
        return SUPPORT_MINOR
    return SUPPORT_FUTURE


# ============================================================
# The decision: six branches, one result object
# ============================================================
class CompatibilityResult:
    """Read-only outcome of a check_compatibility() call.

    ``status`` is one of the three STATUS_* values; ``reason`` is a
    human-readable sentence (empty when compatible); ``support_level``
    classifies the running version.
    """

    __slots__ = ("status", "reason", "support_level")

    def __init__(self, status, reason="", support_level=SUPPORT_OFFICIAL):
        self.status = status
        self.reason = reason
        self.support_level = support_level

    @property
    def is_compatible(self):
        return self.status == STATUS_COMPATIBLE

    @property
    def can_load(self):
        """Whether the tool may be loaded.

        Distinct from is_compatible: an untested tool (above the tested
        maximum) is not fully compatible but must still be loadable --
        the UI warns about it instead of blocking it. Only a genuinely
        incompatible result refuses loading.
        """
        return self.status != STATUS_INCOMPATIBLE


def compat_status_of(env, tool):
    """Return (status, support_level) for a tool on an environment.

    Convenience wrapper used by discovery and the import/export layers:
    they need the classified status and support level, not the full
    result object. Pure, like check_compatibility().
    """
    result = check_compatibility(env, tool)
    return result.status, result.support_level


def check_compatibility(env, tool):
    """Judge whether a tool record runs on an environment.

    Inputs: ``env`` (Environment) and ``tool`` (a ToolRecord or any
    dict-like with get(), exposing contract_version and
    required_capabilities). Output: CompatibilityResult. Pure — no bpy
    context, no preferences, no side effects.

    The seven branches, in order:
      1. below floor        -> incompatible
      2. known-bad upper    -> incompatible
      3. contract mismatch  -> incompatible
      4. tool version bounds-> incompatible
      5. missing capability -> incompatible
      6. above tested max   -> untested
      7. otherwise          -> compatible
    """
    version = env.blender_version
    level = support_level(version)

    # 1. Below the hard floor.
    if version < MIN_BLENDER:
        return CompatibilityResult(
            STATUS_INCOMPATIBLE,
            f"Blender {env.version_string()} is below the supported "
            f"floor {_fmt(MIN_BLENDER)}",
            support_level=SUPPORT_UNSUPPORTED,
        )

    # 2. Known-bad upper bound.
    if KNOWN_BAD_UPPER is not None and version >= KNOWN_BAD_UPPER:
        return CompatibilityResult(
            STATUS_INCOMPATIBLE,
            f"Blender {env.version_string()} is a known-broken version; "
            f"add-on not supported from {_fmt(KNOWN_BAD_UPPER)}",
            support_level=level,
        )

    # 3. Tool contract version mismatch.
    contract = tool.get("contract_version")
    if contract is not None and contract != CONTRACT_VERSION:
        return CompatibilityResult(
            STATUS_INCOMPATIBLE,
            f"tool contract version {contract} is not supported by this "
            f"framework (current contract {CONTRACT_VERSION})",
            support_level=level,
        )

    # 4. Tool-declared version bounds. The tool's own floor/ceiling
    #    takes precedence over the framework-wide floor: a tool that
    #    declares blender_version_min refuses to load on older Blenders
    #    even when the framework still runs there. The upper bound is
    #    inclusive -- version_max == running version is allowed.
    #    Discovery stores the normalized bounds as list; a malformed
    #    declaration is recorded as None (both kept here).
    version_min = tool.get("version_min")
    if version_min is not None:
        try:
            version_min = tuple(version_min)
            if version < version_min:
                return CompatibilityResult(
                    STATUS_INCOMPATIBLE,
                    f"tool requires Blender {_fmt(version_min)} or newer; "
                    f"current {env.version_string()} is too old",
                    support_level=level,
                )
        except TypeError:
            pass

    version_max = tool.get("version_max")
    if version_max is not None:
        try:
            version_max = tuple(version_max)
            if version > version_max:
                return CompatibilityResult(
                    STATUS_INCOMPATIBLE,
                    f"tool supports Blender up to {_fmt(version_max)}; "
                    f"current {env.version_string()} is too new",
                    support_level=level,
                )
        except TypeError:
            pass

    # 5. Missing capability.
    for cap in tool.get("required_capabilities") or ():
        if cap not in CAPABILITY_KEYS:
            return CompatibilityResult(
                STATUS_INCOMPATIBLE,
                f"tool requires unknown capability {cap!r}",
                support_level=level,
            )
        if not env.has_capability(cap):
            return CompatibilityResult(
                STATUS_INCOMPATIBLE,
                f"tool requires capability {cap!r} which this Blender "
                f"does not provide",
                support_level=level,
            )

    # 6. Above the highest official line.
    if version[:2] > TESTED_MAX[:2]:
        return CompatibilityResult(
            STATUS_UNTESTED,
            f"Blender {env.version_string()} is above the tested maximum "
            f"{_fmt(TESTED_MAX)}",
            support_level=SUPPORT_FUTURE,
        )

    # 7. All pass.
    return CompatibilityResult(
        STATUS_COMPATIBLE,
        "",
        support_level=level,
    )


# Contract version for tool modules (declared via `contract_version`).
# The default is 1 for this framework revision; a tool that declares a
# different number is refused so a mismatched tool authoring convention
# fails loudly instead of silently misbehaving. The UI and preset
# handling decide what the status means; here it is only the judgement.
CONTRACT_VERSION = 1


def _fmt(version):
    return ".".join(str(v) for v in version)
