"""Runs started by a person: results are shown first, and only the ticked ones are written. They can be undone."""

import ast
import json
import logging
from datetime import timedelta

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import html2plaintext

_logger = logging.getLogger(__name__)

MAX_RECORDS = 200  # in one run by hand
RIGHT_AWAY = 3  # more records than this are worked out in the background
BATCH = 20
KEEP_DAYS = 90
CRON = "ai_automations.cron_ai_automations_previews"
# Methods a script may call and still be sure to change nothing. Any other call means it can't be previewed.
READING_CALLS = {
    "search", "search_count", "search_read", "browse", "exists", "mapped", "filtered", "filtered_domain", "sorted",
    "grouped", "read", "get", "items", "keys", "values", "ensure_one", "has_group", "context_today",
    "strip", "lstrip", "rstrip", "lower", "upper", "title", "capitalize", "split", "splitlines", "join", "replace",
    "format", "startswith", "endswith", "find", "count", "index", "append", "extend", "add", "sort",
    "strftime", "isoformat", "today", "now", "date", "timedelta", "datetime", "relativedelta", "total_seconds",
}
READING_NAMES = {
    "run_ai", "str", "int", "float", "bool", "len", "sum", "min", "max", "abs", "round", "sorted", "list", "dict",
    "set", "tuple", "range", "enumerate", "zip", "any", "all", "isinstance", "reversed", "relativedelta",
    "UserError",
}

# These call what they are given, so they may only be given a field name or a lambda, which is checked itself.
CALLS_ITS_ARGUMENT = {"filtered", "mapped", "sorted", "grouped", "sort", "min", "max"}


def only_returns_a_value(code):
    """Whether a script sets ``result`` and certainly changes nothing itself. When unsure: False."""
    try:
        tree = ast.parse((code or "").strip())
    except SyntaxError:
        return False
    sets_result = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.For, ast.Delete, ast.With, ast.NamedExpr, ast.comprehension)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [getattr(node, "target", None)]
            for target in (part for item in targets if item is not None for part in ast.walk(item)):
                if isinstance(target, (ast.Attribute, ast.Subscript)) and isinstance(target.ctx, (ast.Store, ast.Del)):
                    # record.name = ..., record["name"] = ...
                    return False
                if isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store):
                    if target.id in READING_NAMES:
                        return False
                    sets_result = sets_result or target.id == "result"
        if isinstance(node, (ast.FunctionDef, ast.Lambda)) and any(a.arg in READING_NAMES for a in node.args.args):
            return False
        if isinstance(node, ast.Call):
            called = node.func
            name = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
            if name in CALLS_ITS_ARGUMENT:
                given = [keyword.value for keyword in node.keywords if keyword.arg in (None, "key", "func")]
                if isinstance(called, ast.Attribute):
                    given += node.args
                if not all(isinstance(value, (ast.Constant, ast.Lambda)) for value in given):
                    return False
            if isinstance(called, ast.Attribute) and called.attr in READING_CALLS:
                continue
            if isinstance(called, ast.Name) and called.id in READING_NAMES:
                continue
            return False
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in ("unlink", "write", "create"):
            return False  # mapped("unlink") and the like
    return sets_result


