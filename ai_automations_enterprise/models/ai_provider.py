"""Odoo 20 Enterprise AI provider implementation for AI Automations."""

import json
import re

from odoo import api, models
from odoo.exceptions import UserError
from odoo.tools import html2plaintext

from odoo.addons.ai.utils.ai_utils import markdown_format

JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)


class AiAutomationsProviderEnterprise(models.AbstractModel):
    _inherit = "ai_automations.provider"

    @api.model
    def _default_agent(self):
        return (
            self.env.ref("ai.ai_default_agent", raise_if_not_found=False)
            or self.env["ai.agent"].sudo().search([], limit=1)
        )

    @api.model
    def _is_configured(self):
        if "ai.agent" in self.env and self._default_agent():
            return True
        return super()._is_configured()

    @api.model
    def _record_context(self, record, text=""):
        lines = [f"Record: {record._name} (id={record.id}, name={record.display_name})"]
        for fname in ("name", "partner_id", "user_id", "state", "stage_id", "priority", "email_from", "amount_total"):
            if fname in record._fields and record[fname]:
                val = record[fname]
                lines.append(f"- {fname}: {val.display_name if hasattr(val, 'display_name') else val}")
        if text:
            plain = html2plaintext(text).strip()
            if plain:
                lines.append(f"\nSource text:\n{plain[:15000]}")
        return "\n".join(lines)

    @api.model
    def _call_agent(self, agent, prompt):
        """Invoke Odoo 20's ``ai.agent._generate_single_response`` and return plain text."""
        parts = [{"type": "text", "text": prompt}]
        response = agent.sudo()._generate_single_response(parts)
        if isinstance(response, list):
            texts = [
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in response
                if not isinstance(part, dict) or part.get("type") == "text"
            ]
            return "\n".join(t for t in texts if t).strip()
        return str(response or "").strip()

    @api.model
    def _run_prompt(self, instructions, record, text="", rules=None, action=None):
        agent = self._default_agent() if "ai.agent" in self.env else None
        if not agent:
            return super()._run_prompt(instructions, record, text=text, rules=rules, action=action)
        parts = [instructions, "", self._record_context(record, text=text)]
        if rules:
            parts.extend(["", rules])
        answer = self._call_agent(agent, "\n".join(parts))
        html = str(markdown_format(answer)) if answer else ""
        # Answers for a field or a button are compared word for word, so they stay as the model wrote them.
        return {"html": html, "text": answer if rules else html2plaintext(html).strip()}

    @api.model
    def _ask_json(self, system_prompt, user_prompt):
        agent = self._default_agent() if "ai.agent" in self.env else None
        if not agent:
            return super()._ask_json(system_prompt, user_prompt)
        raw = self._call_agent(agent, f"{system_prompt}\n\n{user_prompt}")
        cleaned = JSON_FENCE.sub("", raw.strip()).strip()
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise UserError(f"AI did not return valid JSON: {e}") from e
