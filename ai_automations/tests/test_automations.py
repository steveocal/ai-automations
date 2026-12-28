from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestAiAutomations(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Jobs never run as the system user, so test as the administrator.
        cls.env = cls.env(user=cls.env.ref("base.user_admin"))
        cls.partner_model = cls.env["ir.model"]._get("res.partner")
        cls.partner = cls.env["res.partner"].create({
            "name": "Acme Corp",
            "email": "hello@acme.test",
            "comment": "Interested in infrared heating panels.",
        })

    def setUp(self):
        super().setUp()
        # The job queue commits after each job, which a test must not do.
        self.patch(type(self.env["ir.cron"]), "_commit_progress", lambda *args, **kwargs: float("inf"))

    def _make_action(self, **kwargs):
        vals = {
            "name": "Test AI Automation",
            "model_id": self.partner_model.id,
            "state": "ai_automation",
            "usage": "ir_actions_server",
            "ai_automation_instructions": "Summarise {record}",
            "ai_automation_output": "note",
            "ai_automation_run_as_id": self.env.user.id,
        }
        vals.update(kwargs)
        action = self.env["ir.actions.server"].create(vals)
        action.sudo().write({"ai_automation_approved_by_id": self.env.uid})  # these tests are about automatic runs
        return action

    def test_queue_and_run_ai_note(self):
        action = self._make_action()
        with patch.object(
            type(self.env["ai_automations.provider"]),
            "_run_prompt",
            return_value={"text": "Summary note", "html": "<p>Summary note</p>"},
        ):
            action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
            self.env["ai_automations.job"]._cron_run()

        job = self.env["ai_automations.job"].search([("action_id", "=", action.id)], limit=1)
        self.assertEqual(job.state, "done")
        self.assertEqual(job.mode, "ai")
        self.assertIn("Summary note", self.partner.message_ids.mapped("body")[0])

    def test_mode_column_accepts_actions_created_before_this_addon_loads(self):
        """Addons upgraded before this one insert server actions without knowing its fields."""
        self.env.cr.execute(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'ir_act_server' AND column_name = 'ai_automation_mode'"
        )
        self.assertEqual(self.env.cr.fetchone()[0], "YES")

    def test_empty_mode_means_ai(self):
        action = self._make_action(ai_automation_mode=False)
        with patch.object(
            type(self.env["ai_automations.provider"]),
            "_run_prompt",
            return_value={"text": "Summary note", "html": "<p>Summary note</p>"},
        ):
            action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
            self.env["ai_automations.job"]._cron_run()
        job = self.env["ai_automations.job"].search([("action_id", "=", action.id)], limit=1)
        self.assertEqual((job.state, job.mode), ("done", "ai"))
        with self.assertRaises(ValidationError):
            self._make_action(ai_automation_mode=False, ai_automation_instructions=" ")

    def test_domain_filter_skips_non_matching(self):
        action = self._make_action(ai_automation_domain="[('email', '=like', '%@vip.test')]")
        action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
        self.assertEqual(self.env["ai_automations.job"].search_count([("action_id", "=", action.id)]), 0)

    def test_write_to_field_and_python_mode(self):
        comment_field = self.env["ir.model.fields"]._get("res.partner", "comment")
        action = self._make_action(
            ai_automation_output="field",
            ai_automation_field_id=comment_field.id,
            ai_automation_mode="python",
            ai_automation_python_code="result = f'Partner: {record.name}'",
        )
        action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
        self.env["ai_automations.job"]._cron_run()

        job = self.env["ai_automations.job"].search([("action_id", "=", action.id)], limit=1)
        self.assertEqual(job.state, "done")
        self.assertEqual(job.mode, "python")
        self.assertIn("Partner: Acme Corp", self.partner.comment)

    def test_hybrid_python_calls_run_ai(self):
        comment_field = self.env["ir.model.fields"]._get("res.partner", "comment")
        action = self._make_action(
            ai_automation_output="field",
            ai_automation_field_id=comment_field.id,
            ai_automation_mode="python",
            ai_automation_python_code="summary = run_ai('Short summary')\nresult = f'{record.name}: {summary}'",
        )
        with patch.object(
            type(self.env["ai_automations.provider"]),
            "_run_prompt",
            return_value={"text": "VIP", "html": "<p>VIP</p>"},
        ):
            action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
            self.env["ai_automations.job"]._cron_run()

        self.assertIn("Acme Corp: VIP", self.partner.comment)

    def test_convert_to_python_feasible_and_not_feasible(self):
        action = self._make_action(ai_automation_instructions="Set comment to Partner name")
        with (
            patch.object(type(self.env["ai_automations.provider"]), "_is_configured", return_value=True),
            patch.object(
                type(self.env["ai_automations.provider"]),
                "_ask_json",
                return_value={
                    "feasible": True,
                    "reason": "Simple deterministic string formatting.",
                    "code": "result = record.name",
                },
            ),
        ):
            action.action_convert_to_python()
        self.assertEqual(action.ai_automation_mode, "python")
        self.assertEqual(action.ai_automation_conversion_status, "converted")
        self.assertEqual(action.ai_automation_python_code, "result = record.name")

        action2 = self._make_action(ai_automation_instructions="Summarise the conversation")
        with (
            patch.object(type(self.env["ai_automations.provider"]), "_is_configured", return_value=True),
            patch.object(
                type(self.env["ai_automations.provider"]),
                "_ask_json",
                return_value={
                    "feasible": False,
                    "reason": "Requires open-ended summarisation.",
                    "code": "",
                },
            ),
        ):
            action2.action_convert_to_python()
        self.assertEqual(action2.ai_automation_mode, "ai")
        self.assertEqual(action2.ai_automation_conversion_status, "not_feasible")

    def test_rejects_unsafe_python_import(self):
        action = self._make_action()
        with (
            patch.object(type(self.env["ai_automations.provider"]), "_is_configured", return_value=True),
            patch.object(
                type(self.env["ai_automations.provider"]),
                "_ask_json",
                return_value={"feasible": True, "reason": "bad", "code": "import os\nresult = 'x'"},
            ),
        ):
            action.action_convert_to_python()
        self.assertEqual(action.ai_automation_conversion_status, "failed")
        self.assertEqual(action.ai_automation_mode, "ai")

    def test_save_prompt_creates_action_and_rule(self):
        with (
            patch.object(type(self.env["ai_automations.provider"]), "_is_configured", return_value=True),
            patch.object(
                type(self.env["ai_automations.provider"]),
                "_ask_json",
                return_value={
                    "feasible": True,
                    "reason": "Deterministic.",
                    "code": "result = f'Welcome {record.name}'",
                },
            ),
        ):
            res = self.env["ai_automations.saver"].create_from_prompt(
                name="Welcome Note",
                model_name="res.partner",
                instructions="Post a welcome note with the partner name.",
                trigger="on_create",
                try_python=True,
            )
        self.assertTrue(res["server"].exists())
        self.assertTrue(res["automation"].exists())
        self.assertEqual(res["automation"].trigger, "on_create")
        self.assertEqual(res["server"].ai_automation_mode, "python")

    def test_seed_examples(self):
        self.env["ir.actions.server"]._seed_examples()
        seeded = self.env["ir.actions.server"].search([("ai_automation_example", "=", "contact_summary")])
        self.assertEqual(len(seeded), 1)

    def test_ai_action_calls_record_method(self):
        action = self._make_action(
            ai_automation_output="action",
            ai_automation_instructions="Archive the partner if requested.",
        )
        action.action_load_buttons()
        action.ai_automation_button_ids = self.env["ai_automations.button"].search(
            [("model_id", "=", self.partner_model.id), ("method", "=", "action_archive")]
        )
        action.action_approve_unattended()
        with patch.object(
            type(self.env["ai_automations.provider"]),
            "_run_prompt",
            return_value={
                "text": '{"method": "action_archive", "note": "Archived by AI"}',
                "html": '<p>{"method": "action_archive", "note": "Archived by AI"}</p>',
            },
        ):
            action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
            self.env["ai_automations.job"]._cron_run()

        job = self.env["ai_automations.job"].search([("action_id", "=", action.id)], limit=1)
        self.assertEqual(job.state, "done")
        self.assertFalse(self.partner.active)
        self.assertIn("Archived by AI", self.partner.message_ids.mapped("body")[0])

    def _run_button_action(self, action, method):
        answer = '{"method": "%s", "note": ""}' % method
        with patch.object(
            type(self.env["ai_automations.provider"]), "_run_prompt", return_value={"text": answer, "html": answer}
        ) as prompt:
            action.with_context(active_model="res.partner", active_ids=[self.partner.id]).run()
            self.env["ai_automations.job"]._cron_run()
        return self.env["ai_automations.job"].search([("action_id", "=", action.id)], limit=1), prompt

    def test_ai_presses_only_ticked_buttons(self):
        action = self._make_action(ai_automation_output="action")
        action.action_load_buttons()
        self.assertFalse(action.ai_automation_button_ids, "Finding buttons must not allow them")
        job, prompt = self._run_button_action(action, "action_archive")
        self.assertEqual(job.state, "failed")
        prompt.assert_not_called()
        self.assertTrue(self.partner.active)
        action.ai_automation_button_ids = self.env["ai_automations.button"].search(
            [("model_id", "=", self.partner_model.id), ("method", "=", "action_unarchive")]
        )
        action.action_approve_unattended()
        job, prompt = self._run_button_action(action, "action_archive")
        self.assertEqual(job.state, "failed")
        self.assertTrue(self.partner.active)

    def test_methods_that_are_not_buttons_cannot_be_listed(self):
        for method in ("unlink", "write", "sudo", "_compute_display_name", "no_such_method"):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.env["ai_automations.button"].create(
                    {"name": method, "method": method, "model_id": self.partner_model.id}
                )

    def test_button_action_is_never_converted_to_a_script(self):
        action = self._make_action(ai_automation_output="action")
        with patch.object(type(self.env["ai_automations.provider"]), "_is_configured", return_value=True):
            action.action_convert_to_python()
        self.assertEqual((action.ai_automation_mode, action.ai_automation_conversion_status), ("ai", "not_feasible"))
        with self.assertRaises(ValidationError):
            action.write({"ai_automation_mode": "python", "ai_automation_python_code": "record.action_archive()"})
