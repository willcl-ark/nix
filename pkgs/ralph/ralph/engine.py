"""Common review-engine case, runtime, output, and local loader."""

import hashlib
import importlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import config, pipeline, profiles, progress
from .errors import StaleReview
from .final_comment import load_format, validate_format
from .repository import RepositorySnapshot

_DEFAULT_USAGE = object()


@dataclass(frozen=True)
class ReviewCase:
    review: str
    snapshot: RepositorySnapshot
    source: dict | None = None
    research_evidence: object | None = None
    backport_evidence: dict | None = None
    review_feedback: dict | None = None


@dataclass
class Output:
    content: str
    data: dict
    exports: dict
    schema_version: int = 1
    status: str = "completed"


class Runtime:
    """Per-run access to model requests, usage, cancellation, and diagnostics."""

    def __init__(
        self,
        *,
        case,
        api_key,
        usage=None,
        is_current=None,
        is_cancelled=None,
        discussion_lookup=None,
        allow_web_search=False,
        attempt=None,
        log_context=None,
    ):
        from . import feedback, research

        feedback.validate_packet(case.review_feedback, case.source, case.snapshot)
        research.validate(case.research_evidence)
        self.case = case
        self.api_key = api_key
        self.openai_api_base = "https://api.openai.com/v1"
        self.agy_executable = None
        self.usage = usage
        self.is_current = is_current
        self.is_cancelled = is_cancelled
        self.discussion_lookup = discussion_lookup
        self.allow_web_search = allow_web_search
        self.attempt = attempt if attempt is not None else {}
        self.debug = self.attempt
        self._records = []
        self.log_context = dict(log_context or {})

    def check_current(self):
        if self.is_current is not None and not self.is_current():
            raise StaleReview()

    def check_cancelled(self):
        """Check local cancellation without consulting the source repository."""
        if self.is_cancelled is not None and self.is_cancelled():
            raise StaleReview()

    def review(
        self,
        stage_name,
        input_text,
        *,
        prompt,
        model_name,
        tools,
        max_tool_calls,
        max_context_calls=8,
        max_history_calls=8,
        max_web_search_calls_per_response=2,
        max_output_tokens,
        reasoning_effort,
        response_schema,
        record=None,
        first_tool_required=False,
        research_evidence=None,
        usage=_DEFAULT_USAGE,
        api_base=None,
        timeout=1800,
        final_timeout=1800,
        experiment_session=None,
        check_answer=None,
        backend="http",
        base_only=False,
    ):
        record = record if record is not None else {}
        self._records.append(record)
        selected_usage = self.usage if usage is _DEFAULT_USAGE else usage
        from . import dispatch

        target = dispatch.DispatchTarget(
            model=model_name,
            backend=backend,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
            timeout=timeout,
            final_timeout=final_timeout,
        )
        return dispatch.dispatch_review(
            stage_name=stage_name,
            input_text=input_text,
            snapshot=self.case.snapshot,
            target=target,
            prompt=prompt,
            tools=tools,
            max_tool_calls=max_tool_calls,
            max_context_calls=max_context_calls,
            max_history_calls=max_history_calls,
            max_web_search_calls_per_response=max_web_search_calls_per_response,
            first_tool_required=first_tool_required,
            response_schema=response_schema,
            api_key=self.api_key,
            api_base=api_base or self.openai_api_base,
            agy_executable=self.agy_executable,
            record=record,
            usage=selected_usage,
            discussion_lookup=self.discussion_lookup,
            excluded_discussion_url=(
                (self.case.source or {}).get("url")
                if stage_name == "historical_context"
                else None
            ),
            allow_web_search=self.allow_web_search,
            is_current=self.is_current,
            is_cancelled=self.is_cancelled,
            experiment_session=experiment_session,
            check_answer=check_answer,
            backport_evidence=self.case.backport_evidence,
            research_evidence=(
                self.case.research_evidence
                if self.case.research_evidence is not None
                else research_evidence
            ),
            base_only=base_only,
            log_context=self.log_context,
        )

    def audit(
        self,
        stage_name,
        prompt,
        input_text,
        *,
        model_name,
        max_output_tokens,
        response_schema,
        reasoning_effort="low",
        debug_record=None,
        timeout=1800,
        backend="http",
    ):
        from . import dispatch

        debug_record = debug_record if debug_record is not None else {}
        self._records.append(debug_record)
        target = dispatch.DispatchTarget(
            model=model_name,
            backend=backend,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
            timeout=timeout,
            final_timeout=timeout,
        )
        return dispatch.dispatch_audit(
            stage_name=stage_name,
            prompt=prompt,
            input_text=input_text,
            target=target,
            response_schema=response_schema,
            api_key=self.api_key,
            api_base=self.openai_api_base,
            agy_executable=self.agy_executable,
            usage=self.usage,
            is_current=self.is_current,
            is_cancelled=self.is_cancelled,
            debug=debug_record,
            log_context=self.log_context,
        )

    def metrics(self):
        from .trace import request_metrics

        return request_metrics(self._records)


