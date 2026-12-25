# -*- coding: utf-8 -*-

from odoo import api, fields, models, _ # type: ignore
from odoo.exceptions import UserError # type: ignore
import logging
import re
_logger = logging.getLogger(__name__)
from functools import partial
from operator import itemgetter
from odoo.tools.safe_eval import safe_eval # type: ignore
import base64
from dateutil.relativedelta import relativedelta
from markupsafe import Markup 

# Томьёон дахь prev_salary('КОД' хэсэг. Доторх код нь энэ сарын утгаар солигдох ёсгүй.
PREV_SALARY_RE = re.compile(r'''\bprev_salary\s*\(\s*(?:'[^'\n]*'|"[^"\n]*")''')


class _SummedRecordset:
    """Дүрмийн python_code дотор ганц мөр мэт (object.field) хандахад,
    доор нь олон мөр (жишээ нь өдөр тутмын time.planing.lines) байвал
    тоон талбаруудыг нийлбэрээр нь буцаана; бусад бүх хандалт (метод
    дуудлага, ганц мөрийн үед талбарт хандах гэх мэт) шууд recordset
    рүү дамжина."""

    def __init__(self, records):
        self._records = records

    def __getattr__(self, name):
        if len(self._records) > 1:
            field = self._records._fields.get(name)
            if field and field.type in ('integer', 'float', 'monetary'):
                return sum(self._records.mapped(name))
        return getattr(self._records, name)

    def __bool__(self):
        return bool(self._records)


