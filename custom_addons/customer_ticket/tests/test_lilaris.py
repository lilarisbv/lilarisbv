from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestLilaris(TransactionCase):

    def test_every_internal_user_sees_all_tickets(self):
        ticket = self.env['customer.ticket'].create({'name': 'Help'})
        user = new_test_user(self.env, 'lilaris-user', groups='base.group_user')
        self.assertIn(ticket, self.env['customer.ticket'].with_user(user).search([]))

    def test_client_alias(self):
        self.assertEqual(self.env['ir.config_parameter'].get_param('base_nametech.client_alias'), 'lilaris')
