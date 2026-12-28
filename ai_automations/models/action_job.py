"""Background job queue for AI Automations (AI prompt or Python script execution)."""

import json
import logging
import re
from datetime import timedelta

from dateutil.relativedelta import relativedelta
from markupsafe import Markup

from odoo import Command, SUPERUSER_ID, _, api, fields, models, modules
from odoo.exceptions import AccessError, UserError
from odoo.tools import html2plaintext, plaintext2html
from odoo.tools.safe_eval import datetime, dateutil, safe_eval, time  # the versions scripts may use

_logger = logging.getLogger(__name__)

BATCH = 20
KEEP_DONE_DAYS = 30
KEEP_FAILED_DAYS = 90
CRON = "ai_automations.cron_ai_automations_jobs"


def _norm(text):
    return " ".join(re.sub(r"[^\w\s]", " ", str(text or "").lower()).split())


def match_choice(answer, choices):
    """Return the selection key matching ``answer`` among ``choices`` [(value, label)]."""
    said = _norm(answer)
    for value, label in choices:
        if said in (_norm(label), _norm(value)):
            return value
    found = [
        (value, _norm(label))
        for value, label in choices
        if _norm(label) and re.search(rf"\b{re.escape(_norm(label))}\b", said)
    ]
    found = [(v, l) for v, l in found if not any(l != other and l in other for __, other in found)]
    return found[0][0] if len(found) == 1 else None


