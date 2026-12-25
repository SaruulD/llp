# -*- coding: utf-8 -*-
from odoo import api, fields, models, _ # type: ignore
from odoo.exceptions import UserError # type: ignore
from io import BytesIO
import base64
from collections import defaultdict

try:
    import openpyxl # type: ignore
except ImportError:
    openpyxl = None

import xlsxwriter # type: ignore

# Тоон утга бичдэг дүрмийн төрлүүд. Бусад (жишээ нь 'sign') текст утгатай.
NUMERIC_RULEFIELD_TYPES = ('digit', 'from_previous_payroll')



class LLPPayrollEditWizard(models.TransientModel):
    _name = 'llp.payroll.edit.wizard'
    _description = 'Payroll Edit Wizard (Export/Import)'

    mode = fields.Selection([('export', 'Export'), ('import', 'Import')], default='export', required=True)
    payroll_id = fields.Many2one('llp.payroll', string="Payroll", required=True)
    file_data = fields.Binary(string="Excel File")
    file_name = fields.Char(string="File Name")

    # -----------------------------
    # EXPORT (matrix)
    # -----------------------------
    def action_export(self):
        self.ensure_one()

        query = """
            SELECT
                G.id as employee_id,
                G.lastname,
                G.firstname,
                G.identification_id,
                D.id as rule_id,
                D.name as rule_name,
                D.code as rule_code,
                D.rulefield_type as rulefield_type,
                COALESCE(F.value, 0) as value,
                F.char_value as char_value,
                C.sequence as seq
            FROM llp_payroll A
                LEFT JOIN llp_payroll_structure B ON B.id = A.struct_id
                LEFT JOIN llp_payroll_structure_line C ON C.struct_id = B.id
                INNER JOIN llp_payroll_rule D ON D.id = C.rule_id AND D.ruleview_type = 'edit'
                LEFT JOIN llp_payroll_line E ON E.payroll_id = A.id
                LEFT JOIN llp_payroll_rule_value F ON F.payroll_rule_id = D.id AND F.line_id = E.id
                LEFT JOIN hr_employee G ON G.id = E.employee_id
            WHERE A.id = %s
            ORDER BY G.lastname, G.firstname, C.sequence
        """
        self.env.cr.execute(query, (self.payroll_id.id,))
        rows = self.env.cr.fetchall()
        if not rows:
            raise UserError(_("Засах боломжтой өгөгдөл олдсонгүй."))

        employees = {}
        rules = []          # list of (rule_id, name, code, rulefield_type)
        rule_index = {}      # rule_id -> index
        rule_type_by_id = {} # rule_id -> rulefield_type

        for (emp_id, last, first, identification, rule_id, rule_name,
            rule_code, rulefield_type, value, char_value, seq) in rows:

            if rule_id not in rule_index:
                rule_index[rule_id] = len(rules)
                rules.append((rule_id, rule_name or '', rule_code or '', rulefield_type))
                rule_type_by_id[rule_id] = rulefield_type

            if emp_id not in employees:
                employees[emp_id] = {
                    'last': last or '',
                    'first': first or '',
                    'identification': identification or '',
                    'values': defaultdict(float),
                    'text_values': {},
                }

            if rulefield_type in NUMERIC_RULEFIELD_TYPES:
                employees[emp_id]['values'][rule_id] += float(value or 0.0)
            else:
                # Текст (sign) төрлийн утгыг нэмэхгүй, зөвхөн хадгална
                if char_value:
                    employees[emp_id]['text_values'][rule_id] = char_value

        # ---- Excel
        output = BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        sheet = workbook.add_worksheet("Payroll")

        header_fmt = workbook.add_format({'bold': True, 'border': 1, 'align': 'center', 'valign': 'vcenter'})
        text_fmt = workbook.add_format({'border': 1})
        num_fmt = workbook.add_format({'border': 1, 'align': 'right', 'num_format': '#,##0.00'})

        sheet.set_column(0, 0, 16)
        sheet.set_column(1, 1, 16)
        sheet.set_column(2, 2, 18)

        sheet.merge_range(0, 0, 1, 0, "Овог", header_fmt)
        sheet.merge_range(0, 1, 1, 1, "Нэр", header_fmt)
        sheet.merge_range(0, 2, 1, 2, "Регистрийн дугаар", header_fmt)

        start_rule_col = 3
        for i, (rid, rname, rcode, rtype) in enumerate(rules):
            col = start_rule_col + i
            sheet.write(0, col, rname, header_fmt)
            sheet.write(1, col, rcode, header_fmt)
            sheet.set_column(col, col, 18)

        row = 2
        column_totals = [0.0] * len(rules)

        for emp in sorted(employees.values(), key=lambda e: (e['last'], e['first'])):
            sheet.write(row, 0, emp['last'], text_fmt)
            sheet.write(row, 1, emp['first'], text_fmt)
            sheet.write(row, 2, emp['identification'], text_fmt)

            for rule_id, idx in rule_index.items():
                col = start_rule_col + idx
                rtype = rule_type_by_id.get(rule_id)

                if rtype in NUMERIC_RULEFIELD_TYPES:
                    val = emp['values'].get(rule_id, 0.0)
                    sheet.write_number(row, col, val, num_fmt)
                    column_totals[idx] += val
                else:
                    text_val = emp['text_values'].get(rule_id, '')
                    sheet.write(row, col, text_val, text_fmt)

            row += 1

        workbook.close()

        file_name = "Цалин бодолт.xlsx"
        data = base64.b64encode(output.getvalue())
        attachment = self.env['ir.attachment'].create({
            'name': file_name,
            'type': 'binary',
            'datas': data,
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })

        return {'type': 'ir.actions.act_url', 'url': f'/web/content/{attachment.id}?download=true', 'target': 'self'}
    def action_import(self):
        self.ensure_one()

        if not openpyxl:
            raise UserError(_("openpyxl is not installed on server."))

        if not self.file_data:
            raise UserError(_("Please upload an Excel file."))

        content = base64.b64decode(self.file_data)
        wb = openpyxl.load_workbook(filename=BytesIO(content), data_only=True)
        ws = wb.active

        header_row = 2
        data_start_row = 3

        ident_col = 3
        first_rule_col = 4

        col_rule_code = {}
        max_col = ws.max_column

        for col in range(first_rule_col, max_col + 1):
            code = ws.cell(row=header_row, column=col).value
            if code:
                col_rule_code[col] = str(code).strip()

        if not col_rule_code:
            raise UserError(_("No rule codes found in header row."))

        rule_codes = list(set(col_rule_code.values()))
        # Код нь зөвхөн компани дотор давхардахгүй тул өөр компанийн ижил кодтой дүрмийг
        # авахгүйн тулд цалингийн (payroll) компаниар шүүнэ. Компанигүй (хоосон) дүрэм ч зөвшөөрөгдөнө.
        payroll_company = self.payroll_id.company_id
        rules = self.env['llp.payroll.rule'].sudo().search([
            ('code', 'in', rule_codes),
            '|', ('company_id', '=', payroll_company.id), ('company_id', '=', False),
        ])
        # Нэг код хоёр дүрэмд таарвал тухайн компанийн дүрмийг давуу авна.
        rule_by_code = {}
        for r in rules.sorted(lambda rule: 0 if rule.company_id == payroll_company else 1, reverse=True):
            rule_by_code[r.code] = r

        missing = [c for c in rule_codes if c not in rule_by_code]
        if missing:
            raise UserError(_("These rule codes do not exist in llp.payroll.rule:\n%s") % ", ".join(missing))

        plines = self.env['llp.payroll.line'].sudo().search([('payroll_id', '=', self.payroll_id.id)])
        line_by_emp = {l.employee_id.id: l for l in plines if l.employee_id}

        RV = self.env['llp.payroll.rule.value'].sudo()

        updates = 0
        skipped = []

        for r in range(data_start_row, ws.max_row + 1):
            ident = ws.cell(row=r, column=ident_col).value
            if not ident:
                continue
            ident = str(ident).strip()

            emp = self.env['hr.employee'].sudo().with_context(active_test=False).search([('identification_id', '=', ident)], limit=1)
            if not emp:
                continue

            pline = line_by_emp.get(emp.id)
            if not pline:
                continue

            for col, code in col_rule_code.items():
                cell_val = ws.cell(row=r, column=col).value
                if cell_val is None or cell_val == '':
                    continue

                rule = rule_by_code[code]

                rv = RV.search([('payroll_rule_id', '=', rule.id), ('line_id', '=', pline.id)], limit=1)
                if not rv:
                    continue

                if rule.rulefield_type in NUMERIC_RULEFIELD_TYPES:
                    # Тоон талбар (digit / from_previous_payroll) -> value
                    try:
                        val = float(cell_val)
                    except Exception:
                        skipped.append(_("Мөр %s, багана '%s': '%s' тоон утга биш тул алгаслаа") % (
                            r, code, cell_val
                        ))
                        continue
                    rv.write({'value': val, 'is_edited': True})
                else:
                    # Текст (sign) талбар -> char_value
                    val = str(cell_val).strip()
                    rv.write({'char_value': val, 'is_edited': True})

                updates += 1

        if updates:
            payroll = self.payroll_id._lock_and_guard()
            if payroll:
                payroll.action_computebyQUERY()

        message = _("%s мөр амжилттай импортлогдлоо.") % updates
        if skipped:
            message += "\n\n" + _("Алгассан мөрүүд (%s):") % len(skipped) + "\n" + "\n".join(skipped[:20])

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Импорт дууслаа"),
                'message': message,
                'type': 'warning' if skipped else 'success',
                'sticky': bool(skipped),
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }