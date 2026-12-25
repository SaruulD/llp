# -*- coding: utf-8 -*-
"""Ажилтан өөрийн цалин, суутгалаа харах ("Миний цалин").

Цалингийн хуудас нь имэйлээр илгээдэг хуудастай ижил: бүтэц (structure)-ийн
`send_mail` тэмдэглэсэн дүрмүүд, бүтцийн дарааллаар. Ийм дүрэм тохируулаагүй
бүтэц дээр `show_in_payroll` дүрмүүдийг харуулна.
"""
from markupsafe import Markup, escape

from odoo import api, fields, models

# Ажилтанд харагдах цалингийн төлөв (батлагдсанаас хойш).
MY_PAYROLL_STATES = ('confirmed', 'done', 'closed')
MY_DEBT_STATES = ('done', 'closed')


def _fmt(value, decimals=2):
    try:
        decimals = max(0, min(int(decimals), 4))
        return f'{float(value):,.{decimals}f}'
    except (TypeError, ValueError):
        return str(value or '')


class LLPPayrollLine(models.Model):
    _inherit = 'llp.payroll.line'

    # Хайлт / эрхийн дүрэмд llp.payroll, hr.employee руу эрхгүй ажилтан
    # ашиглах боломжтой байхаар store хийв.
    payroll_state = fields.Selection(related='payroll_id.state', store=True, index=True)
    employee_user_id = fields.Many2one(
        'res.users', string='Хэрэглэгч', related='employee_id.user_id', store=True, index=True)
    payroll_name = fields.Char(related='payroll_id.name', string='Цалингийн дугаар', store=True)
    payroll_start_date = fields.Date(related='payroll_id.start_date', string='Эхлэх огноо', store=True)
    payroll_end_date = fields.Date(related='payroll_id.end_date', string='Дуусах огноо', store=True)
    # Нэвтэрсэн хэрэглэгчийн батлагдсан цалин эсэх. Хадгалагдсан талбар биш:
    # цалингийн төлөв шууд DB-ээр (ORM-гүй) солигдвол store хийсэн хуулбар
    # хуучирдаг тул бодит llp.payroll.state, hr.employee.user_id-аар (sudo) хайна.
    is_my_payslip = fields.Boolean('Миний цалин', compute='_compute_is_my_payslip',
                                   search='_search_is_my_payslip')
    my_net_amount = fields.Float('Гарт олгох', compute='_compute_my_payslip', compute_sudo=True)
    my_payslip_html = fields.Html('Цалингийн хуудас', compute='_compute_my_payslip',
                                  compute_sudo=True, sanitize=False)

    def _compute_is_my_payslip(self):
        for line in self.sudo():
            line.is_my_payslip = (line.employee_id.user_id.id == self.env.uid
                                  and line.payroll_id.state in MY_PAYROLL_STATES)

    def _search_is_my_payslip(self, operator, value):
        employees = self.env['hr.employee'].sudo().with_context(active_test=False)._search(
            [('user_id', '=', self.env.uid)])
        payrolls = self.env['llp.payroll'].sudo()._search([('state', 'in', MY_PAYROLL_STATES)])
        domain = ['&', ('employee_id', 'in', employees), ('payroll_id', 'in', payrolls)]
        positive = (operator == '=') == bool(value)
        return domain if positive else ['!'] + domain

    def _my_payslip_rows(self):
        """Цалингийн хуудасны мөрүүд: [{name, code, value, sign, decimals, highlight, net}]."""
        self.ensure_one()
        struct_lines = self.payroll_id.struct_id.line_ids.filtered(lambda l: l.rule_id)
        mail_lines = struct_lines.filtered(lambda l: l.rule_id.send_mail)
        if not mail_lines:
            mail_lines = struct_lines.filtered(lambda l: l.rule_id.show_in_payroll)
        # "Гарт олгох" (банкны тайлангийн дүн) мөрийг үргэлж харуулна.
        struct_lines = mail_lines | struct_lines.filtered(lambda l: l.rule_id.is_net_amount)
        values = {v.payroll_rule_id.id: v for v in self.rule_value_ids}
        rows = []
        for sl in struct_lines.sorted(key=lambda l: (l.sequence, l.id)):
            rule = sl.rule_id
            rv = values.get(rule.id)
            if not rv:
                continue
            sign = rv.rulefield_type == 'sign'
            value = (rv.char_value or '') if sign else (rv.value or 0.0)
            if sign and value.strip().lower() in ('false', 'none'):
                value = ''  # хоосон char утга "false" болж хадгалагдсан
            # Хоосон / тэг мөрийг (тодруулах, гарт олгохоос бусад) нуух.
            if not value and not rule.need_highlight and not rule.is_net_amount:
                continue
            rows.append({
                'name': rule.name or '',
                'code': rule.code or '',
                'value': value,
                'sign': sign,
                'decimals': rv.decimal_point or rule.decimal_point or 2,
                'highlight': bool(rule.need_highlight),
                'net': bool(rule.is_net_amount),
            })
        return rows

    @api.depends('rule_value_ids.value', 'rule_value_ids.char_value', 'payroll_id.struct_id')
    def _compute_my_payslip(self):
        for line in self:
            rows = line._my_payslip_rows() if line.payroll_id else []
            net = next((r['value'] for r in rows if r['net'] and not r['sign']), 0.0)
            line.my_net_amount = net
            line.my_payslip_html = line._my_payslip_render(rows)

    def _my_payslip_render(self, rows):
        if not rows:
            return Markup('<p class="text-muted">Цалингийн мэдээлэл алга.</p>')
        trs = []
        for r in rows:
            val = escape(r['value']) if r['sign'] else escape(_fmt(r['value'], r['decimals']))
            style = ''
            if r['net']:
                style = ' style="font-weight:700;background:#e8f5e9;"'
            elif r['highlight']:
                style = ' style="font-weight:600;background:#f3f6fb;"'
            trs.append(Markup('<tr%s><td>%s</td><td class="text-end">%s</td></tr>') % (
                Markup(style), escape(r['name']), val))
        return Markup(
            '<table class="table table-sm table-borderless o_llp_my_payslip" style="max-width:640px;">'
            '<tbody>%s</tbody></table>') % Markup('').join(trs)

    # ------------------------------------------------------------------
    # Мобайл апп (Leadline)
    # ------------------------------------------------------------------

    @api.model
    def get_my_payslips(self, limit=24):
        """Нэвтэрсэн хэрэглэгчийн батлагдсан цалингийн хуудсууд (шинэ нь эхэндээ)."""
        lines = self.sudo().search([('is_my_payslip', '=', True)],
                                   order='payroll_end_date desc, id desc', limit=limit)
        res = []
        for line in lines:
            rows = line._my_payslip_rows()
            res.append({
                'id': line.id,
                'payroll': line.payroll_name or '',
                'employee': line.name or '',
                'start_date': fields.Date.to_string(line.payroll_start_date) or False,
                'end_date': fields.Date.to_string(line.payroll_end_date) or False,
                'state': line.payroll_id.state,
                'net': next((r['value'] for r in rows if r['net'] and not r['sign']), None),
                'rows': rows,
            })
        return res

    @api.model
    def get_my_debts(self):
        """Нэвтэрсэн хэрэглэгчийн авлага суутгал (батлагдсан)."""
        lines = self.env['llp.payroll.employee.debt.line'].sudo().search(
            [('is_my_debt', '=', True)], order='debt_month desc, id desc')
        types = dict(self.env['llp.payroll.employee.debt']._fields['struct_type']._description_selection(self.env))
        return [{
            'id': l.id,
            'name': l.debt_id.name or '',
            'month': fields.Date.to_string(l.debt_month) or False,
            'type': types.get(l.debt_id.struct_type) or '',
            'state': l.debt_id.state,
            'total': l.total_debt,
            'withholding': l.withholding_amount,
            'balance': l.balance,
            'details': [{
                'date': fields.Date.to_string(d.date) or False,
                'name': d.transaction_value or '',
                'amount': d.amount,
            } for d in l.line_details_ids.sorted(lambda d: (d.date or fields.Date.today(), d.id))],
        } for l in lines]


