{
    "name": "AI Automations",
    "version": "20.0.1.1.0",
    "category": "Productivity",
    "author": "New Wave",
    "license": "LGPL-3",
    "summary": "Run AI or compiled Python scripts on Odoo records from automation rules, schedules, or the Action menu.",
    "description": "Create AI automations manually or by saving a prompt. Each automation runs in the background "
    "to post a note or update a field, and AI automatically attempts to convert deterministic automations into "
    "fast Python scripts.",
    "depends": ["web", "mail", "base_automation"],
    "data": [
        "security/access.xml",
        "data/cron.xml",
        "views/ir_actions_server_views.xml",
        "views/action_job_views.xml",
        "views/action_run_views.xml",
        "views/save_wizard_views.xml",
        "views/menus.xml",
    ],
    "installable": True,
    "application": False,
}
