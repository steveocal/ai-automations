"""AI Connect provider implementation for AI Automations."""

import json
import re

from markupsafe import Markup

from odoo import api, models
from odoo.exceptions import UserError
from odoo.tools import html2plaintext

JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)


class AiAutomationsProviderConnect(models.AbstractModel):
    _inherit = "ai_automations.provider"

    @api.model
    def _is_configured(self):
        if "ai_connect.action" in self.env and "ai_connect.model" in self.env:
            if self.env["ai_connect.model"].sudo().search_count([("enabled", "=", True)], limit=1):
                return True
        return super()._is_configured()

    @api.model
    def _run_prompt(self, instructions, record, text="", rules=None, action=None):
        if "ai_connect.action" not in self.env:
            return super()._run_prompt(instructions, record, text=text, rules=rules, action=action)
        answer = self.env["ai_connect.action"]._run(
            action_id=None,
            instruction=instructions,
            text=text,
            res_model=record._name,
            res_id=record.id,
            source="action",
            log_as=action,
            remember=False,
            use_record=True,
            rules=rules,
        )
        html = answer.get("html") or ""
        return {"html": str(html), "text": html2plaintext(Markup(html)).strip()}

    @api.model
    def _ask_json(self, system_prompt, user_prompt):
        if "ai_connect.action" not in self.env:
            return super()._ask_json(system_prompt, user_prompt)
        answer = self.env["ai_connect.action"]._run(
            action_id=None,
            instruction=f"{system_prompt}\n\n{user_prompt}",
            text="",
            source="action",
            remember=False,
            use_record=False,
        )
        raw = html2plaintext(Markup(answer.get("html") or "")).strip()
        cleaned = JSON_FENCE.sub("", raw).strip()
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise UserError(f"AI did not return valid JSON: {e}") from e
