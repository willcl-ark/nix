"""Unified stage backend dispatch for OpenAI Responses, Claude Messages, and Antigravity CLI."""

from dataclasses import dataclass

from . import agy, model, progress

BACKENDS = ("http", "agy")
TRANSPORTS = ("openai_responses", "claude_messages", "agy")
PROVIDERS = ("openai", "claude", "gemini")


class BackendUnavailable(RuntimeError):
    """Raised when a stage's configured backend cannot execute in the current runtime."""


@dataclass(frozen=True)
class DispatchTarget:
    model: str
    backend: str = "http"
    reasoning_effort: str = "high"
    max_output_tokens: int = 16000
    timeout: int = 1800
    final_timeout: int = 1800
    provider: str = ""

    def __post_init__(self):
        if self.backend not in BACKENDS:
            raise ValueError(f"Unknown stage backend: {self.backend}")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Target model must be a nonempty string")
        if not self.provider:
            object.__setattr__(
                self, "provider", provider_for_target(self.model, self.backend)
            )
        elif self.provider not in PROVIDERS:
            raise ValueError(f"Unknown provider: {self.provider}")

    @property
    def transport(self):
        return transport_for_target(self.model, self.backend)


def transport_for_target(model_name, backend="http"):
    """Return the wire transport for a (model, backend) pair."""
    if backend == "agy":
        return "agy"
    if backend != "http":
        raise ValueError(f"Unknown stage backend: {backend}")
    return model.provider_for_model(model_name)


def provider_for_target(model_name, backend="http"):
    """Return the logical provider family ('openai', 'claude', 'gemini')."""
    if backend == "agy":
        if isinstance(model_name, str) and model_name.startswith("claude-"):
            return "claude"
        return "gemini"
    if isinstance(model_name, str) and model_name.startswith("claude-"):
        return "claude"
    return "openai"


def require_backend(backend, agy_executable):
    """Validate that the requested backend is available in the runtime."""
    if backend == "agy" and not agy_executable:
        raise BackendUnavailable("Antigravity CLI is not configured.")
    if backend not in BACKENDS:
        raise ValueError(f"Unknown stage backend: {backend}")


def dispatch_review(
    *,
    stage_name,
    input_text,
    snapshot,
    target,
    prompt,
    tools,
    max_tool_calls,
    response_schema,
    api_key,
    api_base="https://api.openai.com/v1",
    agy_executable=None,
    record=None,
    max_context_calls=8,
    max_history_calls=8,
    max_web_search_calls_per_response=2,
    first_tool_required=False,
    usage=None,
    discussion_lookup=None,
    excluded_discussion_url=None,
    allow_web_search=False,
    is_current=None,
    is_cancelled=None,
    experiment_session=None,
    check_answer=None,
    backport_evidence=None,
    research_evidence=None,
    base_only=False,
    log_context=None,
):
    """Execute a tool-using review stage via the target's backend."""
    require_backend(target.backend, agy_executable)
    with progress.stage(log_context or {}, stage_name, target.model):
        if target.backend == "agy":
            return agy.agy_review(
                agy_executable,
                input_text,
                snapshot,
                record,
                prompt=prompt,
                model=target.model,
                stage_name=stage_name,
                usage=usage,
                response_schema=response_schema,
                reasoning_effort=target.reasoning_effort,
                max_output_tokens=target.max_output_tokens,
                base_only=base_only,
                is_current=is_current,
                is_cancelled=is_cancelled,
                timeout=target.timeout,
            )

        selected_api_base = api_base or "https://api.openai.com/v1"
        return model.openai_review(
            api_key,
            input_text,
            snapshot,
            record,
            prompt=prompt,
            model=target.model,
            tools=tools,
            max_tool_calls=max_tool_calls,
            max_context_calls=max_context_calls,
            max_history_calls=max_history_calls,
            max_web_search_calls_per_response=max_web_search_calls_per_response,
            max_output_tokens=target.max_output_tokens,
            reasoning_effort=target.reasoning_effort,
            first_tool_required=first_tool_required,
            stage_name=stage_name,
            usage=usage,
            response_schema=response_schema,
            discussion_lookup=discussion_lookup,
            excluded_discussion_url=excluded_discussion_url,
            allow_web_search=allow_web_search,
            is_current=is_current,
            is_cancelled=is_cancelled,
            **(
                {"api_base": selected_api_base}
                if selected_api_base != "https://api.openai.com/v1"
                else {}
            ),
            timeout=target.timeout,
            final_timeout=target.final_timeout,
            **(
                {"experiment_session": experiment_session}
                if experiment_session is not None
                else {}
            ),
            **({"check_answer": check_answer} if check_answer is not None else {}),
            backport_evidence=backport_evidence,
            research_evidence=research_evidence,
        )


def dispatch_audit(
    *,
    stage_name,
    prompt,
    input_text,
    target,
    response_schema,
    api_key,
    api_base="https://api.openai.com/v1",
    agy_executable=None,
    usage=None,
    is_current=None,
    is_cancelled=None,
    debug=None,
    log_context=None,
):
    """Execute a no-tool structured audit stage via the target's backend."""
    require_backend(target.backend, agy_executable)
    with progress.stage(log_context or {}, stage_name, target.model):
        if target.backend == "agy":
            return agy.agy_audit(
                agy_executable,
                stage_name,
                prompt,
                input_text,
                model_name=target.model,
                max_output_tokens=target.max_output_tokens,
                response_schema=response_schema,
                reasoning_effort=target.reasoning_effort,
                usage=usage,
                is_current=is_current,
                is_cancelled=is_cancelled,
                debug=debug,
                timeout=target.timeout,
            )

        selected_api_base = api_base or "https://api.openai.com/v1"
        return model.run_audit(
            api_key,
            stage_name,
            prompt,
            input_text,
            usage=usage,
            response_schema=response_schema,
            reasoning_effort=target.reasoning_effort,
            is_current=is_current,
            is_cancelled=is_cancelled,
            debug=debug,
            model_name=target.model,
            max_output_tokens=target.max_output_tokens,
            api_base=selected_api_base,
            timeout=target.timeout,
        )
