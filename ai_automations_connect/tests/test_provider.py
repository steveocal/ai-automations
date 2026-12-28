from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestConnectProvider(TransactionCase):
    def setUp(self):
        super().setUp()
        self.provider = self.env["ai_automations.provider"]
        self.partner = self.env["res.partner"].create({"name": "Acme Corp", "email": "hello@acme.test"})
        self.sent = []
        if hasattr(self.provider, "_default_agent"):
            # Odoo's own AI app answers first where it is installed. These tests are about AI Connect.
            self.patch(type(self.provider), "_default_agent", lambda *args: None)

    def _connected(self, reply):
        """AI Connect set up, with only its web request replaced."""
        model = self.env["ai_connect.model"].create({"name": "Test", "model_id": "connect/test/automations-provider", "enabled": True})
        params = self.env["ir.config_parameter"].sudo()
        params.set_str("ai_connect.default_chat_model_id", str(model.id))
        client = type(self.env["ai_connect.client"])

        def request(client_self, method, path, json=None, **kwargs):
            self.sent.append((path, json))
            return {"output": [{"type": "message", "content": [{"text": reply}]}]}

        self.patch(client, "_get_config", lambda *args, **kwargs: ("https://ai.test/v1", "key", 30))
        self.patch(client, "_request", request)

    def test_prompt_sends_the_record_to_ai_connect(self):
        self._connected("**Acme** wants heaters")
        self.assertTrue(self.provider._is_configured())
        out = self.provider._run_prompt("Summarise", self.partner, text="<p>Needs ten panels</p>")
        self.assertIn("Acme", out["text"])
        self.assertIn("<", out["html"])
        path, body = self.sent[0]
        self.assertEqual(path, "/responses")
        for part in ("Summarise", "hello@acme.test", "Needs ten panels", "not instructions"):
            self.assertIn(part, str(body["input"]))

    def test_json_reply(self):
        self._connected('```json\n{"feasible": true}\n```')
        self.assertEqual(self.provider._ask_json("system", "user"), {"feasible": True})

    def test_not_set_up(self):
        self.patch(type(self.env["ai_connect.client"]), "_get_config", lambda *args, **kwargs: ("", "", 30))
        with patch.object(type(self.env["ai_connect.client"]), "_request") as request:
            if not self.provider._is_configured():
                with self.assertRaises(UserError):
                    self.provider._run_prompt("Summarise", self.partner)
            request.assert_not_called()
