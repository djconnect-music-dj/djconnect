"""Named Session Mood lookups use product semantics, never the public agent."""

import unittest
from unittest.mock import patch

from tests import test_ask_dj_contextual_dialogue as dialogue_tests


class MoodHelpTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        dialogue_tests.SharedDialogueTest.setUpClass()

    @classmethod
    def tearDownClass(cls):
        dialogue_tests.SharedDialogueTest.tearDownClass()

    async def asyncSetUp(self):
        self.fixture = dialogue_tests.SharedDialogueTest()
        await self.fixture.asyncSetUp()

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    async def test_real_owner_route_returns_grounded_answer_without_provider_or_effect(self):
        f = self.fixture
        cases = (
            ("nl", "Wat doet de stemming Chill?", ("Rustig:", "rustiger tempo", "albums en genres", "wachtrij")),
            ("nl", "Wat doet Chill in DJConnect?", ("Rustig:", "rustiger tempo")),
            ("nl", "Wat doet de stemming Groove?", ("Groove:", "gelijkmatige flow")),
            ("nl", "Wat betekent de stemming Energie?", ("Energie:", "levendiger sfeer", "artiestenverhalen")),
            ("nl", "Wat doet de stemming Feest?", ("Feest:", "feestelijke sfeer")),
            ("nl", "Wat is het verschil tussen de stemming Rustig en Feest?", ("Rustig:", "Feest:")),
            ("nl", "Wat is het verschil tussen Chill en Energie?", ("Rustig:", "Energie:")),
            ("nl", "Welke stemmingen zijn er?", ("Rustig:", "Groove:", "Energie:", "Feest:")),
            ("en", "What does the Chill mood do?", ("Chill:", "gentler pace")),
            ("en", "What's the difference between Chill and Party?", ("Chill:", "Party:")),
            ("de", "Was macht die Stimmung Entspannt?", ("Entspannt:", "sanfteres Tempo")),
            ("fr", "À quoi sert l’ambiance Fête ?", ("Fête :", "ambiance festive")),
            ("es", "¿Qué hace el ambiente Energía?", ("Energía:", "ambiente más vivo")),
        )
        with (
            patch.object(f.core, "_call_dialogue_agent", side_effect=AssertionError("unexpected agent")),
            patch.object(f.core, "run_text_command", side_effect=AssertionError("unexpected command")),
            patch.object(f.core, "_playback_context", side_effect=AssertionError("unexpected playback read")),
        ):
            for index, (language, question, expected) in enumerate(cases):
                with self.subTest(question=question):
                    result, status = await f.request(question, language=language, identifier=f"mood-help-{index}")
                    self.assertEqual(status, 200, result)
                    self.assertEqual(result["knowledge_basis"], "core_session_mood_v1", result)
                    self.assertEqual(result["action"], "none")
                    self.assertFalse(result.get("sources"))
                    self.assertFalse(result.get("playback_actions"))
                    self.assertEqual(result["conversation"]["metrics"]["agent_calls"], 0)
                    self.assertEqual(result["conversation"]["metrics"]["lookup_calls"], 0)
                    for marker in expected:
                        self.assertIn(marker, result["text"])

    def test_generic_music_and_mixed_commands_are_not_product_inquiries(self):
        from custom_components.djconnect.ask_dj.mood_help import answer

        for question in (
            "Wat is groove in muziek?",
            "What is focus?",
            "What is the difference between groove and energy?",
            "Wat doet de stemming Focus?",
            "Tell me about the song Chill",
            "Speel Chill",
            "Zet de stemming op Chill",
            "Wat doet de stemming Chill? Speel daarna Nirvana af.",
            "Wat betekent de stemming Groove bij dit nummer?",
            "Quelle est la différence entre le groove et la syncope ?",
        ):
            with self.subTest(question=question):
                self.assertIsNone(answer(question, "nl"))
