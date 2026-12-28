def migrate(cr, version):
    """Actions already run by a rule or schedule keep running, without the new daily limit. New ones need approval."""
    cr.execute(
        """
        UPDATE ir_act_server
           SET ai_automation_approved_by_id = COALESCE(ai_automation_run_as_id, write_uid, 2),
               ai_automation_approved_at = now() AT TIME ZONE 'UTC',
               ai_automation_daily_limit = 0
         WHERE state = 'ai_automation'
           AND (base_automation_id IS NOT NULL OR usage = 'ir_cron')
        """
    )
