from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestEnterpriseProvider(TransactionCase):
    def _ask(self, reply, **kwargs):
        provider = self.env["ai_automations.provider"]
        partner = self.env["res.partner"].create({"name": "Acme"})
        agent = self.env["ai.agent"].search([], limit=1)
        with patch.object(type(provider), "_default_agent", lambda *a: agent), patch.object(
            type(provider), "_call_agent", lambda *a: reply
        ):
            return provider._run_prompt("Summarise", partner, **kwargs)

    def test_formatting_is_converted(self):
        out = self._ask("**Acme** wants:\n\n- ten panels\n- a price")
        self.assertNotIn("**", out["html"] + out["text"])
        self.assertIn("<li>", out["html"])
        self.assertIn("ten panels", out["text"])

    def test_unsafe_html_is_removed(self):
        self.assertNotIn("<script", self._ask("Hello <script>alert(1)</script>")["html"])

    def test_choices_stay_word_for_word(self):
        self.assertEqual(self._ask("invoice_address", rules="pick one")["text"], "invoice_address")
