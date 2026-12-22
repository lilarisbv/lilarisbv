import base64
import logging
import re
import uuid
from datetime import timedelta

import requests
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import is_html_empty

_logger = logging.getLogger(__name__)

REMIND_AFTER_DAYS = 5
HOLD_REMINDER_LIMIT = 3
APPROVE_AFTER_DAYS = 10
WARN_BEFORE_APPROVAL_DAYS = 3
DAILY_TICKET_LIMIT = 10
MAX_ATTACHMENT_SIZE = 2 * 1024 * 1024

# What the customer writes; closed once the ticket is sent
CONTENT_FIELDS = {'name', 'description', 'is_urgent', 'attachment_file', 'attachment_filename'}
# Stages in which the next step is the support team's
SUPPORT_STAGES = ('draft', 'queue', 'process', 'review', 'change')

# route: (system parameter with the URL, default URL, default token)
CENTRAL_ROUTES = {
    'create': ('central_odoo.url', 'https://panel.nametech.be/api/ticket/create', 'Ticket2026'),
    'respond': ('central_odoo.url_respond', 'https://panel.nametech.be/api/ticket/respond', 'RespondTicket2026'),
    'get_stage': ('central_odoo.url_get_stage', 'https://panel.nametech.be/api/ticket/get_stage', 'TicketStage2026'),
}
# Image of the HTML editor: src="/web/image/<attachment id>-<checksum>/<name>"
EDITOR_IMAGE = re.compile(r'''(?<![\w-])src=(["'])([^"']*?)/web/image/(\d+)[^"']*\1''')


