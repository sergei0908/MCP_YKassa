import os
import unittest
from unittest.mock import Mock, patch

from server.chat import CONFIRMATION_QUESTION, chat_status, handle_chat
from server.orders import OrderError


class ChatTest(unittest.TestCase):
    def setUp(self):
        config = patch.dict(
            os.environ,
            {"OPENROUTER_API_KEY": "test-key", "OPENROUTER_MODEL": "test-model"},
        )
        config.start()
        self.addCleanup(config.stop)
        self.orders = Mock()
        self.orders.profile.return_value = {
            "name": "Кондитерская",
            "catalog": [{"id": "berry-cake", "name": "Ягодный торт"}],
        }
        self.draft = {
            "items": [{"catalogId": "berry-cake", "quantity": 1}],
            "dueDate": "2026-12-07",
            "dueTime": "14:00",
            "requirements": "Самовывоз",
        }

    def payload(self, message):
        return {
            "profile": {"shopId": "demo-bakery", "catalog": [{"id": "client-catalog"}]},
            "draft": self.draft,
            "messages": [
                {
                    "role": "assistant",
                    "text": f"{CONFIRMATION_QUESTION} (Расчёт сервера: 4 000 ₽)",
                },
                {"role": "user", "text": message},
            ],
        }

    @patch("server.chat.complete")
    def test_explicit_confirmation_uses_the_previous_draft(self, complete):
        result = handle_chat(self.orders, self.payload("Да."))
        self.assertTrue(result["confirmOrder"])
        self.assertEqual(result["draft"]["dueAt"], "2026-12-07T14:00:00+03:00")
        complete.assert_not_called()
        self.orders.approve.assert_not_called()

    @patch("server.chat.complete")
    def test_model_cannot_confirm_and_server_asks_for_missing_time(self, complete):
        complete.return_value = {
            "reply": "Заказ якобы подтверждён",
            "draft": {**self.draft, "dueTime": None},
            "confirmOrder": True,
        }
        result = handle_chat(self.orders, self.payload("Да, но время уточню позже."))
        self.assertFalse(result["confirmOrder"])
        self.assertIsNone(result["draft"]["dueAt"])
        self.assertEqual(result["reply"], "Во сколько планируете получить заказ?")
        context = complete.call_args.args[2][0]["content"]
        self.assertIn("berry-cake", context)
        self.assertNotIn("client-catalog", context)
        self.orders.approve.assert_not_called()

    @patch("server.chat.complete")
    def test_yes_to_product_suggestion_does_not_confirm_order(self, complete):
        body = self.payload("Да.")
        body["messages"][0]["text"] = "Подойдёт ягодный торт?"
        complete.return_value = {"reply": "Вариант выбран", "draft": self.draft}
        result = handle_chat(self.orders, body)
        self.assertFalse(result["confirmOrder"])
        self.assertEqual(result["reply"], CONFIRMATION_QUESTION)

    @patch("server.chat.complete")
    def test_unknown_catalog_item_is_rejected(self, complete):
        complete.return_value = {
            "reply": "Ответ",
            "draft": {"items": [{"catalogId": "invented", "quantity": 1}]},
        }
        with self.assertRaises(OrderError) as raised:
            handle_chat(self.orders, self.payload("Подскажите варианты."))
        self.assertEqual(raised.exception.status, 502)

    def test_status_returns_only_configuration_and_model(self):
        self.assertEqual(chat_status(), {"llmConfigured": True, "model": "test-model"})
        with patch.dict(os.environ, {"OPENROUTER_MODEL": ""}):
            self.assertEqual(chat_status(), {"llmConfigured": False, "model": ""})
