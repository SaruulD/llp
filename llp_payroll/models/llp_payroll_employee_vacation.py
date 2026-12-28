# -*- coding: utf-8 -*-

from odoo import api, fields, models, _ # type: ignore
from odoo.exceptions import UserError # type: ignore
from datetime import date, datetime, timedelta
from dateutil.relativedelta import relativedelta # type: ignore
from markupsafe import escape

class HrEmployee(models.Model):
	_inherit = 'hr.employee'

	last_vacation_salary_date = fields.Date(
		string="Last Vacation Salary Date", 
		tracking=True
	)
	next_vacation_salary_date = fields.Date(
		string="Next Vacation Salary Date",
		compute="_compute_next_vacation_salary_date",
		store=True,
		tracking=True
	)

	@api.depends('last_vacation_salary_date')
	def _compute_next_vacation_salary_date(self):
		for rec in self:
			if rec.last_vacation_salary_date:
				rec.next_vacation_salary_date = rec.last_vacation_salary_date + relativedelta(months=11)
			else:
				rec.next_vacation_salary_date = False

	contract_id = fields.Many2one(
			'hr.contract',
			string='Current Contract',
			groups='hr.group_hr_user,llp_regulation.group_regulation_senior_manager,llp_regulation.group_regulation_director,llp_regulation.group_regulation_department_director,llp_payroll.group_payroll_accountant',
			domain="[('company_id', '=', company_id), ('employee_id', '=', id)]",
			help='Current contract of the employee',
			copy=False,
		)



