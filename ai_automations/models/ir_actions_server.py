"""AI automation server actions: run AI prompts or compiled Python scripts on Odoo records."""

import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import request
from odoo.tools.safe_eval import safe_eval

_logger = logging.getLogger(__name__)

# Changing any of these changes what the action does, so automatic runs need approving again.
REVIEWED_FIELDS = {
    "model_id", "state", "ai_automation_instructions", "ai_automation_text_field_id", "ai_automation_output",
    "ai_automation_field_id", "ai_automation_domain", "ai_automation_run_as_id", "ai_automation_mode",
    "ai_automation_python_code", "ai_automation_button_ids", "ai_automation_daily_limit",
}
APPROVAL_FIELDS = {"ai_automation_approved_by_id", "ai_automation_approved_at", "ai_automation_stopped"}

TEXT_TYPES = ("char", "text", "html")
OUTPUT_TYPES = TEXT_TYPES + ("selection",)
SEEDED_PARAM = "ai_automations.seeded_examples"

# Example AI automations, added once each for installed apps (see _seed_examples).
# None is attached to an Action menu or automation rule until an administrator enables it.
EXAMPLES = [
    {
        "code": "lead_summary",
        "name": "Summarise the enquiry",
        "model": "crm.lead",
        "text_field": "description",
        "output": "note",
        "instructions": (
            "Summarise what the customer is asking for in up to three bullet points (what, where, how "
            "many, by when, if known). Then one line: the next thing we should do. If the request is "
            "unclear, say what we need to ask them."
        ),
    },
    {
        "code": "lead_priority",
        "name": "Rate the lead's priority",
        "model": "crm.lead",
        "text_field": "description",
        "output": "field",
        "field": "priority",
        "instructions": (
            "Rate how promising this lead is from what they wrote and the record's details: a clear "
            "need, a size or budget, a timescale and contact details make it higher; a vague or "
            "very small enquiry makes it lower."
        ),
    },
    {
        "code": "quotation_check",
        "name": "Check the quotation before sending",
        "model": "sale.order",
        "output": "note",
        "instructions": (
            "Check this quotation before it goes to the customer. List only real problems, each in one "
            "line: missing or odd quantities, prices or discounts, lines that don't fit what the customer "
            "asked for in the messages, a missing delivery address, customer reference or expiry date. "
            "If nothing is wrong, reply 'No problems found.'"
        ),
    },
    {
        "code": "product_description",
        "name": "Write the sales description",
        "model": "product.template",
        "output": "field",
        "field": "description_sale",
        "instructions": (
            "Write the product's sales description, as printed on quotations: two or three plain "
            "sentences on what it is and its key specifications, from the record's details only. No "
            "prices, no marketing superlatives."
        ),
    },
    {
        "code": "ticket_reply",
        "name": "Draft a reply to the ticket",
        "model": "helpdesk.ticket",
        "text_field": "description",
        "output": "note",
        "instructions": (
            "Draft a short, friendly reply to the customer that answers their question or says what "
            "happens next. Use [placeholders] for anything we don't know yet. Sign off as {user}, "
            "{company}."
        ),
    },
    {
        "code": "contact_summary",
        "name": "Summarise the contact",
        "model": "res.partner",
        "output": "note",
        "instructions": (
            "Summarise this contact for a colleague who is about to call them: who they are, what they "
            "have bought or asked about recently, anything open or promised, in up to five bullet points. "
            "Use only what is on record; leave out settings such as language or currency, and where there "
            "is nothing to say, say so plainly (no [placeholders])."
        ),
    },
]


