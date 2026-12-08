"""Common review-engine case, runtime, output, and local loader."""

import hashlib
import importlib
import json
from dataclasses import dataclass
from pathlib import Path

from . import progress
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
            from .model import StaleReview

            raise StaleReview()

    def check_cancelled(self):
        """Check local cancellation without consulting the source repository."""
        if self.is_cancelled is not None and self.is_cancelled():
            from .model import StaleReview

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
        if backend == "agy":
            from .agy import agy_review

            with progress.stage(self.log_context, stage_name, model_name):
                return agy_review(
                    self.agy_executable,
                    input_text,
                    self.case.snapshot,
                    record,
                    prompt=prompt,
                    model=model_name,
                    stage_name=stage_name,
                    usage=selected_usage,
                    response_schema=response_schema,
                    reasoning_effort=reasoning_effort,
                    max_output_tokens=max_output_tokens,
                    base_only=base_only,
                    is_current=self.is_current,
                    is_cancelled=self.is_cancelled,
                    timeout=timeout,
                )

        from .model import openai_review

        selected_api_base = api_base or self.openai_api_base
        with progress.stage(self.log_context, stage_name, model_name):
            return openai_review(
                self.api_key,
                input_text,
                self.case.snapshot,
                record,
                prompt=prompt,
                model=model_name,
                tools=tools,
                max_tool_calls=max_tool_calls,
                max_context_calls=max_context_calls,
                max_history_calls=max_history_calls,
                max_web_search_calls_per_response=max_web_search_calls_per_response,
                max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort,
                first_tool_required=first_tool_required,
                stage_name=stage_name,
                usage=selected_usage,
                response_schema=response_schema,
                discussion_lookup=self.discussion_lookup,
                excluded_discussion_url=(
                    (self.case.source or {}).get("url")
                    if stage_name == "historical_context"
                    else None
                ),
                allow_web_search=self.allow_web_search,
                is_current=self.is_current,
                is_cancelled=self.is_cancelled,
                **(
                    {"api_base": selected_api_base}
                    if selected_api_base != "https://api.openai.com/v1"
                    else {}
                ),
                timeout=timeout,
                final_timeout=final_timeout,
                **(
                    {"experiment_session": experiment_session}
                    if experiment_session is not None
                    else {}
                ),
                **({"check_answer": check_answer} if check_answer is not None else {}),
                backport_evidence=self.case.backport_evidence,
                research_evidence=(
                    self.case.research_evidence
                    if self.case.research_evidence is not None
                    else research_evidence
                ),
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
    ):
        from .model import run_audit

        debug_record = debug_record if debug_record is not None else {}
        self._records.append(debug_record)
        with progress.stage(self.log_context, stage_name, model_name):
            return run_audit(
                self.api_key,
                stage_name,
                prompt,
                input_text,
                usage=self.usage,
                response_schema=response_schema,
                reasoning_effort=reasoning_effort,
                is_current=self.is_current,
                is_cancelled=self.is_cancelled,
                debug=debug_record,
                model_name=model_name,
                max_output_tokens=max_output_tokens,
                api_base=self.openai_api_base,
                timeout=timeout,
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
    paths = [
        *package_dir.glob("*.py"),
        *(package_dir.parent / "final_comment").glob("*.py"),
    ]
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
    module_name = "ralph.current_engine" if name == "current" else name
    module = importlib.import_module(module_name)
    normalized = config if configured else module.configure(config or {})
    if not isinstance(normalized, dict):
        raise TypeError("engine configuration must be a JSON object")
    _canonical_json(normalized)
    return LoadedEngine(name, module, normalized)
