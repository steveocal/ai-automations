"""Register AI Automations skill and tools on Odoo 20's AI assistant."""

import json

from odoo import _, api, models
from odoo.exceptions import AccessError

MODULE = "ai_automations_enterprise"

DESCRIPTION = "Create and list AI automations (and compile deterministic ones into Python scripts)."
INSTRUCTIONS = (
    "When the user asks to save a prompt as an automation or automate a recurring/event-driven task on Odoo "
    "records, call `automation_save` with the model technical name, instructions, output type (`note` or `field`), "
    "and trigger (`manual`, `on_create`, `on_write`, `on_create_or_write`, or `on_time`)."
)


class AiAutomationsAssistant(models.AbstractModel):
    _name = "ai_automations.assistant"
    _description = "AI Automations Assistant Tools"

    @api.model
    def _tools(self):
        return {
            "save": {
                "thinking": _("Creating automation..."),
                "description": (
                    "Save a prompt or instruction as an Odoo AI automation (optionally with an automation rule "
                    "and automatic Python script conversion)."
                ),
                "schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Short name for the automation."},
                        "model_name": {"type": "string", "description": "Odoo model technical name, e.g. crm.lead."},
                        "instructions": {"type": "string", "description": "What the automation should do."},
                        "output": {
                            "type": "string",
                            "enum": ["note", "field", "action"],
                            "description": "Post a note, write a field, or run a record action/button.",
                        },
                        "field_name": {"type": "string", "description": "Target field technical name if output is field."},
                        "text_field_name": {"type": "string", "description": "Optional source text field technical name."},
                        "domain": {"type": "string", "description": "Optional Odoo domain string, e.g. [('stage_id', '!=', False)]."},
                        "trigger": {
                            "type": "string",
                            "enum": ["manual", "on_create", "on_write", "on_create_or_write", "on_time"],
                            "description": "When the automation runs.",
                        },
                    },
                    "required": ["name", "model_name", "instructions"],
                },
            },
            "list": {
                "thinking": _("Listing automations..."),
                "description": "List existing AI automations.",
                "schema": {"type": "object", "properties": {}, "required": []},
            },
        }

    @api.model
    def _register_tools(self):
        """Create or update the AI Automations tools and skill on install/update."""
        if "ai.skill" not in self.env:
            return
        Server = self.env["ir.actions.server"]
        model = self.env["ir.model"]._get("ai_automations.assistant")
        new = not self.env.ref(f"{MODULE}.skill", raise_if_not_found=False)
        data = []
        for name, tool in self._tools().items():
            given = ", ".join(f"'{p}': {p}" for p in tool["schema"]["properties"])
            values = {
                "name": f"AI Automations: {name}",
                "state": "code",
                "use_in_ai": True,
                "model_id": model.id,
                "ai_tool_description": tool["description"],
                "ai_tool_schema": json.dumps(tool["schema"], indent=1),
                "ai_tool_name": f"ai_automation_{name}",
                "ai_tool_thinking_text": tool["thinking"],
                "code": f"ai['result'] = env['ai_automations.assistant']._for_odoo('{name}', {{{given}}})",
            }
            data.append({"xml_id": f"{MODULE}.ai_automation_{name}", "values": values, "noupdate": False})
        tools = Server._load_records(data)
        skill = self.env["ai.skill"]._load_records([{
            "xml_id": f"{MODULE}.skill",
            "noupdate": False,
            "values": {
                "name": "AI Automations",
                "description": DESCRIPTION,
                "instructions": INSTRUCTIONS,
                "tool_ids": [(6, 0, tools.ids)],
            },
        }])
        if new:
            agent = self.env.ref("ai.ai_default_agent", raise_if_not_found=False)
            if agent:
                agent.write({"skill_ids": [(4, skill.id)]})

    @api.model
    def _for_odoo(self, name, args):
        if not self.env.user._is_internal():
            raise AccessError(_("Only internal users can manage AI automations."))
        if name == "list":
            actions = self.env["ir.actions.server"].search([("state", "=", "ai_automation")], limit=50)
            lines = [
                f"- {a.name} ({a.model_id.model}, mode={a.ai_automation_mode}, status={a.ai_automation_conversion_status})"
                for a in actions
            ]
            return {
                "response": "\n".join(lines) or "No AI automations found.",
                "summary": {"icon": "cogs", "text": _("Listed AI automations")},
            }
        if name == "save":
            res = self.env["ai_automations.saver"].create_from_prompt(
                name=args["name"],
                model_name=args["model_name"],
                instructions=args["instructions"],
                output=args.get("output") or "note",
                field_name=args.get("field_name"),
                text_field_name=args.get("text_field_name"),
                domain=args.get("domain") or "[]",
                trigger=args.get("trigger") or "manual",
                try_python=True,
            )
            server = res["server"]
            status = server.ai_automation_conversion_status
            msg = (
                f"Created automation '{server.name}' on {server.model_id.model} "
                f"(mode: {server.ai_automation_mode}, conversion: {status})."
            )
            if server.ai_automation_conversion_note:
                msg += f" {server.ai_automation_conversion_note}"
            return {
                "response": msg,
                "summary": {"icon": "cogs", "text": _("Created automation %s", server.name)},
                "client_tool": {
                    "name": "do_action",
                    "oneway": True,
                    "params": {
                        "action": {
                            "type": "ir.actions.act_window",
                            "res_model": "ir.actions.server",
                            "res_id": server.id,
                            "views": [[False, "form"]],
                        }
                    },
                },
            }
        raise AccessError(_("Unknown tool %s.", name))