class LLPPayroll(models.Model):
    _name = 'llp.payroll'
    _inherit = ['mail.thread']
    _description = "LLP payroll"
    _order = "create_date desc"

    def _model_id_domain(self):
        model = self.env['ir.model']._get(self._name)
        return [('model_id', '=', model.id)]

    name = fields.Char(string='Code',tracking=True, readonly=True)
    start_date = fields.Date(string="Start Date", required=True, tracking=True)
    end_date = fields.Date(string="End Date", required=True, tracking=True)
    # dynamic_workflow_id = fields.Many2one(
    #     'dynamic.workflow',
    #     string="Dynamic workflow",
    #     domain=_model_id_domain,
    # )

    company_id = fields.Many2one('res.company', string="Company",default=lambda self: self.env.company,)
	
    department_id = fields.Many2many('hr.department',string="Department",tracking=True,
        domain="['|', ('company_id', '=', company_id), ('company_id', '=', False)]")
    struct_id = fields.Many2one('llp.payroll.structure',string="Stucture", domain="[('state','=','done')]",tracking=True)
    line_ids = fields.One2many('llp.payroll.line','payroll_id',string="Lines")
    employee_ids = fields.Many2many('hr.employee', string="Employees",
        compute='_compute_employee_ids', search='_search_employee_ids')
    state = fields.Selection([
        ('draft','Draft'),
        ('sent','Sent'),
        ('pending','Pending'),
        ('verify','Verify'),
        ('confirmed','Confirmed'),
        ('done','Done'),
        ('closed','Closed')
    ],string='State',default='draft',tracking=True)
    history_ids = fields.One2many('request.history','payroll_id',string="State History")
    payment_history_ids = fields.One2many('payroll.payment.history', 'payroll_id', string="Payment history")

    @api.depends('line_ids.employee_id')
    def _compute_employee_ids(self):
        for rec in self:
            rec.employee_ids = rec.line_ids.employee_id

    def _search_employee_ids(self, operator, value):
        # Search view-д ажилтны нэрээр хайхад цалингийн мөрийн ажилтнаар шүүнэ.
        return [('line_ids.employee_id', operator, value)]


    def send_mail_to_employees(self):
        """Header-ийн "Send Email" товч: өмнөх зарчмаараа бvх ажилтанд
        (line_ids) илгээнэ, send_mail_ok чагтаар шvvхгvй."""
        self._send_payroll_rule_mail(self.line_ids)

    def send_mail_to_selected_employees(self):
        """"Employee" табан дээрх, тусдаа "Send Email to Selected" товч:
        зөвхөн send_mail_ok чагтыг тэмдэглэсэн ажилтнуудад л илгээнэ."""
        mail_lines = self.line_ids.filtered(lambda l: l.send_mail_ok)
        if not mail_lines:
            raise UserError(_(
                'Имэйл илгээх ажилтан сонгогдоогvй байна. "Employee" табан '
                'дээрх жагсаалтаас дор хаяж нэг ажилтны "Send Email" '
                'чагтыг тэмдэглэнэ vv.'
            ))
        self._send_payroll_rule_mail(mail_lines)

    def _send_payroll_rule_mail(self, mail_lines):
        self.ensure_one()

        # Тухайн payroll-ийн struct-д хамаарах, send_mail=True бөгөөд имэйл
        # илгээх дараалал (mail_sequence) нь 0-ээс их рулиудыг тэр дарааллаар авна
        struct_lines = self.struct_id.line_ids.filtered(
            lambda l: l.rule_id.send_mail and l.mail_sequence > 0
        ).sorted(key=lambda l: (l.mail_sequence, l.sequence))

        if not struct_lines:
            return

        sent_employees = []      # имэйл амжилттай илгээгдсэн ажилтнууд
        skipped_employees = []   # private_email байхгүй тул имэйл яваагүй ажилтнууд
        no_value_employees = []  # send_mail=True рультэй тохирох дүн олдоогүй тул имэйл яваагүй ажилтнууд

        for line in mail_lines:
            employee = line.employee_id
            employee_label = employee.name or (_('ID %s') % employee.id)

            if not employee.private_email:
                skipped_employees.append(employee_label)
                continue

            values = []

            for struct_line in struct_lines:
                rule = struct_line.rule_id

                rule_value = line.rule_value_ids.filtered(
                    lambda r: r.payroll_rule_id == rule
                )

                if not rule_value:
                    continue

                # sign төрлийн утга char_value дотор, бусад нь value дотор хадгалагдана
                if rule_value.rulefield_type == 'sign':
                    val = rule_value.char_value
                else:
                    val = rule_value.value

                values.append({
                    'name': rule.name,
                    'code': rule.code,
                    'value': val,
                    'need_highlight': rule.need_highlight,
                })

            if not values:
                no_value_employees.append(employee_label)
                continue

            self._send_employee_mail(employee, values)
            sent_employees.append(employee_label)

        # Ажилтан бүрээр имэйл явсан эсэхийг chatter дээр тэмдэглэнэ.
        # Имэйлийн агуулга (body) энд ОРОХГvй - зөвхөн нэр/шалтгаан.
        # Имэйл бvр (_send_employee_mail) model/res_id-гvй явдаг тул
        # тэдгээрийн бvтэн body chatter-т автоматаар давхар бичигдэхгvй.
        body_parts = []
        if sent_employees:
            body_parts.append(_(
                "Дараах ажилтнуудад цалингийн мэдээлэл имэйлээр амжилттай илгээгдлээ:%s"
            ) % ','.join(sent_employees))
        if skipped_employees:
            body_parts.append(_(
                "Дараах ажилтнуудад <b>Хувийн И-Майл (private_email)</b> бүртгэгдээгүй "
                "тул цалингийн мэдээлэл имэйлээр илгээгдсэнгүй:%s"
            ) % ','.join(skipped_employees))
        if no_value_employees:
            body_parts.append(_(
                "Дараах ажилтнуудад имэйлээр илгээх тохирох цалингийн дүн олдоогүй "
                "тул имэйл илгээгдсэнгүй:%s"
            ) % ','.join(no_value_employees))

        if body_parts:
            self.message_post(body='<br/><br/>'.join(body_parts))
 
 
    def _send_employee_mail(self, employee, values):
        self.ensure_one()
 
        template = self.env.ref('llp_payroll.mail_template_payroll') 
        template.with_context(
            employee_id=employee.id,
            employee_values=values,
        ).send_mail(
            self.id,
            force_send=True,
            email_values={
                'auto_delete': True,
                'email_to': employee.private_email,
                # model/res_id-г санаатайгаар хоослож байна: эс тэгвэл
                # илгээсэн имэйл бvрийн БvТЭН body (задаргаа) энэ payroll
                # бичлэгийн chatter/log-т өөрөө автоматаар давхар харагдана.
                # Зөвхөн дээрх нэгтгэсэн (нэр+шалтгаан) мэдэгдэл л chatter-т vлдэнэ.
                'model': False,
                'res_id': False,
                # Subject-ийг ажилтан бүрээр ялгаатай болгож байна: анхны
                # template.subject нь зөвхөн object.name (payroll)-оос
                # тогтдог тул хэд хэдэн ажилтан ижил private_email хуваалцаж
                # байгаа тохиолдолд бүх мэйл яг ижил Subject-тэй болж,
                # имэйл клиент (Gmail гэх мэт) тэднийг нэг thread рүү
                # нэгтгээд зөвхөн сүүлчийн ажилтных л харагддаг байсан.
                'subject': _('Цалингийн хуудас - %(payroll)s - %(employee)s') % {
                    'payroll': self.name,
                    'employee': employee.name,  
                },
            },
        )
 
 
    def _get_employee_header_html(self, employee):
        """Ажилтны нэр / Алба / регистрийн дугаар / албан тушаалыг
        xlsx загварын A5:D6 layout-той адил 2 мөр, 4 баганаар харуулна.
        Ашиглалт: report/mail template дотор
        `t-raw="doc._get_employee_header_html(employee)"`.
        """
        label = "padding: 4px 8px; font-size: 12pt; font-family: 'Arial'; font-weight: bold;"
        value = "padding: 4px 8px; font-size: 12pt; font-family: 'Arial';"
 
        return """
            <table style="border: 1px solid black; border-collapse: collapse;" width="100%%">
                <tr>
                    <td style="%s" width="20%%">Ажилтны нэр</td>
                    <td style="%s" width="30%%">%s</td>
                    <td style="%s" width="20%%">Газар, алба , нэгж</td>
                    <td style="%s" width="30%%">%s</td>
                </tr>
                <tr>
                    <td style="%s">Регистрийн дугаар</td>
                    <td style="%s">%s</td>
                    <td style="%s">Албан тушаал</td>
                    <td style="%s">%s</td>
                </tr>
            </table>
        """ % (
            label, value, employee.name or '',
            label, value, employee.department_id.name or '',
            label, value, employee.identification_id or '',
            label, value, employee.job_id.name or '',
        )
    def _get_employee_report_html(self, values):
        """`values` жагсаалт (`_send_payroll_rule_mail`-с ирнэ, [{'name','code','value'}, ...])-ыг
        № | Нэр | Дүн гэсэн бүрэн хүрээтэй (bordered) хүснэгт болгоно.
        """
        cell = "border: 1px solid black; border-collapse: collapse; padding: 4px 8px; font-size: 11pt; font-family: 'Arial';"
        head = cell + "background-color: #333369; color: white; font-weight: bold; text-align: center;"

        inner = """
            <table style="border: 1px solid black; border-collapse: collapse;" width="100%%">
                <tr>
                    <td style="%s" width="10%%">№</td>
                    <td style="%s" width="60%%">Нэр</td>
                    <td style="%s" width="30%%">Дүн</td>
                </tr>
        """ % (head, head, head)

        highlight = cell + "background-color: #A8ECFF;"  # тодруулах мөрийн өнгө

        for index, val in enumerate(values or [], start=1):
            amount = val.get('value')
            if isinstance(amount, (int, float)):
                amount_display = '{:,.2f}'.format(amount)
            else:
                amount_display = amount or ''

            row_style = highlight if val.get('need_highlight') else cell

            inner += """
                <tr>
                    <td style="%s text-align: center;">%s</td>
                    <td style="%s text-align: left;">%s</td>
                    <td style="%s text-align: right;">%s</td>
                </tr>
            """ % (
                row_style, index,
                row_style, val.get('name') or '',
                row_style, amount_display,
            )

        inner += "</table>"

        return """
            <table width="100%%" style="border-collapse: collapse; margin-top: 8px;">
                <tr>
                    <td width="10%%"></td>
                    <td width="80%%">%s</td>
                    <td width="10%%"></td>
                </tr>
            </table>
        """ % inner
    
    def get_company_logo_mail(self, ids):
        """Мэйлийн body_html-д зориулсан лого.
        `get_company_logo_*`-ийн base64 `data:` URI-г Outlook зэрэг
        зарим мэйл клиент дэмждэггүй тул (зураг ачаалахгүй, зөвхөн
        alt текст нь харагдана) үүний оронд Odoo-ийн стандарт
        `/web/image/res.company/<id>/logo` URL ашиглана.
 
        АНХААРАХ: 'web.base.url' систем параметр (Тохиргоо > Техникийн
        > Системийн параметрүүд) нь гадна талаас (хүлээн авагчийн
        мэйл клиентээс) хүрэх боломжтой жинхэнэ домэйн/IP байх ёстой,
        localhost биш.
        """
        report_id = self.browse(ids).exists()
        if not report_id or not report_id.company_id or not report_id.company_id.logo:
            return ''
 
        company = report_id.company_id
        base_url = report_id.get_base_url()
 
        return (
            '<img alt="%s" width="300" src="%s/web/image/res.company/%s/logo" />'
        ) % (company.name or '', base_url, company.id)
 
 
    def get_company_logo_small(self, ids):
        report_id = self.browse(ids)
        image_buf = report_id.company_id.logo_web.decode('utf-8')
        image_str = ''
        if len(image_buf)>10:
            image_str = '<img alt="Embedded Image" width="128" src="data:image/png;base64,%s" />'%(image_buf)
        return image_str
    def get_company_logo_medium(self, ids):
        report_id = self.browse(ids).exists()

        if not report_id:
            return ''
        logo = report_id.company_id.logo_web
        if not logo:
            return ''

        image_buf = logo.decode('utf-8') if isinstance(logo, bytes) else logo

        return (
            '<img alt="Embedded Image" width="300" '
            'src="data:image/png;base64,%s" />'
        ) % image_buf
    def get_company_logo_big(self, ids):
        report_id = self.browse(ids).exists()

        if not report_id or not report_id.company_id:
            return ''

        logo = report_id.company_id.logo_web
        if not logo:
            return ''

        # Odoo binary field нь ихэнхдээ base64 bytes/string хэлбэртэй ирдэг
        image_buf = logo.decode('utf-8') if isinstance(logo, bytes) else logo

        return (
            '<img alt="Company Logo" width="1024" '
            'src="data:image/png;base64,%s" />'
        ) % image_buf
        
    
 

    @api.model
    def create(self, vals):
        seq_code = 'llp.payroll.seq'
        if not self.env['ir.sequence'].sudo().search([('code', '=', seq_code)], limit=1):
            self.env['ir.sequence'].sudo().create({
                'name': 'LLP Payroll Sequence',
                'code': seq_code,
                'prefix': 'PA/%(year)s/',
                'padding': 4,
                'number_next': 1,
                'number_increment': 1,
            })

        vals['name'] = self.env['ir.sequence'].next_by_code(seq_code) or '/'

        result = super(LLPPayroll, self).create(vals)
        return result
    
    def action_send(self):
        if not self.line_ids:
            raise UserError(_(u"No employee information found."))
        self.write({'state':'sent'})
        self.create_history('sent')
        
    def action_approve(self):
        self.write({'state':'pending'})
        self.create_history('pending')

    def action_verify(self):
        self.write({'state':'verify'})
        self.create_history('verify')

    def action_return(self):
        self.write({'state':'draft'})
        self.create_history('draft')

    # def action_confirm(self):
    #     self.write({'state':'confirmed'})
    #     self.create_history('confirmed')
    # def action_confirm(self):
    #     for payroll in self:
    #         payroll.write({'state': 'confirmed'})
    #         payroll.create_history('confirmed')

    #         for line in payroll.line_ids:
    #             # debt rule ашигласан эсэх
    #             if not line.rule_value_ids.filtered('is_debt_rule'):
    #                 continue

    #             loan_lines = self.env['llp.payroll.employee.debt.line'].search([
    #                 ('employee_id', '=', line.employee_id.id),
    #                 ('state', '=', 'waiting_approval_1'),
    #             ])

    #             loan_lines.write({
    #                 'state': 'approve',
    #                 'done_or_not': True
    #             })
    def action_confirm(self):
        for payroll in self:
            # payroll.write({'state': 'confirmed'})
            # payroll.create_history('confirmed')

            for line in payroll.line_ids:
                has_debt_rule = bool(line.rule_value_ids.filtered('is_debt_rule'))
                has_vacation_rule = bool(line.rule_value_ids.filtered('is_vacation_rule'))

                if not has_debt_rule and not has_vacation_rule:
                    continue

                # --- DEBT тал ---
                if has_debt_rule:
                    debt_lines = self.env['llp.payroll.employee.debt.line'].search([
                        ('employee_id', '=', line.employee_id.id),
                        ('debt_id.state', '=', 'done'),
                        ('debt_id.struct_type', '=', payroll.struct_id.struct_type),
                        ('debt_id.month', '>=', payroll.start_date),
                        ('debt_id.month', '<=', payroll.end_date),
                    ])

                    if debt_lines:
                        debt_lines.write({'done_or_not': True})

                        debts = debt_lines.mapped('debt_id')
                        for debt in debts:
                            if debt.line_ids and all(debt.line_ids.mapped('done_or_not')):
                                debt.write({'state': 'closed'})

                # --- VACATION тал ---
                if has_vacation_rule:
                    vacation_lines = self.env['llp.payroll.employee.vacation.line'].search([
                        ('employee_id', '=', line.employee_id.id),
                        ('vacation_id.state', '=', 'done'),
                        ('vacation_id.struct_type', '=', payroll.struct_id.struct_type),
                        ('vacation_id.month', '>=', payroll.start_date),
                        ('vacation_id.month', '<=', payroll.end_date),
                    ])

                    if vacation_lines:
                        vacation_lines.write({'done_or_not': True})

                        vacations = vacation_lines.mapped('vacation_id')
                        for vacation in vacations:
                            if vacation.line_ids and all(vacation.line_ids.mapped('done_or_not')):
                                vacation.write({'state': 'locked'})
                                
                                employees = vacation.line_ids.mapped('employee_id')
                                if vacation.month:
                                    employees.write({'last_vacation_salary_date': vacation.month})

                                    log_message = Markup(_(
                                    "<b style=\"color:#17a2b8\">%(number)s</b> дугаартай эхлэх огноо: "
                                    "<b style=\"color:#17a2b8\">%(start_date)s</b> - дуусах огноо: "
                                    "<b style=\"color:#17a2b8\">%(end_date)s</b>-той цалин бодолтоос"
                                    "<b> Өмнөх ээлжийн амралтын мөнгө бодогдсон огноо, Дараагийн ээлжийн амралтын мөнгө бодох огноо</b> шинэчлэв "
                                )) % {
                                    'number': payroll.name,
                                    'start_date': payroll.start_date,
                                    'end_date': payroll.end_date,
                                }
                                for employee in employees:
                                    employee.message_post(body=log_message)



    def action_payment_request(self):
        self.ensure_one()
        action = self.env.ref('llp_payroll.action_llp_payroll_payment_request').read()[0]
        return action
    

    def action_account_move(self):
        action = self.env["ir.actions.actions"]._for_xml_id("llp_payroll.action_llp_payroll_account_move")
        return action
    
    # def action_get_data(self):
    #     rules = []
    #     lines= []
    #     for pay in self:
    #         employee_ids = self.env['hr.employee'].search([('department_id','=',pay.department_ids.ids),('active','=',True)])

    #         if not pay.line_ids:
    #             for line in pay.struct_id.line_ids:
    #                 is_edit =False
    #                 if line.rule_id.ruleview_type=='edit':
    #                     is_edit = True
    #                 rules.append((0,0,{'payroll_rule_id':line.rule_id.id,
    #                                    'show_in_payroll':line.rule_id.show_in_payroll,
    #                                    'decimal_point':line.rule_id.decimal_point,
    #                                    'rulefield_type':line.rule_id.rulefield_type,
    #                                    'sequence':line.sequence,
    #                                    'value':0,
    #                                    'is_edit':is_edit}))
    #             for employee_id in employee_ids:
    #                 lines.append((0,0,{'rule_value_ids':rules,'employee_id':employee_id.id}))
    #             if lines:
    #                 pay.write({'line_ids':lines})

    #         self.action_computebyQUERY()
    #     return {'type': 'ir.actions.client', 'tag': 'reload'}


    # def action_get_data(self):
    #     for pay in self:
    #         employee_ids = self.env['hr.employee'].search([
    #             ('department_id', 'in', pay.department_id.ids),
    #             ('active', '=', True)
    #         ])

    #         if not pay.line_ids:
    #             lines = []
    #             number = 1

    #             for employee in employee_ids:
    #                 rules = []

    #                 for line in pay.struct_id.line_ids:
    #                     is_edit = line.rule_id.ruleview_type == 'edit'

    #                     rules.append((0, 0, {
    #                         'payroll_rule_id': line.rule_id.id,
    #                         'show_in_payroll': line.rule_id.show_in_payroll,
    #                         'decimal_point': line.rule_id.decimal_point,
    #                         'rulefield_type': line.rule_id.rulefield_type,
    #                         'sequence': line.sequence,
    #                         'value': 0,
    #                         'is_edit': is_edit,
    #                     }))

    #                 lines.append((0, 0, {
    #                     'number': number,
    #                     'rule_value_ids': rules,
    #                     'employee_id': employee.id,
    #                 }))

    #                 number += 1

    #             if lines:
    #                 pay.write({'line_ids': lines})

    #         pay.action_computebyQUERY()

    #     return {'type': 'ir.actions.client', 'tag': 'reload'}


    def action_get_data(self):
        self = self._lock_and_guard()
        for pay in self:
            emp_domain = []
 
            if pay.department_id:
                emp_domain.append(('department_id', 'in', pay.department_id.ids))
 
            if pay.company_id:
                emp_domain.append(('company_id', '=', pay.company_id.id))

            contracts = self.env['hr.contract'].search([
                ('employee_id', '!=', False),
                ('date_start', '<=', pay.end_date),
                ('state', 'in', ['open','close']),
                '|',
                    ('date_end', '=', False),
                    ('date_end', '>=', pay.start_date),
            ])
            emp_domain.append(('id', 'in', contracts.employee_id.ids))

            employee_ids = self.env['hr.employee'].with_context(active_test=False).search(emp_domain)
            pay.line_ids.unlink()
 
            lines = []
            number = 1
            additional_lines = []
            for employee in employee_ids:
                    rules = []
                    additional_lines = []
                    if pay.struct_id.struct_type == 'salary_late':
                        emp_contracts = contracts.filtered(
                            lambda c: c.employee_id.id == employee.id
                        ).sorted('date_start')
                        for contract in emp_contracts:
                            if contract.state =='close':
                                contract_vals = {'contract_id': contract.id}
                                end_bound = contract.date_end or pay.end_date
                                contract_dep = contract.department_id.id
                                balance_lines = self.env['time.balance.line'].search([
                                    ('employee_id', '=', employee.id),
                                    ('date_from', '>=', pay.start_date),
                                    ('date_to', '<=', pay.end_date),
                                    ('department_id', '=', contract_dep),
                                    ('type', '=', 'final'),
                                    ('state','=','accountant'),
                                ])
                                contract_vals['balance_lines'] = [(6, 0, balance_lines.ids)]
                                planing_start = max(contract.date_start, pay.start_date)
                                planing_end = min(end_bound, pay.end_date)
                                self.env.cr.execute(
                                    "select tpls.id from time_planing_lines tpls "
                                    "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                                    "where tpls.employee_id = %s "
                                    "and tpls.date >= %s and tpls.date <= %s",
                                    (employee.id, planing_start, planing_end)
                                )
                                contract_vals['planing_lines'] = [(6, 0, [row[0] for row in self.env.cr.fetchall()])]

                                additional_lines.append((0, 0, contract_vals))

                            else:
                                contract_vals = {'contract_id': contract.id}
                                contract_dep = contract.department_id.id
                                balance_lines = self.env['time.balance.line'].search([
                                    ('employee_id', '=', employee.id),
                                    ('department_id', '=', contract_dep),
                                    ('date_from', '>=', pay.start_date),
                                    ('date_to', '<=', pay.end_date),
                                    ('type', '=', 'final'),
                                    ('state','=','accountant')
                                ])
                                contract_vals['balance_lines'] = [(6, 0, balance_lines.ids)]
                                planing_start = max(contract.date_start, pay.start_date)
                                planing_end = min(contract.date_end or pay.end_date, pay.end_date)
                                self.env.cr.execute(
                                    "select tpls.id from time_planing_lines tpls "
                                    "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                                    "where tpls.employee_id = %s and tpl.state in ('done','lock') "
                                    "and tpls.date >= %s and tpls.date <= %s",
                                    (employee.id, planing_start, planing_end)
                                )
                                contract_vals['planing_lines'] = [(6, 0, [row[0] for row in self.env.cr.fetchall()])]
                                additional_lines.append((0, 0, contract_vals))
                    if self.struct_id.struct_type=='salary_advance':
                        emp_contracts = contracts.filtered(
                            lambda c: c.employee_id.id == employee.id
                        ).sorted('date_start')
                        print('emp_contracts',emp_contracts)
                        for contract in emp_contracts:
                            if contract.state =='close':
                                contract_vals = {'contract_id': contract.id}
                                end_bound = contract.date_end or pay.end_date
                                contract_dep = contract.department_id.id
                                balance_lines = self.env['time.balance.line'].search([
                                    ('employee_id', '=', employee.id),
                                    ('date_from', '>=', pay.start_date),
                                    ('date_to', '<=', pay.end_date),
                                    ('department_id', '=', contract_dep),
                                    ('type', '=', 'advance'),
                                    ('state','=','accountant'),
                                ])
                                contract_vals['balance_lines'] = [(6, 0, balance_lines.ids)]
                                planing_start = max(contract.date_start, pay.start_date)
                                planing_end = min(end_bound, pay.end_date)
                                self.env.cr.execute(
                                    "select tpls.id from time_planing_lines tpls "
                                    "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                                    "where tpls.employee_id = %s "
                                    "and tpls.date >= %s and tpls.date <= %s",
                                    (employee.id, planing_start, planing_end)
                                )
                                contract_vals['planing_lines'] = [(6, 0, [row[0] for row in self.env.cr.fetchall()])]

                                additional_lines.append((0, 0, contract_vals))

                            else:
                                contract_vals = {'contract_id': contract.id}
                                contract_dep = contract.department_id.id
                                balance_lines = self.env['time.balance.line'].search([
                                    ('employee_id', '=', employee.id),
                                    ('department_id', '=', contract_dep),
                                    ('date_from', '>=', pay.start_date),
                                    ('date_to', '<=', pay.end_date),
                                    ('type', '=', 'advance'),
                                    ('state','=','accountant')
                                ])
                                contract_vals['balance_lines'] = [(6, 0, balance_lines.ids)]
                                planing_start = max(contract.date_start, pay.start_date)
                                planing_end = min(contract.date_end or pay.end_date, pay.end_date)
                                self.env.cr.execute(
                                    "select tpls.id from time_planing_lines tpls "
                                    "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                                    "where tpls.employee_id = %s and tpl.state in ('done','lock') "
                                    "and tpls.date >= %s and tpls.date <= %s",
                                    (employee.id, planing_start, planing_end)
                                )
                                contract_vals['planing_lines'] = [(6, 0, [row[0] for row in self.env.cr.fetchall()])]
                                additional_lines.append((0, 0, contract_vals))
                    for line in pay.struct_id.line_ids:
                        is_edit = line.rule_id.ruleview_type == 'edit'
                        python_code = line.rule_id.python_code or ''

                        is_debt_rule = (
                            line.rule_id.object_type == 'debt'
                            and any(
                                x in python_code
                                for x in (
                                    'object.sum_total',
                                    'object.withholding_amount',
                                    'object.sum_loan_amount',
                                )
                            )
                        )

                        is_vacation_rule = (
                            line.rule_id.object_type == 'vacation'
                            and any(
                                x in python_code
                                for x in (
                                    'object.total_vacation_amount',
                                )
                            )
                        )

                        rules.append((0, 0, {
                            'payroll_rule_id': line.rule_id.id,
                            'show_in_payroll': line.rule_id.show_in_payroll,
                            'decimal_point': line.rule_id.decimal_point,
                            'rulefield_type': line.rule_id.rulefield_type,
                            'sequence': line.sequence,
                            'value': 0,
                            'is_edit': is_edit,
                            'is_debt_rule': is_debt_rule,
                            'is_vacation_rule': is_vacation_rule,
                        }))

                    lines.append((0, 0, {
                        'number': number,
                        'rule_value_ids': rules,
                        'employee_id': employee.id,
                        'line_ids': additional_lines,
                    }))

                    number += 1
 
            if lines:
                pay.write({'line_ids': lines})
 
            pay.action_computebyQUERY()
 
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    
    def action_compute(self):

        self = self._lock_and_guard()
        for pay in self:
            if not pay.line_ids:
                raise UserError(_(
                    'Employee information has not been loaded. '
                    'Please click the "Get Data" button first.'
                ))
            pay.action_computebyQUERY()

        return {'type': 'ir.actions.client', 'tag': 'reload'}
    
 
    def action_computebyQUERY(self):
        self.env.cr.execute(
            """
            UPDATE llp_payroll_rule_value A
            SET is_edited = false
            FROM llp_payroll_rule B, llp_payroll_line L
            WHERE A.payroll_rule_id = B.id
              AND A.line_id = L.id
              AND L.payroll_id = %s
              AND B.ruleview_type = 'view'
              AND A.is_edited = true
            """,
            (self.id,)
        )
        query = "select C.id as rule_value_id,D.rule_type as rule_type, D.rulefield_type as rulefield_type, D.object_type as object_type, \
                    G.id as employee , D.ruleview_type as ruleview_type, D.code as code, D.name as rule_name, D.regular_number as regular_number, B.id as line_id, D.python_code as python_code, F.exp_sequence as exp_sequence, C.is_edited as is_edited\
                    from llp_payroll A inner join llp_payroll_line B ON A.id= B.payroll_id \
                        inner join llp_payroll_rule_value C on B.id=C.line_id \
                        inner join llp_payroll_rule D on D.id=C.payroll_rule_id \
                        inner join llp_payroll_structure E ON E.id= A.struct_id \
                        inner join llp_payroll_structure_line F ON F.struct_id= E.id and F.rule_id=D.id\
                        inner join hr_employee G ON G.id=B.employee_id \
                where A.id=%s \
                group by rule_value_id, rule_type, D.rulefield_type, object_type, employee, ruleview_type, code, D.name, B.id,\
                    python_code, regular_number, exp_sequence, is_edited \
                order by F.exp_sequence asc "%(self.id)
        self.env.cr.execute(query)
        dictfetchall = self.env.cr.dictfetchall()

        formulas = {}
        if dictfetchall:
            for dic in dictfetchall:
                group = dic['exp_sequence']
                if group not in formulas:
                    formulas[group] = {'exp_sequence': 0, 'rules': {}}
                formulas[group]['exp_sequence'] = group
                group1 = dic['code']
                if group1 not in formulas[group]['rules']:
                    formulas[group]['rules'][group1] = {
                        'code': '', 'name': '', 'python_code': '', 'rule_type': '',
                        'object_type': '', 'rulefield_type': '', 'employees': {}
                    }
                formulas[group]['rules'][group1]['code'] = group1
                formulas[group]['rules'][group1]['name'] = dic.get('rule_name') or ''
                formulas[group]['rules'][group1]['python_code'] = dic['python_code']
                formulas[group]['rules'][group1]['regular_number'] = dic['regular_number']
                formulas[group]['rules'][group1]['rule_type'] = dic['rule_type']
                formulas[group]['rules'][group1]['object_type'] = dic['object_type']
                formulas[group]['rules'][group1]['rulefield_type'] = dic['rulefield_type']
                group2 = dic['employee']
                if group2 not in formulas[group]['rules'][group1]['employees']:
                    formulas[group]['rules'][group1]['employees'][group2] = {
                        'employee': 0, 'rule_value_id': 0, 'line_id': 0, 'is_edited': False,
                    }
                formulas[group]['rules'][group1]['employees'][group2]['employee'] = dic['employee']
                formulas[group]['rules'][group1]['employees'][group2]['rule_value_id'] = dic['rule_value_id']
                formulas[group]['rules'][group1]['employees'][group2]['line_id'] = dic['line_id']
                formulas[group]['rules'][group1]['employees'][group2]['is_edited'] = dic['is_edited']

        errors_by_rule = {}  # {rule_code: {'error': str, 'python_code': str, 'count': int}} 
        employee_errors = []

        if formulas:
            object_type_base_map = self.env['llp.payroll.rule']._get_object_type_base_map()
            for formula in sorted(formulas.values(), key=itemgetter('exp_sequence')):
                for ruled in sorted(formula['rules'].values(), key=itemgetter('code')):
                    for emp in sorted(ruled['employees'].values(), key=itemgetter('employee')):
                        value = None
                        rule = False
                        if emp['rule_value_id']:
                            rule = self.env['llp.payroll.rule.value'].browse(emp['rule_value_id'])

                        if ruled['rule_type'] == 'code':
                            try:
                                with self.env.cr.savepoint():
                                    value = 0
                                    python_code = ruled['python_code']
                                    object = {}
                                    iteration_objects = None
                                    line_ids = []
                                    balance_lines = self.env['time.balance.line']
                                    object_base_type = object_type_base_map.get(ruled['object_type'], ruled['object_type'])

                                    if object_base_type == 'contract':
                                        addtl_lines = self.env['llp.payroll.line'].browse(emp['line_id']).line_ids.filtered('contract_id')
                                        needs_per_contract = (
                                            ruled['rulefield_type'] == 'digit'
                                            and (
                                                bool(re.search(r'\bplaning_lines\b', python_code))
                                                or bool(re.search(r'\bbalance_lines\b', python_code))
                                            )
                                        )

                                        if needs_per_contract and addtl_lines:
                                            iteration_objects = [
                                                (l.contract_id, l.planing_lines, l.planing_lines.ids, l.balance_lines)
                                                for l in addtl_lines
                                            ]
                                        else:
                                            open_lines = addtl_lines.filtered(lambda l: l.contract_id.state == 'open')
                                            if open_lines:
                                                object = _SummedRecordset(open_lines.mapped('contract_id'))
                                            else:
                                                object = self.env['hr.contract'].search([
                                                    ('employee_id', '=', emp['employee']),
                                                    ('date_start', '<=', self.end_date),
                                                    '|',
                                                        ('date_end', '=', False),
                                                        ('date_end', '>=', self.start_date),
                                                ], limit=1)

                                    elif object_base_type == 'vacation':
                                        self.env.cr.execute(
                                            "select B.id from llp_payroll_employee_vacation A "
                                            "inner join llp_payroll_employee_vacation_line B ON A.id=B.vacation_id "
                                            "where A.state = 'done' and B.employee_id = %s and A.month BETWEEN %s AND %s and A.struct_type=%s",
                                            (emp['employee'], self.start_date, self.end_date, self.struct_id.struct_type)
                                        )
                                        fetch = self.env.cr.fetchone()
                                        if fetch and fetch[0]:
                                            object = self.env['llp.payroll.employee.vacation.line'].browse(fetch[0])

                                    elif object_base_type == 'employee':
                                        object = self.env['hr.employee'].browse(emp['employee'])

                                    elif object_base_type == 'debt':
                                        self.env.cr.execute(
                                            "select A.id from llp_payroll_employee_debt_line A "
                                            "inner join llp_payroll_employee_debt B ON A.debt_id=B.id "
                                            "where B.month BETWEEN %s AND %s and A.employee_id=%s "
                                            "and B.struct_type=%s and B.state in ('done')",
                                            (self.start_date, self.end_date, emp['employee'], self.struct_id.struct_type)
                                        )
                                        fetch = self.env.cr.fetchone()
                                        if fetch and fetch[0]:
                                            object = self.env['llp.payroll.employee.debt.line'].sudo().browse(fetch[0])

                                    elif object_base_type == 'attendance':
                                        object = {}
                                        if self.struct_id.struct_type=='salary_late':
                                            self.env.cr.execute(
                                                "select tpls.id from time_planing_lines tpls "
                                                "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                                                "where tpls.employee_id = %s and tpl.state in ('done','lock') "
                                                "and tpl.date_from <= %s and tpl.date_to >= %s",
                                                (emp['employee'], self.end_date, self.start_date)
                                            )
                                            ids = [row[0] for row in self.env.cr.fetchall()]
                                            line_ids = ids
                                            # planing_lines-аас шууд бодохгүй, батлагдсан
                                            # (state='accountant') time_balance-аас авна.
                                            self.env.cr.execute(
                                                "select tbl.id from time_balance tb "
                                                "inner join time_balance_line tbl ON tb.id=tbl.balance_id "
                                                "where tb.state = 'accountant' and tbl.employee_id = %s "
                                                "and tb.date_from <= %s and tb.date_to >= %s",
                                                (emp['employee'], self.start_date, self.end_date)
                                            )
                                            balance_line_ids = [row[0] for row in self.env.cr.fetchall()]
                                            if not balance_line_ids:
                                                # Бүтэн хугацааг хамарсан батлагдсан time_balance олдоогүй
                                                # бол хугацаа давхацсан ямар ч батлагдсан time_balance-аас авна.
                                                self.env.cr.execute(
                                                    "select tbl.id from time_balance tb "
                                                    "inner join time_balance_line tbl ON tb.id=tbl.balance_id "
                                                    "where tb.state = 'accountant' and tbl.employee_id = %s "
                                                    "and tb.date_from <= %s and tb.date_to >= %s",
                                                    (emp['employee'], self.end_date, self.start_date)
                                                )
                                                balance_line_ids = [row[0] for row in self.env.cr.fetchall()]
                                            if balance_line_ids:
                                                balance_lines = self.env['time.balance.line'].browse(balance_line_ids)
                                                object = _SummedRecordset(balance_lines)
                                        if self.struct_id.struct_type=='salary_advance':
                                            self.env.cr.execute(
                                                "select tpls.id from time_planing_lines tpls "
                                                "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                                                "where tpls.employee_id = %s and tpl.state in ('done','lock') "
                                                "and tpl.date_from <= %s and tpl.date_to >= %s",
                                                (emp['employee'], self.end_date, self.start_date)
                                            )
                                            ids = [row[0] for row in self.env.cr.fetchall()]
                                            line_ids = ids
                                            self.env.cr.execute(
                                                "select tbl.id from time_balance tb "
                                                "inner join time_balance_line tbl ON tb.id=tbl.balance_id "
                                                "where tb.state = 'accountant' and tbl.employee_id = %s "
                                                "and tb.type = 'advance' "
                                                "and tb.date_from <= %s and tb.date_to >= %s",
                                                (emp['employee'], self.end_date, self.start_date)
                                            )
                                            balance_line_ids = [row[0] for row in self.env.cr.fetchall()]
                                            if balance_line_ids:
                                                balance_lines = self.env['time.balance.line'].browse(balance_line_ids)
                                                object = _SummedRecordset(balance_lines)

                                    elif object_base_type == 'kpi':
                                        object = {}
                                    elif ruled['object_type'] == 'employee':
                                        object = self.env['hr.employee'].browse(emp['employee'])

                                    # prev_salary('КОД' хэсгүүдийг доорх код солилтоос хамгаалж түр
                                    # тэмдэгтээр орлуулаад, солилтын дараа буцааж тавина.
                                    prev_salary_calls = PREV_SALARY_RE.findall(python_code or '')
                                    for index, call in enumerate(prev_salary_calls):
                                        python_code = python_code.replace(call, chr(0xE000 + index))

                                    rule_codes = re.findall(r'\b[A-Za-z_][A-Za-z0-9_]*\b', str(python_code))
                                    if rule_codes:
                                        where = "where A.line_id = %s " % (emp['line_id'],)
                                        if len(rule_codes) > 1:
                                            where += " and B.code in %s" % (str(tuple(rule_codes)))
                                        else:
                                            where += " and B.code = '%s'" % (str(rule_codes[0]))

                                        query = """
                                            select A.value as value, A.char_value as char_value,
                                                B.code as code, B.rulefield_type as rulefield_type
                                            from llp_payroll_rule_value A
                                            inner join llp_payroll_rule B ON A.payroll_rule_id = B.id
                                        """ + where + " order by A.create_date desc, A.id desc"

                                        self.env.cr.execute(query)
                                        fetchedAll = self.env.cr.dictfetchall()

                                        if fetchedAll:
                                            # ★ Нэг код (жиш нь MIT) ижил ажилтны line дээр олон rule_value
                                            #   мөртэй байж болно (structure дотор тэр rule олон удаа
                                            #   ашиглагдсан тул). Ийм үед НИЙЛБЭРЛЭХГҮЙ, харин
                                            #   payroll sheet (get_line_values) болон Import wizard-тай
                                            #   ЯГ АДИЛ зарчмаар — хамгийн сүүлд үүссэн (create_date desc)
                                            #   мөрийг л авна. ORDER BY-гийн ачаар fetchedAll аль хэдийн
                                            #   create_date desc дарааллаар ирсэн тул, код тус бүрийн
                                            #   ЭХНИЙ (= хамгийн сүүлийн) мөрийг л ашиглаад, дараагийн
                                            #   давхардсан мөрүүдийг алгасна.
                                            seen_codes = set()
                                            for fetched in sorted(fetchedAll, key=lambda x: len(x['code']), reverse=True):
                                                if fetched['code'] in seen_codes:
                                                    continue
                                                seen_codes.add(fetched['code'])

                                                if fetched['rulefield_type'] == 'sign':
                                                    new_val = repr(fetched['char_value'] or '')
                                                else:
                                                    new_val = str(fetched['value'] if fetched['value'] is not None else 0)
                                                # Зөвхөн бүтэн үгийг солино: D код ADD15 доторх D-г солихгүй
                                                python_code = re.sub(
                                                    r'\b%s\b' % re.escape(fetched['code']),
                                                    lambda m, v=new_val: v,
                                                    python_code,
                                                )

                                            rule_codes2 = re.findall(r'n\d+', str(python_code))
                                            if rule_codes2:
                                                for code in rule_codes2:
                                                    python_code = python_code.replace(code, str(0))

                                    for index, call in enumerate(prev_salary_calls):
                                        python_code = python_code.replace(chr(0xE000 + index), call)
                                    prev_salary = partial(self._get_prev_salary, emp['employee'])
                                    # Дүрэм дээр тохируулсан "Өмнөх сарын тоо"
                                    month_count = rule.sudo().payroll_rule_id.prev_month_count if rule else 1

                                    if ruled['rulefield_type'] == 'from_previous_payroll':
                                        try:
                                            value = self.get_from_previous_payroll(emp['employee'], python_code, self.start_date, self.end_date)
                                            if value is None:
                                                value = 0
                                        except Exception as e_prev:
                                            _logger.info(
                                                "Payroll: from_previous_payroll error (харуулахгүй) - rule: %s, employee: %s, error: %s",
                                                ruled['code'], emp['employee'], e_prev
                                            )
                                            value = 0
                                        if emp['is_edited'] == False:
                                            self.env.cr.execute(
                                                "update llp_payroll_rule_value set value=%s where id=%s",
                                                (value, emp['rule_value_id'])
                                            )

                                    else:
                                        if iteration_objects is not None:
                                            value = 0
                                            for contract_obj, planing_lines_rs, contract_line_ids, contract_balance_lines in iteration_objects:
                                                local_dict = {
                                                    'rule': rule,
                                                    'object': contract_obj,
                                                    'payroll': self,
                                                    'planing_lines': planing_lines_rs,
                                                    'payroll_start_date': self.start_date,
                                                    'payroll_end_date': self.end_date,
                                                    'line_ids': contract_line_ids,
                                                    'balance_lines': contract_balance_lines,
                                                    'prev_salary': prev_salary,
                                                    'month_count': month_count,
                                                }
                                                safe_eval(python_code, local_dict, mode="exec", nocopy=True)
                                                iter_value = local_dict.get('result')
                                                if isinstance(iter_value, (tuple, list)):
                                                    raise UserError(_(
                                                        "The formula returned a tuple/list value: %r"
                                                    ) % (iter_value,))
                                                value += (iter_value or 0)
                                        elif rule:
                                            local_dict = {
                                                'rule': rule,
                                                'object': object,
                                                'payroll': self,
                                                'planing_lines': self.env['time.planing.lines'],
                                                'payroll_start_date': self.start_date,
                                                'payroll_end_date': self.end_date,
                                                'line_ids': line_ids,
                                                'balance_lines': balance_lines,
                                                'prev_salary': prev_salary,
                                                'month_count': month_count,
                                            }
                                            safe_eval(python_code, local_dict, mode="exec", nocopy=True)
                                            value = local_dict.get('result')
                                        else:
                                            value = eval(python_code)

                                        if isinstance(value, (tuple, list)):
                                            raise UserError(_(
                                                "The formula returned a tuple/list value: %r"
                                            ) % (value,))

                                        if ruled['rulefield_type'] == 'digit':
                                            if not value:
                                                value = 0
                                            if emp['is_edited'] == False:
                                                self.env.cr.execute(
                                                    'update llp_payroll_rule_value set value = %s where id = %s',
                                                    (value, emp['rule_value_id'])
                                                )
                                        elif ruled['rulefield_type'] == 'sign':
                                            if emp['is_edited'] == False:
                                                self.env.cr.execute(
                                                    "update llp_payroll_rule_value set char_value = %s where id = %s",
                                                    (value if value is not None else False, emp['rule_value_id'])
                                                )
                            except Exception as e:
                                if isinstance(e, ZeroDivisionError):
                                    _logger.info(
                                        "Payroll: zero division (хэвийн, харуулахгүй) - rule: %s, employee: %s",
                                        ruled['code'], emp['employee']
                                    )

                                elif object_type_base_map.get(ruled['object_type'], ruled['object_type']) in ('attendance' , 'vacation' , 'debt'):
                                    _logger.info(
                                        "Payroll: %s object error (хэвийн, харуулахгүй) - rule: %s, employee: %s, error: %s",
                                        object_type_base_map.get(ruled['object_type'], ruled['object_type']),
                                        ruled['code'], emp['employee'], e
                                    )

                                elif isinstance(e, (NameError, SyntaxError, TypeError, UserError)):
                                    if ruled['code'] not in errors_by_rule:
                                        errors_by_rule[ruled['code']] = {
                                            'error': str(e),
                                            'python_code': ruled['python_code'],
                                            'name': ruled.get('name') or '',
                                        }
                                    _logger.error(
                                        "Payroll compute error (rule)\n"
                                        "  Дүрэм: %s\n"
                                        "  Ажилтан: %s\n"
                                        "  Алдаа: %s\n"
                                        "  Томьёо: %s",
                                        ruled['code'], emp['employee'], e, ruled['python_code']
                                    )

                                else:
                                    try:
                                        emp_rec = self.env['hr.employee'].browse(emp['employee'])
                                        emp_name = emp_rec.name or ('ID %s' % emp['employee'])
                                    except Exception:
                                        emp_name = 'ID %s' % emp['employee']

                                    employee_errors.append({
                                        'rule': ruled['code'],
                                        'rule_name': ruled.get('name') or '',
                                        'employee': emp_name,
                                        'error': str(e),
                                        'python_code': ruled['python_code'],
                                    })
                                    _logger.error(
                                        "Payroll compute error (employee)\n"
                                        "  Дүрэм: %s\n"
                                        "  Ажилтан: %s\n"
                                        "  Алдаа: %s\n"
                                        "  Томьёо: %s",
                                        ruled['code'], emp_name, e, ruled['python_code']
                                    )

                                try:
                                    with self.env.cr.savepoint():
                                        if ruled['rulefield_type'] == 'digit':
                                            if emp['is_edited'] == False:
                                                self.env.cr.execute(
                                                    'update llp_payroll_rule_value set value = %s where id = %s',
                                                    (0, emp['rule_value_id'])
                                                )
                                        elif ruled['rulefield_type'] == 'sign':
                                            if emp['is_edited'] == False:
                                                self.env.cr.execute(
                                                    "update llp_payroll_rule_value set char_value = %s where id = %s",
                                                    (False, emp['rule_value_id'])
                                                )
                                except Exception as e2:
                                    _logger.error(
                                        "Fallback update ч бас алдаа гаргалаа - rule: %s, employee: %s, error: %s",
                                        ruled['code'], emp['employee'], e2
                                    )
                        elif ruled['rule_type'] == 'regular':
                            if emp['is_edited'] == False:
                                try:
                                    with self.env.cr.savepoint():
                                        value = ruled['regular_number']
                                        if value is None:
                                            value = 0
                                        self.env.cr.execute(
                                            'update llp_payroll_rule_value set value = %s where id = %s',
                                            (value, emp['rule_value_id'])
                                        )
                                except Exception as e:
                                    if ruled['code'] not in errors_by_rule:
                                        errors_by_rule[ruled['code']] = {
                                            'error': str(e),
                                            'python_code': '',
                                            'name': ruled.get('name') or '',
                                        }
                                    _logger.error(
                                        "Payroll regular-rule update error - rule: %s, employee: %s, error: %s",
                                        ruled['code'], emp['employee'], e
                                    )
            self.env.cr.commit()
        if errors_by_rule or employee_errors:
            DUPLICATE_THRESHOLD = 3
            grouped = {}
            for item in employee_errors:
                key = item['rule']
                grouped.setdefault(key, []).append(item)
            remaining_employee_errors = []
            for rule_code, items in grouped.items():
                if len(items) >= DUPLICATE_THRESHOLD:
                    if rule_code not in errors_by_rule:
                        errors_by_rule[rule_code] = {
                            'error': items[0]['error'],
                            'python_code': items[0].get('python_code', ''),
                            'name': items[0].get('rule_name', ''),
                        }
                else:
                    remaining_employee_errors.extend(items)

            employee_errors = remaining_employee_errors
        if errors_by_rule or employee_errors:
            message_parts = []

            if errors_by_rule:
                max_show = 20
                rule_codes = list(errors_by_rule.keys())[:max_show]
                error_lines = []
                for code in rule_codes:
                    name = errors_by_rule[code].get('name') or ''
                    if name:
                        error_lines.append("Дүрэм: %s (%s)" % (code, name))
                    else:
                        error_lines.append("Дүрэм: %s" % code)
                extra = ''
                if len(errors_by_rule) > max_show:
                    extra = _("\n... болон бусад %s дүрэм дээр алдаа гарсан. Дэлгэрэнгүйг server log-оос харна уу.") % (
                        len(errors_by_rule) - max_show
                    )
                message_parts.append(
                    _("Доорх %(count)s дүрэм дээр алдаа гарсан тул тухайн утгыг 0 болгов:\n\n%(details)s%(extra)s") % {
                        'count': len(errors_by_rule),
                        'details': '\n'.join(error_lines),
                        'extra': extra,
                    }
                )
            if employee_errors:
                max_show_emp = 30
                emp_lines = []
                for item in employee_errors[:max_show_emp]:
                    rule_name = item.get('rule_name') or ''
                    rule_display = "%s (%s)" % (item['rule'], rule_name) if rule_name else item['rule']
                    emp_lines.append(
                        "Дүрэм: %s | Ажилтан: %s |" % (
                            rule_display, item['employee']
                        )
                    )

                extra_emp = ''
                if len(employee_errors) > max_show_emp:
                    extra_emp = _("\n... болон бусад %s ажилтан дээр алдаа гарсан. Дэлгэрэнгүйг server log-оос харна уу.") % (
                        len(employee_errors) - max_show_emp
                    )

                message_parts.append(
                    _("Доорх ажилтнуудын өгөгдлөөс шалтгаалж утгыг 0 болгов:\n\n%(details)s%(extra)s") % {
                        'details': '\n'.join(emp_lines),
                        'extra': extra_emp,
                    }
                )

            raise UserError(_("Calculation complete.\n\n") + '\n\n'.join(message_parts))


    def _lock_and_guard(self, expected_states=None, expected_line_state_ids=None, silent=True, lock_timeout_seconds=5):
        if not self:
            return self

        self.env.cr.execute("SET LOCAL lock_timeout = '%ss'" % int(lock_timeout_seconds))
        try:
            self.env.cr.execute(
                'SELECT id FROM llp_payroll WHERE id IN %s FOR UPDATE',
                (tuple(self.ids),)
            )
        except Exception as e:
            if getattr(e, 'pgcode', None) == '55P03':  # lock_not_available
                raise UserError(_(
                    'This record is currently being processed by another window/user. '
                    'Please try again shortly.'
                ))
            raise
        self.invalidate_recordset()

        for rec in self:
            if expected_states is not None and rec.state not in expected_states:
                if silent:
                    self -= rec
                    continue
                raise UserError(_('This request has already been processed.'))
            if expected_line_state_ids is not None and rec.line_state.id not in expected_line_state_ids:
                if silent:
                    self -= rec
                    continue
                raise UserError(_('This request has already been processed.'))
        return self
        
    def get_from_previous_payroll(self,employee_id,code,start_date, end_date):
        value = 0.0

        query="select C.value as value \
        from llp_payroll A \
        left join llp_payroll_line B ON A.id=B.payroll_id \
        left join llp_payroll_rule_value C ON C.line_id = B.id \
        left join llp_payroll_rule D ON D.id = C.payroll_rule_id \
        left join llp_payroll_structure E ON E.id= A.struct_id \
        where A.state in ('confirmed') and E.struct_type ='salary_advance' and B.employee_id = %s and D.code ='%s' \
        and A.company_id = %s \
        and A.start_date between '%s' and '%s' and A.end_date between '%s' and '%s' "%(employee_id,code,self.company_id.id,start_date, end_date,start_date, end_date)

        self.env.cr.execute(query)
        fetch = self.env.cr.fetchone()
        if fetch:
            value = fetch[0]
        return value

    def _get_prev_salary(self, employee_id, code, months=1):
        """Томьёонд prev_salary('КОД', n) хэлбэрээр дуудагдана.

        Энэ цалин бодолтын дуусах огнооноос `months` сарын өмнөх сард дууссан,
        батлагдсан "Сарын сүүл" төрлийн цалин бодолтоос тухайн ажилтны `code`
        кодтой дүрмийн утгыг буцаана. Олдохгүй бол 0. Нэг сард хэд хэдэн цалин
        бодолт байвал хамгийн сүүлд үүссэнийг авна."""
        self.ensure_one()
        if not isinstance(months, int) or months < 1:
            raise UserError(_("prev_salary: сарын тоо 1 буюу түүнээс их бүхэл тоо байна (%s).", months))
        if not self.env['llp.payroll.rule'].sudo().with_context(active_test=False).search_count(
                [('code', '=', code)], limit=1):
            raise UserError(_("prev_salary: \"%s\" кодтой цалингийн дүрэм олдсонгүй.", code))

        month_start = self.end_date.replace(day=1) - relativedelta(months=months)
        self.env.cr.execute("""
            SELECT value.value
              FROM llp_payroll payroll
              JOIN llp_payroll_structure struct ON struct.id = payroll.struct_id
              JOIN llp_payroll_line line ON line.payroll_id = payroll.id
              JOIN llp_payroll_rule_value value ON value.line_id = line.id
              JOIN llp_payroll_rule rule ON rule.id = value.payroll_rule_id
             WHERE struct.struct_type = 'salary_late'
               AND payroll.state IN ('confirmed', 'done', 'closed')
               AND payroll.company_id = %s
               AND payroll.end_date >= %s
               AND payroll.end_date < %s
               AND line.employee_id = %s
               AND rule.code = %s
          ORDER BY payroll.create_date DESC, payroll.id DESC,
                   value.create_date DESC, value.id DESC
             LIMIT 1
        """, (self.company_id.id, month_start, month_start + relativedelta(months=1),
              employee_id, code))
        row = self.env.cr.fetchone()
        return float(row[0] or 0) if row else 0.0

    def create_history(self,state):
        history_obj = self.env['request.history']
        history_obj.create({'user_id':self._uid,
                                    'date':fields.Date.context_today(self),
                                    'type':state,
                                    'payroll_id':self.id
                                    })
    def action_open_edit_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Payroll Import/Export',
            'res_model': 'llp.payroll.edit.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_payroll_id': self.id,
            }
        }

    def action_set_to_draft(self):
        """'Ноорог болгох' товчны handler."""
        self.ensure_one()
        moves = self._get_active_related_moves()

        if moves:
            return {
                'type': 'ir.actions.act_window',
                'name': _('Баталгаажуулах'),
                'res_model': 'llp.payroll.draft.confirm',
                'view_mode': 'form',
                'target': 'new',
                'context': {
                    'default_payroll_id': self.id,
                    'default_move_count': len(moves),
                },
            }

        self._revert_debt_vacation_states()
        self.action_draft()
        return True

    def _get_active_related_moves(self):
        """Тухайн payroll-той холбоотой, аль хэдийн cancel болоогүй account.move-үүд."""
        self.ensure_one()
        return self.payment_history_ids.mapped('move_id').filtered(
            lambda m: m and m.state != 'cancel'
        )

    def _cancel_related_moves(self):
        """Холбоотой ажил гүйлгээг цуцална (state = cancel)."""
        self.ensure_one()
        moves = self._get_active_related_moves()
        moves.button_cancel()

    def _revert_debt_vacation_states(self):
        """action_confirm()-ий эсрэг: зөвхөн энэ цалин бодолтын ажилтны
        мөрийг done_or_not=False болгож, улмаар бүрэн хаагдсан/түгжигдсэн
        байсан Debt/Vacation-ийг нэг шат бууруулна (closed→done, locked→done).
        Бусад ажилтны мөрд хамаарахгүй тул header-ийг бүхэлд нь draft болгохгүй."""
        self.ensure_one()
        if not self.struct_id:
            return

        for line in self.line_ids:
            has_debt_rule = bool(line.rule_value_ids.filtered('is_debt_rule'))
            has_vacation_rule = bool(line.rule_value_ids.filtered('is_vacation_rule'))

            if not has_debt_rule and not has_vacation_rule:
                continue

            if has_debt_rule:
                debt_lines = self.env['llp.payroll.employee.debt.line'].search([
                    ('employee_id', '=', line.employee_id.id),
                    ('done_or_not', '=', True),
                    ('debt_id.struct_type', '=', self.struct_id.struct_type),
                    ('debt_id.month', '>=', self.start_date),
                    ('debt_id.month', '<=', self.end_date),
                ])
                if debt_lines:
                    debts = debt_lines.mapped('debt_id')
                    debt_lines.write({'done_or_not': False})
                    debts.filtered(lambda d: d.state == 'closed').write({'state': 'done'})

            if has_vacation_rule:
                vacation_lines = self.env['llp.payroll.employee.vacation.line'].search([
                    ('employee_id', '=', line.employee_id.id),
                    ('done_or_not', '=', True),
                    ('vacation_id.struct_type', '=', self.struct_id.struct_type),
                    ('vacation_id.month', '>=', self.start_date),
                    ('vacation_id.month', '<=', self.end_date),
                ])
                if vacation_lines:
                    vacations = vacation_lines.mapped('vacation_id')
                    vacation_lines.write({'done_or_not': False})
                    vacations.filtered(lambda v: v.state == 'locked').write({'state': 'done'})

