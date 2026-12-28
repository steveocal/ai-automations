"""Create AI automations from saved prompts or chat requests, with optional base.automation rules."""

from odoo import _, api, fields, models
from odoo.exceptions import UserError

TRIGGER_SELECTION = [
    ("manual", "Manual (Action menu / on demand)"),
    ("on_create", "On creation"),
    ("on_write", "On update"),
    ("on_create_or_write", "On creation & update"),
    ("on_time", "Scheduled (recurring)"),
]


class AiAutomationsSaver(models.AbstractModel):
    _name = "ai_automations.saver"
    _description = "Save Prompt as AI Automation"

    @api.model
    def create_from_prompt(
        self,
        name,
        model_name,
        instructions,
        output="note",
        field_name=None,
        text_field_name=None,
        domain="[]",
        trigger="manual",
        interval_number=1,
        interval_type="days",
        run_as_id=None,
        try_python=True,
    ):
        """Create an AI automation server action (and optional base.automation rule) from a prompt."""
        if model_name not in self.env:
            raise UserError(_("Unknown model: %s", model_name))
        ir_model = self.env["ir.model"]._get(model_name)
        get_field = self.env["ir.model.fields"]._get

        text_field = get_field(model_name, text_field_name) if text_field_name else False
        target_field = get_field(model_name, field_name) if (output == "field" and field_name) else False
        if output == "field" and not target_field:
            raise UserError(_("Target field %s not found on %s.", field_name, model_name))

        server_vals = {
            "name": name,
            "model_id": ir_model.id,
            "state": "ai_automation",
            "usage": "ir_actions_server",
            "ai_automation_instructions": instructions,
            "ai_automation_text_field_id": text_field.id if text_field else False,
            "ai_automation_output": output,
            "ai_automation_field_id": target_field.id if target_field else False,
            "ai_automation_domain": domain or "[]",
            "ai_automation_run_as_id": run_as_id or self.env.user.id,
        }
        if trigger == "manual":
            server_vals["binding_model_id"] = ir_model.id

        server = self.env["ir.actions.server"].create(server_vals)
        if output == "action":
            server.action_load_buttons()  # so an administrator can tick the allowed ones

        automation = self.env["base.automation"]
        if trigger and trigger != "manual":
            rule_vals = {
                "name": name,
                "model_id": ir_model.id,
                "trigger": trigger,
                "filter_domain": domain if domain and domain != "[]" else False,
                "action_server_ids": [(4, server.id)],
            }
            if trigger == "on_time":
                rule_vals.update({
                    "trg_date_range": interval_number or 1,
                    "trg_date_range_type": interval_type or "days",
                })
            automation = self.env["base.automation"].create(rule_vals)

        if try_python and self.env["ai_automations.provider"]._is_configured():
            self.env["ai_automations.python_converter"]._convert_action(server)

        return {"server": server, "automation": automation}


class AiAutomationsSaveWizard(models.TransientModel):
    _name = "ai_automations.save_wizard"
    _description = "Save Prompt as Automation Wizard"

    name = fields.Char(string="Automation name", required=True)
    model_id = fields.Many2one("ir.model", string="Model", required=True, ondelete="cascade")
    model_name = fields.Char(related="model_id.model", readonly=True)
    instructions = fields.Text(string="Prompt / Instructions", required=True)
    text_field_id = fields.Many2one(
        "ir.model.fields",
        string="Text from",
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('char', 'text', 'html'))]",
    )
    output = fields.Selection(
        [
            ("note", "Post as a note"),
            ("field", "Write to a field"),
            ("action", "Run record action / button"),
        ],
        string="Result",
        default="note",
        required=True,
    )
    field_id = fields.Many2one(
        "ir.model.fields",
        string="Write to",
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('char', 'text', 'html', 'selection')), "
               "('readonly', '=', False)]",
    )
    domain = fields.Char(string="Apply to", default="[]")
    trigger = fields.Selection(TRIGGER_SELECTION, string="When to run", default="manual", required=True)
    interval_number = fields.Integer(string="Every", default=1)
    interval_type = fields.Selection(
        [("minutes", "Minutes"), ("hours", "Hours"), ("days", "Days"), ("months", "Months")],
        string="Unit",
        default="days",
    )
    try_python = fields.Boolean(
        string="Try converting to Python script",
        default=True,
        help="Have AI evaluate whether this automation can run as a fast deterministic Python script.",
    )

    def action_create_automation(self):
        self.ensure_one()
        res = self.env["ai_automations.saver"].create_from_prompt(
            name=self.name,
            model_name=self.model_id.model,
            instructions=self.instructions,
            output=self.output,
            field_name=self.field_id.name if self.field_id else None,
            text_field_name=self.text_field_id.name if self.text_field_id else None,
            domain=self.domain or "[]",
            trigger=self.trigger,
            interval_number=self.interval_number,
            interval_type=self.interval_type,
            try_python=self.try_python,
        )
        server = res["server"]
        return {
            "type": "ir.actions.act_window",
            "res_model": "ir.actions.server",
            "res_id": server.id,
            "views": [(False, "form")],
            "target": "current",
        }
