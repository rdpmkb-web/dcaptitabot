import os
import unittest
from unittest.mock import MagicMock, patch

import bot_telegram


class ProviderFailoverTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.original_key = bot_telegram.GROQ_API_KEY
        self.original_client = bot_telegram.client_groq

    def tearDown(self):
        bot_telegram.GROQ_API_KEY = self.original_key
        bot_telegram.client_groq = self.original_client

    def test_groq_success_does_not_call_fallback(self):
        self.client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content=" resposta Groq "))
        ]
        bot_telegram.GROQ_API_KEY = "test-key"
        bot_telegram.client_groq = self.client
        with patch.dict(os.environ, {}, clear=True), patch.object(
            bot_telegram, "_ask_claude", side_effect=AssertionError("Claude should not run")
        ):
            self.assertEqual(bot_telegram.ask_ai("teste"), "resposta Groq")

    def test_claude_is_used_after_groq_failure(self):
        self.client.chat.completions.create.side_effect = RuntimeError("provider down")
        bot_telegram.GROQ_API_KEY = "test-key"
        bot_telegram.client_groq = self.client
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test", "ANTHROPIC_MODEL": "test-model"}, clear=True), patch.object(
            bot_telegram, "_ask_claude", return_value="resposta Claude"
        ):
            self.assertEqual(bot_telegram.ask_ai("teste"), "resposta Claude")

    def test_openrouter_is_used_after_groq_and_claude_failure(self):
        self.client.chat.completions.create.side_effect = RuntimeError("provider down")
        bot_telegram.GROQ_API_KEY = "test-key"
        bot_telegram.client_groq = self.client
        env = {
            "ANTHROPIC_API_KEY": "test",
            "ANTHROPIC_MODEL": "test-model",
            "OPENROUTER_API_KEY": "test",
            "OPENROUTER_MODEL": "test-model",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(
            bot_telegram, "_ask_claude", side_effect=RuntimeError("Claude down")
        ), patch.object(bot_telegram, "_ask_openrouter", return_value="resposta OpenRouter"):
            self.assertEqual(bot_telegram.ask_ai("teste"), "resposta OpenRouter")

    def test_no_configured_provider_returns_actionable_message(self):
        bot_telegram.GROQ_API_KEY = ""
        bot_telegram.client_groq = None
        with patch.dict(os.environ, {}, clear=True):
            result = bot_telegram.ask_ai("teste")
        self.assertIn("não está configurada", result.lower())

    def test_all_configured_providers_fail_returns_safe_message(self):
        self.client.chat.completions.create.side_effect = RuntimeError("Groq down")
        bot_telegram.GROQ_API_KEY = "test-key"
        bot_telegram.client_groq = self.client
        env = {
            "ANTHROPIC_API_KEY": "test",
            "ANTHROPIC_MODEL": "test-model",
            "OPENROUTER_API_KEY": "test",
            "OPENROUTER_MODEL": "test-model",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(
            bot_telegram, "_ask_claude", side_effect=RuntimeError("Claude down")
        ), patch.object(bot_telegram, "_ask_openrouter", side_effect=RuntimeError("OpenRouter down")):
            result = bot_telegram.ask_ai("private prompt must not appear in logs")
        self.assertEqual(result, "Não consegui consultar a IA agora. Tente novamente em instantes.")
        self.assertNotIn("private prompt", result)


if __name__ == "__main__":
    unittest.main()
