from odoo import models, fields, api, Command
import logging

_logger = logging.getLogger(__name__)


class ResUsers(models.Model):
    _inherit = 'res.users'

    customer_ticket_access = fields.Selection([
        ('none', 'No Access'),
        ('user', 'User: Own Documents'),
        ('manager', 'Manager: All Documents'),
    ], string='Customer Ticket Access', default='none',
       help="Control access to Customer Ticket module. 'User' can only see their own tickets, 'Manager' can see all tickets.")

    def write(self, vals):
        if 'customer_ticket_access' in vals:
            group_user = self.env.ref('customer_ticket.group_customer_ticket_user')
            group_manager = self.env.ref('customer_ticket.group_customer_ticket_manager')

            if vals['customer_ticket_access'] == 'none':
                vals['group_ids'] = [Command.unlink(group_user.id), Command.unlink(group_manager.id)]
            elif vals['customer_ticket_access'] == 'user':
                vals['group_ids'] = [Command.link(group_user.id), Command.unlink(group_manager.id)]
            elif vals['customer_ticket_access'] == 'manager':
                vals['group_ids'] = [Command.link(group_user.id), Command.link(group_manager.id)]

            _logger.warning("Customer Ticket Access changed to %s for user(s) %s - group_ids set to %s",
                            vals['customer_ticket_access'], self.ids, vals['group_ids'])

        return super(ResUsers, self).write(vals)