class AiAutomationsRun(models.Model):
    _name = "ai_automations.run"
    _description = "AI action run by a person"
    _order = "id desc"
    _rec_name = "action_id"

    action_id = fields.Many2one("ir.actions.server", string="Action", required=True, ondelete="cascade", index=True)
    action_name = fields.Char(readonly=True)
    user_id = fields.Many2one("res.users", string="Run by", required=True, ondelete="cascade", index=True)
    res_model = fields.Char("Model", required=True)
    output = fields.Char(required=True)
    field_name = fields.Char()
    field_label = fields.Char()
    state = fields.Selection(
        [("preparing", "Preparing"), ("ready", "To check"), ("done", "Applied"), ("undone", "Undone")],
        default="preparing",
        required=True,
        index=True,
    )
    line_ids = fields.One2many("ai_automations.run.line", "run_id", string="Records")
    waiting_count = fields.Integer(compute="_compute_counts")
    can_undo = fields.Boolean(compute="_compute_counts")
    can_apply = fields.Boolean(compute="_compute_counts")
    can_retry = fields.Boolean(compute="_compute_counts")
    is_html = fields.Boolean(readonly=True)

    @api.depends("state", "line_ids.state", "line_ids.kind")
    def _compute_counts(self):
        for run in self:
            run.waiting_count = len(run.line_ids.filtered(lambda line: line.state == "waiting"))
            run.can_apply = run.state == "ready" and any(line.state == "ready" for line in run.line_ids)
            # Failed while being worked out, so nothing was written.
            run.can_retry = run.state == "ready" and any(line.state == "failed" for line in run.line_ids)
            run.can_undo = any(line.state == "applied" and line.kind in ("field", "note") for line in run.line_ids)

    def _compute_display_name(self):
        for run in self:
            run.display_name = run.action_name or run.sudo().action_id.name

    def write(self, vals):
        # The form saves ticks and edited proposals through the run. Nothing else may be changed by hand.
        if not self.env.su and set(vals) - {"line_ids"}:
            raise AccessError(_("Only the ticks and the proposed values can be changed."))
        return super().write(vals)

    def _check_mine(self):
        self.ensure_one()
        if self.sudo().user_id != self.env.user:
            raise AccessError(_("Only the person who started this run can do that."))

    def _user_env(self):
        """The person's own rights. The context keeps a result from starting automation rules on this same action."""
        run = self.sudo()
        return self.env(user=run.user_id.id, su=False, context=dict(self.env.context, ai_automations_from_job=True))

    # ---- starting

    @api.model
    def _start(self, server, records):
        """Work out the results without writing them, and open them for checking."""
        server = server.sudo()
        if len(records) > MAX_RECORDS:
            raise UserError(_("Choose at most %s records at a time.", MAX_RECORDS))
        field = server.ai_automation_field_id if server.ai_automation_output == "field" else server.ai_automation_field_id.browse()
        run = self.sudo().create({
            "action_id": server.id,
            "action_name": server.name,
            "user_id": self.env.uid,
            "res_model": records._name,
            "output": server.ai_automation_output or "note",
            "field_name": field.name,
            "field_label": field.field_description,
            "is_html": server.ai_automation_output == "note" or field.ttype == "html",
            "line_ids": [(0, 0, {"res_id": rid}) for rid in records.ids],
        })
        run._work_out()
        return run.with_env(self.env)._open()

    def _work_out(self):
        """A few records right away, more in the background."""
        waiting = self.line_ids.filtered(lambda line: line.state == "waiting")
        if len(waiting) <= RIGHT_AWAY:
            waiting._prepare()
            self._set_ready()
            return
        cron = self.env.ref(CRON, raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def _open(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": self.sudo().action_name,
            "res_model": self._name,
            "res_id": self.id,
            "views": [(False, "form")],
            "target": "current",
        }

    def _set_ready(self):
        for run in self.sudo():
            if run.state == "preparing" and not run.line_ids.filtered(lambda line: line.state == "waiting"):
                run.state = "ready"

    @api.model
    def _cron_prepare(self):
        Line = self.env["ai_automations.run.line"].sudo()
        domain = [("state", "=", "waiting"), ("run_id.state", "=", "preparing")]
        lines = Line.search(domain, order="id", limit=BATCH)
        left = Line.search_count(domain) - len(lines)
        for number, line in enumerate(lines, start=1):
            run = line.run_id
            line._prepare()
            run._set_ready()
            if run.state == "ready":
                run.user_id._bus_send("simple_notification", {
                    "type": "info",
                    "title": run.action_name,
                    "message": _("The results are ready to check. Press Refresh on the page."),
                    "sticky": True,
                })
            self.env["ir.cron"]._commit_progress(1, remaining=len(lines) - number + left)

    # ---- the person's choices

    def action_refresh(self):
        return True  # the web client reads the page again

    def action_tick_all(self):
        self._check_mine()
        self.line_ids.filtered(lambda line: line.state == "ready").write({"selected": True})
        return True

    def action_tick_none(self):
        self._check_mine()
        self.line_ids.filtered(lambda line: line.state == "ready").write({"selected": False})
        return True

    def action_retry(self):
        """Work out the failed ones again. Results already on the page stay as they are."""
        self._check_mine()
        run = self.sudo()
        run.lock_for_update()
        if not run.can_retry:
            raise UserError(_("There is nothing to try again."))
        run.line_ids.filtered(lambda line: line.state == "failed").write({"state": "waiting", "message": False})
        run.state = "preparing"
        run._work_out()
        return True

    def action_apply(self):
        self._check_mine()
        run = self.sudo()
        run.lock_for_update()
        if run.state != "ready":
            raise UserError(_("These results are not waiting to be applied. Refresh the page."))
        server = run.action_id
        if (server.ai_automation_output or "note") != run.output or (
            run.output == "field" and server.ai_automation_field_id.name != run.field_name
        ):
            raise UserError(_("The action has been changed since these results were worked out. Run it again."))
        ticked = run.line_ids.filtered(lambda line: line.state == "ready" and line.selected)
        if not ticked:
            raise UserError(_("Tick at least one record first."))
        for line in ticked:
            line._apply()
        (run.line_ids.filtered(lambda line: line.state == "ready")).write({"state": "skipped", "message": _("Not ticked.")})
        run.state = "done"
        return True

    def action_undo(self):
        self._check_mine()
        run = self.sudo()
        run.lock_for_update()
        lines = run.line_ids.filtered(lambda line: line.state == "applied" and line.kind in ("field", "note"))
        if run.state != "done" or not lines:
            raise UserError(_("There is nothing to undo."))
        for line in lines:
            line._undo()
        if not run.line_ids.filtered(lambda line: line.state == "applied"):
            run.state = "undone"
        return True

    @api.autovacuum
    def _gc_old_runs(self):
        self.sudo().search([("create_date", "<", fields.Datetime.now() - timedelta(days=KEEP_DAYS))]).unlink()


class AiAutomationsRunLine(models.Model):
    _name = "ai_automations.run.line"
    _description = "AI action result for one record"
    _order = "id"

    run_id = fields.Many2one("ai_automations.run", required=True, ondelete="cascade", index=True)
    res_model = fields.Char(related="run_id.res_model")
    res_id = fields.Many2oneReference("Record ID", model_field="res_model", required=True)
    record_name = fields.Char("Record", readonly=True)
    selected = fields.Boolean("Apply", default=False)
    state = fields.Selection(
        [
            ("waiting", "Waiting"), ("ready", "To check"), ("applied", "Applied"),
            ("skipped", "Skipped"), ("failed", "Failed"), ("undone", "Undone"),
        ],
        default="waiting",
        required=True,
        index=True,
    )
    kind = fields.Selection(
        [("field", "Field"), ("note", "Note"), ("button", "Button"), ("script", "Script")], readonly=True
    )
    is_html = fields.Boolean(readonly=True)
    current = fields.Text(readonly=True)
    proposed = fields.Text()
    proposed_html = fields.Html("Proposed text", sanitize=True)
    message = fields.Text("Remarks", readonly=True)
    method = fields.Char(readonly=True)
    old_value = fields.Text(readonly=True, groups="base.group_system")
    new_value = fields.Text(readonly=True, groups="base.group_system")
    seen_at = fields.Datetime(readonly=True)
    message_id = fields.Many2one("mail.message", readonly=True, ondelete="set null", groups="base.group_system")

    def write(self, vals):
        if not self.env.su:
            if set(vals) - {"selected", "proposed", "proposed_html"}:
                raise AccessError(_("Only the ticks and the proposed values can be changed."))
            for line in self:
                if line.state != "ready":
                    raise UserError(_("%s is no longer waiting to be checked.", line.record_name))
                if {"proposed", "proposed_html"} & set(vals) and line.kind not in ("field", "note"):
                    raise UserError(_("A button or script can be ticked or left out, but not edited."))
        return super().write(vals)

    def _record(self):
        """The record, with the person's own rights."""
        self.ensure_one()
        env = self.run_id._user_env()
        record = env[self.run_id.res_model].browse(self.res_id).exists()
        if not record:
            raise UserError(_("The record was deleted."))
        record.check_access("read")
        return env, record

    def _guarded(self, method):
        """Run a step for one record. A problem is noted on its line and never stops the others."""
        for line in self.sudo():
            try:
                with self.env.cr.savepoint():
                    getattr(line, method)()
            except (UserError, AccessError) as error:
                line.write({"state": "failed", "message": str(error.args[0] if error.args else error)})
            except Exception as error:
                _logger.exception("ai_automations: %s failed for result %s", method, line.id)
                line.write({"state": "failed", "message": _("Unexpected error: %s", error)})

    # ---- working out

    def _prepare(self):
        self._guarded("_name_one")
        self.filtered(lambda line: line.state == "waiting")._guarded("_prepare_one")

    def _name_one(self):
        """Separately, so a line that fails still says which record it is about."""
        self.record_name = self._record()[1].display_name

    def _prepare_one(self):
        env, record = self._record()
        run = self.run_id
        server = run.action_id
        vals = {"seen_at": record.write_date, "state": "ready", "selected": True}
        if run.output != "note":
            record.check_access("write")
        if server.ai_automation_mode == "python" and not only_returns_a_value(server.ai_automation_python_code):
            self.write({
                **vals,
                "kind": "script",
                "selected": False,
                "proposed": _("Runs the script on this record"),
                "message": _("This script may change records itself, so it can't be previewed or undone."),
            })
            return
        proposal = env["ai_automations.job"]._propose(server, env, record)
        vals["kind"] = proposal["kind"]
        if proposal["kind"] == "button":
            if not proposal["method"]:
                vals.update(state="skipped", selected=False, message=proposal["note"] or _("AI chose to press nothing."))
            else:
                button = server.ai_automation_button_ids.filtered(lambda b: b.method == proposal["method"])
                vals.update(
                    method=proposal["method"],
                    selected=False,
                    proposed=_("Press %s", button.name),
                    message=" ".join(filter(None, [proposal["note"], _("This can't be undone here.")])),
                )
        elif proposal["kind"] == "field":
            field = record._fields[run.field_name]
            old = record[run.field_name]
            vals.update(old_value=json.dumps(old or False, default=str), is_html=field.type == "html")
            if field.type == "html":
                vals.update(current=html2plaintext(old or "").strip(), proposed_html=proposal["value"])
            elif field.type == "selection":
                labels = dict(field._description_selection(env))
                vals.update(current=labels.get(old, ""), proposed=labels[proposal["value"]])
            else:
                vals.update(current=old or "", proposed=proposal["value"])
            if field.type != "html" and vals["current"] == vals["proposed"]:
                vals.update(state="skipped", selected=False, message=_("Already has this value."))
        else:
            vals.update(is_html=True, proposed_html=proposal["html"])
        self.write(vals)

    # ---- writing

    def _apply(self):
        self._guarded("_apply_one")

    def _apply_one(self):
        env, record = self._record()
        run, server, Job = self.run_id, self.run_id.action_id, env["ai_automations.job"]
        done = {"state": "applied"}
        if self.kind == "field":
            record.check_access("write")
            field = record._fields[run.field_name]
            if json.dumps(record[run.field_name] or False, default=str) != self.old_value:
                self.write({"state": "skipped", "message": _("Changed by someone since the preview, so it was left alone.")})
                return
            html = Markup(self.proposed_html or "") if field.type == "html" else Markup("")
            value = Job._field_value(env, record, run.field_name, html, self.proposed or "")
            record.write({run.field_name: value})
            env.flush_all()
            record.invalidate_recordset([run.field_name])
            done["new_value"] = json.dumps(record[run.field_name] or False, default=str)
        elif self.kind == "note":
            if not html2plaintext(self.proposed_html or "").strip():
                raise UserError(_("The note is empty."))
            done["message_id"] = Job._post_note(env, record, Markup(self.proposed_html)).id
        elif self.kind == "button":
            if record.write_date != self.seen_at:
                self.write({"state": "skipped", "message": _("The record has changed since the preview. Run the action again.")})
                return
            Job._press_button(server, record, self.method)
        else:
            done["message"] = html2plaintext(Job._execute_on(server, env, record)[0] or "").strip()
        self.write(done)

    def _undo(self):
        for line in self:
            before = line.message
            line._guarded("_undo_one")
            if line.state == "failed":
                # The change is still there, so the line stays applied and says why.
                line.write({"state": "applied", "message": _("Not undone: %s", line.message or before)})

    def _undo_one(self):
        env, record = self._record()
        if self.kind == "field":
            name = self.run_id.field_name
            record.check_access("write")
            if json.dumps(record[name] or False, default=str) != self.new_value:
                raise UserError(_("someone has changed it since."))
            record.write({name: json.loads(self.old_value)})
        elif self.message_id:
            # Our own note, so it is removed even where people can't delete messages.
            if self.message_id.model != record._name or self.message_id.res_id != record.id:
                raise UserError(_("the note has moved to another record."))
            self.message_id.unlink()
        self.write({"state": "undone", "message": False})