class LLPPayrollLine(models.Model):
    _name = 'llp.payroll.line'
    _description = "LLP payroll line"
    _order = "name asc"

    name = fields.Char(related="employee_id.name",string="Name", store=True, index=True)
    employee_id = fields.Many2one('hr.employee',string="HR Employee", store=True, index=True)
    payroll_id = fields.Many2one('llp.payroll',string="Payroll", ondelete='cascade', index=True)
    rule_value_ids = fields.One2many('llp.payroll.rule.value','line_id', string="Value")
    number = fields.Integer(string='№')
    payroll_state = fields.Selection(related='payroll_id.state', string="Payroll State", store=False)
    line_ids  = fields.One2many('llp.payroll.line.addtional','payroll_line_id', string="Additional Lines")
    send_mail_ok = fields.Boolean(string="Send Email", default=False,
        help="Цалингийн мэдээллийг имэйлээр илгээхдээ зөвхөн энэ чагтыг "
             "тэмдэглэсэн ажилтнуудад илгээнэ.")
    
    def action_computebyQUERY(self):
        return

    # Ажилтаны мөр дээрх утга буцаах
    @api.model
    def get_values(self,lines,fields):
        line_ids = []			
        line_ids = self.search([('id','in',lines)])
        line_obj = {}
        for line in line_ids:
            for field in fields:
                if field in line:	
                    if type(line[field]) is str or type(line[field]) is int or type(line[field]) is float:
                        line_obj[field]= line[field]
                    else:
                        line_obj[field]= line[field].id			
        return line_obj

    @api.model
    def get_line_values(self, payroll_id):
        payroll_id = self.env['llp.payroll'].search([('id','=',payroll_id)])
        lines = {}
        employees = []
        rules = [] 
        employee_values = {}
        employee_lines = {}
        is_edits = {}
        is_signs = {}
        decimals = {}
        sum_rules = {}
        
        struct_id = False

        for obj in payroll_id.line_ids:
            line = obj.sudo()
            struct_id = line.payroll_id.struct_id
            employees.append([line.employee_id.id,line.employee_id.name])
            if line.employee_id.id not in employee_values:
                employee_values.update({line.employee_id.id:{}})
                employee_lines.update({line.employee_id.id:{}})
                is_edits.update({line.employee_id.id:{}})
                is_signs.update({line.employee_id.id:{}})
            
            for rule in line.rule_value_ids:
                if [rule.payroll_rule_id.id,rule.payroll_rule_id.name] not in rules:
                    rules.append([
                        rule.payroll_rule_id.id, 
                        rule.payroll_rule_id.name, 
                        rule.payroll_rule_id.rulefield_type
                    ])
                    decimals.update({rule.payroll_rule_id.id: rule.payroll_rule_id.decimal_point})
                if rule.payroll_rule_id.id not in employee_values[line.employee_id.id]:
                    
                    is_edits[line.employee_id.id].update({rule.payroll_rule_id.id:rule.is_edit})
                    employee_lines[line.employee_id.id].update({rule.payroll_rule_id.id:rule.id})
                    if rule.payroll_rule_id.id not in sum_rules:
                        sum_rules.update({rule.payroll_rule_id.id:round(rule.value,2)})
                    else:
                        sum_rules[rule.payroll_rule_id.id] = sum_rules[rule.payroll_rule_id.id] + round(rule.value,2)
                    if rule.payroll_rule_id.rulefield_type in ['digit', 'from_previous_payroll']:
                        employee_values[line.employee_id.id].update({rule.payroll_rule_id.id:rule.value})
                        is_signs[line.employee_id.id].update({rule.payroll_rule_id.id:True})
                    else:
                        employee_values[line.employee_id.id].update({rule.payroll_rule_id.id:rule.char_value})
                        is_signs[line.employee_id.id].update({rule.payroll_rule_id.id:False})

        if struct_id:
            rules = []
            struct_line_ids = self.env['llp.payroll.structure.line'].search([('struct_id','=',struct_id.id)],order='sequence asc')
            for struct in struct_line_ids:
                if struct.rule_id.show_in_payroll:
                    if [struct.rule_id.id,struct.rule_id.name] not in rules:
                        rules.append([
                            struct.rule_id.id,
                            struct.rule_id.name,
                            bool(struct.rule_id.is_show_sum),
                            struct.rule_id.rulefield_type,
                            struct.rule_id.ruleview_type,
                            struct.rule_id.code,
                        ])

        lines.update({
            'employees':employees,
            'rules':rules,
            'employee_values':employee_values,
            'employee_lines':employee_lines,
            'decimals':decimals,
            'is_signs':is_signs,
            'sum_rules':sum_rules,
            'is_edits':is_edits
            })
        return lines
    
    @api.model
    def update_value(self, rule_value_id, value):
        rule_value = self.env['llp.payroll.rule.value'].browse(rule_value_id)
        # digit / from_previous_payroll -> тоон 'value' талбарт,
        # бусад (жишээ нь 'sign') -> текст 'char_value' талбарт хадгална
        if rule_value.rulefield_type in ('digit', 'from_previous_payroll'):
            rule_value.write({'value': value, 'is_edited': True})
        else:
            rule_value.write({'char_value': value, 'is_edited': True})
        return True
    # @api.model
    # def update_value(self, rule_value_id, value):
    #     rule_value = self.env['llp.payroll.rule.value'].browse(rule_value_id)
    #     current_type = rule_value.payroll_rule_id.rulefield_type  # дүрмийн одоогийн бодит төрөл

    #     vals = {'is_edited': True}

    #     if current_type in ('digit', 'from_previous_payroll'):
    #         try:
    #             vals['value'] = float(value or 0.0)
    #         except (TypeError, ValueError):
    #             raise UserError(_(
    #                 "'%s' гэсэн утга буруу байна. '%s' дүрэм зөвхөн тоон утга авдаг."
    #             ) % (value, rule_value.payroll_rule_id.name))
    #     else:
    #         vals['char_value'] = str(value) if value else ''

    #     # rule_value дээрх хуучирсан snapshot-ыг мөн шинэчилж, дараагийн удаа
    #     # ижил алдаа гарахаас сэргийлнэ
    #     if rule_value.rulefield_type != current_type:
    #         vals['rulefield_type'] = current_type
        

    #     rule_value.write(vals)
    #     if rule_value.rulefield_type in ('digit', 'from_previous_payroll'):
    #         rule_value.write({'value': value, 'is_edited': True})
    #     else:
    #         rule_value.write({'char_value': value, 'is_edited': True})
    #     return True

