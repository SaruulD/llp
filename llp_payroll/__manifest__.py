# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

{
    'name': 'LLP Payroll',
    'category': 'Hidden',
    'summary': 'Payroll',
    'website': '',
    'description': """
    Payroll
    """,
    'depends': ['hr', 'base', 'mail' , 'llp_hr_timeplan', 'llp_hr', 'llp_regulation', 'llp_hr_insurance_type', 'hr_skills', 'llp_hr_contract', 'llp_hr_benifit', 'llp_hr_offboarding'],
    'data': [
        'security/security.xml',    
        'security/ir.model.access.csv',
        'security/my_salary_security.xml',
        'data/mail_data_template.xml',
        'views/llp_payroll_rule_views.xml',
        'views/llp_payroll_structure_views.xml',
        'views/llp_payroll_report_config_views.xml',
        'views/llp_payroll_employee_vacation_views.xml',
        'views/llp_payroll_employee_debt_views.xml',
        'views/llp_payroll_unit_views.xml',
        'views/llp_payroll_views.xml',
        'wizard/llp_payroll_payment_request_views.xml',
        'wizard/llp_payroll_account_move_views.xml',
        'wizard/llp_payroll_edit_wizard_views.xml',
        'wizard/llp_payroll_draft_confirm_views.xml',
        'report/llp_payroll_salary_report_views.xml',
        'report/llp_payroll_bank_report_views.xml',
        'report/llp_payroll_salary_matrix_pdf.xml',
        'report/llp_payroll_insurance_import_views.xml',
        'report/llp_payroll_insurance_tax_report_views.xml',
        'report/llp_payroll_income_tax_import_views.xml',
        # 'report/llp_payroll_employee_report.xml',
        'views/menu_views.xml',
        'views/llp_payroll_my_salary_views.xml',
    ],
    'installable': True,
    'application': True,
    'version': '18.1.3',
    'license': 'LGPL-3',
    'assets' : {
        'web.assets_backend': [
            'llp_payroll/static/src/js/llp_payroll_sheet.js',
            'llp_payroll/static/src/css/payroll_table.css',
            'llp_payroll/static/src/xml/llp_payroll_sheet.xml',
        ],
        # 'web.assets_qweb': [
        #     'llp_payroll/static/src/xml/llp_payroll_sheet.xml',
        # ],
    }, 
}