class CustomerTicket(models.Model):
    _name = 'customer.ticket'
    _description = 'Customer Ticket'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char(string='Subject', required=True, tracking=True)
    description = fields.Html(string='Description')

    is_urgent = fields.Boolean(string='Urgent', default=False, tracking=True)
    active = fields.Boolean(string='Active', default=True, tracking=True)

    # 'draft' was the first stage before drafts existed and means "received by support"
    stage = fields.Selection([
        ('unsent', 'Draft'),
        ('draft', 'New'),
        ('queue', 'Queued'),
        ('process', 'In Progress'),
        ('on_hold', 'On Hold'),
        ('review', 'Under Review'),
        ('delivery', 'Delivered'),
        ('change', 'Change Requested'),
        ('done', 'Approved'),
        ('cancel', 'Cancelled')
    ], string='Stage', default='unsent', tracking=True, readonly=True, copy=False)

    central_task_id = fields.Integer(string='Central Task ID', readonly=True, copy=False)
    central_uuid = fields.Char(
        string='Central UUID', readonly=True, copy=False,
        help="Lets support recognise this ticket when it is sent again after a lost connection.")
    ticket_number = fields.Char(string='Ticket No', readonly=True, copy=False, default='New')

    confirmation_status = fields.Char(string='Support Note', readonly=True, copy=False)
    attachment_file = fields.Binary(string='Attachment / Screenshot', attachment=True)
    attachment_filename = fields.Char(string='Filename')

    contact_person_name = fields.Char(string='Contact Person', readonly=True, copy=False)
    contact_person_email = fields.Char(string='Contact Email', readonly=True, copy=False)
    contact_person_calendar_link = fields.Char(string='Calendar Link', readonly=True, copy=False)

    sent_date = fields.Datetime(string='Sent On', readonly=True, copy=False)
    last_central_update = fields.Datetime(
        string='Last Support Update', readonly=True, copy=False,
        help="Last change of stage, support note or contact person.")
    last_reminder_date = fields.Datetime(string='Last Reminder', readonly=True, copy=False)
    can_remind = fields.Boolean(string='Can Be Reminded', compute='_compute_can_remind')

    on_hold_date = fields.Datetime(string='On Hold Since', readonly=True, copy=False)
    hold_reply_date = fields.Datetime(string='Replied On', readonly=True, copy=False)
    hold_reminder_date = fields.Datetime(string='Last On Hold Reminder', readonly=True, copy=False)
    hold_reminder_count = fields.Integer(string='On Hold Reminders', readonly=True, copy=False)

    delivery_date = fields.Datetime(string='Delivered On', readonly=True, copy=False)
    approval_warning_date = fields.Datetime(string='Approval Reminder Sent On', readonly=True, copy=False)
    approval_deadline = fields.Date(string='Automatic Approval On', compute='_compute_approval_deadline')

    @api.depends('stage', 'central_task_id', 'last_central_update', 'last_reminder_date', 'hold_reply_date')
    def _compute_can_remind(self):
        limit = fields.Datetime.now() - timedelta(days=REMIND_AFTER_DAYS)
        for ticket in self:
            waits_for_support = ticket.stage in SUPPORT_STAGES or (
                ticket.stage == 'on_hold' and ticket.hold_reply_date)
            dates = [d for d in (
                ticket.last_central_update, ticket.last_reminder_date, ticket.hold_reply_date) if d]
            ticket.can_remind = bool(
                waits_for_support and ticket.central_task_id and dates and max(dates) <= limit)

    @api.depends('stage', 'delivery_date', 'approval_warning_date')
    def _compute_approval_deadline(self):
        for ticket in self:
            if ticket.stage != 'delivery' or not ticket.delivery_date:
                ticket.approval_deadline = False
                continue
            deadline = ticket.delivery_date.date() + timedelta(days=APPROVE_AFTER_DAYS)
            if ticket.approval_warning_date:
                # The customer always keeps the announced days after the reminder
                deadline = max(deadline, ticket.approval_warning_date.date() + timedelta(
                    days=WARN_BEFORE_APPROVAL_DAYS))
            ticket.approval_deadline = deadline

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._check_attachment_size(vals)
            vals['central_uuid'] = str(uuid.uuid4())
        return super().create(vals_list)

    def write(self, vals):
        # Our own flows (change request, cancellation) add to the description with sudo()
        if not self.env.su and CONTENT_FIELDS & vals.keys() and any(t.stage != 'unsent' for t in self):
            raise UserError(_("This ticket has been sent to support and can no longer be edited."))
        self._check_attachment_size(vals)
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_only_drafts(self):
        if any(ticket.stage != 'unsent' for ticket in self):
            raise UserError(_("Only drafts can be deleted. Cancel the ticket instead."))

    @api.model
    def _check_attachment_size(self, vals):
        if vals.get('attachment_file') and len(vals['attachment_file']) * 3 / 4 > MAX_ATTACHMENT_SIZE:
            raise ValidationError(_("File size too large! Screenshots must be a maximum of 2MB."))

    # ------------------------------------------------------------
    # Central Odoo
    # ------------------------------------------------------------

    def _call_central(self, route, params, timeout=10):
        """Call the central ticket API.

        :return: the result of the call
        :raise UserError: when support did not receive or refused it
        """
        url_param, default_url, default_token = CENTRAL_ROUTES[route]
        # sudo: ticket users cannot read system parameters
        get_param = self.env['ir.config_parameter'].sudo().get_param
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f"Bearer {get_param('central_odoo.token', default_token)}",
        }
        try:
            response = requests.post(
                get_param(url_param, default_url), json={'params': params}, headers=headers, timeout=timeout)
            if response.status_code == 413:
                raise UserError(_("The screenshots are too large to send. Please remove some or make them smaller."))
            response.raise_for_status()
            result = response.json().get('result') or {}
        except (requests.RequestException, ValueError) as error:
            _logger.error("Central ticket API %s, ticket %s: %s", route, self.ids, error)
            result = {}
        if result.get('status') != 'success':
            if result:
                _logger.error("Central ticket API %s, ticket %s: %s", route, self.ids, result.get('message'))
            raise UserError(_("Support could not be reached. Nothing was sent; please try again in a few minutes."))
        return result

    def _call_central_api_respond(self, action, reason="", **params):
        self.ensure_one()
        self._call_central(
            'respond',
            {'central_task_id': self.central_task_id, 'action': action, 'reason': reason, **params},
            timeout=30,
        )

    def _embed_images(self, html):
        """Return `html` with the screenshots inside it as data URIs: the central Odoo
        cannot open this database's image URLs. The images are linked to the ticket."""
        self.ensure_one()
        base_url = self.get_base_url()

        def embed(match):
            if match[2] not in ('', base_url):
                return match[0]
            # sudo: an image pasted in a new ticket is linked to no record, so only its
            # author may read it, also when a manager sends the ticket; checked below
            attachment = self.env['ir.attachment'].sudo().browse(int(match[3])).exists()
            if not attachment or not (
                attachment.create_uid == self.create_uid or attachment.sudo(False).has_access('read')
            ):
                return match[0]
            if attachment.res_model in ('customer.ticket', 'customer.ticket.wizard') and (
                not attachment.res_id or attachment.res_model != self._name
            ):
                attachment.write({'res_model': self._name, 'res_id': self.id})
            if not attachment.raw or not (attachment.mimetype or '').startswith('image/'):
                return match[0]
            return f'src="data:{attachment.mimetype};base64,{base64.b64encode(attachment.raw).decode()}"'

        return EDITOR_IMAGE.sub(embed, str(html or ''))

    def _get_stage_vals(self, stage):
        """Values that go with entering `stage`: they restart the reminder and approval periods."""
        now = fields.Datetime.now()
        vals = {'stage': stage, 'last_central_update': now}
        if stage == 'on_hold':
            vals.update(on_hold_date=now, hold_reply_date=False, hold_reminder_date=False, hold_reminder_count=0)
        elif stage == 'delivery':
            vals.update(delivery_date=now, approval_warning_date=False)
        return vals

    # ------------------------------------------------------------
    # Customer actions
    # ------------------------------------------------------------

    def action_send(self):
        """Send the draft to the central Odoo; from then on it can no longer be edited."""
        self.ensure_one()
        if self.stage != 'unsent':
            raise UserError(_("This ticket has already been sent."))
        if is_html_empty(self.description):
            raise UserError(_("Please describe your request before sending the ticket."))

        # sudo: ticket users cannot read system parameters
        alias = (self.env['ir.config_parameter'].sudo().get_param('base_nametech.client_alias') or '').strip()
        if not alias:
            raise UserError(_(
                "A client alias must be defined in the settings to create a ticket. "
                "Please contact your support team."
            ))
        sent_today = self.with_context(active_test=False).search_count([
            ('create_uid', '=', self.create_uid.id),
            ('sent_date', '>=', fields.Date.today()),
        ])
        if sent_today >= DAILY_TICKET_LIMIT:
            raise ValidationError(_("Security Limit: You cannot open more than 10 tickets per day."))

        attachment_file = self.with_context(bin_size=False).attachment_file
        result = self._call_central('create', {
            "title": self.name,
            "description": self._embed_images(self.description),
            "is_urgent": self.is_urgent,
            "customer_ref": alias,
            "remote_ticket_id": self.id,
            "remote_ticket_uuid": self.central_uuid,
            "attachment_file": attachment_file.decode() if attachment_file else False,
            "attachment_filename": self.attachment_filename or "ekran_goruntusu.png",
            "ticket_create_uid": self.create_uid.name,
        }, timeout=30)

        vals = {
            **self._get_stage_vals('draft'),
            'central_task_id': result.get('central_task_id'),
            'sent_date': fields.Datetime.now(),
        }
        if self.ticket_number in (False, 'New'):
            vals['ticket_number'] = self.env['ir.sequence'].next_by_code('customer.ticket') or 'TCK-000'
        self.write(vals)

    def action_remind(self):
        self.ensure_one()
        if not self.can_remind:
            raise UserError(_(
                "You can send a reminder when support has not updated the ticket for %(days)s days.",
                days=REMIND_AFTER_DAYS))
        self.last_reminder_date = fields.Datetime.now()
        self.message_post(body=_("Reminder sent to support."))
        self._call_central_api_respond('remind')
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'success',
                'message': _("Your reminder has been sent to support."),
                # Closing an action reloads the view, so the button disappears
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

    def action_approve(self):
        """Trigger to send approval to Central Odoo"""
        self.ensure_one()
        self.write(self._get_stage_vals('done'))
        self._call_central_api_respond('approve')

    def _approve_automatically(self):
        self.ensure_one()
        self.write(self._get_stage_vals('done'))
        self.message_post(body=_(
            "Approved automatically: no answer within %(days)s days of delivery.", days=APPROVE_AFTER_DAYS))
        self._call_central_api_respond('approve', automatic=True)

    def _action_open_wizard(self, name, action_type):
        self.ensure_one()
        return {
            'name': name,
            'type': 'ir.actions.act_window',
            'res_model': 'customer.ticket.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_ticket_id': self.id, 'default_action_type': action_type}
        }

    def action_open_change_wizard(self):
        return self._action_open_wizard(_('Request Change'), 'change')

    def action_open_cancel_wizard(self):
        return self._action_open_wizard(_('Cancel Ticket'), 'cancel')

    def action_open_reply_wizard(self):
        return self._action_open_wizard(_('Reply to Support'), 'reply')

    def action_book_appointment(self):
        self.ensure_one()

        if not self.contact_person_calendar_link:
            raise ValidationError(_("No appointment link could be found for your company representative!"))

        return {
            'type': 'ir.actions.act_url',
            'url': self.contact_person_calendar_link,
            'target': 'new',
        }

    def _append_description(self, title, text):
        """Add a dated block, e.g. a change request, under the description."""
        self.ensure_one()
        date = fields.Datetime.context_timestamp(self, fields.Datetime.now()).strftime('%Y-%m-%d %H:%M')
        # sudo: the description of a sent ticket is closed to users
        self.sudo().description = Markup('%s<br/><hr/><strong>[%s - %s]:</strong> %s') % (
            self.description or '', date, title, Markup('<br/>').join(text.split('\n')))

    # ------------------------------------------------------------
    # Updates and follow-up
    # ------------------------------------------------------------

    def _send_customer_email(self, template_xmlid):
        self.ensure_one()
        template = self.env.ref(template_xmlid, raise_if_not_found=False)
        if template and self.create_uid.email:
            template.send_mail(self.id, force_send=True)

    def _send_customer_stage_email_notification(self, new_stage):
        """Tell the customer that the ticket now waits for them"""
        template = {
            'on_hold': 'customer_ticket.email_template_ticket_on_hold',
            'delivery': 'customer_ticket.email_template_ticket_delivery',
        }.get(new_stage)
        if template:
            self._send_customer_email(template)

    def _pull_stage(self):
        """Bring the ticket in line with its central task.

        :raise UserError: when the central Odoo did not answer
        """
        self.ensure_one()
        result = self._call_central('get_stage', {'central_task_id': self.central_task_id}, timeout=5)
        stage_name_mapping = {
            'talep': 'draft',
            'to-do': 'queue',
            'islemde': 'process',
            'beklemede': 'on_hold',
            'kontrol/mutaala': 'review',
            'teslim': 'delivery'
        }
        state = result.get('state')

        # State and archiving come before the kanban stage
        if state == '1_done':
            stage = 'done'
        elif state == '1_canceled' or not result.get('active', True):
            stage = 'cancel'
        elif state == '02_changes_requested':
            stage = 'change'
        else:
            stage = stage_name_mapping.get((result.get('stage_name') or '').lower().strip())

        # `or False`: an empty value from the API equals an empty field
        new_values = {
            'confirmation_status': result.get('client_note') or False,
            'contact_person_name': result.get('rep_name') or False,
            'contact_person_email': result.get('rep_email') or False,
            'contact_person_calendar_link': result.get('rep_calendar_link') or False,
        }
        vals = {name: value for name, value in new_values.items() if self[name] != value}
        if vals:
            vals['last_central_update'] = fields.Datetime.now()
        stage_changed = stage and self.stage != stage
        if stage_changed:
            vals.update(self._get_stage_vals(stage))
        if vals:
            self.write(vals)
        if stage_changed:
            self._send_customer_stage_email_notification(stage)

    @api.model
    def cron_pull_stage_updates(self, *args, **kwargs):
        """Pull the changes of all open tickets; also the Refresh button of the list"""
        tickets = self.search([('stage', 'not in', ['unsent', 'done', 'cancel']), ('central_task_id', '>', 0)])
        for ticket in tickets:
            ticket._run_safely(ticket._pull_stage)
        return {
            'type': 'ir.actions.client',
            'tag': 'reload'
        }

    @api.model
    def _cron_follow_up(self):
        """Daily: remind customers of tickets that wait for them, approve unanswered deliveries"""
        tickets = self.search([('stage', 'in', ['on_hold', 'delivery']), ('central_task_id', '>', 0)])
        for ticket in tickets:
            ticket._run_safely(ticket._follow_up)

    def _run_safely(self, method):
        """Run `method` for one ticket of a batch: a failure is logged and undoes only this ticket."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                method()
        except Exception:
            _logger.exception("Customer ticket %s: %s failed", self.id, method.__name__)

    def _follow_up(self):
        # First the current stage: support may have taken the ticket back since the last pull
        self._pull_stage()
        now = fields.Datetime.now()
        today = now.date()
        if self.stage == 'on_hold' and not self.hold_reply_date and self.hold_reminder_count < HOLD_REMINDER_LIMIT:
            since = self.hold_reminder_date or self.on_hold_date
            if since and (today - since.date()).days >= REMIND_AFTER_DAYS:
                self.write({'hold_reminder_date': now, 'hold_reminder_count': self.hold_reminder_count + 1})
                self._send_customer_email('customer_ticket.email_template_ticket_on_hold_reminder')
        elif self.stage == 'delivery' and self.delivery_date:
            if not self.approval_warning_date:
                if (self.approval_deadline - today).days <= WARN_BEFORE_APPROVAL_DAYS:
                    self.approval_warning_date = now
                    self._send_customer_email('customer_ticket.email_template_ticket_approval_warning')
            elif self.approval_deadline <= today:
                self._approve_automatically()