class LLPPayrollRuleValue(models.Model):
    _name = 'llp.payroll.rule.value'
    _description = "LLP payroll"
    _order = "create_date desc"

    line_id = fields.Many2one('llp.payroll.line', string="Lines",ondelete='cascade',index=True)
    payroll_rule_id = fields.Many2one('llp.payroll.rule', string="Rule", ondelete='restrict',index=True)
    rulefield_type = fields.Selection([
        ('digit','Digit'),
        ('sign','Sign'),
        ('from_previous_payroll','Get from previous payroll')
        ], string="Rule field type", default="digit")
    currency_id = fields.Many2one('res.currency', string="Currency")
    value = fields.Monetary(string="Value", currency_field='currency_id', digits=(16, 2))
    char_value = fields.Char(string="Value")
    sequence = fields.Integer(string="Value")
    is_edit = fields.Boolean(string="is_edit")
    is_edited = fields.Boolean(string="Is edited",default=False,index=True)
    attend = fields.Text(string="Formula",index=True)
    decimal_point = fields.Integer(string='Decimal point',index=True)
    show_in_payroll = fields.Boolean(string="Show in payroll Active",default=True,index=True)
    is_show = fields.Boolean(string="Is show" ,default=True,index=True)
    is_sum_view = fields.Boolean(string="Is sum view" ,default=False,index=True)

    is_debt_rule = fields.Boolean(
        string='Is Debt Rule',
        default=False,
        index=True,
    )

    is_vacation_rule = fields.Boolean(
        string='Is Vacation Rule',
        default=False,
        index=True,
    )
	

