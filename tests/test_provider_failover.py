import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bot_telegram


def completion_with(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


class ProviderFailoverTests(unittest.TestCase):
    def setUp(self):
        self.groq = MagicMock()
        self.openrouter = MagicMock()

    def test_openrouter_is_used_when_groq_fails(self):
        self.groq.chat.completions.create.side_effect = TimeoutError("private detail")
        self.openrouter.chat.completions.create.return_value = completion_with("resposta de fallback")

        with (
            patch.object(bot_telegram, "GROQ_API_KEY", "configured"),
            patch.object(bot_telegram, "OPENROUTER_API_KEY", "configured"),
            patch.object(bot_telegram, "GROQ_MODEL", "test-groq"),
            patch.object(bot_telegram, "OPENROUTER_MODEL", "test-openrouter"),
            patch.object(bot_telegram, "client_groq", self.groq),
            patch.object(bot_telegram, "client_openrouter", self.openrouter),
        ):
            result = bot_telegram.ask_ai("pergunta de teste")

        self.assertEqual(result, "resposta de fallback")
        self.groq.chat.completions.create.assert_called_once()
        self.openrouter.chat.completions.create.assert_called_once()

    def test_groq_success_does_not_call_openrouter(self):
        self.groq.chat.completions.create.return_value = completion_with("resposta groq")

        with (
            patch.object(bot_telegram, "GROQ_API_KEY", "configured"),
            patch.object(bot_telegram, "OPENROUTER_API_KEY", "configured"),
            patch.object(bot_telegram, "GROQ_MODEL", "test-groq"),
            patch.object(bot_telegram, "client_groq", self.groq),
            patch.object(bot_telegram, "client_openrouter", self.openrouter),
        ):
            result = bot_telegram.ask_ai("pergunta de teste")

        self.assertEqual(result, "resposta groq")
        self.openrouter.chat.completions.create.assert_not_called()

    def test_empty_groq_response_falls_back_to_openrouter(self):
        self.groq.chat.completions.create.return_value = completion_with("  ")
        self.openrouter.chat.completions.create.return_value = completion_with("resposta alternativa")

        with (
            patch.object(bot_telegram, "GROQ_API_KEY", "configured"),
            patch.object(bot_telegram, "OPENROUTER_API_KEY", "configured"),
            patch.object(bot_telegram, "GROQ_MODEL", "test-groq"),
            patch.object(bot_telegram, "OPENROUTER_MODEL", "test-openrouter"),
            patch.object(bot_telegram, "client_groq", self.groq),
            patch.object(bot_telegram, "client_openrouter", self.openrouter),
        ):
            result = bot_telegram.ask_ai("pergunta de teste")

        self.assertEqual(result, "resposta alternativa")
        self.openrouter.chat.completions.create.assert_called_once()

    def test_no_provider_returns_configuration_message(self):
        with (
            patch.object(bot_telegram, "GROQ_API_KEY", ""),
            patch.object(bot_telegram, "OPENROUTER_API_KEY", ""),
            patch.object(bot_telegram, "client_groq", None),
            patch.object(bot_telegram, "client_openrouter", None),
        ):
            result = bot_telegram.ask_ai("pergunta de teste")

        self.assertIn("não está configurada", result.lower())

    def test_all_providers_fail_returns_safe_message(self):
        self.groq.chat.completions.create.side_effect = RuntimeError("secret prompt should not be logged")
        self.openrouter.chat.completions.create.side_effect = TimeoutError("private detail")

        with (
            patch.object(bot_telegram, "GROQ_API_KEY", "configured"),
            patch.object(bot_telegram, "OPENROUTER_API_KEY", "configured"),
            patch.object(bot_telegram, "GROQ_MODEL", "test-groq"),
            patch.object(bot_telegram, "OPENROUTER_MODEL", "test-openrouter"),
            patch.object(bot_telegram, "client_groq", self.groq),
            patch.object(bot_telegram, "client_openrouter", self.openrouter),
        ):
            result = bot_telegram.ask_ai("pergunta de teste")

        self.assertEqual(result, "Não consegui consultar a IA agora. Tente novamente em instantes.")


if __name__ == "__main__":
    unittest.main()