class LLPPayrollEmployeeDebtLine(models.Model):
    _inherit = 'llp.payroll.employee.debt.line'

    employee_user_id = fields.Many2one(
        'res.users', string='Хэрэглэгч', related='employee_id.user_id', store=True, index=True)
    debt_state = fields.Selection(related='debt_id.state', string='Төлөв', store=True, index=True)
    debt_code = fields.Char(related='debt_id.code', string='Дугаар', store=True)
    debt_month = fields.Date(related='debt_id.month', string='Сар', store=True)
    debt_type = fields.Selection(related='debt_id.struct_type', string='Төрөл', store=True)
    is_my_debt = fields.Boolean('Миний суутгал', compute='_compute_is_my_debt', search='_search_is_my_debt')

    def _compute_is_my_debt(self):
        for line in self.sudo():
            line.is_my_debt = (line.employee_id.user_id.id == self.env.uid
                               and line.debt_id.state in MY_DEBT_STATES)

    def _search_is_my_debt(self, operator, value):
        employees = self.env['hr.employee'].sudo().with_context(active_test=False)._search(
            [('user_id', '=', self.env.uid)])
        debts = self.env['llp.payroll.employee.debt'].sudo()._search([('state', 'in', MY_DEBT_STATES)])
        domain = ['&', ('employee_id', 'in', employees), ('debt_id', 'in', debts)]
        positive = (operator == '=') == bool(value)
        return domain if positive else ['!'] + domain