class LLPPayrollEmployeeVacation(models.Model):
	_name ='llp.payroll.employee.vacation'
	_inherit = ['mail.thread']
	_description = "LLP payroll vacation"
	_order = "create_date desc"

	name = fields.Char(related='code')
	code = fields.Char(string="Code")
	month = fields.Date(string="Month",required=True, tracking=True)
	department_ids = fields.Many2many('hr.department', string="Departments", tracking=True)
	dynamic_workflow_id = fields.Many2one('dynamic.workflow', string="Dynamic workflow")
	struct_type = fields.Selection([('salary_advance','Salary advance'),('salary_late','Salary late')],string="Type")
	state = fields.Selection([
		('draft', 'Draft'), # Ноорог
		('pending', 'Pending Approval'), # Зөвшөөрөл хүлээж буй
		('done', 'Done'), # Батлагдсан
		('locked', 'Locked'), # Түгжигдсэн
	], string="State", default='draft', tracking=True)
	line_ids = fields.One2many('llp.payroll.employee.vacation.line','vacation_id',string="Lines")
	history_ids = fields.One2many('request.history','payroll_vacation_id',string="State History")
	company_id = fields.Many2one('res.company', string="Company",default=lambda self: self.env.company,)


	@api.model
	def create(self, vals):
		seq_code = 'llp.payroll.employee.vacation.seq'
		if not self.env['ir.sequence'].sudo().search([('code', '=', seq_code)], limit=1):
			self.env['ir.sequence'].sudo().create({
				'name': 'LLP Vacation Sequence',
				'code': seq_code,
            	'prefix': 'SV/%(year)s/',
				'padding': 4,
				'number_next': 1,
				'number_increment': 1,
			})

		vals['code'] = self.env['ir.sequence'].next_by_code(seq_code) or '/'

		result = super(LLPPayrollEmployeeVacation, self).create(vals)
		return result

	
	def write(self, vals):
		result = super(LLPPayrollEmployeeVacation, self).write(vals)
		return result

	def unlink(self):
		for rec in self:
			if rec.state != 'draft':
				raise UserError(_("Зөвхөн ноорог төлөвт байгаа бичлэгүүдийг устгаж болно."))

		return super(LLPPayrollEmployeeVacation, self).unlink()
	

	def action_send(self):
		self.action_check_lines()
		self.write({'state':'pending'})
		self.create_history('pending')

	def action_confirm(self):
		self.write({'state':'done'})
		self.create_history('done')

	def action_return(self):
		# TODO: Үүсгэсэн хэрэглэгчид мэйл явуулах
		# shaltgaan oruulah
		self.write({'state':'draft'})
		self.create_history('draft')

	def action_set_draft(self):
		"""Батлагдсан (done) ээлжийн амралтыг Цалин нягтлан ноорог руу буцаана.
		Цалин бодолтод ашиглагдаж эхэлсэн (done_or_not) мөртэй бол буцаахгүй."""
		if not self.env.user.has_group('llp_payroll.group_payroll_accountant'):
			raise UserError(_("Зөвхөн Цалин нягтлан эрхтэй хэрэглэгч батлагдсан ээлжийн амралтыг ноорог болгоно."))
		for rec in self:
			if rec.state != 'done':
				raise UserError(_("Зөвхөн батлагдсан төлөвтэй ээлжийн амралтыг ноорог болгоно."))
			if any(rec.line_ids.mapped('done_or_not')):
				raise UserError(_("%s ээлжийн амралтын мөр цалин бодолтод ашиглагдсан тул ноорог болгох боломжгүй.") % rec.name)
			rec.write({'state': 'draft'})
			rec.create_history('draft')
	

	def create_history(self,state, note = ""):
		history_obj = self.env['request.history']
		history_obj.create({'user_id':self._uid,
									'date':fields.Date.context_today(self),
									'type':state,
									'payroll_vacation_id':self.id,
									'comment': note
									})




	def action_get_data(self):

		for vac in self:
			if not vac.department_ids:
				raise UserError(_("Алба нэгж сонгоно уу."))

			today = fields.Date.context_today(vac)
			prev_month_end = (today.replace(day=1) - timedelta(days=1))
			emp_domain = [
				('department_id', 'in', vac.department_ids.ids),
				('last_vacation_salary_date', '!=', False),
			]
			if vac.company_id:
				emp_domain.append(('company_id', '=', vac.company_id.id))
			employees = self.env['hr.employee'].sudo().with_context(active_test=False).search(emp_domain)

			existing_emp_lines = vac.line_ids.filtered('employee_id')

			if existing_emp_lines:
				# Line дээр ажилтан гараар аль хэдийн сонгогдсон байгаа тул
				# struct_type-с хамаарсан автомат ажилтан татах, шүүх хэсгийг алгасна.
				employees = self.env['hr.employee']
			else:
				# struct_type-с хамааран next_vacation_salary_date-ийн өдрөөр шүүх
				if vac.struct_type == 'salary_advance':
					employees = employees.filtered(
						lambda e: e.next_vacation_salary_date
						and e.next_vacation_salary_date.year == vac.month.year
						and e.next_vacation_salary_date.month == vac.month.month
						and 1 <= e.next_vacation_salary_date.day <= 15
					)
				elif vac.struct_type == 'salary_late':
					employees = employees.filtered(
						lambda e: e.next_vacation_salary_date
						and e.next_vacation_salary_date.year == vac.month.year
						and e.next_vacation_salary_date.month == vac.month.month
						and e.next_vacation_salary_date.day >= 16
					)
				else:
					return

			line_by_emp = {l.employee_id.id: l for l in vac.line_ids if l.employee_id}
			for emp in employees:
				if emp.id not in line_by_emp:
					line_by_emp[emp.id] = self.env['llp.payroll.employee.vacation.line'].create({
						'employee_id': emp.id,
						'vacation_id': vac.id,
					})

			if not line_by_emp:
				continue

			all_lines = self.env['llp.payroll.employee.vacation.line'].browse([l.id for l in line_by_emp.values()])
			all_lines.mapped('month_line_ids').unlink()

			struct_ids = self.env['llp.payroll.structure'].sudo().search([
				('struct_type', '=', 'salary_late')
			]).ids
			if not struct_ids:
				raise UserError(_("Сарын сүүл төрөлтэй цалингийн бүтэц олдсонгүй."))

			self.env.cr.execute("""
				SELECT DISTINCT r.id
				FROM llp_payroll_structure_line sl
				JOIN llp_payroll_rule r ON r.id = sl.rule_id
				WHERE sl.struct_id = ANY(%s)
					AND (r.is_vacation_salary = TRUE OR r.is_vacation_time = TRUE)
			""", (struct_ids,))
			rule_ids = [r[0] for r in self.env.cr.fetchall()]
			if not rule_ids:
				continue

			vac_month_start = vac.month.replace(day=1)

			emp_start_map = {}
			bounded_starts = []
			has_unbounded_employee = False
			for emp_id, line in line_by_emp.items():
				d = line.employee_id.last_vacation_salary_date
				if d:
					start = d.replace(day=1)
					emp_start_map[emp_id] = start
					bounded_starts.append(start)
				else:
					# Сонгосон ажилтны Өмнөх ээлжийн амралтын мөнгө бодогдсон
					# огноо хоосон бол vacation-ий сонгосон (vac.month) сараас
					# өмнөх бодогдсон бүх цалин бодолтыг (доод хязгааргүйгээр) татна.
					emp_start_map[emp_id] = None
					has_unbounded_employee = True

			earliest_start = min(bounded_starts) if bounded_starts else None

			if earliest_start and earliest_start > prev_month_end and not has_unbounded_employee:
				continue

			query_start_date = date(1900, 1, 1) if has_unbounded_employee else earliest_start
			m2m_field = self.env['llp.payroll']._fields['department_id']
			rel_table = m2m_field.relation
			rel_col1 = m2m_field.column1
			rel_col2 = m2m_field.column2
			query = f"""
				SELECT
					pl.employee_id AS employee_id,
					date_trunc('month', p.start_date)::date AS month,
					SUM(CASE WHEN r.is_vacation_salary = TRUE THEN COALESCE(rv.value, 0) ELSE 0 END) AS salary,
					SUM(CASE WHEN r.is_vacation_time = TRUE THEN COALESCE(rv.value, 0) ELSE 0 END) / 8 AS worked_day
				FROM llp_payroll p
				JOIN llp_payroll_line pl ON pl.payroll_id = p.id
				JOIN llp_payroll_rule_value rv ON rv.line_id = pl.id
				JOIN llp_payroll_rule r ON r.id = rv.payroll_rule_id
				JOIN llp_payroll_structure s ON s.id = p.struct_id
				WHERE p.state = 'confirmed'
					AND EXISTS (
						SELECT 1
						FROM {rel_table} rel
						WHERE rel.{rel_col1} = p.id
							AND rel.{rel_col2} = ANY(%s)
					)
					AND p.end_date <= %s
					AND p.start_date >= %s
					AND s.struct_type = 'salary_late'
					AND r.id = ANY(%s)
				GROUP BY pl.employee_id, date_trunc('month', p.start_date)::date
				ORDER BY pl.employee_id, month
			"""

			self.env.cr.execute(query, (
				vac.department_ids.ids,
				prev_month_end,
				query_start_date,
				rule_ids,
			))
			rows = self.env.cr.fetchall()

			by_emp = {}
			for emp_id, mon, sal, wd in rows:
				by_emp.setdefault(emp_id, []).append((mon, float(sal or 0.0), float(wd or 0.0)))

			MonthLine = self.env['llp.payroll.employee.month.line']
			create_vals = []

			for emp_id, line in line_by_emp.items():
				if emp_id not in emp_start_map:
					continue
				emp_start = emp_start_map[emp_id]

				for mon, sal, wd in by_emp.get(emp_id, []):
					if emp_start:
						# Одоогийн чадамж: last_vacation_salary_date-тай ажилтны хувьд
						# ямар ч өөрчлөлтгүй хэвээрээ ажиллана.
						if mon < emp_start:
							continue
						if mon > prev_month_end.replace(day=1):
							continue
					else:
						# Шинэ шаардлага: last_vacation_salary_date хоосон бол
						# vacation-ий сонгосон (vac.month) сараас өмнөх бүх сарыг авна.
						if mon >= vac_month_start:
							continue

					create_vals.append({
						'line_id': line.id,
						'month': mon,
						'salary': sal,
						'worked_day': wd,
					})
			if create_vals:
				MonthLine.create(create_vals)

		return True

	# def action_get_data(self):
	# 	for vac in self:
	# 		if not vac.department_ids:
	# 			raise UserError(_("Алба нэгж сонгоно уу."))

	# 		today = fields.Date.context_today(vac)
	# 		prev_month_end = (today.replace(day=1) - timedelta(days=1))

	# 		employees = self.env['hr.employee'].sudo().search([
	# 			('active', '=', True),
	# 			('department_id', 'in', vac.department_ids.ids),
	# 			('last_vacation_salary_date', '!=', False),
	# 		])

	# 		line_by_emp = {l.employee_id.id: l for l in vac.line_ids if l.employee_id}
	# 		for emp in employees:
	# 			if emp.id not in line_by_emp:
	# 				line_by_emp[emp.id] = self.env['llp.payroll.employee.vacation.line'].create({
	# 					'employee_id': emp.id,
	# 					'vacation_id': vac.id,
	# 				})

	# 		if not line_by_emp:
	# 			continue

	# 		all_lines = self.env['llp.payroll.employee.vacation.line'].browse([l.id for l in line_by_emp.values()])
	# 		all_lines.mapped('month_line_ids').unlink()

	# 		struct_ids = self.env['llp.payroll.structure'].sudo().search([
	# 			('struct_type', '=', 'salary_late')
	# 		]).ids
	# 		if not struct_ids:
	# 			raise UserError(_("Сарын сүүл төрөлтэй цалингийн бүтэц олдсонгүй."))

	# 		self.env.cr.execute("""
	# 			SELECT DISTINCT r.id
	# 			FROM llp_payroll_structure_line sl
	# 			JOIN llp_payroll_rule r ON r.id = sl.rule_id
	# 			WHERE sl.struct_id = ANY(%s)
	# 				AND (r.is_vacation_salary = TRUE OR r.is_vacation_time = TRUE)
	# 		""", (struct_ids,))
	# 		rule_ids = [r[0] for r in self.env.cr.fetchall()]
	# 		if not rule_ids:
	# 			continue

	# 		emp_start_map = {}
	# 		earliest_start = None
	# 		for emp in employees:
	# 			d = emp.last_vacation_salary_date
	# 			start = d.replace(day=1)
	# 			emp_start_map[emp.id] = start
	# 			if earliest_start is None or start < earliest_start:
	# 				earliest_start = start

	# 		if earliest_start and earliest_start > prev_month_end:
	# 			continue

	# 		self.env.cr.execute("""
	# 			SELECT
	# 				pl.employee_id AS employee_id,
	# 				date_trunc('month', p.start_date)::date AS month,
	# 				SUM(CASE WHEN r.is_vacation_salary = TRUE THEN COALESCE(rv.value, 0) ELSE 0 END) AS salary,
	# 				SUM(CASE WHEN r.is_vacation_time   = TRUE THEN COALESCE(rv.value, 0) ELSE 0 END)/8 AS worked_day
	# 			FROM llp_payroll p
	# 			JOIN llp_payroll_line pl ON pl.payroll_id = p.id
	# 			JOIN llp_payroll_rule_value rv ON rv.line_id = pl.id
	# 			JOIN llp_payroll_rule r ON r.id = rv.payroll_rule_id
	# 			JOIN llp_payroll_structure s ON s.id = p.struct_id
	# 			WHERE p.state = 'confirmed'
	# 				AND p.department_id = ANY(%s)
	# 				AND p.end_date <= %s
	# 				AND p.start_date >= %s
	# 				AND s.struct_type = 'salary_late'
	# 				AND r.id = ANY(%s)
	# 			GROUP BY pl.employee_id, date_trunc('month', p.start_date)::date
	# 			ORDER BY pl.employee_id, month
	# 		""", (vac.department_ids.ids, prev_month_end, earliest_start, rule_ids))

	# 		rows = self.env.cr.fetchall()

	# 		by_emp = {}
	# 		for emp_id, mon, sal, wd in rows:
	# 			by_emp.setdefault(emp_id, []).append((mon, float(sal or 0.0), float(wd or 0.0)))

	# 		MonthLine = self.env['llp.payroll.employee.month.line']
	# 		create_vals = []

	# 		for emp_id, line in line_by_emp.items():
	# 			emp_start = emp_start_map.get(emp_id)
	# 			if not emp_start:
	# 				continue

	# 			for mon, sal, wd in by_emp.get(emp_id, []):
	# 				if mon < emp_start:
	# 					continue
	# 				if mon > prev_month_end.replace(day=1):
	# 					continue

	# 				create_vals.append({
	# 					'line_id': line.id,
	# 					'month': mon,
	# 					'salary': sal,
	# 					'worked_day': wd,
	# 				})

	# 		if create_vals:
	# 			MonthLine.create(create_vals)

	# 	return True


	def action_check_lines(self):
		employees = []
		if not self.line_ids:
			raise UserError((u'Мөр хоосон байна.'))

		for line in self.line_ids:
			if line.employee_id.id not in employees:
				employees.append(line.employee_id.id)
			else:
				raise UserError((u'%s ажилтан дээр 2 амралт бодох гэж байна.'%(line.employee_id.name)))


	# ---------------- Ээлжийн амралт хэвлэх (PDF) ----------------
	VACATION_PRINT_TEMPLATE_CODE = 'vacation_print'

	def action_print_vacation(self):
		"""Батлагдсан ээлжийн амралтын бодолтын БҮХ ажилтны ээлжийн амралтын
		баримтыг pdf.template.generator-ийн 'vacation_print' кодтой (эсвэл нэртэй)
		загвараар нэг PDF болгож хэвлэнэ. Ажилтан бүр тусдаа хуудсанд гарна.

		Загварын HTML нь НЭГ ажилтны хуудсыг агуулна: ээлжийн амралтын бодолтын
		талбаруудыг {field_name} (жишээ нь {company_id}, {month}), ажилтны мөрийн
		утгуудыг {function_simple:vacation_print_*} хэлбэрээр авна. Мөр бүрээр
		загварыг дахин боловсруулахдаа тухайн мөрийг context-оор дамжуулна."""
		self.ensure_one()
		if self.state != 'done':
			raise UserError(_('Зөвхөн "Батлагдсан" төлөвтэй ээлжийн амралтыг хэвлэнэ.'))
		if not self.line_ids:
			raise UserError(_('Ээлжийн амралтын бодолтод ажилтан алга байна.'))
		if 'pdf.template.generator' not in self.env:
			raise UserError(_('PDF Template Generator модуль суугаагүй байна. Системийн админд хандана уу!'))
		template = self.env['pdf.template.generator'].sudo().search([
			('model_id.model', '=', self._name),
			'|', ('code', '=', self.VACATION_PRINT_TEMPLATE_CODE), ('name', '=', self.VACATION_PRINT_TEMPLATE_CODE),
		], limit=1)
		if not template:
			raise UserError(_('"%s" кодтой ээлжийн амралтын хэвлэх загвар (PDF Template Generator) '
							  'тохируулагдаагүй байна. Системийн админд хандана уу!') % self.VACATION_PRINT_TEMPLATE_CODE)
		lines = self.line_ids.sudo().sorted(lambda l: (l.employee_id.name or '').lower())
		pages = []
		for line in lines:
			# template_text (Html талбар) нь Markup тул str болгоно: эс бөгөөс pdfkit CSS-ийн
			# <style> tag-ийг урд нь залгахад Markup түүнийг escape хийж CSS текстээр хэвлэгдэнэ.
			pages.append(str(template.with_context(vacation_print_line_id=line.id).get_template_data_html(self.id) or ''))
		html = ''.join(
			'<div style="page-break-after:always;">%s</div>' % page if i < len(pages) - 1 else '<div>%s</div>' % page
			for i, page in enumerate(pages))
		name = self.name if self.name and self.name != '/' else 'Ээлжийн амралт'
		return template.print_template_html(html, file_name='%s.pdf' % name.replace('/', '-'))

	def _vacation_print_record(self, ids):
		# function_simple нь хоосон model дээр id-гаар дуудагдана
		return self.sudo().browse(ids if isinstance(ids, (list, tuple)) else [ids]).exists()[:1]

	def _vacation_print_line(self, ids):
		"""Хэвлэж буй ажилтны мөр (action_print_vacation context-оор дамжуулна)."""
		rec = self._vacation_print_record(ids)
		line = self.env['llp.payroll.employee.vacation.line'].sudo().browse(
			self.env.context.get('vacation_print_line_id') or []).exists()
		return line if line and line.vacation_id == rec else self.env['llp.payroll.employee.vacation.line']

	@staticmethod
	def _vacation_print_amount(value):
		return '{:,.2f}'.format(value or 0.0)

	@staticmethod
	def _vacation_print_number(value):
		return '{:,.2f}'.format(value or 0.0).rstrip('0').rstrip('.')

	def vacation_print_company_logo(self, ids):
		"""{function_simple:vacation_print_company_logo} - бодолтын Компани талбарын компаний лого"""
		rec = self._vacation_print_record(ids)
		logo = rec.company_id.logo
		if not logo:
			return ''
		logo = logo.decode() if isinstance(logo, bytes) else logo
		return '<img src="data:image/png;base64,%s" style="max-height:70px;max-width:200px;"/>' % logo

	def vacation_print_employee_lastname(self, ids):
		"""{function_simple:vacation_print_employee_lastname} - ажилтны Овог"""
		return escape(self._vacation_print_line(ids).employee_id.lastname or '')

	def vacation_print_employee_firstname(self, ids):
		"""{function_simple:vacation_print_employee_firstname} - ажилтны Нэр"""
		employee = self._vacation_print_line(ids).employee_id
		return escape(employee.firstname or employee.name or '')

	def vacation_print_employee_register(self, ids):
		"""{function_simple:vacation_print_employee_register} - ажилтны Регистр"""
		return escape(self._vacation_print_line(ids).employee_id.identification_id or '')

	def vacation_print_department(self, ids):
		"""{function_simple:vacation_print_department} - мөрийн Алба нэгж"""
		return escape(self._vacation_print_line(ids).department_id.name or '')

	def vacation_print_month_table_html(self, ids):
		"""{function_simple:vacation_print_month_table_html} - сарын мөрүүдийн хүснэгт бүтнээрээ:
		№ | Сар | Цалин | Ажилласан хоног, сүүлд НИЙТ (Нийт цалин, Нийт ажилласан өдөр).
		Мөрийн тоогоор доошоо давтаж зурна. Html editor <tbody> доторх текстийг
		хүснэгтээс гадна гаргадаг тул толгой хэсэгтэй нь хамт энд үүсгэнэ."""
		line = self._vacation_print_line(ids)
		td = '<td style="border:1px solid #000;padding:3px 5px;%s">%s</td>'
		th = '<th style="border:1px solid #000;padding:3px 5px;text-align:center;font-weight:bold;width:%s;">%s</th>'
		center, right, bold = 'text-align:center;', 'text-align:right;', 'font-weight:bold;'
		header = '<tr>%s</tr>' % ''.join([
			th % ('12%', '№'), th % ('22%', 'Сар'), th % ('36%', 'Цалин'), th % ('30%', 'Ажилласан хоног')])
		rows = []
		for i, month_line in enumerate(line.month_line_ids.sorted(lambda m: (m.month, m.id)), 1):
			month = '%s.%s' % (month_line.month.year, month_line.month.month) if month_line.month else ''
			rows.append('<tr>%s</tr>' % ''.join([
				td % (center, i),
				td % (center, month),
				td % (right, self._vacation_print_amount(month_line.salary)),
				td % (right, self._vacation_print_number(month_line.worked_day)),
			]))
		rows.append('<tr>%s</tr>' % ''.join([
			td % ('', '&nbsp;'),
			td % (center + bold, 'НИЙТ'),
			td % (right + bold, self._vacation_print_amount(line.total_salary)),
			td % (right + bold, self._vacation_print_number(line.total_worked_day)),
		]))
		return ('<table style="width:100%%;border-collapse:collapse;font-size:12pt;'
				'font-family:\'Times New Roman\', Times, \'Liberation Serif\', serif;">'
				'<thead>%s</thead><tbody>%s</tbody></table>') % (header, ''.join(rows))

	def vacation_print_total_salary(self, ids):
		"""{function_simple:vacation_print_total_salary} - Нийт цалин"""
		return self._vacation_print_amount(self._vacation_print_line(ids).total_salary)

	def vacation_print_total_worked_day(self, ids):
		"""{function_simple:vacation_print_total_worked_day} - Нийт ажилласан өдөр"""
		return self._vacation_print_number(self._vacation_print_line(ids).total_worked_day)

	def vacation_print_one_day_salary(self, ids):
		"""{function_simple:vacation_print_one_day_salary} - Нэг өдрийн цалин"""
		return self._vacation_print_amount(self._vacation_print_line(ids).one_day_salary)

	def vacation_print_vacation_day(self, ids):
		"""{function_simple:vacation_print_vacation_day} - Нийт амралтын хоног"""
		return self._vacation_print_number(self._vacation_print_line(ids).total_vacation_day)

	def vacation_print_vacation_amount(self, ids):
		"""{function_simple:vacation_print_vacation_amount} - Нийт амралтын мөнгө (татварын өмнөх)"""
		return self._vacation_print_amount(self._vacation_print_line(ids).total_vacation_amount)

	def vacation_print_prepared_by(self, ids):
		"""{function_simple:vacation_print_prepared_by} - бодолт үүсгэсэн хэрэглэгч (Н.Номин-Эрдэнэ)"""
		rec = self._vacation_print_record(ids)
		user = rec.create_uid
		employee = user.employee_id or self.env['hr.employee'].sudo().search([('user_id', '=', user.id)], limit=1)
		return escape(employee.employee_short_name or employee.name or user.name or '')


