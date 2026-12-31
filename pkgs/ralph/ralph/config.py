"""Validated review prompts."""

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .profiles import (
    DEFAULT_AGENTS_DIR,
    ReviewProfile,
    get_profile,
    load_agent_configs,
)
from .stages import (
    AUDIT_NAMES as AUDIT_NAMES,
    DISCOVERY_STAGES as DISCOVERY_STAGES,
    GUI_CONTEXTUAL_STAGES,
    LIMITATION_STAGES,
    STAGE_NAMES,
    STAGE_SPECS,
)

ADVERSARIAL_PROFILES = ("consensus", "wallet", "p2p")
STRATEGY_PROJECTS = {
    "core": "Bitcoin Core",
    "gui": "GUI-QML",
}
SHARED_PROMPTS = {
    "common": "shared/discovery.md",
    "backport": "shared/backport.md",
    "draft": "shared/draft.md",
    "concept_verifier": "verifier/concept.md",
    **{name: f"adversarial/domains/{name}.md" for name in ADVERSARIAL_PROFILES},
}
PROMPT_NAMES = (
    *[name for name in STAGE_NAMES if name != "independent"],
    *SHARED_PROMPTS,
)


@dataclass(frozen=True)
class ReviewStrategy:
    name: str
    audits: tuple[str, ...]
    adversarial_profiles: tuple[str, ...]

    def __post_init__(self):
        if self.name not in {"core", "gui"}:
            raise ValueError("Unknown review strategy")
        if (
            not self.audits
            or len(set(self.audits)) != len(self.audits)
            or set(self.audits) - set(AUDIT_NAMES)
            or len(set(self.adversarial_profiles)) != len(self.adversarial_profiles)
            or set(self.adversarial_profiles) - set(ADVERSARIAL_PROFILES)
        ):
            raise ValueError("Invalid review strategy stages")
        if self.name == "gui" and (
            {"script", "crypto"} & set(self.audits)
            or set(self.adversarial_profiles) - {"wallet"}
        ):
            raise ValueError("GUI strategy cannot select Core protocol audits")

    def to_dict(self):
        return {
            key: list(value) if isinstance(value, tuple) else value
            for key, value in asdict(self).items()
        }

    @classmethod
    def load(cls, value="core"):
        if isinstance(value, dict):
            if set(value) != {"name", "audits", "adversarial_profiles"}:
                raise ValueError("Invalid review strategy fields")
            return cls(
                value["name"],
                tuple(value["audits"]),
                tuple(value["adversarial_profiles"]),
            )
        if value == "gui":
            return cls(
                "gui",
                tuple(name for name in AUDIT_NAMES if name not in {"script", "crypto"}),
                ("wallet",),
            )
        return cls(value, AUDIT_NAMES, ADVERSARIAL_PROFILES)


def load_prompt_file(path):
    return path.read_text(encoding="utf-8").removesuffix("\n")


@dataclass(frozen=True)
class PromptConfig:
    instructions: str
    audit_prompts: dict[str, str]
    profile: ReviewProfile
    high_profile: ReviewProfile | None = None
    strategy: ReviewStrategy = field(default_factory=ReviewStrategy.load)

    @property
    def models(self):
        return {name: settings.model for name, settings in self.profile.stages.items()}

    @classmethod
    def load(
        cls,
        agents_dir=DEFAULT_AGENTS_DIR,
        profile="default",
        strategy="core",
        *,
        agy_available=True,
        quota_snapshot=None,
        routing_seed=None,
        provider_pin=None,
    ):
        from . import model_router

        strategy = ReviewStrategy.load(strategy)
        agents_dir = Path(agents_dir).resolve()
        configs = load_agent_configs(agents_dir)
        tiers_config = model_router.load_tiers_if_present(agents_dir)
        selected = get_profile(
            profile,
            agents_dir,
            agent_configs=configs,
            tiers_config=tiers_config,
            agy_available=agy_available,
            quota_snapshot=quota_snapshot,
            routing_seed=routing_seed,
            provider_pin=provider_pin,
        )
        high = get_profile(
            "high",
            agents_dir,
            agent_configs=configs,
            tiers_config=tiers_config,
            agy_available=agy_available,
            quota_snapshot=quota_snapshot,
            routing_seed=routing_seed,
            provider_pin=provider_pin,
        )
        prompts = {}
        for name, values in configs.items():
            role = STAGE_SPECS[name].role
            path = (agents_dir / role / values.get("prompt", "prompt.md")).resolve()
            if not path.is_relative_to(agents_dir):
                raise ValueError(
                    f"{name}: prompt must stay inside the agents directory"
                )
            prompts[name] = load_prompt_file(path)
        prompts.update(
            {
                name: load_prompt_file(agents_dir / path)
                for name, path in SHARED_PROMPTS.items()
            }
        )
        if any(not prompt.strip() for prompt in prompts.values()):
            raise ValueError("agent prompt files must not be empty")
        project_name = STRATEGY_PROJECTS[strategy.name]
        prompts = {
            name: prompt.replace("${project_name}", project_name)
            for name, prompt in prompts.items()
        }
        if strategy.name == "gui":
            prompts["router"] = load_prompt_file(agents_dir / "gui/router.md").replace(
                "${project_name}", project_name
            )
            context = load_prompt_file(agents_dir / "shared/gui.md")
            if not context.strip() or not prompts["router"].strip():
                raise ValueError("GUI strategy instructions must not be empty")
            # Discovery roles already receive common instructions. Add the
            # domain context once to each independently dispatched prompt.
            contextual = GUI_CONTEXTUAL_STAGES | {"common"}
            prompts = {
                name: (context + "\n\n" if name in contextual else "") + prompt
                for name, prompt in prompts.items()
            }
        limitations = load_prompt_file(agents_dir / "shared/limitations.md")
        if not limitations.strip():
            raise ValueError("shared limitation instructions must not be empty")
        for name in LIMITATION_STAGES:
            prompts[name] = f"{prompts[name]}\n\n{limitations}"
        tool_use = load_prompt_file(agents_dir / "shared/tool-use.md")
        if not tool_use.strip():
            raise ValueError("shared tool instructions must not be empty")
        for name in (
            "common",
            "concept_verifier",
            *(
                name
                for name in STAGE_NAMES
                if name not in DISCOVERY_STAGES
                and selected.stages[name].tool_set != "none"
                and any(
                    selected.stages[pass_name].backend != "agy"
                    for pass_name in selected.stage_passes(name)
                )
            ),
        ):
            prompts[name] = f"{prompts[name]}\n\n{tool_use}"
        finding_format = load_prompt_file(agents_dir / "shared/finding-format.md")
        if not finding_format.strip():
            raise ValueError("shared finding format must not be empty")
        prompts["judge"] += f"\n\n{finding_format}"
        return cls(prompts.pop("independent"), prompts, selected, high, strategy)
