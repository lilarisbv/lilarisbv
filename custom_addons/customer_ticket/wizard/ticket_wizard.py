from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import is_html_empty


class CustomerTicketWizard(models.TransientModel):
    _name = 'customer.ticket.wizard'
    _description = 'Ticket Action Wizard'

    ticket_id = fields.Many2one('customer.ticket', string='Ticket', required=True)
    action_type = fields.Selection([
        ('change', 'Request Change'),
        ('cancel', 'Cancel'),
        ('reply', 'Reply'),
    ], string='Action Type', required=True)

    instruction = fields.Char(string='Instruction', compute='_compute_instruction')
    reason = fields.Text(string='Details / Reason')
    reply_body = fields.Html(string='Reply')

    @api.depends('action_type')
    @api.depends_context('lang')
    def _compute_instruction(self):
        for rec in self:
            if rec.action_type == 'change':
                rec.instruction = _('Please enter your request details below:')
            elif rec.action_type == 'reply':
                rec.instruction = _('Write your answer to support below. You can paste screenshots.')
            else:
                rec.instruction = _('Please briefly explain the reason for cancellation below:')

    def action_submit(self):
        self.ensure_one()
        ticket = self.ticket_id
        if self.action_type == 'reply':
            if is_html_empty(self.reply_body):
                raise UserError(_("Please write your answer first."))
            embedded_body = ticket._embed_images(self.reply_body)
            ticket.hold_reply_date = fields.Datetime.now()
            ticket.message_post(body=self.reply_body)
            ticket._call_central_api_respond('reply', embedded_body)
        else:
            if not (self.reason or '').strip():
                raise UserError(_("Please fill in the details."))
            date = fields.Datetime.context_timestamp(self, fields.Datetime.now()).strftime('%Y-%m-%d %H:%M')
            if self.action_type == 'change':
                stage, title, action = 'change', 'Revision Requested', 'reject'
            else:
                stage, title, action = 'cancel', 'Cancellation', 'cancel'
            ticket.write(ticket._get_stage_vals(stage))
            ticket._append_description(title, self.reason)
            ticket._call_central_api_respond(action, f"{self.reason} [{date}]")
        return {'type': 'ir.actions.act_window_close'}
