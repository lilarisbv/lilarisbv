{
    'name': 'Customer Support Ticket',
    'version': '19.0.3.0.0',
    'category': 'Services',
    'summary': 'Create support tickets and follow them until approval',
    'description': """
        Customer Support Ticket
        =======================
        Customers write tickets as drafts, send them to NameTech support, follow
        their stage, remind support, reply, and approve or reject the delivery.
    """,
    'author': 'NameTech Solutions BV',
    'website': 'https://nametech.be',
    'license': 'LGPL-3',
    'depends': [
        'base',
        'mail',
        'web',
        'web_tour',
    ],
    'data': [
        'security/customer_ticket_security.xml',
        'security/ir.model.access.csv',
        'data/lilaris_data.xml',
        'views/ticket_views.xml',
        'data/ir_cron.xml',
        'wizard/ticket_wizard_view.xml',
        'views/email_templates.xml',
        'views/help_views.xml',
        'data/ticket_tour.xml',
    ],
    'assets': {
            'web.assets_backend': [
                'customer_ticket/static/src/js/ticket_tour.js',
            ],
        },
    'installable': True,
    'application': True,
    'auto_install': False,
    'icon': '/customer_ticket/static/description/icon.png',
}