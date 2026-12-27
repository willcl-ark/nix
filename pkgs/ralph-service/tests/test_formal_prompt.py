import unittest

from ralph_service.formal.runner import build_pass1_prompt


class FormalPromptTests(unittest.TestCase):
    def test_pass1_targets_current_formal_recipes(self):
        prompt = build_pass1_prompt(1, "test", "base", "merge", [], "diff")
        for fragment in (
            "components/",
            "models/",
            "lean/",
            "link/configs.txt",
            "just check <model> <config>",
            "just check <model>`",
            "just differential-check <model>",
            "just differential-fuzz <model> 60",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, prompt)
        self.assertNotRegex(
            prompt, r"just (?:tlac|link|lean|fuzz-|bfs-link|check-all|core-ipc|dos-)"
        )
