"""The buttons an administrator can let AI press."""

from lxml import etree

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class AiAutomationsButton(models.Model):
    _name = "ai_automations.button"
    _description = "Button AI may press"
    _order = "name, id"

    name = fields.Char("Button", required=True)
    method = fields.Char("Technical name", required=True, help="The method the button calls, e.g. action_confirm.")
    model_id = fields.Many2one("ir.model", string="Model", required=True, ondelete="cascade", index=True)

    _method_uniq = models.Constraint("UNIQUE(model_id, method)", "This button is already listed for this model.")

    @api.depends("name", "method")
    def _compute_display_name(self):
        for button in self:
            button.display_name = f"{button.name} ({button.method})"

    @api.constrains("method", "model_id")
    def _check_method(self):
        for button in self:
            if not self._is_public_method(button.model_id.model, button.method):
                raise ValidationError(
                    _("%(method)s is not a button of %(model)s.", method=button.method, model=button.model_id.name)
                )

    @api.model
    def _is_public_method(self, model_name, method):
        if model_name not in self.env or not method or method.startswith("_") or hasattr(models.BaseModel, method):
            # Odoo's own methods (unlink, write, sudo...) are never buttons. Archiving is the exception.
            return model_name in self.env and method in ("action_archive", "action_unarchive")
        function = getattr(type(self.env[model_name]), method, None)
        return callable(function) and not getattr(function, "_api_private", False)

    @api.model
    def _load_for(self, ir_model):
        """List the buttons on the model's form, so an administrator can tick them."""
        if ir_model.model not in self.env:
            return self.browse()
        model = self.env[ir_model.model]
        found = {}
        arch = model.get_views([(False, "form")])["views"]["form"]["arch"]
        for node in etree.fromstring(arch).iter("button"):
            if node.get("type") != "object" or any(parent.tag == "field" for parent in node.iterancestors()):
                continue
            method = node.get("name")
            if method and self._is_public_method(ir_model.model, method):
                label = " ".join((node.get("string") or " ".join(node.itertext())).split())
                if label or method not in found:
                    found[method] = label or method.removeprefix("action_").replace("_", " ").capitalize()
        if "active" in model._fields:
            found.setdefault("action_archive", _("Archive"))
            found.setdefault("action_unarchive", _("Unarchive"))
        known = self.search([("model_id", "=", ir_model.id)])
        self.create([
            {"name": label, "method": method, "model_id": ir_model.id}
            for method, label in found.items()
            if method not in known.mapped("method")
        ])
        return self.search([("model_id", "=", ir_model.id)])
