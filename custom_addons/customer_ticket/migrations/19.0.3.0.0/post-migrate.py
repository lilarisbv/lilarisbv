"""Tickets are now sent with a button and start as a draft (stage 'unsent').

- Tickets support never received (no central task) become drafts again, so the
  customer can send them. Until now a failed connection was only logged.
- The reminder period of the others starts at their last change.
- The approval and on hold periods start today: nothing is approved because of
  the days before this update.
- The on hold and delivery emails have a new text. An update keeps existing
  translations, so the old ones are removed; the new ones load right after this.
"""


def migrate(cr, version):
    cr.execute("""
        UPDATE customer_ticket
           SET stage = 'unsent', central_uuid = gen_random_uuid()::varchar
         WHERE stage = 'draft' AND COALESCE(central_task_id, 0) = 0
    """)
    cr.execute("""
        UPDATE customer_ticket
           SET sent_date = create_date,
               last_central_update = write_date,
               delivery_date = CASE WHEN stage = 'delivery' THEN now() AT TIME ZONE 'UTC' END,
               on_hold_date = CASE WHEN stage = 'on_hold' THEN now() AT TIME ZONE 'UTC' END
         WHERE stage != 'unsent' AND sent_date IS NULL
    """)
    cr.execute("""
        UPDATE mail_template
           SET body_html = jsonb_build_object('en_US', body_html->'en_US')
         WHERE body_html->'en_US' IS NOT NULL
           AND id IN (SELECT res_id
                        FROM ir_model_data
                       WHERE module = 'customer_ticket'
                         AND model = 'mail.template'
                         AND name IN ('email_template_ticket_on_hold', 'email_template_ticket_delivery'))
    """)
