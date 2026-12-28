from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, new_test_user, tagged

from odoo.addons.ai_automations.models.action_run import only_returns_a_value


@tagged("post_install", "-at_install")
class TestRunsByHand(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, "ai_hand", groups="base.group_user,base.group_partner_manager")
        cls.other = new_test_user(cls.env, "ai_other", groups="base.group_user,base.group_partner_manager")
        cls.model = cls.env["ir.model"]._get("res.partner")
        cls.partners = cls.env["res.partner"].create([{"name": f"Customer {n}", "function": f"Old {n}"} for n in range(3)])

    def setUp(self):
        super().setUp()
        self.patch(type(self.env["ir.cron"]), "_commit_progress", lambda *args, **kwargs: float("inf"))
        self.reply = "New"
        provider = type(self.env["ai_automations.provider"])
        self.patch(provider, "_run_prompt", lambda *args, **kwargs: {"text": self.reply, "html": f"<p>{self.reply}</p>"})

    def _action(self, **vals):
        field = vals.pop("field", None)
        if field:
            vals.update(
                ai_automation_output="field",
                ai_automation_field_id=self.env["ir.model.fields"]._get("res.partner", field).id,
            )
        return self.env["ir.actions.server"].create({
            "name": "By hand",
            "model_id": self.model.id,
            "state": "ai_automation",
            "ai_automation_instructions": "Do it",
            **vals,
        })

    def _run(self, action, records=None, user=None):
        records = self.partners if records is None else records
        result = action.with_user(user or self.user).with_context(
            active_model="res.partner", active_ids=records.ids, ai_automations_by_hand=True
        ).run()
        self.assertEqual(result["res_model"], "ai_automations.run")
        return self.env["ai_automations.run"].with_user(user or self.user).browse(result["res_id"])

    def test_preview_changes_nothing_then_applies_only_ticked(self):
        run = self._run(self._action(field="function"))
        self.assertEqual(run.state, "ready")
        self.assertEqual(self.partners.mapped("function"), ["Old 0", "Old 1", "Old 2"])
        self.assertEqual(run.line_ids.mapped("current"), ["Old 0", "Old 1", "Old 2"])
        run.write({"line_ids": [
            (1, run.line_ids[0].id, {"selected": False}),
            (1, run.line_ids[1].id, {"proposed": "Edited"}),
        ]})
        run.action_apply()
        self.assertEqual(self.partners.mapped("function"), ["Old 0", "Edited", "New"])
        self.assertEqual(run.line_ids.mapped("state"), ["skipped", "applied", "applied"])
        with self.assertRaises(UserError):
            run.action_apply()

    def test_undo_restores_unless_changed_since(self):
        run = self._run(self._action(field="function"))
        run.action_apply()
        self.partners[1].function = "Changed later"
        run.action_undo()
        self.assertEqual(self.partners.mapped("function"), ["Old 0", "Changed later", "Old 2"])
        self.assertEqual(run.line_ids.mapped("state"), ["undone", "applied", "undone"])
        self.assertIn("Not undone", run.line_ids[1].message)

    def test_undo_restores_an_empty_field(self):
        self.partners[0].function = False
        run = self._run(self._action(field="function"), self.partners[0])
        run.action_apply()
        run.action_undo()
        self.assertFalse(self.partners[0].function)
        self.assertEqual(run.state, "undone")

    def test_record_changed_since_preview_is_left_alone(self):
        run = self._run(self._action(field="function"))
        self.partners[0].function = "Someone else"
        run.action_apply()
        self.assertEqual(self.partners[0].function, "Someone else")
        self.assertEqual(run.line_ids[0].state, "skipped")

    def test_html_field(self):
        self.partners[0].comment = "<p>Before</p>"
        run = self._run(self._action(field="comment"), self.partners[0])
        self.assertIn("Before", self.partners[0].comment)
        run.action_apply()
        self.assertIn("New", self.partners[0].comment)
        run.action_undo()
        self.assertIn("Before", self.partners[0].comment)

    def test_selection_edit_must_be_an_option(self):
        options = dict(self.env["res.partner"]._fields["type"]._description_selection(self.env))
        self.reply = options["invoice"]
        run = self._run(self._action(field="type"), self.partners[:2])
        run.line_ids[0].proposed = "Nonsense"
        run.action_apply()
        self.assertEqual(run.line_ids.mapped("state"), ["failed", "applied"])
        self.assertEqual(self.partners[1].type, "invoice")

    def test_note_and_undo(self):
        run = self._run(self._action(), self.partners[0])
        before = self.partners[0].message_ids
        run.action_apply()
        note = self.partners[0].message_ids - before
        self.assertIn("New", note.body)
        self.assertEqual(note.author_id, self.user.partner_id)
        run.action_undo()
        self.assertFalse(note.exists())

    def test_button(self):
        self.reply = '{"method": "action_archive", "note": "Closed"}'
        action = self._action(ai_automation_output="action")
        action.action_load_buttons()
        action.ai_automation_button_ids = self.env["ai_automations.button"].search(
            [("model_id", "=", self.model.id), ("method", "=", "action_archive")]
        )
        run = self._run(action, self.partners[:2])
        self.assertFalse(any(run.line_ids.mapped("selected")), "What can't be undone starts unticked")
        self.assertTrue(self.partners[0].active)
        run.line_ids[0].selected = True
        run.action_apply()
        self.assertEqual(self.partners[:2].mapped("active"), [False, True])
        self.assertFalse(run.can_undo)

    def test_button_no_longer_allowed_is_refused(self):
        self.reply = '{"method": "action_archive"}'
        action = self._action(ai_automation_output="action")
        action.action_load_buttons()
        action.ai_automation_button_ids = self.env["ai_automations.button"].search(
            [("model_id", "=", self.model.id), ("method", "=", "action_archive")]
        )
        run = self._run(action, self.partners[0])
        run.line_ids.selected = True
        action.ai_automation_button_ids = False
        run.action_apply()
        self.assertEqual(run.line_ids.state, "failed")
        self.assertTrue(self.partners[0].active)

    def test_scripts(self):
        value = self._action(
            field="function", ai_automation_mode="python", ai_automation_python_code="result = record.name.upper()"
        )
        run = self._run(value, self.partners[0])
        self.assertEqual(run.line_ids.proposed, "CUSTOMER 0")
        direct = self._action(ai_automation_mode="python", ai_automation_python_code="record.write({'function': 'Direct'})")
        run = self._run(direct, self.partners[0])
        self.assertEqual((run.line_ids.kind, run.line_ids.selected), ("script", False))
        self.assertEqual(self.partners[0].function, "Old 0")
        run.line_ids.selected = True
        run.action_apply()
        self.assertEqual(self.partners[0].function, "Direct")

    def test_which_scripts_can_be_previewed(self):
        for code in (
            "result = record.name.upper()",
            "total = sum(records.mapped('color'))\nresult = str(total)",
            "result = run_ai('Summarise', text=text)",
            "result = str(max(records.filtered(lambda r: r.color > 1).mapped('color')))",
        ):
            self.assertTrue(only_returns_a_value(code), code)
        for code in (
            "record.write({'name': 'x'})\nresult = 'x'",
            "record.name = 'x'\nresult = 'x'",
            "record['name'] = 'x'\nresult = 'x'",
            "record.action_archive()\nresult = 'x'",
            "for record.name in ['x']:\n    pass\nresult = 'x'",
            "[0 for record.name in ['x']]\nresult = 'x'",
            "str = record.unlink\nstr()\nresult = 'x'",
            "result = record.mapped('unlink')",
            "record.filtered(record.unlink)\nresult = 'x'",
            "result = list(map(env['res.partner'].create, [{'name': 'x'}]))",
            "f = record.unlink\nresult = max([1], key=f)",
            "result = sorted([1], key=record.sudo().unlink)",
            "x = 1",
            "result = (",
        ):
            self.assertFalse(only_returns_a_value(code), code)

    def test_many_records_are_worked_out_in_the_background(self):
        partners = self.env["res.partner"].create([{"name": f"Many {n}"} for n in range(5)])
        run = self._run(self._action(field="function"), partners)
        self.assertEqual((run.state, run.waiting_count), ("preparing", 5))
        with self.assertRaises(UserError):
            run.action_apply()
        self.env["ai_automations.run"]._cron_prepare()
        self.assertEqual((run.state, run.waiting_count), ("ready", 0))

    def test_one_failure_does_not_stop_the_others(self):
        calls = []

        def answer(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise UserError("AI is busy")
            return {"text": "New", "html": "<p>New</p>"}

        self.patch(type(self.env["ai_automations.provider"]), "_run_prompt", answer)
        run = self._run(self._action(field="function"))
        self.assertEqual(run.line_ids.mapped("state"), ["failed", "ready", "ready"])
        self.assertEqual(run.line_ids[0].record_name, "Customer 0")
        run.line_ids[1].proposed = "Edited"
        run.action_retry()
        self.assertEqual(run.line_ids.mapped("state"), ["ready", "ready", "ready"])
        self.assertEqual(run.line_ids[1].proposed, "Edited")
        self.assertFalse(run.can_retry)

    def test_own_rights_only(self):
        run = self._run(self._action(field="function"))
        with self.assertRaises(AccessError):
            run.with_user(self.other).action_apply()
        with self.assertRaises(AccessError):
            run.with_user(self.other).line_ids[0].selected = False
        with self.assertRaises(AccessError):
            run.line_ids[0].write({"res_id": self.partners[1].id})
        with self.assertRaises(AccessError):
            run.write({"state": "done"})
        self.user.write({"group_ids": [(3, self.env.ref("base.group_partner_manager").id)]})
        run.action_apply()
        self.assertEqual(set(run.line_ids.mapped("state")), {"failed"})
        self.assertEqual(self.partners[0].function, "Old 0")

    def test_result_does_not_start_a_rule_on_the_same_action(self):
        action = self._action(field="function")
        self.env["base.automation"].create({
            "name": "On update", "model_id": self.model.id, "trigger": "on_create_or_write", "action_server_ids": [(4, action.id)],
        })
        action.action_approve_unattended()
        self._run(action, self.partners[0]).action_apply()
        self.assertFalse(self.env["ai_automations.job"].search([("action_id", "=", action.id)]))

    def _unattended(self, action, records=None):
        records = self.partners if records is None else records
        action.with_context(active_model="res.partner", active_ids=records.ids).run()
        return self.env["ai_automations.job"].search_count([("action_id", "=", action.id)])

    def test_automatic_runs_need_approval_and_lose_it_when_changed(self):
        action = self._action(field="function")
        self.assertEqual(self._unattended(action), 0)
        self.assertTrue(action.ai_automation_stopped)
        action.action_approve_unattended()
        self.assertFalse(action.ai_automation_stopped)
        action.name = "Renamed"
        self.assertTrue(action.ai_automation_approved_by_id)
        self.assertEqual(self._unattended(action), 3)
        action.ai_automation_instructions = "Do something else"
        self.assertFalse(action.ai_automation_approved_by_id)
        admin = self.env.ref("base.user_admin")
        with self.assertRaises(AccessError):
            action.with_user(admin).write({"ai_automation_approved_by_id": admin.id})
        with self.assertRaises(AccessError):
            action.with_user(self.user).action_approve_unattended()

    def test_daily_limit(self):
        action = self._action(field="function", ai_automation_daily_limit=2)
        action.action_approve_unattended()
        self.assertEqual(self._unattended(action), 2)
        self.assertIn("limit", action.ai_automation_stopped)
        self.env["ai_automations.job"].search([("action_id", "=", action.id)]).write({"state": "done"})
        self.assertEqual(self._unattended(action), 2)

    def test_automation_rule_never_opens_a_preview(self):
        action = self._action(field="function").with_context(__action_done={})
        with patch("odoo.addons.ai_automations.models.ir_actions_server.request", new=MagicMock()) as request:
            request.httprequest.path = "/web/action/run"
            self.assertFalse(action._ai_automation_by_hand())
            self.assertTrue(action.with_context({})._ai_automation_by_hand())
