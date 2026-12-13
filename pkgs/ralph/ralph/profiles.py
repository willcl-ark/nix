"""Complete model and request limits for each review stage."""

import tomllib
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from .stages import ROLE_DIRECTORIES, STAGE_NAMES, STAGE_SPECS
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
    refusal_model: str | None = None
    refusal_max_output_tokens: int | None = None
    backend: str = "http"

    def __post_init__(self):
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
        if self.refusal_model is None and self.refusal_max_output_tokens is None:
            return
        if not isinstance(self.refusal_model, str) or not self.refusal_model.strip():
            raise ValueError("Refusal model must be a nonempty string")
        if (
            type(self.refusal_max_output_tokens) is not int
            or self.refusal_max_output_tokens <= 0
        ):
            raise ValueError("Refusal output tokens must be a positive integer")


@dataclass(frozen=True)
class ReviewProfile:
    name: str
    stages: dict[str, StageSettings]

    def __post_init__(self):
        if self.name not in PROFILE_NAMES:
            raise ValueError("Unknown review profile")
        if set(self.stages) != set(STAGE_NAMES):
            raise ValueError("Profile must name every review stage")
        settings = self.stages["feedback"]
        if settings.tool_set != "none" or any(settings.max_tool_calls.values()):
            raise ValueError("feedback does not support tools")

    def to_dict(self):
        return asdict(self)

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
        runners = values.pop("runners", {})
        if not isinstance(runners, dict):
            raise ValueError(f"{path}: runners must be a table")
        configs[role] = values
        for runner_name, runner_values in runners.items():
            if not isinstance(runner_values, dict):
                raise ValueError(f"{path}: runners.{runner_name} must be a table")
            if runner_name in configs:
                raise ValueError(f"{path}: duplicate stage {runner_name}")
            spec = STAGE_SPECS.get(runner_name)
            if spec is None or spec.role != role:
                raise ValueError(
                    f"{path}: unknown runner {runner_name} for role {role}"
                )
            merged = dict(runner_values)
            merged.setdefault("prompt", values.get("prompt", "prompt.md"))
            configs[runner_name] = merged
    if set(configs) != set(STAGE_NAMES):
        missing = sorted(set(STAGE_NAMES) - set(configs))
        unknown = sorted(set(configs) - set(STAGE_NAMES))
        raise ValueError(
            f"{agents_dir}: missing stages {missing}; unknown stages {unknown}"
        )
    return {name: configs[name] for name in STAGE_NAMES}


def get_profile(name="default", agents_dir=DEFAULT_AGENTS_DIR, *, agent_configs=None):
    agents_dir = Path(agents_dir)
    if name not in PROFILE_NAMES:
        raise ValueError("Unknown review profile")
    if agent_configs is None:
        agent_configs = load_agent_configs(agents_dir)
    stages = {}
    for stage, values in agent_configs.items():
        values = dict(values)
        prompt = values.pop("prompt", "prompt.md")
        overrides = values.pop("profiles", {})
        path = agents_dir / STAGE_SPECS[stage].role / "config.toml"
        if not isinstance(prompt, str) or not prompt:
            raise ValueError(f"{path}: prompt must name a Markdown file")
        if not isinstance(overrides, dict) or set(overrides) - {"high"}:
            raise ValueError(f"{path}: only profiles.high overrides are supported")
        selected = overrides.get(name, {})
        if not isinstance(selected, dict):
            raise ValueError(f"{path}: profile overrides must be a table")
        try:
            stages[stage] = StageSettings(**(values | selected))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path} ({name}): {exc}") from exc
    return ReviewProfile(name, stages)