class LLPPayrollEmployeeVacationLine(models.Model):
	_name ='llp.payroll.employee.vacation.line'
	_inherit = ['mail.thread']
	_description = "LLP payroll vacation line"
	_order = "create_date desc"


	def _compute_total(self):
		total_worked_day = 1
		for line in self:		
			if line.total_vacation_day == False:
				line.total_vacation_day = line.employee_id.annual_leave_remaining_days
			line.total_salary = sum(line.salary for line in line.month_line_ids)	
			line.total_worked_day = sum(line.worked_day for line in line.month_line_ids)
			if line.total_worked_day !=0:
				total_worked_day = line.total_worked_day				
			line.one_day_salary = line.total_salary / total_worked_day
			line.total_vacation_amount = line.total_vacation_day * line.one_day_salary

	def _onchange_total_vacation_day(self):
		if self.total_vacation_day == 0:
			self.total_vacation_day = self.employee_id.annual_leave_remaining_days
		

	employee_id = fields.Many2one(
		'hr.employee',
		string="Employee",
		required=True,
		tracking=True
	)
	department_id = fields.Many2one('hr.department', string="Department", related='employee_id.department_id', store=True, readonly=True)
	total_salary = fields.Float(string="11 months total salary",compute='_compute_total',digits=(16,2))
	total_worked_day =fields.Float(string="11 months total work days",compute='_compute_total',digits=(16,2))
	one_day_salary = fields.Float(string="One day salary", compute='_compute_total',digits=(16,2))	
	total_vacation_day = fields.Float(string="Total vacation days",digits=(16,2))
	total_vacation_amount = fields.Float(string="Total vacation amount",compute= '_compute_total',digits=(16,2))
	month_line_ids = fields.One2many('llp.payroll.employee.month.line','line_id',string="Month lines")
	vacation_id = fields.Many2one('llp.payroll.employee.vacation', string="Vacation")
	month = fields.Date(string="Month", related="vacation_id.month", required=True, tracking=True)
	done_or_not = fields.Boolean(string="Done or Not", store=True, default=False)


class LLPPayrollEmployeeMonthLine(models.Model):
	_name = 'llp.payroll.employee.month.line'
	_order = 'month desc'
	_description = "LLP payroll employee month line"

	month = fields.Date(string="Month", required=True, tracking=True)
	salary = fields.Float(string="Salary")
	worked_day = fields.Float(string="Worked day",digits=(16,5))
	line_id = fields.Many2one('llp.payroll.employee.vacation.line',string="Vacation",ondelete='cascade')

class LLPPayrollVacationHistory(models.Model):
	_inherit = 'request.history'

	payroll_vacation_id = fields.Many2one('llp.payroll.employee.vacation', string='Payroll Vacation', ondelete="cascade")
