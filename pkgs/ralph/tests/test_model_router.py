from datetime import datetime, timedelta, timezone
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from ralph import config, engine, model_router, profiles


def _fresh_snapshot(now, *, codex_used=0.0, gemini_used=0.0, claude_used=0.0, codex_login="ok", claude_login="ok", gemini_status="ok"):
    return {
        "checked_at": now.isoformat().replace("+00:00", "Z"),
        "status": "ok",
        "accounts": [
            {
                "provider": "codex",
                "login": codex_login,
                "status": "ok",
                "windows": [{"name": "Weekly", "used_percent": codex_used, "window_seconds": 604800}],
            },
            {
                "provider": "gemini",
                "status": gemini_status,
                "windows": [
                    {"name": "Weekly", "used_percent": gemini_used, "window_seconds": 604800},
                    {"name": "5-hour", "used_percent": gemini_used / 2, "window_seconds": 18000},
                ],
            },
            {
                "provider": "claude",
                "login": claude_login,
                "status": "ok",
                "windows": [{"name": "Weekly", "used_percent": claude_used, "window_seconds": 604800}],
            },
        ],
    }


class ModelRouterTests(unittest.TestCase):
    def test_default_tiers_toml_loads_and_validates(self):
        tiers = model_router.load_tiers(model_router.DEFAULT_TIERS_FILE)
        self.assertEqual(
            set(tiers.tiers),
            {"low", "medium", "high", "xhigh", "ultra"},
        )
        self.assertEqual(set(tiers.providers), {"openai", "gemini", "claude"})
        self.assertNotIn("claude", tiers.tiers["low"])
        self.assertNotIn("claude", tiers.tiers["medium"])
        self.assertIn("claude", tiers.tiers["high"])

    def test_quota_multiplier_linear_ramp(self):
        policy = model_router.RoutingPolicy(
            soft_threshold_percent=65.0,
            hard_threshold_percent=95.0,
        )
        self.assertEqual(model_router.quota_multiplier(0.0, policy), 1.0)
        self.assertEqual(model_router.quota_multiplier(65.0, policy), 1.0)
        self.assertAlmostEqual(model_router.quota_multiplier(80.0, policy), 0.5)
        self.assertEqual(model_router.quota_multiplier(95.0, policy), 0.0)
        self.assertEqual(model_router.quota_multiplier(100.0, policy), 0.0)

    def test_stale_or_missing_quota_snapshot_falls_back_to_base_weights(self):
        tiers = model_router.load_tiers()
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        old = _fresh_snapshot(now - timedelta(hours=2), codex_used=99.0)
        snap = model_router.load_quota_snapshot(old, max_age_seconds=1800, now=now)
        self.assertTrue(snap.stale)
        weights, _ = model_router.effective_weights(tiers, snap)
        self.assertEqual(weights["openai"], tiers.providers["openai"].base_weight)

        self.assertIsNone(model_router.load_quota_snapshot("/nonexistent/path.json"))

    def test_quota_pressure_shifts_routing_away_from_hot_provider(self):
        tiers = model_router.load_tiers()
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        hot_openai = model_router.load_quota_snapshot(
            _fresh_snapshot(now, codex_used=96.0, gemini_used=5.0),
            max_age_seconds=1800,
            now=now,
        )
        self.assertFalse(hot_openai.stale)
        weights, _ = model_router.effective_weights(tiers, hot_openai)
        self.assertEqual(weights["openai"], 0.0)
        self.assertEqual(weights["gemini"], tiers.providers["gemini"].base_weight)

        # Tiered agy-compatible stage should always pick Gemini when OpenAI is at 96%.
        stage_configs = {
            "state": {
                "prompt": "prompt.md",
                "tool_set": "focused",
                "tier": "high",
                "allowed_providers": ["openai", "gemini"],
                "max_tool_calls": {"routine": 12, "standard": 24, "sensitive": 96},
            }
        }
        for seed in range(10):
            resolved, report = model_router.resolve_stage_values(
                stage_configs,
                tiers,
                profile_name="default",
                quota_snapshot=hot_openai,
                routing_seed=f"seed-{seed}",
            )
            self.assertEqual(resolved["state"]["backend"], "agy")
            self.assertEqual(resolved["state"]["model"], "gemini-4-neon-high")
            self.assertEqual(report["stages"]["state"]["provider"], "gemini")

    def test_multi_pass_enforces_distinct_providers_across_passes(self):
        tiers = model_router.load_tiers()
        stage_configs = {
            "design": {
                "prompt": "prompt.md",
                "tool_set": "focused",
                "passes": 2,
                "tier": "high",
                "allowed_providers": ["openai", "gemini"],
                "max_tool_calls": {"routine": 24, "standard": 48, "sensitive": 96},
            },
            "adversarial": {
                "prompt": "prompt.md",
                "tool_set": "full",
                "passes": 3,
                "tier": "high",
                "allowed_providers": ["openai", "gemini", "claude"],
                "max_tool_calls": {"routine": 128, "standard": 128, "sensitive": 128},
            },
        }
        providers_seen = set()
        for seed in range(40):
            resolved, report = model_router.resolve_stage_values(
                stage_configs,
                tiers,
                profile_name="default",
                routing_seed=f"pair-{seed}",
            )
            p1 = report["stages"]["design"]["provider"]
            p2 = report["stages"]["design_2"]["provider"]
            self.assertNotEqual(p1, p2)
            self.assertEqual({p1, p2}, {"openai", "gemini"})
            providers_seen.add(p1)
            adv_providers = {
                report["stages"][name]["provider"]
                for name in ("adversarial", "adversarial_2", "adversarial_3")
            }
            self.assertEqual(adv_providers, {"openai", "gemini", "claude"})
        # Across 40 seeds with 50:40 weights, both providers should appear as pass 1.
        self.assertEqual(providers_seen, {"openai", "gemini"})

    def test_http_only_stage_never_routes_to_agy(self):
        tiers = model_router.load_tiers()
        stage_configs = {
            "challenger": {
                "prompt": "prompt.md",
                "tool_set": "full",
                "tier": "high",
                "allowed_providers": ["openai", "gemini"],
                "max_tool_calls": {"routine": 24, "standard": 48, "sensitive": 96},
            }
        }
        for seed in range(20):
            resolved, report = model_router.resolve_stage_values(
                stage_configs,
                tiers,
                profile_name="default",
                routing_seed=f"http-{seed}",
            )
            self.assertEqual(resolved["challenger"]["backend"], "http")
            self.assertEqual(report["stages"]["challenger"]["provider"], "openai")

    def test_agy_unavailable_routes_multi_provider_stages_to_http(self):
        tiers = model_router.load_tiers()
        stage_configs = {
            "state": {
                "prompt": "prompt.md",
                "tool_set": "focused",
                "tier": "high",
                "allowed_providers": ["openai", "gemini"],
                "max_tool_calls": {"routine": 12, "standard": 24, "sensitive": 96},
            }
        }
        resolved, report = model_router.resolve_stage_values(
            stage_configs,
            tiers,
            profile_name="default",
            agy_available=False,
            routing_seed="no-agy",
        )
        self.assertEqual(resolved["state"]["backend"], "http")
        self.assertEqual(report["stages"]["state"]["provider"], "openai")

    def test_all_exhausted_degrades_to_lowest_usage_provider(self):
        tiers = model_router.load_tiers()
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        all_hot = model_router.load_quota_snapshot(
            _fresh_snapshot(now, codex_used=99.0, gemini_used=96.0),
            max_age_seconds=1800,
            now=now,
        )
        stage_configs = {
            "state": {
                "prompt": "prompt.md",
                "tool_set": "focused",
                "tier": "high",
                "allowed_providers": ["openai", "gemini"],
                "max_tool_calls": {"routine": 12, "standard": 24, "sensitive": 96},
            }
        }
        resolved, report = model_router.resolve_stage_values(
            stage_configs,
            tiers,
            profile_name="default",
            quota_snapshot=all_hot,
            routing_seed="exhausted",
        )
        self.assertEqual(report["stages"]["state"]["provider"], "gemini")
        self.assertTrue(report["warnings"])

    def test_cyclic_distinct_from_raises(self):
        tiers = model_router.load_tiers()
        stage_configs = {
            "design": {
                "prompt": "prompt.md",
                "tool_set": "focused",
                "tier": "high",
                "distinct_from": ["state"],
                "max_tool_calls": {"routine": 12, "standard": 24, "sensitive": 48},
            },
            "state": {
                "prompt": "prompt.md",
                "tool_set": "focused",
                "tier": "high",
                "distinct_from": ["design"],
                "max_tool_calls": {"routine": 12, "standard": 24, "sensitive": 48},
            },
        }
        with self.assertRaisesRegex(ValueError, "Cyclic distinct_from"):
            model_router.resolve_stage_values(stage_configs, tiers)

    def test_engine_configure_with_seed_and_quota_snapshot_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = datetime.now(timezone.utc)
            snap_path = Path(tmp) / "subscriptions.json"
            snap_path.write_text(
                json.dumps(_fresh_snapshot(now, codex_used=10.0, gemini_used=5.0)),
                encoding="utf-8",
            )
            loaded = engine.load(
                config={
                    "quota_snapshot_path": str(snap_path),
                    "routing_seed": "job-token-123",
                }
            )
            self.assertIn("model_routing", loaded.config)
            self.assertEqual(loaded.config["model_routing"]["seed"], "job-token-123")
            self.assertFalse(loaded.config["model_routing"]["quota_stale"])
            # Reloading a saved normalized config must be strictly idempotent.
            self.assertEqual(engine.configure(loaded.config), loaded.config)

    def test_service_target_resolution(self):
        tiers = model_router.load_tiers()
        target = model_router.resolve_service_target(
            "low",
            tiers,
            allowed_providers=("openai",),
            agy_available=False,
        )
        self.assertEqual(target.provider, "openai")
        self.assertEqual(target.backend, "http")
        self.assertEqual(target.model, "gpt-6.1-sol")
        self.assertEqual(target.reasoning_effort, "medium")

    def test_validate_agents_routing_passes_for_default_agents(self):
        agent_configs = profiles.load_agent_configs(config.DEFAULT_AGENTS_DIR)
        tiers = model_router.validate_agents_routing(
            config.DEFAULT_AGENTS_DIR, agent_configs
        )
        self.assertIsNotNone(tiers)

    def test_refusal_fallbacks_for_write_verifier_and_crypto(self):
        agent_configs = profiles.load_agent_configs(config.DEFAULT_AGENTS_DIR)
        tiers = model_router.load_tiers()

        profile = profiles.get_profile("default", agy_available=True)
        wv = profile.stages["write_verifier"]
        self.assertEqual(wv.model, "gpt-6.3-astra")
        self.assertEqual(
            [fb["model"] for fb in wv.refusal_fallbacks],
            ["claude-opus-5-6"],
        )
        self.assertEqual(wv.refusal_fallbacks[0]["backend"], "http")

        crypto = profile.stages["crypto"]
        self.assertEqual(crypto.model, "gpt-6.2-sol")
        self.assertEqual(
            [(fb["model"], fb["backend"], fb["reasoning_effort"]) for fb in crypto.refusal_fallbacks],
            [
                ("gemini-4-neon-high", "agy", "high"),
                ("gemini-4-hydrogen-xhigh", "agy", "xhigh"),
            ],
        )

        # When OpenAI is disabled, crypto starts on Gemini and falls back to OpenAI then Hydrogen.
        resolved, _ = model_router.resolve_stage_values(
            agent_configs,
            tiers,
            profile_name="default",
            agy_available=True,
            disabled_providers=("openai",),
        )
        self.assertEqual(resolved["crypto"]["model"], "gemini-4-neon-high")
        self.assertEqual(
            [fb["model"] for fb in resolved["crypto"]["refusal_fallbacks"]],
            ["gpt-6.2-sol", "gemini-4-hydrogen-xhigh"],
        )

        # Without agy, agy fallbacks (including Hydrogen) are omitted.
        no_agy = profiles.get_profile("default", agy_available=False)
        self.assertEqual(no_agy.stages["crypto"].refusal_fallbacks, ())
        self.assertEqual(
            [fb["model"] for fb in no_agy.stages["write_verifier"].refusal_fallbacks],
            ["claude-opus-5-6"],
        )


if __name__ == "__main__":
    unittest.main()
