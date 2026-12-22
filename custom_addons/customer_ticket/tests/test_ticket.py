import base64
import importlib.util
from datetime import timedelta
from unittest.mock import Mock, patch

import requests

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import file_path, mute_logger

PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')
TICKET_LOGGER = 'odoo.addons.customer_ticket.models.ticket'


@tagged('post_install', '-at_install')
class TestCustomerTicket(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['res.lang']._activate_lang('en_US')
        # The scheduled actions work on all tickets: keep the database's own out of the tests
        cls.env['customer.ticket'].search([]).active = False
        cls.env['ir.config_parameter'].set_param('base_nametech.client_alias', 'test-customer')
        groups = 'base.group_user,customer_ticket.group_customer_ticket_user'
        cls.user = new_test_user(cls.env, 'ticket-user', groups=groups, email='user@example.com')
        cls.manager = new_test_user(
            cls.env, 'ticket-manager', groups=groups + ',customer_ticket.group_customer_ticket_manager')

    def setUp(self):
        super().setUp()
        self.central = {'stage_name': 'Talep', 'state': '01_in_progress', 'active': True}
        self.calls = []
        self.mails = []

        def post(url, json=None, **kwargs):
            self.calls.append((url.rsplit('/', 1)[-1], json['params']))
            result = {'status': 'success', 'central_task_id': 99, **self.central}
            return Mock(status_code=200, json=lambda: {'result': result})

        def send_customer_email(ticket, template):
            self.mails.append(template.rsplit('email_template_ticket_', 1)[-1])

        self.post = self._patch('odoo.addons.customer_ticket.models.ticket.requests.post', side_effect=post)
        patcher = patch.object(type(self.env['customer.ticket']), '_send_customer_email', send_customer_email)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _draft(self, **vals):
        return self.env['customer.ticket'].with_user(self.user).create({
            'name': 'Help', 'description': '<p>Text</p>', **vals})

    def _sent(self, stage='draft', days_ago=0, **vals):
        """A sent ticket that entered `stage` some days ago"""
        ticket = self._draft(**vals)
        ticket.action_send()
        ticket.write(ticket._get_stage_vals(stage))
        self.central['stage_name'] = {'on_hold': 'Beklemede', 'delivery': 'Teslim'}.get(stage, 'Talep')
        self._shift(ticket, days_ago)
        self.calls.clear()
        return ticket

    def _shift(self, ticket, days):
        """Let `days` pass for the ticket"""
        names = ('last_central_update', 'last_reminder_date', 'on_hold_date', 'hold_reply_date',
                 'hold_reminder_date', 'delivery_date', 'approval_warning_date')
        ticket.write({name: ticket[name] - timedelta(days=days) for name in names if ticket[name]})

    def _follow_up(self):
        self.env['customer.ticket']._cron_follow_up()

    def _wizard(self, ticket, action_type, **vals):
        self.env['customer.ticket.wizard'].with_user(self.user).create({
            'ticket_id': ticket.id, 'action_type': action_type, **vals}).action_submit()

    # Draft and sending

    def test_draft_is_not_sent_and_stays_editable(self):
        ticket = self._draft()
        ticket.name = 'Better subject'
        self.assertEqual(ticket.stage, 'unsent')
        self.assertEqual(ticket.ticket_number, 'New')
        self.assertFalse(self.calls)
        ticket.unlink()

    def test_send(self):
        ticket = self._draft(attachment_file=base64.b64encode(PNG), attachment_filename='a.png')
        ticket.action_send()
        self.assertEqual((ticket.stage, ticket.central_task_id), ('draft', 99))
        self.assertNotEqual(ticket.ticket_number, 'New')
        [(route, params)] = self.calls
        self.assertEqual(route, 'create')
        self.assertEqual(params['remote_ticket_uuid'], ticket.central_uuid)
        self.assertEqual(params['customer_ref'], 'test-customer')
        self.assertEqual(base64.b64decode(params['attachment_file']), PNG)
        with self.assertRaises(UserError):
            ticket.action_send()

    def test_sent_ticket_is_closed(self):
        ticket = self._sent()
        for vals in ({'name': 'X'}, {'description': 'X'}, {'is_urgent': True}, {'attachment_file': False}):
            with self.assertRaises(UserError):
                ticket.write(vals)
        with self.assertRaises(UserError):
            ticket.unlink()

    def test_failed_send_keeps_the_draft(self):
        ticket = self._draft()
        self.post.side_effect = requests.ConnectionError('down')
        with mute_logger(TICKET_LOGGER), self.assertRaises(UserError):
            ticket.action_send()
        self.assertEqual(ticket.stage, 'unsent')

    def test_send_needs_description_and_alias(self):
        with self.assertRaises(UserError):
            self._draft(description='<p><br></p>').action_send()
        self.env['ir.config_parameter'].set_param('base_nametech.client_alias', ' ')
        with self.assertRaises(UserError):
            self._draft().action_send()
        self.assertFalse(self.calls)

    def test_daily_limit_counts_sent_tickets(self):
        self._draft()
        for _index in range(10):
            self._sent()
        with self.assertRaises(ValidationError):
            self._draft().action_send()

    def test_attachment_size_limit(self):
        ticket = self._draft()
        with self.assertRaises(ValidationError):
            ticket.attachment_file = base64.b64encode(b'x' * (2 * 1024 * 1024 + 10))

    def test_duplicate_is_a_new_draft(self):
        copy = self._sent().copy()
        self.assertEqual((copy.stage, copy.central_task_id, copy.ticket_number), ('unsent', 0, 'New'))
        self.assertTrue(copy.central_uuid)

    # Screenshots

    def _image(self, user, **vals):
        return self.env['ir.attachment'].with_user(user).create({
            'name': 'shot.png', 'raw': PNG, 'res_model': 'customer.ticket', **vals})

    def test_screenshot_travels_with_the_description(self):
        image = self._image(self.user)
        ticket = self._draft(description=f'<p>See <img src="{image.image_src}"/></p>')
        # The manager cannot read an image that is linked to no record yet
        ticket.with_user(self.manager).action_send()
        description = self.calls[0][1]['description']
        self.assertIn(f'src="data:image/png;base64,{base64.b64encode(PNG).decode()}"', description)
        self.assertNotIn('/web/image', description)
        self.assertEqual(image.res_id, ticket.id)

    def test_image_of_someone_else_is_not_sent(self):
        image = self._image(self.env.ref('base.user_admin'))
        with self.assertRaises(AccessError):
            image.with_user(self.user).read(['raw'])
        ticket = self._draft(description=f'<p>See <img src="{image.image_src}"/></p>')
        ticket.action_send()
        self.assertNotIn('data:', self.calls[0][1]['description'])

    def test_image_of_another_site_is_left_alone(self):
        image = self._image(self.user)
        ticket = self._draft(description=f'<img src="https://other.example.com{image.image_src}"/>')
        ticket.action_send()
        self.assertNotIn('data:', self.calls[0][1]['description'])

    # Reminder to support

    def test_remind_after_five_days(self):
        ticket = self._sent(days_ago=4)
        self.assertFalse(ticket.can_remind)
        with self.assertRaises(UserError):
            ticket.action_remind()
        self._shift(ticket, 1)
        self.assertTrue(ticket.can_remind)
        ticket.action_remind()
        self.assertEqual(self.calls[0][1]['action'], 'remind')
        self.assertFalse(ticket.can_remind)
        self._shift(ticket, 5)
        self.assertTrue(ticket.can_remind)

    def test_no_reminder_while_customer_must_act(self):
        for stage in ('on_hold', 'delivery', 'done', 'cancel'):
            self.assertFalse(self._sent(stage, days_ago=9).can_remind, stage)

    def test_support_update_restarts_the_period(self):
        ticket = self._sent(days_ago=6)
        self.central['client_note'] = 'Working on it'
        self.env['customer.ticket'].cron_pull_stage_updates()
        self.assertEqual(ticket.confirmation_status, 'Working on it')
        self.assertFalse(ticket.can_remind)

    def test_pull_without_change_keeps_the_period(self):
        ticket = self._sent(days_ago=6)
        self.env['customer.ticket'].cron_pull_stage_updates()
        self.assertTrue(ticket.can_remind)

    # On hold

    def test_on_hold_reminders_stop_after_three(self):
        ticket = self._sent('on_hold')
        for _index in range(5):
            self._shift(ticket, 5)
            self._follow_up()
            self._follow_up()
        self.assertEqual(self.mails, ['on_hold_reminder'] * 3)

    def test_reply(self):
        ticket = self._sent('on_hold', days_ago=4)
        image = self._image(self.user, res_model='customer.ticket.wizard')
        self._wizard(ticket, 'reply', reply_body=f'<p>Here <img src="{image.image_src}"/></p>')
        params = self.calls[0][1]
        self.assertEqual(params['action'], 'reply')
        self.assertIn('data:image/png', params['reason'])
        self.assertIn('Here', ticket.message_ids[0].body)
        self.assertEqual((image.res_model, image.res_id), ('customer.ticket', ticket.id))
        self._shift(ticket, 5)
        self._follow_up()
        self.assertFalse(self.mails)
        self.assertTrue(ticket.can_remind)

    # Delivery

    def test_automatic_approval_after_ten_days(self):
        ticket = self._sent('delivery', days_ago=6)
        self._follow_up()
        self.assertFalse(self.mails)
        self._shift(ticket, 1)
        self._follow_up()
        self.assertEqual(self.mails, ['approval_warning'])
        self._shift(ticket, 2)
        self._follow_up()
        self.assertEqual(ticket.stage, 'delivery')
        self._shift(ticket, 1)
        self._follow_up()
        self.assertEqual(ticket.stage, 'done')
        self.assertEqual(self.calls[-1][1]['action'], 'approve')
        self.assertTrue(self.calls[-1][1]['automatic'])

    def test_no_approval_without_reminder(self):
        ticket = self._sent('delivery', days_ago=30)
        self._follow_up()
        self.assertEqual(ticket.stage, 'delivery')
        self.assertEqual(ticket.approval_deadline, fields.Date.today() + timedelta(days=3))

    def test_no_approval_when_support_took_the_ticket_back(self):
        ticket = self._sent('delivery', days_ago=7)
        self._follow_up()
        self._shift(ticket, 3)
        self.central['stage_name'] = 'Islemde'
        self._follow_up()
        self.assertEqual(ticket.stage, 'process')

    def test_no_approval_when_central_is_down(self):
        ticket = self._sent('delivery', days_ago=7)
        self._follow_up()
        self._shift(ticket, 3)
        self.post.side_effect = requests.ConnectionError('down')
        with mute_logger(TICKET_LOGGER):
            self._follow_up()
        self.assertEqual(ticket.stage, 'delivery')

    def test_change_request_stops_the_approval(self):
        ticket = self._sent('delivery', days_ago=9)
        self._wizard(ticket, 'change', reason='Bigger <logo>\nplease')
        self.assertEqual(ticket.stage, 'change')
        self.assertFalse(ticket.approval_deadline)
        self.assertIn('Bigger &lt;logo&gt;<br>please', ticket.description)
        self.assertEqual(self.calls[0][1]['action'], 'reject')

    # Pull

    def test_cancelled_centrally(self):
        ticket = self._sent()
        self.central['state'] = '1_canceled'
        self.env['customer.ticket'].cron_pull_stage_updates()
        self.assertEqual(ticket.stage, 'cancel')

    def test_drafts_are_not_pulled(self):
        self._draft()
        self.env['customer.ticket'].cron_pull_stage_updates()
        self.assertFalse(self.calls)

    # Migration

    def test_migration(self):
        lost, delivered = self._draft(), self._sent('delivery')
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE customer_ticket SET stage='draft', central_uuid=NULL, central_task_id=NULL WHERE id=%s", [lost.id])
        self.env.cr.execute(
            "UPDATE customer_ticket SET sent_date=NULL, delivery_date=NULL, last_central_update=NULL WHERE id=%s",
            [delivered.id])
        self.env['res.lang']._activate_lang('nl_BE')
        template = self.env.ref('customer_ticket.email_template_ticket_delivery')
        template.with_context(lang='nl_BE').body_html = '<p>Oude tekst</p>'
        self.env.flush_all()
        path = file_path('customer_ticket/migrations/19.0.3.0.0/post-migrate.py')
        spec = importlib.util.spec_from_file_location('customer_ticket_post_migrate', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, '19.0.2.0.0')
        self.env.invalidate_all()
        self.assertEqual(lost.stage, 'unsent')
        self.assertNotIn('Oude tekst', template.with_context(lang='nl_BE').body_html)
        self.assertTrue(lost.central_uuid)
        self.assertFalse(lost.sent_date)
        self.assertEqual(delivered.stage, 'delivery')
        self.assertTrue(delivered.sent_date and delivered.last_central_update)
        self.assertEqual(delivered.approval_deadline, fields.Date.today() + timedelta(days=10))


@tagged('post_install', '-at_install')
class TestCustomerTicketMail(TransactionCase):

    def test_templates_render(self):
        self.env['res.lang']._activate_lang('en_US')
        self.env.user.write({'email': 'me@example.com', 'lang': 'en_US'})
        ticket = self.env['customer.ticket'].create({'name': 'Help'})
        ticket.write(ticket._get_stage_vals('delivery'))
        for name, text in (
            ('on_hold', 'Ticket On Hold'), ('on_hold_reminder', 'Waiting for You'),
            ('delivery', 'approved automatically on'), ('approval_warning', 'approved automatically on'),
        ):
            template = self.env.ref(f'customer_ticket.email_template_ticket_{name}')
            values = template._generate_template(ticket.ids, ('subject', 'body_html', 'email_to'))[ticket.id]
            self.assertIn(text.lower(), str(values['body_html']).lower())
            self.assertEqual(values['email_to'], 'me@example.com')