def _canonical_json(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _code_hash(module):
    package_dir = Path(__file__).parent
    digest = hashlib.sha256()
    paths = list(package_dir.rglob("*.py"))
    for path in sorted(paths):
        digest.update(str(path.relative_to(package_dir.parent)).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    path = Path(module.__file__)
    digest.update(path.name.encode())
    digest.update(b"\0")
    digest.update(path.read_bytes())
    return digest.hexdigest()


def configure(value):
    value = dict(value)
    removed = value.keys() & {"prompt_file", "audit_prompt_dir", "models_json"}
    if removed:
        raise ValueError(
            f"Removed engine settings: {', '.join(sorted(removed))}; "
            "use agents_dir and stages"
        )
    agents_dir = value.get("agents_dir", config.DEFAULT_AGENTS_DIR)
    selected_profile = value.get("profile", "default")
    strategy = config.ReviewStrategy.load(value.get("strategy", "core"))
    prompts = value.get("prompts")
    model_routing = value.get("model_routing")
    if prompts is None or "agents_dir" in value:
        from . import model_router

        agy_available = value.get("agy_available", True)
        if type(agy_available) is not bool:
            raise ValueError("agy_available must be a boolean")
        routing_seed = value.get("routing_seed")
        if routing_seed is not None and not isinstance(routing_seed, (str, int)):
            raise ValueError("routing_seed must be a string or integer")
        provider_pin = value.get("provider_pin")
        if provider_pin is not None and provider_pin not in ("openai", "claude", "gemini"):
            raise ValueError("provider_pin must be openai, claude, or gemini")
        tiers_config = model_router.load_tiers_if_present(agents_dir)
        quota_source = value.get("quota_snapshot", value.get("quota_snapshot_path"))
        quota_snapshot = (
            model_router.load_quota_snapshot(
                quota_source,
                max_age_seconds=tiers_config.policy.snapshot_max_age_seconds,
            )
            if tiers_config is not None and quota_source is not None
            else None
        )
        profile_name = (
            selected_profile
            if isinstance(selected_profile, str)
            else selected_profile["name"]
        )
        loaded = config.PromptConfig.load(
            agents_dir,
            strategy=strategy.to_dict(),
            profile=profile_name,
            agy_available=agy_available,
            quota_snapshot=quota_snapshot,
            routing_seed=routing_seed,
            provider_pin=provider_pin,
        )
        profile = loaded.profile
        high_profile = loaded.high_profile
        if tiers_config is not None and (
            routing_seed is not None
            or quota_snapshot is not None
            or provider_pin is not None
        ):
            _, routing_report = profiles.get_profile(
                profile_name,
                agents_dir,
                tiers_config=tiers_config,
                agy_available=agy_available,
                quota_snapshot=quota_snapshot,
                routing_seed=routing_seed,
                provider_pin=provider_pin,
                return_report=True,
            )
            model_routing = routing_report
        if isinstance(selected_profile, dict) and "agents_dir" not in value:
            profile = profiles.ReviewProfile.from_dict(selected_profile)
        prompts = {
            "instructions": loaded.instructions,
            "audit_prompts": loaded.audit_prompts,
        }
    else:
        if "high_profile" not in value:
            raise ValueError(
                "Saved engine configuration has no high profile; "
                "requeue the review or recapture the evaluation"
            )
        high_profile = profiles.ReviewProfile.from_dict(value["high_profile"])
        if selected_profile == "high":
            profile = high_profile
        elif isinstance(selected_profile, str):
            profile = profiles.get_profile(selected_profile, agents_dir)
        else:
            profile = profiles.ReviewProfile.from_dict(selected_profile)
        prompts = dict(prompts)
        if set(prompts) != {"instructions", "audit_prompts"}:
            raise ValueError("prompts must contain only instructions and audit_prompts")
        if not isinstance(prompts.get("instructions"), str) or not isinstance(
            prompts.get("audit_prompts"), dict
        ):
            raise ValueError("prompts must contain instructions and audit_prompts")
        if set(prompts["audit_prompts"]) != set(config.PROMPT_NAMES):
            raise ValueError(
                "Saved prompts do not match the current review stages; "
                "requeue the review or recapture the evaluation"
            )
    profile = profile.with_stages(value.get("stages", {}))
    high_profile = high_profile.with_stages(value.get("stages", {}))
    if high_profile.name != "high":
        raise ValueError("high_profile must contain the high review settings")
    if profile.name == "high":
        high_profile = profile
    if any(
        not isinstance(prompt, str) or not prompt.strip()
        for prompt in (prompts["instructions"], *prompts["audit_prompts"].values())
    ):
        raise ValueError("agent prompt files must not be empty")
    normalized = {
        "prompts": prompts,
        "profile": profile.to_dict(),
        "high_profile": high_profile.to_dict(),
        "comment_format": validate_format(value["comment_format"])
        if "comment_format" in value
        else load_format(),
        "routing_mode": value.get("routing_mode", "enabled"),
        "blind_alternatives": value.get("blind_alternatives", True),
        "archaeology": value.get("archaeology", False),
        "openai_api_base": value.get("openai_api_base", "https://api.openai.com/v1"),
    }
    # Historical frozen Core configurations keep their original identity. New
    # runs and explicitly selected strategies persist the resolved recipe.
    if "strategy" in value or "prompts" not in value:
        normalized["strategy"] = strategy.to_dict()
    if value.get("agy_executable") is not None:
        agy_executable = value["agy_executable"]
        if not isinstance(agy_executable, str) or not agy_executable.strip():
            raise ValueError("agy_executable must be a nonempty path")
        normalized["agy_executable"] = agy_executable
    if model_routing is not None:
        normalized["model_routing"] = model_routing
    if normalized["routing_mode"] not in {"enabled", "shadow", "full"}:
        raise ValueError("Unknown routing mode")
    if type(normalized["blind_alternatives"]) is not bool:
        raise ValueError("blind_alternatives must be a boolean")
    if type(normalized["archaeology"]) is not bool:
        raise ValueError("archaeology must be a boolean")
    if not isinstance(normalized["openai_api_base"], str):
        raise ValueError("openai_api_base must be an HTTP URL without credentials")
    normalized["openai_api_base"] = normalized["openai_api_base"].rstrip("/")
    endpoint = urlsplit(normalized["openai_api_base"])
    if (
        endpoint.scheme not in {"http", "https"}
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("openai_api_base must be an HTTP URL without credentials")
    return normalized


def validate_saved_configuration(configured):
    """Validate saved settings before any source collection or model request."""
    if "high_profile" not in configured:
        raise ValueError(
            "Saved engine configuration has no high profile; "
            "requeue the review or recapture the evaluation"
        )
    if "openai_api_base" not in configured:
        raise ValueError(
            "Saved engine configuration has no OpenAI endpoint; "
            "requeue the review or recapture the evaluation"
        )
    try:
        validate_format(configured["comment_format"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "Saved comment format is incompatible; "
            "requeue the review or recapture the evaluation"
        ) from exc
    try:
        prompt_config = config.PromptConfig(
            **configured["prompts"],
            strategy=config.ReviewStrategy.load(configured.get("strategy", "core")),
            profile=profiles.ReviewProfile.from_dict(configured["profile"]),
            high_profile=profiles.ReviewProfile.from_dict(configured["high_profile"]),
        )
        if set(prompt_config.audit_prompts) != set(config.PROMPT_NAMES):
            raise ValueError("Saved prompts do not match the current review stages")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "Saved review stages are incompatible; "
            "requeue the review or recapture the evaluation"
        ) from exc
    return prompt_config


def run(case, runtime, configured):
    prompt_config = validate_saved_configuration(configured)
    runtime.openai_api_base = configured["openai_api_base"]
    runtime.agy_executable = configured.get("agy_executable")
    if configured["archaeology"]:
        if (
            not isinstance(case.source, dict)
            or case.source.get("kind") != "pull_request"
            or not case.source.get("url")
            or (case.research_evidence is None and runtime.discussion_lookup is None)
        ):
            raise ValueError(
                "archaeology requires PR context and discussion evidence or a reader"
            )
    runtime.debug["schema_version"] = 2
    if "model_routing" in configured:
        runtime.debug["model_routing"] = configured["model_routing"]
    result = pipeline.review_with_independent_passes(
        case,
        runtime,
        prompt_config,
        configured["routing_mode"],
        configured["blind_alternatives"],
        configured["archaeology"],
        comment_format=configured["comment_format"],
    )
    data = {**runtime.debug, "schema_version": 2}
    exports = {
        "findings": result.findings,
        "actionable": [
            *[finding["id"] for finding in result.findings],
            *(["concept_objection"] if result.concept_concern else []),
        ],
    }
    if case.backport_evidence is not None:
        exports["backport_assessment"] = data["backport_assessment"]
    if case.review_feedback is not None:
        exports["review_memory"] = data.get("review_memory", [])
    verification_failed = (
        data.get("coverage", {}).get("verification", {}).get("status") == "failed"
    )
    return Output(
        result.content,
        data,
        exports,
        schema_version=2,
        status="failed" if verification_failed else "completed",
    )


@dataclass(init=False)
class LoadedEngine:
    name: str
    module: object
    _config_json: str
    _identity: dict

    def __init__(self, name, module, config):
        self.name = name
        self.module = module
        self._config_json = _canonical_json(config)
        self._identity = {
            "name": self.name,
            "code_sha256": _code_hash(self.module),
            "config_sha256": hashlib.sha256(self._config_json.encode()).hexdigest(),
            "config": json.loads(self._config_json),
        }

    @property
    def config(self):
        return json.loads(self._config_json)

    @property
    def identity(self):
        return {**self._identity, "config": json.loads(self._config_json)}

    def run(self, case, runtime):
        output = self.module.run(case, runtime, self.config)
        if not isinstance(output, Output):
            raise TypeError("engine run must return Output")
        if (
            not isinstance(output.content, str)
            or not isinstance(output.data, dict)
            or not isinstance(output.exports, dict)
            or type(output.schema_version) is not int
            or output.schema_version < 1
            or output.status not in {"completed", "failed"}
        ):
            raise TypeError("invalid engine output envelope")
        return output


def load(name="current", config=None, *, configured=False):
    if (
        not isinstance(name, str)
        or not name
        or any(not part.isidentifier() for part in name.split("."))
    ):
        raise ValueError("engine name must be a Python module name")
    module = (
        sys.modules[__name__] if name == "current" else importlib.import_module(name)
    )
    normalized = config if configured else module.configure(config or {})
    if not isinstance(normalized, dict):
        raise TypeError("engine configuration must be a JSON object")
    _canonical_json(normalized)
    return LoadedEngine(name, module, normalized)