class AiAutomationsJob(models.Model):
    _name = "ai_automations.job"
    _description = "AI automation run"
    _order = "id desc"
    _rec_name = "action_id"

    action_id = fields.Many2one("ir.actions.server", string="Action", required=True, ondelete="cascade", index=True)
    res_model = fields.Char("Model", required=True)
    res_id = fields.Many2oneReference("Record", model_field="res_model", required=True)
    user_id = fields.Many2one("res.users", string="Run as", ondelete="cascade")
    mode = fields.Selection([("ai", "AI prompt"), ("python", "Python script")], default="ai", readonly=True)
    state = fields.Selection(
        [("queued", "Queued"), ("done", "Done"), ("failed", "Failed")],
        default="queued",
        required=True,
        index=True,
    )
    result = fields.Html(readonly=True, sanitize=True)
    error = fields.Text(readonly=True)
    done_at = fields.Datetime(readonly=True)

    def _compute_display_name(self):
        for job in self:
            job.display_name = f"{job.action_id.name} ({job.res_model},{job.res_id})"

    def action_open_record(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": self.res_model,
            "res_id": self.res_id,
            "views": [(False, "form")],
        }

    def action_retry(self):
        self.write({"state": "queued", "error": False})
        self._start()

    # ---- queueing

    @api.model
    def _run_as(self, server):
        """Return the user whose access rights the job uses."""
        user = self.env.user
        if self.env.uid != SUPERUSER_ID and user._is_internal():
            return user
        run_as = server.sudo().ai_automation_run_as_id
        return run_as if run_as and run_as.id != SUPERUSER_ID and run_as._is_internal() else self.env["res.users"]

    @api.model
    def _queue(self, server, records):
        """Queue ``server`` on ``records``; return how many jobs were created."""
        user = self._run_as(server)
        jobs = self.sudo()
        queued = jobs.search([
            ("action_id", "=", server.id),
            ("res_model", "=", records._name),
            ("res_id", "in", records.ids),
            ("state", "=", "queued"),
        ]).mapped("res_id")
        values = [
            {
                "action_id": server.id,
                "res_model": records._name,
                "res_id": rid,
                "user_id": user.id or False,
                "mode": server.ai_automation_mode or "ai",
            }
            for rid in records.ids
            if rid not in queued
        ]
        if not values:
            self._start()
            return 0
        created = jobs.create(values)
        if not user:
            created.write({"state": "failed", "error": _("Nobody to run it as: set 'Run as' on the action.")})
            return 0
        created._start()
        return len(created)

    def _start(self):
        if modules.module.current_test:
            return
        cron = self.env.ref(CRON, raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    # ---- running

    @api.model
    def _cron_run(self):
        jobs = self.sudo().search([("state", "=", "queued")], order="id", limit=BATCH)
        left = self.sudo().search_count([("state", "=", "queued")]) - len(jobs)
        for i, job in enumerate(jobs):
            job._run_one()
            self.env["ir.cron"]._commit_progress(1, remaining=len(jobs) - i - 1 + left)
        self._clean()

    def _run_one(self):
        """Run one queued job; failures are recorded on the job, never raised."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                html, used_mode = self._execute()
            self.write({
                "state": "done",
                "mode": used_mode,
                "result": html,
                "error": False,
                "done_at": fields.Datetime.now(),
            })
        except (UserError, AccessError) as e:
            self.write({
                "state": "failed",
                "error": str(e.args[0] if e.args else e),
                "done_at": fields.Datetime.now(),
            })
        except Exception as e:
            _logger.exception("ai_automations: job %s failed", self.id)
            self.write({
                "state": "failed",
                "error": _("Unexpected error: %s", e),
                "done_at": fields.Datetime.now(),
            })

    def _execute(self):
        server = self.action_id.sudo()
        if server.state != "ai_automation":
            raise UserError(_("The action is no longer an AI automation."))
        if not self.user_id or not self.user_id._is_internal():
            raise UserError(_("Nobody to run it as: set 'Run as' on the action."))
        env = self.env(user=self.user_id.id, su=False, context=dict(self.env.context, ai_automations_from_job=True))
        if self.res_model not in env:
            raise UserError(_("Unknown model %s.", self.res_model))
        record = env[self.res_model].browse(self.res_id).exists()
        if not record:
            raise UserError(_("The record was deleted."))
        record.check_access("read")
        return self._execute_on(server, env, record)

    # ---- one record: work out the result, then write it

    @api.model
    def _execute_on(self, server, env, record):
        proposal = self._propose(server, env, record)
        return self._write_result(server, env, record, proposal), proposal["mode"]

    @api.model
    def _propose(self, server, env, record):
        """Work out the result for one record. AI writes nothing here, but a Python script may change records itself."""
        if server.ai_automation_mode == "python" and server.ai_automation_output == "action":
            raise UserError(_("Choosing between buttons needs AI: switch the action back to an AI prompt."))
        if server.ai_automation_mode == "python" and (server.ai_automation_python_code or "").strip():
            return {"mode": "python", **self._propose_python(server, env, record)}
        return {"mode": "ai", **self._propose_ai(server, env, record)}

    def _extract_source_text(self, server, record):
        source = server.ai_automation_text_field_id
        if source and source.name in record._fields:
            value = record[source.name] or ""
            if source.ttype == "html":
                return str(value)
            return str(plaintext2html(str(value)))
        return ""

    def _propose_python(self, server, env, record):
        """Run the compiled Python script in Odoo's safe_eval sandbox."""
        provider = env["ai_automations.provider"]

        def run_ai(prompt, target_record=None, text="", rules=None):
            rec = target_record or record
            out = provider._run_prompt(prompt, rec, text=text, rules=rules, action=server)
            return out.get("text") or html2plaintext(Markup(out.get("html") or "")).strip()

        eval_ctx = {
            "env": env,
            "model": env[record._name],
            "uid": env.uid,
            "user": env.user,
            "record": record,
            "records": record,
            "text": html2plaintext(self._extract_source_text(server, record)).strip(),
            "time": time,
            "datetime": datetime,
            "dateutil": dateutil,
            "relativedelta": relativedelta,
            "Command": Command,
            "UserError": UserError,
            "run_ai": run_ai,
            "result": None,
        }
        safe_eval(server.ai_automation_python_code.strip(), eval_ctx, mode="exec")
        out = eval_ctx.get("result")
        if out is None or out == "":
            return {"kind": "script", "html": Markup("<p>%s</p>") % _("Executed Python script.")}
        html = out if isinstance(out, Markup) else plaintext2html(str(out))
        return self._result_for(server, env, record, html, str(out))

    def _propose_ai(self, server, env, record):
        """Run the automation using the configured AI provider."""
        text = self._extract_source_text(server, record)
        field = server.ai_automation_field_id if server.ai_automation_output == "field" else None
        if server.ai_automation_output == "field" and (not field or field.name not in record._fields):
            raise UserError(_("The field to write to no longer exists."))

        choices = rules = allowed_methods = None
        if server.ai_automation_output == "action":
            buttons = server.ai_automation_button_ids
            allowed_methods = buttons.mapped("method")
            if not allowed_methods:
                raise UserError(_("No buttons are allowed yet: tick them under Allowed buttons on the action."))
            rules = (
                "You are running an Odoo record action. Choose the appropriate button/method on this record, "
                "or null if no action should be taken. Allowed methods: "
                + ", ".join(f"{b.method} ({b.name})" for b in buttons)
                + '. Reply ONLY with JSON: {"method": "<method_name_or_null>", "note": "<optional_short_note>"}.'
            )
        elif field and field.ttype == "selection":
            choices = record._fields[field.name]._description_selection(env)
            rules = (
                f'Your reply goes into the field "{field.field_description}", so it must be exactly one of these '
                f"options, word for word, and nothing else (no HTML, no explanation): "
                + "; ".join(label for __, label in choices)
                + ". This overrides any other formatting rules."
            )

        instructions = self._format_instructions(server.ai_automation_instructions or "", record, text, env)
        answer = env["ai_automations.provider"]._run_prompt(
            instructions, record, text=text, rules=rules, action=server
        )
        html = Markup(answer.get("html") or "")
        plain = answer.get("text") or html2plaintext(html).strip()
        if not plain.strip():
            raise UserError(_("AI gave an empty answer."))
        if server.ai_automation_output == "action":
            return self._chosen_button(record, plain, allowed_methods)
        return self._result_for(server, env, record, html, plain)

    def _chosen_button(self, record, plain, allowed_methods):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", plain.strip(), flags=re.S).strip()
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise UserError(_("AI did not return valid action JSON: %s", e)) from e
        if not isinstance(data, dict):
            raise UserError(_("AI did not return valid action JSON."))
        method = data.get("method") or False
        if method and method not in allowed_methods:
            raise UserError(_("Action method '%(method)s' is not allowed on %(model)s.", method=method, model=record._name))
        return {"kind": "button", "method": method, "note": str(data.get("note") or "").strip()}

    @api.model
    def _press_button(self, server, record, method):
        """Press an allowed button with the user's own rights."""
        if method not in server.ai_automation_button_ids.mapped("method"):
            raise UserError(_("Action method '%(method)s' is not allowed on %(model)s.", method=method, model=record._name))
        record.check_access("write")
        answer = getattr(record, method)()
        if isinstance(answer, dict) and answer.get("target") == "new":
            raise UserError(_("%s opens a window that a person has to fill in, so nothing was done.", method))

    def _format_instructions(self, template, record, text, env):
        plain_text = html2plaintext(text).strip() if text else ""
        today = fields.Date.context_today(record).isoformat()
        replacements = {
            "{text}": plain_text,
            "{record}": record.display_name or str(record.id),
            "{user}": env.user.name or "",
            "{company}": env.company.name or "",
            "{today}": today,
        }
        out = template
        for token, val in replacements.items():
            out = out.replace(token, val)
        return out

    def _result_for(self, server, env, record, html, plain):
        """The answer as a field value or a note."""
        if server.ai_automation_output != "field":
            return {"kind": "note", "html": html}
        name = server.ai_automation_field_id.name
        return {"kind": "field", "html": html, "value": self._field_value(env, record, name, html, plain)}

    @api.model
    def _field_value(self, env, record, name, html, plain):
        """An answer in the form the field stores. Raises when a selection field has no such option."""
        field = record._fields.get(name)
        if field is None:
            raise UserError(_("The field to write to no longer exists."))
        if field.type == "selection":
            choices = field._description_selection(env)
            said = plain or html2plaintext(html)
            value = match_choice(said, choices)
            if value is None:
                raise UserError(
                    _(
                        '"%(answer)s" is not one of the field\'s options: %(options)s.',
                        answer=" ".join(said.split())[:200],
                        options=", ".join(label for __, label in choices),
                    )
                )
            return value
        if field.type == "html":
            return html
        value = (plain or html2plaintext(html)).strip()
        if field.type == "char":
            value = " ".join(value.split())[: field.size or 1000]
        return value

    @api.model
    def _post_note(self, env, record, html):
        return record.message_post(
            body=html,
            message_type="comment",
            subtype_xmlid="mail.mt_note",
            author_id=env.user.partner_id.id,
        )

    @api.model
    def _write_result(self, server, env, record, proposal):
        """Write a proposal to the record. Returns what happened, as HTML for the run's log."""
        kind = proposal["kind"]
        if kind == "script":
            return proposal["html"]  # it has already done its work
        if kind == "button":
            method, note = proposal["method"], proposal["note"]
            if method:
                self._press_button(server, record, method)
            if note and hasattr(record, "message_post"):
                self._post_note(env, record, plaintext2html(note))
            summary = f"Ran {method}()" if method else "No action taken"
            return Markup("<p>%s</p>") % (f"{summary}: {note}" if note else summary)
        if kind == "field":
            name = server.ai_automation_field_id.name
            record.check_access("write")
            record.write({name: proposal["value"]})
            if record._fields[name].type == "selection":
                return Markup("<p>%s</p>") % dict(record._fields[name]._description_selection(env))[proposal["value"]]
            return proposal["html"]
        self._post_note(env, record, proposal["html"])
        return proposal["html"]

    @api.model
    def _clean(self):
        now = fields.Datetime.now()
        self.sudo().search([
            "|",
            "&", ("state", "=", "done"), ("create_date", "<", now - timedelta(days=KEEP_DONE_DAYS)),
            "&", ("state", "=", "failed"), ("create_date", "<", now - timedelta(days=KEEP_FAILED_DAYS)),
        ]).unlink()
