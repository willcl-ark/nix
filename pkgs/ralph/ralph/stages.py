"""Declarative registry of Ralph review stages and roles."""

from dataclasses import dataclass


@dataclass(frozen=True)
class StageSpec:
    name: str
    phase: str
    role: str = ""
    is_audit: bool = False
    is_discovery: bool = False
    is_context: bool = False
    gui_contextual: bool = False
    needs_limitations: bool = False
    agy_compatible: bool = False

    def __post_init__(self):
        if not self.role:
            object.__setattr__(self, "role", self.name)


STAGE_REGISTRY: tuple[StageSpec, ...] = (
    StageSpec("router", phase="routing", gui_contextual=True),
    StageSpec(
        "historical_context",
        phase="context",
        is_context=True,
        gui_contextual=True,
    ),
    StageSpec(
        "independent",
        phase="discovery",
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "adversarial",
        phase="adversarial",
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "script",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "crypto",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "concurrency",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "gui",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "state",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "public_contract",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec("tests", phase="discovery", is_audit=True, is_discovery=True),
    StageSpec(
        "symbol_usage",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec("commit_flow", phase="discovery", is_audit=True, is_discovery=True),
    StageSpec(
        "design",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "build",
        phase="discovery",
        is_audit=True,
        is_discovery=True,
        agy_compatible=True,
    ),
    StageSpec(
        "archaeologist",
        phase="concept",
        is_context=True,
        gui_contextual=True,
        agy_compatible=True,
    ),
    StageSpec(
        "alternatives",
        phase="concept",
        is_context=True,
        gui_contextual=True,
        agy_compatible=True,
    ),
    StageSpec(
        "challenger",
        phase="verification",
        gui_contextual=True,
        needs_limitations=True,
    ),
    StageSpec(
        "feedback",
        phase="feedback",
        is_context=True,
        gui_contextual=True,
        agy_compatible=True,
    ),
    StageSpec(
        "verifier",
        phase="verification",
        gui_contextual=True,
        needs_limitations=True,
    ),
    StageSpec("reconciliation", phase="verification", is_context=True),
    StageSpec("write_verifier", phase="verification", gui_contextual=True),
    StageSpec(
        "judge",
        phase="judgment",
        gui_contextual=True,
        needs_limitations=True,
    ),
)

STAGE_SPECS = {spec.name: spec for spec in STAGE_REGISTRY}
STAGE_NAMES = tuple(spec.name for spec in STAGE_REGISTRY)
ROLE_DIRECTORIES = frozenset(spec.role for spec in STAGE_REGISTRY)
AUDIT_NAMES = tuple(spec.name for spec in STAGE_REGISTRY if spec.is_audit)
DISCOVERY_STAGES = frozenset(spec.name for spec in STAGE_REGISTRY if spec.is_discovery)
CONCEPT_STAGES = frozenset(
    spec.name for spec in STAGE_REGISTRY if spec.phase == "concept"
)
CONTEXT_STAGES = frozenset(spec.name for spec in STAGE_REGISTRY if spec.is_context)
GUI_CONTEXTUAL_STAGES = frozenset(
    spec.name for spec in STAGE_REGISTRY if spec.gui_contextual
)
LIMITATION_STAGES = frozenset(
    spec.name for spec in STAGE_REGISTRY if spec.needs_limitations
)

LEGACY_ROLE_ALIASES = {
    "adversarial_claude": "adversarial",
    "adversarial_agy": "adversarial",
    "adversarial_gemini": "adversarial",
    "design_agy": "design",
    "alternatives_agy": "alternatives",
    "tests_followup": "tests",
    "concept_verifier": "verifier",
    "backport_assessment": "verifier",
}


def pass_stage_name(role, index):
    """Return the stage key for 1-based pass index of a role."""
    if type(index) is not int or index < 1:
        raise ValueError(f"Invalid pass index {index!r} for role {role!r}")
    return role if index == 1 else f"{role}_{index}"


def parse_pass_stage(name):
    """Return (role, pass_index) if name is a role or numbered pass, else None."""
    if name in STAGE_SPECS:
        return name, 1
    head, sep, tail = name.rpartition("_")
    if sep and tail.isdigit() and head in STAGE_SPECS:
        index = int(tail)
        if index >= 2 and tail == str(index):
            return head, index
    return None


def stage_role(name):
    """Map a concrete stage/pass name (including numbered passes and legacy aliases) to its logical role."""
    parsed = parse_pass_stage(name)
    if parsed is not None:
        return parsed[0]
    return LEGACY_ROLE_ALIASES.get(name, name)