class RequestHistory(models.Model):
    """ Ажлын урсгалын түүх """
    
    _name = 'request.history'
    _description = 'Request History'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'
    STATE_SELECTION = [('draft','Draft'),
                       ('sent','Sent'),#Илгээгдсэн
                       ('approved',u'Зөвшөөрсөн'),#Зөвшөөрсөн
                       ('verified',u'Хянасан'),#Хянасан
                       ('next_confirm_user',u'Зөвшөөрсөн'),#Дараагийн батлах хэрэглэгчид илгээгдсэн
                       ('confirmed',u'Баталсан'),#Батласан
                       ('tender_created',u'Тендер үүссэн'),#Тендер үүссэн
                       ('sent_to_supply',u'Хангамжид илгээгдсэн'),#Хангамжаарх худалдан авалт
                       ('fulfil_request',u'Биелүүлэх хүсэлт'),# Биелүүлэх хүсэлт
                       ('fulfill',u'Биелүүлэх'),# Биелүүлэх
                       ('retrived',u'Буцаагдсан'),# Буцаагдсан
                       ('retrive_request',u'Буцаагдах хүсэлт'),# Буцаагдах хүсэлт
                       ('rejected',u'Rejected'),
                       ('assigned',u'Хувиарласан'),
                       ('canceled',u'Цуцлагдсан'),#Цуцлагдсан
                       ('purchased',u'Худалдан авалт үүссэн'),#Худалдан авалт үүссэн
                       ('purchase',U'Худалдан авах захиалга'),#Худалдан авалт үүссэн
                       ('sent_to_supply_manager',u'Бараа тодорхойлох'),#Хангамж импортын менежер
                       ('closed',u'Хаагдсан'),
                       ('done',u'Дууссан'),
                       ('anket', 'Анкет'),
                        ('exam', 'Шалгалт'),
                        ('interview', 'Ярилцлага'),
                        ('professional', 'Мэргэжлийн шалгалт'),	
                        ('interview2', 'Ярилцлага2'),	
                        ('task', 'Даалгавар'),	
                        ('interview3', 'Ярилцлага3'),	
                       ('receive',u'Хүлээн авах'),
                       ('completed','Completed'),
                       ('pending',u'Хүлээгдэж буй'),
                       ('verify',u'Хянах'),
                                   ]
    user_id = fields.Many2one('res.users', string='User', required=True)
    date = fields.Datetime(string='Action Date', required=True)
    type = fields.Selection(STATE_SELECTION, string='Type', required=True, default='draft')
    comment = fields.Text(string='Comment')
    sequence = fields.Integer(string='Sequence', default=1)

