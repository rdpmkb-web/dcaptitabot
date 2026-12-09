import os
import unittest
from unittest.mock import MagicMock, patch

import bot_telegram


class ProviderAdapterTests(unittest.TestCase):
    def test_claude_parses_text_blocks(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "content": [
                {"type": "text", "text": "Primeira parte"},
                {"type": "tool_use", "id": "ignored"},
                {"type": "text", "text": "Segunda parte"},
            ]
        }
        env = {"ANTHROPIC_API_KEY": "test-key", "ANTHROPIC_MODEL": "test-model"}
        with patch.dict(os.environ, env, clear=True), patch(
            "bot_telegram.requests.post", return_value=response
        ) as post:
            answer = bot_telegram._ask_claude("pergunta de teste")
        self.assertEqual(answer, "Primeira parte\nSegunda parte")
        self.assertEqual(post.call_args.kwargs["timeout"], 45)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "test-model")

    def test_claude_http_error_raises_without_parsing_body(self):
        response = MagicMock(status_code=429)
        env = {"ANTHROPIC_API_KEY": "test-key", "ANTHROPIC_MODEL": "test-model"}
        with patch.dict(os.environ, env, clear=True), patch(
            "bot_telegram.requests.post", return_value=response
        ):
            with self.assertRaisesRegex(RuntimeError, "Claude HTTP 429"):
                bot_telegram._ask_claude("pergunta de teste")
        response.json.assert_not_called()

    def test_openrouter_uses_configured_model_and_returns_content(self):
        client = MagicMock()
        client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content="resposta OpenRouter"))
        ]
        env = {"OPENROUTER_API_KEY": "test-key", "OPENROUTER_MODEL": "test-model"}
        with patch.dict(os.environ, env, clear=True), patch(
            "bot_telegram.OpenAI", return_value=client
        ) as openai:
            answer = bot_telegram._ask_openrouter("pergunta de teste")
        self.assertEqual(answer, "resposta OpenRouter")
        self.assertEqual(openai.call_args.kwargs["base_url"], "https://openrouter.ai/api/v1")
        self.assertEqual(client.chat.completions.create.call_args.kwargs["model"], "test-model")

    def test_openrouter_empty_content_raises(self):
        client = MagicMock()
        client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content="  "))
        ]
        env = {"OPENROUTER_API_KEY": "test-key", "OPENROUTER_MODEL": "test-model"}
        with patch.dict(os.environ, env, clear=True), patch(
            "bot_telegram.OpenAI", return_value=client
        ):
            with self.assertRaisesRegex(RuntimeError, "resposta vazia"):
                bot_telegram._ask_openrouter("pergunta de teste")


if __name__ == "__main__":
    unittest.main()
