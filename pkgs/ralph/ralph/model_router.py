"""Tier-based model router with weighted randomization and quota-aware load balancing."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import random
import tomllib
from pathlib import Path

from . import dispatch
from .stages import STAGE_NAMES, STAGE_SPECS, pass_stage_name, stage_role

DEFAULT_TIERS_FILE = Path(__file__).resolve().parent.parent / "agents" / "tiers.toml"
EFFORTS = ("low", "medium", "high", "xhigh")
_SNAPSHOT_PROVIDER_ALIASES = {
    "codex": "openai",
    "openai": "openai",
    "claude": "claude",
    "gemini": "gemini",
}


@dataclass(frozen=True)
class RoutingPolicy:
    soft_threshold_percent: float = 65.0
    hard_threshold_percent: float = 95.0
    snapshot_max_age_seconds: int = 1800

    def __post_init__(self):
        if not (0 <= self.soft_threshold_percent < self.hard_threshold_percent <= 100):
            raise ValueError(
                "Quota thresholds must satisfy 0 <= soft < hard <= 100"
            )
        if type(self.snapshot_max_age_seconds) is not int or self.snapshot_max_age_seconds <= 0:
            raise ValueError("snapshot_max_age_seconds must be a positive integer")


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    backend: str
    base_weight: float

    def __post_init__(self):
        if self.name not in dispatch.PROVIDERS:
            raise ValueError(f"Unknown provider: {self.name}")
        if self.backend not in dispatch.BACKENDS:
            raise ValueError(f"Unknown backend for provider {self.name}: {self.backend}")
        if not isinstance(self.base_weight, (int, float)) or isinstance(
            self.base_weight, bool
        ) or self.base_weight < 0:
            raise ValueError(f"Invalid base_weight for provider {self.name}")


@dataclass(frozen=True)
class TierEntry:
    provider: str
    backend: str
    model: str
    reasoning_effort: str
    max_output_tokens: int

    def __post_init__(self):
        if self.provider not in dispatch.PROVIDERS:
            raise ValueError(f"Unknown provider: {self.provider}")
        if self.backend not in dispatch.BACKENDS:
            raise ValueError(f"Unknown backend: {self.backend}")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Tier model must be a nonempty string")
        if self.reasoning_effort not in EFFORTS:
            raise ValueError(f"Unknown reasoning effort: {self.reasoning_effort}")
        if type(self.max_output_tokens) is not int or self.max_output_tokens <= 0:
            raise ValueError("Tier max_output_tokens must be a positive integer")


@dataclass(frozen=True)
class TiersConfig:
    policy: RoutingPolicy
    providers: dict[str, ProviderSpec]
    tiers: dict[str, dict[str, TierEntry]]


@dataclass(frozen=True)
class ProviderQuota:
    used_percent: float = 0.0
    healthy: bool = True


@dataclass(frozen=True)
class QuotaSnapshot:
    checked_at: str | None
    stale: bool
    providers: dict[str, ProviderQuota]


def load_tiers(path=DEFAULT_TIERS_FILE):
    """Load and validate a tiers.toml catalog."""
    path = Path(path)
    try:
        with path.open("rb") as source:
            raw = tomllib.load(source)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: tiers configuration must be a TOML table")

    raw_policy = raw.get("policy", {})
    if not isinstance(raw_policy, dict):
        raise ValueError(f"{path}: [policy] must be a table")
    unknown_policy = set(raw_policy) - {
        "soft_threshold_percent",
        "hard_threshold_percent",
        "snapshot_max_age_seconds",
    }
    if unknown_policy:
        raise ValueError(
            f"{path}: unknown policy keys: {', '.join(sorted(unknown_policy))}"
        )
    policy = RoutingPolicy(**raw_policy)

    raw_providers = raw.get("providers")
    if not isinstance(raw_providers, dict) or not raw_providers:
        raise ValueError(f"{path}: [providers] must define at least one provider")
    providers = {}
    for name, cfg in raw_providers.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"{path}: [providers.{name}] must be a table")
        unknown_keys = set(cfg) - {"backend", "base_weight"}
        if unknown_keys:
            raise ValueError(
                f"{path}: unknown keys in [providers.{name}]: {', '.join(sorted(unknown_keys))}"
            )
        if "backend" not in cfg or "base_weight" not in cfg:
            raise ValueError(
                f"{path}: [providers.{name}] requires backend and base_weight"
            )
        providers[name] = ProviderSpec(
            name=name,
            backend=cfg["backend"],
            base_weight=float(cfg["base_weight"]),
        )

    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, dict) or not raw_tiers:
        raise ValueError(f"{path}: [tiers] must define at least one tier")
    tiers = {}
    for tier_name, tier_table in raw_tiers.items():
        if not isinstance(tier_table, dict) or not tier_table:
            raise ValueError(
                f"{path}: [tiers.{tier_name}] must define at least one provider"
            )
        entries = {}
        for provider_name, entry in tier_table.items():
            if provider_name not in providers:
                raise ValueError(
                    f"{path}: [tiers.{tier_name}.{provider_name}] references undefined provider"
                )
            if not isinstance(entry, dict):
                raise ValueError(
                    f"{path}: [tiers.{tier_name}.{provider_name}] must be a table"
                )
            unknown_entry = set(entry) - {
                "model",
                "reasoning_effort",
                "max_output_tokens",
                "backend",
            }
            if unknown_entry:
                raise ValueError(
                    f"{path}: unknown keys in [tiers.{tier_name}.{provider_name}]: "
                    f"{', '.join(sorted(unknown_entry))}"
                )
            try:
                entries[provider_name] = TierEntry(
                    provider=provider_name,
                    backend=entry.get("backend", providers[provider_name].backend),
                    model=entry["model"],
                    reasoning_effort=entry["reasoning_effort"],
                    max_output_tokens=entry["max_output_tokens"],
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"{path}: [tiers.{tier_name}.{provider_name}]: {exc}"
                ) from exc
        tiers[tier_name] = entries

    return TiersConfig(policy=policy, providers=providers, tiers=tiers)


def load_tiers_if_present(agents_dir):
    """Load agents_dir/tiers.toml if present, otherwise return None."""
    path = Path(agents_dir) / "tiers.toml"
    if not path.is_file():
        return None
    return load_tiers(path)


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def load_quota_snapshot(source, *, max_age_seconds=1800, now=None):
    """Load subscription quota snapshot from a path or dict; degrade gracefully."""
    if source is None:
        return None
    if isinstance(source, (str, Path)):
        path = Path(source)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    elif isinstance(source, dict):
        data = source
    else:
        return None

    if not isinstance(data, dict):
        return None
    checked_at = data.get("checked_at")
    checked_dt = _parse_iso_utc(checked_at)
    current = (
        now.astimezone(timezone.utc)
        if isinstance(now, datetime)
        else datetime.now(timezone.utc)
    )
    stale = True
    if checked_dt is not None:
        age = (current - checked_dt).total_seconds()
        stale = age > max_age_seconds or age < -300

    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        return QuotaSnapshot(checked_at=checked_at, stale=True, providers={})

    providers = {}
    for account in accounts:
        if not isinstance(account, dict):
            continue
        raw_provider = account.get("provider")
        provider = _SNAPSHOT_PROVIDER_ALIASES.get(raw_provider)
        if provider is None:
            continue
        status = account.get("status")
        login = account.get("login")
        healthy = status == "ok" and (login is None or login == "ok")
        windows = account.get("windows") or []
        used_values = [
            float(window["used_percent"])
            for window in windows
            if isinstance(window, dict)
            and isinstance(window.get("used_percent"), (int, float))
            and not isinstance(window.get("used_percent"), bool)
        ]
        used_percent = max(used_values) if used_values else 0.0
        used_percent = max(0.0, min(100.0, used_percent))
        existing = providers.get(provider)
        if existing is None:
            providers[provider] = ProviderQuota(
                used_percent=used_percent, healthy=healthy
            )
        else:
            # Conservative merge if multiple entries share one provider.
            providers[provider] = ProviderQuota(
                used_percent=max(existing.used_percent, used_percent),
                healthy=existing.healthy and healthy,
            )

    return QuotaSnapshot(checked_at=checked_at, stale=stale, providers=providers)


def quota_multiplier(used_percent, policy):
    """Compute [0.0, 1.0] quota scaling factor from used_percent."""
    if used_percent <= policy.soft_threshold_percent:
        return 1.0
    if used_percent >= policy.hard_threshold_percent:
        return 0.0
    span = policy.hard_threshold_percent - policy.soft_threshold_percent
    return max(0.0, (policy.hard_threshold_percent - used_percent) / span)


def effective_weights(
    tiers_config,
    quota_snapshot=None,
    *,
    agy_available=True,
    disabled_providers=(),
):
    """Return per-provider effective weight and observed usage percentage."""
    disabled = set(disabled_providers or ())
    use_quota = quota_snapshot is not None and not quota_snapshot.stale
    weights = {}
    used = {}
    for name, spec in tiers_config.providers.items():
        if name in disabled or (spec.backend == "agy" and not agy_available):
            weights[name] = 0.0
            used[name] = 100.0
            continue
        if use_quota and name in quota_snapshot.providers:
            q = quota_snapshot.providers[name]
            used[name] = q.used_percent
            if not q.healthy:
                weights[name] = 0.0
            else:
                weights[name] = spec.base_weight * quota_multiplier(
                    q.used_percent, tiers_config.policy
                )
        else:
            used[name] = 0.0
            weights[name] = spec.base_weight
    return weights, used


def _topological_order(stage_names, deps):
    """Return stage names ordered so every distinct_from dependency resolves first."""
    ordered = []
    state = {}  # 0/None: unvisited, 1: visiting, 2: done

    def visit(name):
        current = state.get(name, 0)
        if current == 2:
            return
        if current == 1:
            raise ValueError(f"Cyclic distinct_from dependency involving stage '{name}'")
        state[name] = 1
        for dep in deps.get(name, ()):
            if dep not in deps:
                raise ValueError(
                    f"Stage '{name}' distinct_from references unknown stage '{dep}'"
                )
            visit(dep)
        state[name] = 2
        ordered.append(name)

    for name in stage_names:
        visit(name)
    return ordered


def _select_entry(
    entries,
    *,
    weights,
    used,
    rng,
    provider_pin=None,
    excluded_providers=(),
    context_label="",
):
    """Pick one TierEntry from eligible entries, respecting weights and exclusions."""
    if not entries:
        raise ValueError(f"{context_label}: no eligible provider models available")

    if provider_pin is not None:
        for entry in entries:
            if entry.provider == provider_pin:
                return entry, None

    excluded = set(excluded_providers)
    preferred = [entry for entry in entries if entry.provider not in excluded]
    warning = None
    if preferred:
        pool = preferred
    else:
        pool = list(entries)
        warning = (
            f"{context_label}: relaxed distinct_from constraint "
            f"(excluded={sorted(excluded)})"
        )

    weighted = [(entry, weights.get(entry.provider, 0.0)) for entry in pool]
    positive = [(entry, w) for entry, w in weighted if w > 0.0]

    if positive:
        if rng is None:
            # Deterministic mode: pick highest effective weight (ties broken by catalog order).
            chosen = max(positive, key=lambda item: item[1])[0]
            return chosen, warning
        total = sum(w for _, w in positive)
        roll = rng.random() * total
        cumulative = 0.0
        for entry, w in positive:
            cumulative += w
            if roll <= cumulative:
                return entry, warning
        return positive[-1][0], warning

    # All eligible providers have 0 effective weight (e.g. quota exhausted);
    # degrade gracefully to the lowest-utilization eligible provider.
    chosen = min(pool, key=lambda entry: used.get(entry.provider, 100.0))
    fallback_note = (
        f"{context_label}: all eligible providers at zero weight; "
        f"fell back to {chosen.provider} ({chosen.model})"
    )
    warning = f"{warning}; {fallback_note}" if warning else fallback_note
    return chosen, warning


def _eligible_entries(
    tiers_config,
    tier_name,
    *,
    agy_compatible,
    allowed_providers=None,
    allowed_backends=None,
    context_label="",
):
    if tier_name not in tiers_config.tiers:
        raise ValueError(f"{context_label}: unknown tier '{tier_name}'")
    entries = list(tiers_config.tiers[tier_name].values())
    if not agy_compatible:
        entries = [entry for entry in entries if entry.backend != "agy"]
    if allowed_providers is not None:
        allowed = set(allowed_providers)
        unknown = allowed - set(tiers_config.providers)
        if unknown:
            raise ValueError(
                f"{context_label}: unknown allowed_providers: {', '.join(sorted(unknown))}"
            )
        entries = [entry for entry in entries if entry.provider in allowed]
    if allowed_backends is not None:
        allowed_b = set(allowed_backends)
        unknown_b = allowed_b - set(dispatch.BACKENDS)
        if unknown_b:
            raise ValueError(
                f"{context_label}: unknown allowed_backends: {', '.join(sorted(unknown_b))}"
            )
        entries = [entry for entry in entries if entry.backend in allowed_b]
    return entries


def resolve_stage_values(
    stage_configs,
    tiers_config,
    *,
    profile_name="default",
    agy_available=True,
    quota_snapshot=None,
    routing_seed=None,
    provider_pin=None,
    disabled_providers=(),
):
    """Resolve raw agent TOML tables (including passes = N) into concrete StageSettings dicts + routing report."""
    # Extract merged raw config per role and expand passes = N into numbered passes.
    expanded_order = []
    merged = {}
    deps = {}
    for role, raw in stage_configs.items():
        values = dict(raw)
        values.pop("prompt", None)
        overrides = values.pop("profiles", {})
        if not isinstance(overrides, dict) or set(overrides) - {"high"}:
            raise ValueError(
                f"Stage '{role}': only profiles.high overrides are supported"
            )
        selected = overrides.get(profile_name, {})
        if not isinstance(selected, dict):
            raise ValueError(f"Stage '{role}': profile overrides must be a table")
        combined = dict(values)
        combined.update(selected)
        if "model" in selected and "tier" not in selected:
            combined.pop("tier", None)
        if "tier" in selected and "model" not in selected:
            combined.pop("model", None)
        passes = combined.pop("passes", 1)
        if type(passes) is not int or passes < 1:
            raise ValueError(f"Stage '{role}': passes must be a positive integer")
        distinct_from = combined.get("distinct_from", ())
        if isinstance(distinct_from, str) or not isinstance(
            distinct_from, (list, tuple)
        ):
            raise ValueError(
                f"Stage '{role}': distinct_from must be a list of stage names"
            )
        base_distinct = tuple(distinct_from)
        prior_passes = []
        for index in range(1, passes + 1):
            stage = pass_stage_name(role, index)
            pass_combined = dict(combined)
            pass_distinct = (*base_distinct, *prior_passes)
            pass_combined["distinct_from"] = pass_distinct
            expanded_order.append(stage)
            deps[stage] = pass_distinct
            merged[stage] = (pass_combined, values, selected)
            prior_passes.append(stage)

    order = _topological_order(expanded_order, deps)
    weights, used = (
        effective_weights(
            tiers_config,
            quota_snapshot,
            agy_available=agy_available,
            disabled_providers=disabled_providers,
        )
        if tiers_config is not None
        else ({}, {})
    )

    assigned_provider = {}
    resolved = {}
    decisions = {}
    warnings = []

    for stage in order:
        combined, base_values, selected_override = merged[stage]
        tier_name = combined.pop("tier", None)
        allowed_providers = combined.pop("allowed_providers", None)
        allowed_backends = combined.pop("allowed_backends", None)
        distinct_from = combined.pop("distinct_from", None)
        raw_fallback = combined.pop("refusal_fallback", None)
        raw_fallbacks = combined.pop("refusal_fallbacks", None)
        if raw_fallback is not None and raw_fallbacks is not None:
            raise ValueError(
                f"Stage '{stage}': specify at most one of refusal_fallback or refusal_fallbacks"
            )
        explicit_fallbacks = []
        if raw_fallback is not None:
            if not isinstance(raw_fallback, dict):
                raise ValueError(
                    f"Stage '{stage}': refusal_fallback must be a table"
                )
            explicit_fallbacks = [raw_fallback]
        elif raw_fallbacks is not None:
            if not isinstance(raw_fallbacks, list) or not all(
                isinstance(item, dict) for item in raw_fallbacks
            ):
                raise ValueError(
                    f"Stage '{stage}': refusal_fallbacks must be a list of tables"
                )
            explicit_fallbacks = list(raw_fallbacks)
        spec = STAGE_SPECS[stage_role(stage)]
        for fb in explicit_fallbacks:
            unknown_fb = set(fb) - {
                "model",
                "backend",
                "reasoning_effort",
                "max_output_tokens",
            }
            if unknown_fb:
                raise ValueError(
                    f"Stage '{stage}': unknown refusal_fallback keys: "
                    f"{', '.join(sorted(unknown_fb))}"
                )
            if fb.get("backend", "http") == "agy" and not spec.agy_compatible:
                raise ValueError(
                    f"Stage '{stage}': agy refusal_fallback is not supported on HTTP-only stage"
                )

        if tier_name is None:
            if (
                "model" in selected_override
                and "tier" in base_values
                and tiers_config is not None
            ):
                base_tier = base_values["tier"]
                if base_tier in tiers_config.tiers:
                    inferred_provider = dispatch.provider_for_target(
                        combined["model"], combined.get("backend", "http")
                    )
                    fallback_entry = tiers_config.tiers[base_tier].get(
                        inferred_provider
                    ) or next(iter(tiers_config.tiers[base_tier].values()))
                    combined.setdefault(
                        "reasoning_effort", fallback_entry.reasoning_effort
                    )
                    combined.setdefault(
                        "max_output_tokens", fallback_entry.max_output_tokens
                    )
            backend = combined.get("backend", "http")
            provider = dispatch.provider_for_target(combined.get("model", ""), backend)
            assigned_provider[stage] = provider
            resolved_fallbacks = [
                {
                    "model": fb["model"],
                    "backend": fb.get("backend", "http"),
                    "reasoning_effort": fb.get(
                        "reasoning_effort", combined.get("reasoning_effort", "high")
                    ),
                    "max_output_tokens": fb.get(
                        "max_output_tokens", combined.get("max_output_tokens", 16000)
                    ),
                }
                for fb in explicit_fallbacks
                if agy_available or fb.get("backend", "http") != "agy"
            ]
            if resolved_fallbacks:
                combined["refusal_fallbacks"] = tuple(resolved_fallbacks)
            resolved[stage] = combined
            decisions[stage] = {
                "mode": "pinned",
                "provider": provider,
                "backend": backend,
                "model": combined.get("model"),
            }
            continue

        if tiers_config is None:
            raise ValueError(
                f"Stage '{stage}' specifies tier '{tier_name}' but tiers.toml is missing"
            )
        if "model" in combined:
            raise ValueError(
                f"Stage '{stage}' cannot specify both 'tier' and 'model'"
            )
        entries = _eligible_entries(
            tiers_config,
            tier_name,
            agy_compatible=spec.agy_compatible,
            allowed_providers=allowed_providers,
            allowed_backends=allowed_backends,
            context_label=f"Stage '{stage}' ({profile_name})",
        )
        excluded = [
            assigned_provider[dep]
            for dep in (distinct_from or ())
            if dep in assigned_provider
        ]
        rng = (
            random.Random(f"{routing_seed}:{profile_name}:{stage}")
            if routing_seed is not None
            else None
        )
        chosen, warning = _select_entry(
            entries,
            weights=weights,
            used=used,
            rng=rng,
            provider_pin=provider_pin,
            excluded_providers=excluded,
            context_label=f"Stage '{stage}' ({profile_name})",
        )
        if warning:
            warnings.append(warning)
        assigned_provider[stage] = chosen.provider

        stage_settings = dict(combined)
        stage_settings["model"] = chosen.model
        stage_settings["backend"] = chosen.backend
        stage_settings.setdefault("reasoning_effort", chosen.reasoning_effort)
        stage_settings.setdefault("max_output_tokens", chosen.max_output_tokens)

        seen_targets = {(chosen.model, chosen.backend)}
        resolved_fallbacks = []
        if provider_pin is None:
            alt_entries = [
                entry
                for entry in entries
                if entry.provider != chosen.provider
                and entry.provider not in excluded
                and (agy_available or entry.backend != "agy")
            ]
            alt_entries.sort(
                key=lambda entry: (
                    -weights.get(entry.provider, 0.0),
                    used.get(entry.provider, 100.0),
                )
            )
            for entry in alt_entries:
                key = (entry.model, entry.backend)
                if key not in seen_targets:
                    seen_targets.add(key)
                    resolved_fallbacks.append(
                        {
                            "model": entry.model,
                            "backend": entry.backend,
                            "reasoning_effort": combined.get(
                                "reasoning_effort", entry.reasoning_effort
                            ),
                            "max_output_tokens": combined.get(
                                "max_output_tokens", entry.max_output_tokens
                            ),
                        }
                    )
        for fb in explicit_fallbacks:
            fb_backend = fb.get("backend", "http")
            if not agy_available and fb_backend == "agy":
                continue
            key = (fb["model"], fb_backend)
            if key not in seen_targets:
                seen_targets.add(key)
                resolved_fallbacks.append(
                    {
                        "model": fb["model"],
                        "backend": fb_backend,
                        "reasoning_effort": fb.get(
                            "reasoning_effort", stage_settings["reasoning_effort"]
                        ),
                        "max_output_tokens": fb.get(
                            "max_output_tokens", stage_settings["max_output_tokens"]
                        ),
                    }
                )
        if resolved_fallbacks:
            stage_settings["refusal_fallbacks"] = tuple(resolved_fallbacks)

        resolved[stage] = stage_settings
        decisions[stage] = {
            "mode": "tiered",
            "tier": tier_name,
            "provider": chosen.provider,
            "backend": chosen.backend,
            "model": chosen.model,
            "reasoning_effort": stage_settings["reasoning_effort"],
            **(
                {"refusal_fallbacks": [fb["model"] for fb in resolved_fallbacks]}
                if resolved_fallbacks
                else {}
            ),
        }

    report = {
        "profile": profile_name,
        "seed": routing_seed,
        "quota_checked_at": quota_snapshot.checked_at if quota_snapshot else None,
        "quota_stale": quota_snapshot.stale if quota_snapshot else True,
        "effective_weights": {k: round(v, 3) for k, v in weights.items()},
        "stages": {name: decisions[name] for name in expanded_order if name in decisions},
        "warnings": warnings,
    }
    return {name: resolved[name] for name in expanded_order}, report


def resolve_service_target(
    tier_name,
    tiers_config=None,
    *,
    allowed_providers=None,
    distinct_from_providers=(),
    agy_available=False,
    quota_snapshot=None,
    routing_seed=None,
    provider_pin=None,
    timeout=1800,
    final_timeout=1800,
    max_output_tokens=None,
    reasoning_effort=None,
):
    """Resolve a DispatchTarget for a ralph-service caller (followup, post_mortem, formal)."""
    if tiers_config is None:
        tiers_config = load_tiers(DEFAULT_TIERS_FILE)
    weights, used = effective_weights(
        tiers_config,
        quota_snapshot,
        agy_available=agy_available,
    )
    entries = _eligible_entries(
        tiers_config,
        tier_name,
        agy_compatible=agy_available,
        allowed_providers=allowed_providers,
        context_label=f"Service tier '{tier_name}'",
    )
    rng = (
        random.Random(f"{routing_seed}:service:{tier_name}")
        if routing_seed is not None
        else None
    )
    chosen, _warning = _select_entry(
        entries,
        weights=weights,
        used=used,
        rng=rng,
        provider_pin=provider_pin,
        excluded_providers=distinct_from_providers,
        context_label=f"Service tier '{tier_name}'",
    )
    return dispatch.DispatchTarget(
        provider=chosen.provider,
        backend=chosen.backend,
        model=chosen.model,
        reasoning_effort=reasoning_effort or chosen.reasoning_effort,
        max_output_tokens=max_output_tokens or chosen.max_output_tokens,
        timeout=timeout,
        final_timeout=final_timeout,
    )


def validate_agents_routing(agents_dir, agent_configs):
    """Validate tiers.toml and verify every stage resolves across nominal and outage scenarios."""
    tiers_config = load_tiers_if_present(agents_dir)
    if tiers_config is None:
        # Ensure no stage asks for a tier without tiers.toml.
        for profile_name in ("default", "high"):
            resolve_stage_values(agent_configs, None, profile_name=profile_name)
        return None

    for profile_name in ("default", "high"):
        # Nominal (with agy available) and without agy
        for agy_available in (True, False):
            resolve_stage_values(
                agent_configs,
                tiers_config,
                profile_name=profile_name,
                agy_available=agy_available,
            )
        # Single-provider outage simulations (graceful degradation must not crash)
        for provider in tiers_config.providers:
            resolve_stage_values(
                agent_configs,
                tiers_config,
                profile_name=profile_name,
                agy_available=True,
                disabled_providers=(provider,),
            )
    return tiers_config
