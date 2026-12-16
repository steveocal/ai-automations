"""Provider-agnostic AI execution hook for AI Automations.

Bridge addons (such as ``ai_automations_enterprise`` for Odoo 20's native AI app
or ``ai_automations_connect`` for AI Connect) inherit this abstract model and
implement ``_is_configured``, ``_run_prompt``, and ``_ask_json``.
"""

from odoo import _, api, models
from odoo.exceptions import UserError


class AiAutomationsProvider(models.AbstractModel):
    _name = "ai_automations.provider"
    _description = "AI Automations AI Provider Hook"

    @api.model
    def _is_configured(self):
        """Return True if an AI backend is installed and ready to run prompts."""
        return False

    @api.model
    def _run_prompt(self, instructions, record, text="", rules=None, action=None):
        """Execute an AI prompt against ``record`` and return ``{'html': str, 'text': str}``."""
        raise UserError(_(
            "No AI provider is configured. Install AI Automations for Odoo AI (Enterprise) "
            "or AI Connect to run AI prompts."
        ))

    @api.model
    def _ask_json(self, system_prompt, user_prompt):
        """Ask the AI backend for a structured JSON response (used for Python script conversion)."""
        raise UserError(_(
            "No AI provider is configured. Install AI Automations for Odoo AI (Enterprise) "
            "or AI Connect to convert automations into Python scripts."
        ))
