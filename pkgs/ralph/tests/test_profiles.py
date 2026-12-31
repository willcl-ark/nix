import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from ralph import config, engine, pipeline


class StageConfigurationTests(unittest.TestCase):
    def test_remote_research_is_confined_to_historical_context(self):
        prompts = config.PromptConfig.load()
        for frozen in (None, {"entries": []}):
            runtime = SimpleNamespace(
                case=SimpleNamespace(research_evidence=frozen, backport_evidence=None),
                discussion_lookup=lambda *args: "discussion",
                allow_web_search=True,
            )
            for name in prompts.profile.stages:
                tools = pipeline._stage_tools(
                    name, runtime, prompts.profile.stages[name]
                )
                names = {tool.get("name") for tool in tools}
                self.assertNotIn("web_search", {tool.get("type") for tool in tools})
                if name == "historical_context":
                    self.assertIn("bkb_search", names)
                    self.assertIn("read_discussion", names)
                    self.assertNotIn("read_current_pr_discussion", names)
                else:
                    self.assertFalse(
                        names
                        & {
                            "bkb_search",
                            "bkb_get_document",
                            "read_discussion",
                            "search_discussions",
                            "read_current_pr_discussion",
                            "read_github_discussion",
                        }
                    )

    def test_gui_strategy_is_frozen_and_independent_of_compute_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            agents_dir = Path(directory) / "agents"
            shutil.copytree(config.DEFAULT_AGENTS_DIR, agents_dir)
            selected = engine.load(
                config={"strategy": "gui", "agents_dir": str(agents_dir)}
            )
            saved = selected.config
            self.assertEqual(saved["profile"]["name"], "default")
            self.assertEqual(saved["strategy"]["name"], "gui")
            high = engine.load(config={**saved, "profile": "high"})
            self.assertEqual(high.config["strategy"], saved["strategy"])
            self.assertEqual(high.config["prompts"], saved["prompts"])
            (agents_dir / "shared/gui.md").write_text("Changed GUI instructions.")
            reloaded = engine.load(config=saved)
            self.assertEqual(reloaded.identity, selected.identity)
            changed = engine.load(
                config={"strategy": "gui", "agents_dir": str(agents_dir)}
            )
            self.assertNotEqual(changed.identity, selected.identity)
            self.assertNotEqual(engine.load().identity, selected.identity)

    def test_historical_core_configuration_keeps_its_identity(self):
        saved = engine.load().config
        del saved["strategy"]
        self.assertEqual(engine.configure(saved), saved)

    def test_shared_finding_format_is_loaded_and_frozen_with_prompts(self):
        with tempfile.TemporaryDirectory() as directory:
            agents_dir = Path(directory) / "agents"
            shutil.copytree(config.DEFAULT_AGENTS_DIR, agents_dir)
            baseline = engine.load(config={"agents_dir": str(agents_dir)})
            format_file = agents_dir / "shared/finding-format.md"
            instruction = "A changed instruction for public findings."
            format_file.write_text(instruction + "\n", encoding="utf-8")
            changed = engine.load(config={"agents_dir": str(agents_dir)})
            self.assertTrue(
                changed.config["prompts"]["audit_prompts"]["judge"].endswith(
                    "\n\n" + instruction
                )
            )
            self.assertNotEqual(
                baseline.identity["config_sha256"], changed.identity["config_sha256"]
            )
            format_file.write_text(" \n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "finding format must not be empty"):
                config.PromptConfig.load(agents_dir)
            self.assertEqual(engine.configure(changed.config), changed.config)

    def test_limitation_instructions_reach_assessment_stages_once(self):
        instruction = config.load_prompt_file(
            config.DEFAULT_AGENTS_DIR / "shared/limitations.md"
        )
        tool_use = config.load_prompt_file(
            config.DEFAULT_AGENTS_DIR / "shared/tool-use.md"
        )
        finding_format = config.load_prompt_file(
            config.DEFAULT_AGENTS_DIR / "shared/finding-format.md"
        )
        for strategy in ("core", "gui"):
            prompts = config.PromptConfig.load(strategy=strategy)
            stages = {**prompts.audit_prompts, "independent": prompts.instructions}
            for name, prompt in stages.items():
                with self.subTest(strategy=strategy, stage=name):
                    expected = name in {"challenger", "verifier", "judge"}
                    self.assertEqual(prompt.count(instruction), expected)
                    if expected:
                        suffix = f"\n\n{instruction}\n\n{tool_use}"
                        if name == "judge":
                            suffix += f"\n\n{finding_format}"
                        self.assertFalse(prompt.startswith(instruction))
                        self.assertTrue(prompt.endswith(suffix))

    def test_tool_instructions_reach_every_stage_with_tools_once(self):
        instruction = config.load_prompt_file(
            config.DEFAULT_AGENTS_DIR / "shared/tool-use.md"
        )
        finding_format = config.load_prompt_file(
            config.DEFAULT_AGENTS_DIR / "shared/finding-format.md"
        )
        for strategy in ("core", "gui"):
            prompts = config.PromptConfig.load(strategy=strategy)
            stages = {**prompts.audit_prompts, "independent": prompts.instructions}
            expected = {
                name
                for name in config.STAGE_NAMES
                if name not in config.DISCOVERY_STAGES
                and prompts.profile.stages[name].tool_set != "none"
                and any(
                    prompts.profile.stages[pass_name].backend != "agy"
                    for pass_name in prompts.profile.stage_passes(name)
                )
            } | {"common", "concept_verifier"}
            self.assertEqual(
                prompts.profile.stage_passes("adversarial"),
                ("adversarial", "adversarial_2", "adversarial_3"),
            )
            self.assertEqual(
                prompts.profile.stage_passes("design"),
                ("design", "design_2"),
            )
            self.assertEqual(
                prompts.profile.stage_passes("alternatives"),
                ("alternatives", "alternatives_2"),
            )
            for name, prompt in stages.items():
                with self.subTest(strategy=strategy, stage=name):
                    self.assertEqual(prompt.count(instruction), name in expected)
                    if name in expected:
                        suffix = (
                            f"\n\n{instruction}\n\n{finding_format}"
                            if name == "judge"
                            else f"\n\n{instruction}"
                        )
                        self.assertTrue(prompt.endswith(suffix))

    def test_stage_override_survives_high_profile_and_changes_identity(self):
        baseline = engine.load(config={"profile": "high"})
        changed = engine.load(
            config={
                "profile": "high",
                "stages": {
                    "verifier": {
                        "model": "claude-opus-5-5",
                        "reasoning_effort": "high",
                        "timeout": 600,
                        "final_timeout": 600,
                    }
                },
            }
        )
        settings = changed.config["profile"]["stages"]["verifier"]
        self.assertEqual(settings["model"], "claude-opus-5-5")
        self.assertEqual(settings["reasoning_effort"], "high")
        self.assertEqual(settings["timeout"], 600)
        self.assertEqual(settings["final_timeout"], 600)
        self.assertEqual(
            settings["max_output_tokens"],
            baseline.config["profile"]["stages"]["verifier"]["max_output_tokens"],
        )
        self.assertNotEqual(
            changed.identity["config_sha256"], baseline.identity["config_sha256"]
        )
        self.assertEqual(engine.configure(changed.config), changed.config)

    def test_high_escalation_settings_are_frozen_and_overrideable(self):
        with tempfile.TemporaryDirectory() as directory:
            agents_dir = Path(directory) / "agents"
            shutil.copytree(config.DEFAULT_AGENTS_DIR, agents_dir)
            settings = {
                "agents_dir": str(agents_dir),
                "stages": {"public_contract": {"model": "operator-choice"}},
            }
            baseline = engine.load(config=settings)
            test_settings = agents_dir / "tests/config.toml"
            test_settings.write_text(
                test_settings.read_text().split("[profiles.high]", 1)[0]
                + '[profiles.high]\nmodel = "custom-high-tests"\n'
            )
            changed = engine.load(config=settings)
            self.assertEqual(baseline.config["profile"], changed.config["profile"])
            self.assertNotEqual(
                baseline.identity["config_sha256"], changed.identity["config_sha256"]
            )
            for name in ("profile", "high_profile"):
                self.assertEqual(
                    changed.config[name]["stages"]["public_contract"]["model"],
                    "operator-choice",
                )
            self.assertEqual(
                changed.config["high_profile"]["stages"]["tests"]["model"],
                "custom-high-tests",
            )
            shutil.rmtree(agents_dir)
            self.assertEqual(engine.configure(changed.config), changed.config)
            requested_high = engine.configure({**changed.config, "profile": "high"})
            self.assertEqual(requested_high["profile"], changed.config["high_profile"])
            self.assertEqual(requested_high["profile"], requested_high["high_profile"])

    def test_saved_configuration_without_high_profile_requires_recapture(self):
        settings = engine.load().config
        del settings["high_profile"]
        with self.assertRaisesRegex(ValueError, "requeue.*recapture"):
            engine.configure(settings)
        saved = engine.load(config=settings, configured=True)
        with self.assertRaisesRegex(ValueError, "requeue.*recapture"):
            saved.run(None, None)

    def test_saved_retired_stages_require_recapture_before_running(self):
        settings = engine.load().config
        for name in ("profile", "high_profile"):
            stages = settings[name]["stages"]
            stages["collator"] = stages.pop("judge")
        saved = engine.load(config=settings, configured=True)
        with self.assertRaisesRegex(ValueError, "requeue.*recapture"):
            saved.run(None, None)

    def test_saved_configuration_before_gui_requires_recapture(self):
        settings = engine.load().config
        for name in ("profile", "high_profile"):
            del settings[name]["stages"]["gui"]
        del settings["prompts"]["audit_prompts"]["gui"]
        saved = engine.load(config=settings, configured=True)
        with self.assertRaisesRegex(ValueError, "requeue.*recapture"):
            saved.run(None, None)

    def test_invalid_stage_override_fails_configuration(self):
        for stages, message in (
            ({"verifer": {}}, "Unknown review stage: verifer"),
            ({"verifier": {"effort": "high"}}, "Unknown settings for verifier: effort"),
            ({"verifier": {"timeout": 0}}, "verifier.*timeouts"),
            ({"feedback": {"tool_set": "full"}}, "feedback does not support tools"),
        ):
            with (
                self.subTest(stages=stages),
                self.assertRaisesRegex(ValueError, message),
            ):
                engine.configure({"stages": stages})

    def test_tool_settings_reach_dispatch_without_backport_reenabling_tools(self):
        prompts = config.PromptConfig.load()
        prompts = replace(
            prompts,
            profile=prompts.profile.with_stages(
                {
                    "independent": {
                        "tool_set": "none",
                        "max_tool_calls": dict.fromkeys(
                            ("routine", "standard", "sensitive"), 1
                        ),
                    }
                }
            ),
        )
        runtime = SimpleNamespace(
            case=SimpleNamespace(research_evidence=None, backport_evidence={}),
            discussion_lookup=None,
            allow_web_search=True,
            debug={"stages": {}, "stage_outputs": {}},
            review=Mock(return_value="finished"),
        )
        pipeline._run_stage(
            runtime,
            prompts,
            {"tier": "sensitive"},
            "independent",
            "input",
            "prompt",
            None,
        )
        settings = runtime.review.call_args.kwargs
        self.assertEqual(settings["tools"], [])
        self.assertEqual(settings["max_tool_calls"], 1)
        self.assertFalse(settings["first_tool_required"])

    def test_comment_templates_change_identity_and_survive_config_reload(self):
        baseline = engine.load()
        settings = baseline.config
        settings["comment_format"]["finding"] = (
            "${body}\n\n${severity} ${title} ${summary} ${location} ${side}"
        )
        changed = engine.load(config=settings)
        self.assertNotEqual(
            changed.identity["config_sha256"], baseline.identity["config_sha256"]
        )
        self.assertEqual(engine.configure(changed.config), changed.config)
