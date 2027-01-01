"""Complete model and request limits for each review stage."""

import tomllib
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from .stages import (
    ROLE_DIRECTORIES,
    STAGE_NAMES,
    STAGE_SPECS,
    parse_pass_stage,
    pass_stage_name,
    stage_role,
)
from .tools import TOOL_SETS

DEFAULT_AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"
PROFILE_NAMES = ("default", "high")
TIERS = ("routine", "standard", "sensitive")


@dataclass(frozen=True)
class StageSettings:
    model: str
    reasoning_effort: str
    max_output_tokens: int
    max_tool_calls: dict[str, int]
    tool_set: str
    max_context_calls: int = 8
    max_history_calls: int = 8
    max_web_search_calls_per_response: int = 2
    timeout: int = 1800
    final_timeout: int = 1800
    backend: str = "http"
    refusal_fallbacks: tuple[dict, ...] = ()

    def __post_init__(self):
        if isinstance(self.refusal_fallbacks, list):
            object.__setattr__(
                self, "refusal_fallbacks", tuple(self.refusal_fallbacks)
            )
        if not isinstance(self.refusal_fallbacks, tuple):
            raise ValueError("refusal_fallbacks must be a list of target dicts")
        normalized_fallbacks = []
        for entry in self.refusal_fallbacks:
            if not isinstance(entry, dict):
                raise ValueError("Each refusal_fallback must be a dict")
            fb_backend = entry.get("backend", "http")
            if fb_backend not in {"http", "agy"}:
                raise ValueError("Unknown refusal_fallback backend")
            fb_model = entry.get("model")
            if not isinstance(fb_model, str) or not fb_model.strip():
                raise ValueError("refusal_fallback model must be a nonempty string")
            fb_effort = entry.get("reasoning_effort", self.reasoning_effort)
            if fb_effort not in {"low", "medium", "high", "xhigh"}:
                raise ValueError("Unknown refusal_fallback reasoning effort")
            fb_tokens = entry.get("max_output_tokens", self.max_output_tokens)
            if type(fb_tokens) is not int or fb_tokens <= 0:
                raise ValueError(
                    "refusal_fallback max_output_tokens must be a positive integer"
                )
            normalized_fallbacks.append(
                {
                    "model": fb_model,
                    "backend": fb_backend,
                    "reasoning_effort": fb_effort,
                    "max_output_tokens": fb_tokens,
                }
            )
        object.__setattr__(self, "refusal_fallbacks", tuple(normalized_fallbacks))
        if self.backend not in {"http", "agy"}:
            raise ValueError("Unknown stage backend")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Stage model must be a nonempty string")
        if self.reasoning_effort not in {"low", "medium", "high", "xhigh"}:
            raise ValueError("Unknown reasoning effort")
        if not isinstance(self.tool_set, str) or self.tool_set not in TOOL_SETS:
            raise ValueError("Unknown tool set")
        if not isinstance(self.max_tool_calls, dict) or set(self.max_tool_calls) != set(
            TIERS
        ):
            raise ValueError("Tool limits must name every review tier")
        if any(
            type(value) is not int or value <= 0
            for value in (self.timeout, self.final_timeout)
        ):
            raise ValueError("Stage timeouts must be positive integers")
        limits = [
            self.max_output_tokens,
            *self.max_tool_calls.values(),
            self.max_context_calls,
            self.max_history_calls,
            self.max_web_search_calls_per_response,
        ]
        if (
            any(type(limit) is not int or limit < 0 for limit in limits)
            or self.max_output_tokens == 0
        ):
            raise ValueError(
                "Stage limits must be nonnegative integers with positive output tokens"
            )


