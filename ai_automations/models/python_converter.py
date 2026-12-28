"""AI-to-Python converter: evaluates whether an AI automation can run as a Python script and generates it."""

import ast
import json
import logging

from odoo import _, api, models

_logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You convert Odoo AI automation instructions into safe_eval Python scripts for Odoo 20.

Available variables in the script:
- `record`: single browse record of the target model (guaranteed to exist)
- `records`: same as `record`
- `env`: Odoo Environment (running as the configured Run-as user)
- `model`: `env[record._name]`
- `uid`, `user`: current user id and res.users record
- `text`: plain-text string extracted from the configured source field (or "")
- `time`, `datetime`, `dateutil`, `relativedelta`, `Command`, `UserError`
- `run_ai(prompt, target_record=None, text="", rules=None)`: optional helper that calls the AI model and returns a plain-text string. Use this ONLY when a sub-step genuinely needs LLM judgment inside an otherwise deterministic workflow.
- `result`: assign a string (or Markup) to `result` if you want the automation runner to automatically write it to the configured output field or post it as an internal note. If you mutate `record` or call `record.message_post(...)` yourself, leave `result = None`.

Rules for `safe_eval` in Odoo:
- NO `import` statements, NO `def` / `class` unless simple, NO double-underscore attributes (`__...__`), NO `open`/`eval`/`exec`.
- Keep the code concise, readable, and idiomatic Odoo Python.

Decide if the instruction is feasible as a Python script:
- `feasible: true` if the logic is deterministic (checking fields, computing values, filtering/updating records, formatting text) OR a hybrid script where Python orchestrates deterministic steps and calls `run_ai(...)` only for a small sub-step.
- `feasible: false` if the entire task is pure open-ended AI judgment/writing (e.g. "Summarise the enquiry in 3 bullet points", "Draft a friendly reply to the customer", "Rate how promising this lead is from free-text").

Return ONLY a JSON object with keys:
- "feasible": boolean
- "reason": short 1-2 sentence explanation for the user
- "code": string (valid Odoo safe_eval Python code if feasible is true, else "")
"""


def _validate_python(code):
    """Ensure ``code`` parses as valid Python without disallowed imports or dunders."""
    tree = ast.parse(code, mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise ValueError("Imports are not allowed in Odoo safe_eval scripts.")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ValueError(f"Access to dunder attribute {node.attr} is not allowed.")
    compile(tree, "<ai_automation>", "exec")


class AiAutomationsPythonConverter(models.AbstractModel):
    _name = "ai_automations.python_converter"
    _description = "AI to Python Script Converter"

    @api.model
    def _model_summary(self, action):
        """Return a compact description of the target model's fields for the converter prompt."""
        model_name = action.model_id.model
        if model_name not in self.env:
            return f"Model: {model_name}"
        model = self.env[model_name]
        lines = [f"Model: {model_name} ({action.model_id.name})"]
        if action.ai_automation_text_field_id:
            tf = action.ai_automation_text_field_id
            lines.append(f"Source text field (`text` variable): {tf.name} ({tf.ttype})")
        lines.append(f"Output mode: {action.ai_automation_output}")
        if action.ai_automation_output == "field" and action.ai_automation_field_id:
            ff = action.ai_automation_field_id
            extra = ""
            if ff.ttype == "selection" and ff.name in model._fields:
                choices = model._fields[ff.name]._description_selection(self.env)
                extra = " options=" + json.dumps(choices)
            lines.append(f"Target field: {ff.name} ({ff.ttype}){extra}")
        # Include up to 40 key fields on the model so AI uses real field names
        field_items = []
        for fname, field in sorted(model._fields.items()):
            if fname.startswith("_") or fname in ("create_uid", "write_uid", "create_date", "write_date"):
                continue
            desc = f"{fname}:{field.type}"
            comodel = getattr(field, "comodel_name", None)
            if comodel:
                desc += f"->{comodel}"
            field_items.append(desc)
            if len(field_items) >= 40:
                break
        lines.append("Key fields: " + ", ".join(field_items))
        actions = [
            name for name in sorted(dir(model))
            if name.startswith("action_") and callable(getattr(model, name, None))
        ][:20]
        if actions:
            lines.append("Available record methods: " + ", ".join(f"{a}()" for a in actions))
        return "\n".join(lines)

    @api.model
    def _convert_action(self, action):
        """Ask AI if ``action`` can be converted to Python; update ``action`` with the result."""
        action.ensure_one()
        if action.ai_automation_output == "action":
            # A script could press any button, not just the allowed ones.
            action.write({
                "ai_automation_conversion_status": "not_feasible",
                "ai_automation_conversion_note": _("Choosing between the allowed buttons needs AI."),
            })
            return False
        provider = self.env["ai_automations.provider"]
        if not provider._is_configured():
            action.write({
                "ai_automation_conversion_status": "failed",
                "ai_automation_conversion_note": _(
                    "No AI provider is configured to evaluate Python conversion."
                ),
            })
            return False

        user_prompt = (
            f"Automation name: {action.name}\n"
            f"Apply-to domain: {action.ai_automation_domain or '[]'}\n"
            f"{self._model_summary(action)}\n\n"
            f"Instructions:\n{action.ai_automation_instructions or ''}"
        )
        try:
            data = provider._ask_json(SYSTEM_PROMPT, user_prompt)
            feasible = bool(data.get("feasible"))
            reason = (data.get("reason") or "").strip()
            code = (data.get("code") or "").strip()
            if feasible and code:
                _validate_python(code)
                action.write({
                    "ai_automation_python_code": code,
                    "ai_automation_mode": "python",
                    "ai_automation_conversion_status": "converted",
                    "ai_automation_conversion_note": reason or _("Converted to Python script."),
                })
                return True
            action.write({
                "ai_automation_conversion_status": "not_feasible",
                "ai_automation_conversion_note": reason or _("This automation requires AI judgment at runtime."),
            })
            return False
        except Exception as e:
            _logger.warning("ai_automations: Python conversion failed for action %s: %s", action.id, e)
            action.write({
                "ai_automation_conversion_status": "failed",
                "ai_automation_conversion_note": str(e),
            })
            return False