class LLPPayrollHistory(models.Model):
	_inherit = 'request.history'

	payroll_id = fields.Many2one('llp.payroll', string='Payroll', ondelete="cascade")

class PayrollPaymentHistory(models.Model):
    _name = 'payroll.payment.history'
    _order = 'create_date desc'

    move_id = fields.Many2one('account.move', string="Move")
    state = fields.Selection(
        related="move_id.state",
        string="State",
        store=True,
        index=True,
        readonly=True
    )
    payroll_id = fields.Many2one('llp.payroll', string="Payroll")
    
class LLPPayrollLineAddtional(models.Model):
    _name = 'llp.payroll.line.addtional'
    _description = "LLP payroll line addtional"

    payroll_line_id = fields.Many2one('llp.payroll.line', string="Payroll Line", ondelete='cascade', index=True)
    employee_id = fields.Many2one('hr.employee', string="Employee", related="payroll_line_id.employee_id", store=True, index=True)
    contract_id = fields.Many2one('hr.contract', string="Contract", ondelete='restrict', index=True)
    contract_start_date = fields.Date(string="Contract Start Date", related="contract_id.date_start", store=True, index=True)
    contract_end_date = fields.Date(string="Contract End Date", related="contract_id.date_end", store=True, index=True)
    balance_lines = fields.Many2many('time.balance.line', string="Balance Lines")
    planing_lines = fields.Many2many('time.planing.lines', string="Planing Lines")