@dataclass(frozen=True)
class ReviewProfile:
    name: str
    stages: dict[str, StageSettings]

    def __post_init__(self):
        if self.name not in PROFILE_NAMES:
            raise ValueError("Unknown review profile")
        missing = set(STAGE_NAMES) - set(self.stages)
        if missing:
            raise ValueError("Profile must name every review stage")
        pass_indices: dict[str, set[int]] = {}
        for name in self.stages:
            parsed = parse_pass_stage(name)
            if parsed is None:
                raise ValueError(f"Unknown review stage: {name}")
            role, index = parsed
            pass_indices.setdefault(role, set()).add(index)
        for role, indices in pass_indices.items():
            if indices != set(range(1, len(indices) + 1)):
                raise ValueError(f"Non-contiguous pass indices for stage: {role}")
        for name in self.stage_passes("feedback"):
            settings = self.stages[name]
            if settings.tool_set != "none" or any(settings.max_tool_calls.values()):
                raise ValueError("feedback does not support tools")

    def stage_passes(self, role):
        """Return ordered pass stage keys for a logical role (e.g. ('design', 'design_2'))."""
        passes = []
        index = 1
        while (key := pass_stage_name(role, index)) in self.stages:
            passes.append(key)
            index += 1
        return tuple(passes)

    def to_dict(self):
        data = asdict(self)
        for stage_data in data["stages"].values():
            if "refusal_fallbacks" in stage_data:
                stage_data["refusal_fallbacks"] = list(stage_data["refusal_fallbacks"])
        return data

    @classmethod
    def from_dict(cls, value):
        return cls(
            value["name"],
            {
                name: StageSettings(**settings)
                for name, settings in value["stages"].items()
            },
        )

    def with_stages(self, overrides):
        if not isinstance(overrides, dict):
            raise ValueError("stages must be an object of stage settings")
        stages = dict(self.stages)
        setting_names = {field.name for field in fields(StageSettings)}
        for name, settings in overrides.items():
            if name not in stages:
                raise ValueError(f"Unknown review stage: {name}")
            if not isinstance(settings, dict):
                raise ValueError(f"Settings for {name} must be an object")
            unknown = settings.keys() - setting_names
            if unknown:
                raise ValueError(
                    f"Unknown settings for {name}: {', '.join(sorted(unknown))}"
                )
            try:
                stages[name] = replace(stages[name], **settings)
            except ValueError as exc:
                raise ValueError(f"Invalid settings for {name}: {exc}") from exc
        return replace(self, stages=stages)


def read_toml(path):
    try:
        with path.open("rb") as source:
            return tomllib.load(source)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def load_agent_configs(agents_dir=DEFAULT_AGENTS_DIR):
    agents_dir = Path(agents_dir)
    role_dirs = {path.parent.name for path in agents_dir.glob("*/config.toml")}
    if role_dirs != set(ROLE_DIRECTORIES):
        missing = sorted(set(ROLE_DIRECTORIES) - role_dirs)
        unknown = sorted(role_dirs - set(ROLE_DIRECTORIES))
        raise ValueError(
            f"{agents_dir}: missing agents {missing}; unknown agents {unknown}"
        )
    configs = {}
    for role in sorted(ROLE_DIRECTORIES):
        path = agents_dir / role / "config.toml"
        values = dict(read_toml(path))
        if "runners" in values:
            raise ValueError(
                f"{path}: [runners.*] has been replaced by passes = N"
            )
        configs[role] = values
    if set(configs) != set(STAGE_NAMES):
        missing = sorted(set(STAGE_NAMES) - set(configs))
        unknown = sorted(set(configs) - set(STAGE_NAMES))
        raise ValueError(
            f"{agents_dir}: missing stages {missing}; unknown stages {unknown}"
        )
    return {name: configs[name] for name in STAGE_NAMES}


def get_profile(
    name="default",
    agents_dir=DEFAULT_AGENTS_DIR,
    *,
    agent_configs=None,
    tiers_config=None,
    agy_available=True,
    quota_snapshot=None,
    routing_seed=None,
    provider_pin=None,
    return_report=False,
):
    from . import model_router

    agents_dir = Path(agents_dir)
    if name not in PROFILE_NAMES:
        raise ValueError("Unknown review profile")
    if agent_configs is None:
        agent_configs = load_agent_configs(agents_dir)
    if tiers_config is None:
        tiers_config = model_router.load_tiers_if_present(agents_dir)
    for stage, values in agent_configs.items():
        prompt = values.get("prompt", "prompt.md")
        path = agents_dir / STAGE_SPECS[stage].role / "config.toml"
        if not isinstance(prompt, str) or not prompt:
            raise ValueError(f"{path}: prompt must name a Markdown file")
    resolved_values, report = model_router.resolve_stage_values(
        agent_configs,
        tiers_config,
        profile_name=name,
        agy_available=agy_available,
        quota_snapshot=quota_snapshot,
        routing_seed=routing_seed,
        provider_pin=provider_pin,
    )
    stages = {}
    for stage, values in resolved_values.items():
        path = agents_dir / STAGE_SPECS[stage_role(stage)].role / "config.toml"
        try:
            stages[stage] = StageSettings(**values)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path} ({name}): {exc}") from exc
    profile = ReviewProfile(name, stages)
    if return_report:
        return profile, report
    return profile