class IrActionsServer(models.Model):
    _inherit = "ir.actions.server"

    state = fields.Selection(
        selection_add=[("ai_automation", "AI automation")],
        ondelete={"ai_automation": "cascade"},
    )
    ai_automation_instructions = fields.Text(
        string="Instructions",
        help="What AI (or the converted Python script) should do with each record. "
             "Placeholders: {text} (the field below), {record}, {user}, {company}, {today}.",
    )
    ai_automation_text_field_id = fields.Many2one(
        "ir.model.fields",
        string="Text from",
        ondelete="cascade",
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('char', 'text', 'html'))]",
        help="The record's text the action works on ({text}), e.g. the description. Empty: the record's details only.",
    )
    ai_automation_output = fields.Selection(
        [
            ("note", "Post as a note"),
            ("field", "Write to a field"),
            ("action", "Run record action / button"),
        ],
        string="Result",
        default="note",
        help="Note: an internal note in the record's chatter. Field: replaces the field's content; "
             "for a selection field AI picks one of its options. Record action: lets AI call a button "
             "or action method on the record (such as action_confirm or action_post).",
    )
    ai_automation_field_id = fields.Many2one(
        "ir.model.fields",
        string="Write to",
        ondelete="cascade",
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('char', 'text', 'html', 'selection')), "
               "('readonly', '=', False)]",
        help="A text field, or a selection field: AI is given its options and must answer with one of them.",
    )
    ai_automation_button_ids = fields.Many2many(
        "ai_automations.button",
        "ai_automations_action_button_rel",
        "action_id",
        "button_id",
        string="Allowed buttons",
        domain="[('model_id', '=', model_id)]",
        help="The only buttons AI may press. With none ticked, it can't press any.",
    )
    ai_automation_domain = fields.Char(
        string="Apply to",
        default="[]",
        help="Only records that match this filter; empty or [] applies to every record.",
    )
    ai_automation_run_as_id = fields.Many2one(
        "res.users",
        string="Run as",
        default=lambda self: self.env.user,
        ondelete="set null",
        domain=[("share", "=", False)],
        help="Whose access rights are used when the action is not started by a user (e.g. a schedule or incoming email).",
    )
    ai_automation_mode = fields.Selection(
        [("ai", "AI prompt"), ("python", "Python script")],
        string="Execution mode",
        default="ai",
        # Not required=True: a NOT NULL column here breaks the upgrade of any addon that loads before this
        # one and creates a server action or scheduled job. The form view requires it; empty means "ai".
        help="AI prompt runs the instructions with the AI model. Python script runs the generated deterministic "
             "Python code in Odoo's safe_eval sandbox (which can also invoke run_ai(...) for hybrid steps).",
    )
    ai_automation_python_code = fields.Text(
        string="Python script",
        help="Python code executed in Odoo's safe_eval sandbox with `record`, `env`, `user`, `Command`, and `run_ai`. "
             "Assign `result` to write to the target field or post a note, or update `record` directly.",
    )
    ai_automation_conversion_status = fields.Selection(
        [
            ("not_checked", "Not checked"),
            ("converted", "Converted to Python"),
            ("not_feasible", "Requires AI"),
            ("failed", "Conversion failed"),
        ],
        string="Python conversion",
        default="not_checked",
        readonly=True,
        copy=False,
    )
    ai_automation_conversion_note = fields.Text(
        string="Conversion note",
        readonly=True,
        copy=False,
    )
    ai_automation_example = fields.Char(
        readonly=True,
        copy=False,
        help="Set on the example automations this module adds (see _seed_examples).",
    )
    ai_automation_approved_by_id = fields.Many2one(
        "res.users", string="Automatic runs approved by", readonly=True, copy=False, ondelete="set null"
    )
    ai_automation_approved_at = fields.Datetime(string="Approved on", readonly=True, copy=False)
    ai_automation_daily_limit = fields.Integer(
        string="Automatic runs per day",
        default=200,
        help="The most records it may work on in 24 hours when nobody is watching. 0 means no limit.",
    )
    ai_automation_stopped = fields.Char(string="Automatic run stopped", readonly=True, copy=False)
    ai_automation_job_ids = fields.One2many("ai_automations.job", "action_id", string="Runs")
    ai_automation_job_count = fields.Integer(compute="_compute_ai_automation_job_count", string="Run count")

    def _compute_ai_automation_job_count(self):
        counts = dict(
            self.env["ai_automations.job"]._read_group(
                [("action_id", "in", self.ids)], ["action_id"], ["__count"]
            )
        )
        for action in self:
            action.ai_automation_job_count = counts.get(action, 0)

    def _ai_automation_domain(self):
        """Return the Apply to filter as a domain ([] for every record)."""
        self.ensure_one()
        text = (self.ai_automation_domain or "").strip()
        if not text or text == "[]":
            return []
        domain = safe_eval(text, self._get_eval_context(self))
        if not isinstance(domain, (list, tuple)):
            raise ValidationError(_("%s: the Apply to filter is not a domain.", self.name))
        return list(domain)

    @api.constrains(
        "state",
        "ai_automation_instructions",
        "ai_automation_output",
        "ai_automation_field_id",
        "model_id",
        "ai_automation_domain",
        "ai_automation_mode",
        "ai_automation_python_code",
        "ai_automation_button_ids",
    )
    def _check_ai_automation(self):
        for action in self.filtered(lambda a: a.state == "ai_automation"):
            try:
                domain = action._ai_automation_domain()
                if domain and action.model_id.model in self.env:
                    self.env[action.model_id.model].search_count(domain, limit=1)
            except Exception as e:
                raise ValidationError(
                    _("%(action)s: the Apply to filter can't be used: %(error)s", action=action.name, error=e)
                ) from None
            if (action.ai_automation_mode or "ai") == "ai" and not (action.ai_automation_instructions or "").strip():
                raise ValidationError(_("%s: write the AI instructions.", action.name))
            if action.ai_automation_mode == "python" and not (action.ai_automation_python_code or "").strip():
                raise ValidationError(_("%s: Python mode requires a Python script.", action.name))
            if action.ai_automation_output == "field" and not action.ai_automation_field_id:
                raise ValidationError(_("%s: choose the field to write the result to.", action.name))
            if action.ai_automation_output == "field" and action.ai_automation_field_id.ttype not in OUTPUT_TYPES:
                raise ValidationError(_("%s: AI automations can write to text and selection fields only.", action.name))
            if action.ai_automation_output == "action" and action.ai_automation_mode == "python":
                raise ValidationError(
                    _("%s: choosing between buttons needs AI. A Python script could press any button.", action.name)
                )
            if action.ai_automation_button_ids.model_id - action.model_id:
                raise ValidationError(_("%s: an allowed button belongs to another model.", action.name))
            model = self.env[action.model_id.model] if action.model_id.model in self.env else None
            if action.ai_automation_output == "note" and model is not None and not hasattr(model, "message_post"):
                raise ValidationError(
                    _(
                        "%(action)s: %(model)s records have no chatter; write the result to a field instead.",
                        action=action.name,
                        model=action.model_id.name,
                    )
                )

    # ---- approval of runs nobody watches

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su and any(APPROVAL_FIELDS & set(vals) for vals in vals_list):
            raise AccessError(_("Approve automatic runs with the button on the action."))
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su and APPROVAL_FIELDS & set(vals):
            raise AccessError(_("Approve automatic runs with the button on the action."))
        reviewed = REVIEWED_FIELDS & set(vals)
        approved = self.filtered("ai_automation_approved_by_id") if reviewed else self.browse()
        before = {action.id: [action[name] for name in sorted(reviewed)] for action in approved}
        result = super().write(vals)
        changed = approved.filtered(lambda a: before[a.id] != [a[name] for name in sorted(reviewed)])
        if changed:
            changed.sudo().write({"ai_automation_approved_by_id": False, "ai_automation_approved_at": False})
        return result

    def action_approve_unattended(self):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only an administrator can approve automatic runs."))
        for action in self:
            if action.ai_automation_output == "action" and not action.ai_automation_button_ids:
                raise UserError(_("Tick the buttons AI may press first."))
        self.sudo().write({
            "ai_automation_approved_by_id": self.env.uid,
            "ai_automation_approved_at": fields.Datetime.now(),
            "ai_automation_stopped": False,
        })
        return True

    def action_withdraw_approval(self):
        self.check_access("write")
        self.sudo().write({"ai_automation_approved_by_id": False, "ai_automation_approved_at": False})
        return True

    def _ai_automation_may_run_unattended(self, records):
        """The records an automatic run may work on now. Says on the action why any were left out."""
        self.ensure_one()
        action = self.sudo()
        reason = ""
        if not action.ai_automation_approved_by_id:
            records, reason = records.browse(), _("An administrator has to approve automatic runs first.")
        elif action.ai_automation_daily_limit > 0:
            since = fields.Datetime.subtract(fields.Datetime.now(), days=1)
            used = self.env["ai_automations.job"].sudo().search_count(
                [("action_id", "=", action.id), ("create_date", ">=", since)]
            )
            left = max(action.ai_automation_daily_limit - used, 0)
            if len(records) > left:
                records, reason = records[:left], _("The daily limit was reached, so some records were left out.")
        if reason and action.ai_automation_stopped != reason:
            action.write({"ai_automation_stopped": reason})
        return records

    @api.model
    def _ai_automation_by_hand(self):
        """Whether a person started this from a menu or button, so they can check the results first."""
        if "ai_automations_by_hand" in self.env.context:
            return self.env.context["ai_automations_by_hand"]
        if "__action_done" in self.env.context or not request:
            return False  # an automation rule or a schedule
        return request.httprequest.path.startswith("/web/action/run") and self.env.user._is_internal()

    def _run_action_ai_automation_multi(self, eval_context=None):
        """Queue one background job per matching record (`ai_automations.job`)."""
        if self.env.context.get("ai_automations_from_job"):
            return False  # a result written by a job must not start the same rule again
        records = (eval_context or {}).get("records") or (eval_context or {}).get("record")
        if not records:
            ids = self.env.context.get("active_ids") or (
                [self.env.context["active_id"]] if self.env.context.get("active_id") else []
            )
            records = self.env[self.model_name].browse(ids)
        domain = self._ai_automation_domain()
        if domain and records:
            records = records.filtered_domain(domain)
        if not records:
            return False
        if self._ai_automation_by_hand():
            return self.env["ai_automations.run"].with_user(self.env.uid)._start(self, records.with_user(self.env.uid))
        records = self._ai_automation_may_run_unattended(records)
        if not records:
            return False
        count = self.env["ai_automations.job"]._queue(self, records)
        if count and not self.env.context.get("__action_done"):
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "type": "info",
                    "message": _(
                        "Automation queued for %s record(s): the result will be ready in a few seconds.",
                        count,
                    ),
                    "next": {"type": "ir.actions.act_window_close"},
                },
            }
        return False

    def action_load_buttons(self):
        """List the buttons of the model's form under Allowed buttons. Nothing is ticked."""
        self.ensure_one()
        self.env["ai_automations.button"]._load_for(self.model_id)
        return True

    def action_convert_to_python(self):
        """Attempt to convert this AI automation into a deterministic/hybrid Python script."""
        converter = self.env["ai_automations.python_converter"]
        for action in self.filtered(lambda a: a.state == "ai_automation"):
            converter._convert_action(action)
        return True

    def action_switch_to_ai(self):
        """Switch execution mode back to the AI prompt."""
        self.write({"ai_automation_mode": "ai"})
        return True

    def action_view_jobs(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("ai_automations.ai_automations_job_action")
        action["domain"] = [("action_id", "=", self.id)]
        action["context"] = {"default_action_id": self.id}
        return action

    # ---- examples

    @api.model
    def _seed_examples(self):
        """Add the shipped example automations whose app is installed, once each."""
        params = self.env["ir.config_parameter"].sudo()
        seeded = set(filter(None, params.get_str(SEEDED_PARAM).split(",")))
        seeded |= set(
            self.with_context(active_test=False)
            .search([("ai_automation_example", "!=", False)])
            .mapped("ai_automation_example")
        )
        admin = self.env.ref("base.user_admin", raise_if_not_found=False)
        for spec in EXAMPLES:
            if spec["code"] in seeded or spec["model"] not in self.env:
                continue
            model_fields = self.env[spec["model"]]._fields
            if any(name and name not in model_fields for name in (spec.get("field"), spec.get("text_field"))):
                continue
            try:
                with self.env.cr.savepoint():
                    get_field = self.env["ir.model.fields"]._get
                    self.create({
                        "name": spec["name"],
                        "model_id": self.env["ir.model"]._get_id(spec["model"]),
                        "state": "ai_automation",
                        "usage": "ir_actions_server",
                        "ai_automation_instructions": spec["instructions"],
                        "ai_automation_text_field_id": spec.get("text_field")
                        and get_field(spec["model"], spec["text_field"]).id,
                        "ai_automation_output": spec["output"],
                        "ai_automation_field_id": spec.get("field") and get_field(spec["model"], spec["field"]).id,
                        "ai_automation_run_as_id": admin.id if admin and admin.active else False,
                        "ai_automation_example": spec["code"],
                    })
                seeded.add(spec["code"])
            except Exception:
                _logger.warning("ai_automations: example automation %s not created", spec["code"], exc_info=True)
        params.set_str(SEEDED_PARAM, ",".join(sorted(seeded)))
