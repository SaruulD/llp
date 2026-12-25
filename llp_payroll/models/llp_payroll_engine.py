# -*- coding: utf-8 -*-
"""Цалингийн дүрмүүдийг бодох хөдөлгүүр.

Дүрмийн томьёо, бодох дараалал, алдааны дүрэм нь өмнөхтэй яг адил. Ялгаа нь
өгөгдөлд хандах аргад байна:

* Бүтцийн бүх дүрмийн утгыг нэг удаа уншаад санах ойд барина. Өмнө нь
  ажилтан x дүрэм бүрд баазаас дахин уншдаг байсан.
* Ажилтны гэрээ, цаг, өр, амралтыг нэг л удаа хайна.
* Нэг дүрмийн бүх ажилтны үр дүнг нэг UPDATE-ээр бичнэ.
* SAVEPOINT-ийг ажилтан бүрд биш, дүрэм бүрд нэг удаа нээнэ.

Танил бус метод дууддаг, эсвэл энэ бодолтын өөр мөрийн утгыг уншдаг томьёог
ISOLATED горимоор, өмнөх шигээ ажилтан бүрд тусад нь бодно.
"""
import logging
import math
import re
from functools import partial
from operator import itemgetter

from psycopg2.extensions import TRANSACTION_STATUS_INERROR

from odoo import _  # type: ignore
from odoo.exceptions import UserError  # type: ignore
from odoo.tools.safe_eval import safe_eval  # type: ignore

_logger = logging.getLogger(__name__)

# Томьёон дахь prev_salary('КОД' хэсэг. Доторх код нь энэ сарын утгаар солигдох ёсгүй.
PREV_SALARY_RE = re.compile(r'''\bprev_salary\s*\(\s*(?:'[^'\n]*'|"[^"\n]*")''')
IDENTIFIER_RE = re.compile(r'\b[A-Za-z_][A-Za-z0-9_]*\b')
PLACEHOLDER_RE = re.compile(r'n\d+')
PER_CONTRACT_RE = re.compile(r'\b(?:planing_lines|balance_lines)\b')
METHOD_RE = re.compile(r'\.\s*([A-Za-z_]\w*)\s*\(')
# Зөвхөн уншдаг методууд. Энд байхгүй метод дуудсан томьёо ISOLATED горимоор бодогдоно.
READ_ONLY_METHODS = {
    'mapped', 'filtered', 'sorted', 'sudo', 'exists', 'get', 'keys', 'values', 'items',
    'append', 'extend', 'count', 'index', 'date', 'weekday', 'isoweekday', 'replace', 'strftime',
    'isoformat', 'total_seconds', 'split', 'strip', 'upper', 'lower', 'startswith', 'endswith',
    'join', 'format',
}
# Энэ бодолтын бусад мөр, утгад хүрч болох хандалт
SHARED_STATE_RE = re.compile(
    r'\benv\b|rule_value|payroll_line|llp_payroll|'
    r'\bpayroll\b(?!\s*\.\s*(?:id|name|state|start_date|end_date|struct_id|company_id|department_id)\b)|'
    r'\brule\b(?!\s*\.\s*(?:id|payroll_rule_id|is_edit|is_edited|line_id\s*\.\s*(?:id|number|employee_id))\b)'
)
UPDATE_CHUNK = 2000


class SummedRecordset:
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


class PayrollEngine:

    def __init__(self, payroll, formulas):
        self.payroll = payroll
        self.env = payroll.env
        self.cr = payroll.env.cr
        self.start_date = payroll.start_date
        self.end_date = payroll.end_date
        self.struct_type = payroll.struct_id.struct_type
        self.formulas = formulas
        self.object_types = self.env['llp.payroll.rule']._get_object_type_base_map()
        self.errors_by_rule = {}    # {rule_code: {'error', 'python_code', 'name'}}
        self.employee_errors = []
        self.latest = {}            # line_id -> {code: [дараалал, төрөл, value, char_value]}
        self.entries = {}           # rule_value_id -> дээрх жагсаалт
        self.pending = {'value': [], 'char_value': []}
        self.memo = {}
        self.savepoint = None
        rules = [rule for formula in formulas.values() for rule in formula['rules'].values()]
        self.employee_ids = sorted({e for rule in rules for e in rule['employees']})
        self.line_ids = sorted({e['line_id'] for rule in rules for e in rule['employees'].values()})
        self.rules = self.env['llp.payroll.rule'].sudo().browse(
            {rule['rule_id'] for rule in rules})
        self.rule_by_id = {rule.id: rule for rule in self.rules}

    # ------------------------------------------------------------------
    # Үндсэн давталт
    # ------------------------------------------------------------------
    def run(self):
        self._load_values()
        self._warm_cache()
        for formula in sorted(self.formulas.values(), key=itemgetter('exp_sequence')):
            for rule in sorted(formula['rules'].values(), key=itemgetter('code')):
                employees = sorted(rule['employees'].values(), key=itemgetter('employee'))
                if rule['rule_type'] == 'code':
                    if self._is_isolated(rule['python_code']):
                        self._run_isolated(rule, employees)
                    else:
                        self._run_batched(rule, employees)
                elif rule['rule_type'] == 'regular':
                    for emp in employees:
                        if not emp['is_edited']:
                            self.pending['value'].append(
                                (emp['rule_value_id'], rule['regular_number'] or 0))
                self._flush()
        return self.errors_by_rule, self.employee_errors

    @staticmethod
    def _is_isolated(python_code):
        code = python_code or ''
        return bool(SHARED_STATE_RE.search(code)
                    or any(name not in READ_ONLY_METHODS for name in METHOD_RE.findall(code)))

    def _run_batched(self, rule, employees):
        self.cr.flush()
        self.savepoint = self.cr.savepoint(flush=False)
        for emp in employees:
            try:
                value = self._evaluate(rule, emp)
                self._check_transaction()
                if not emp['is_edited']:
                    self._store(rule, emp, value)
            except Exception as e:
                if self._in_failed_transaction():
                    self.cr.clear()
                    self.savepoint.rollback()
                self._register_error(rule, emp, e)
                self._store_fallback(rule, emp)
        self.savepoint.close(rollback=False)
        self.savepoint = None

    def _run_isolated(self, rule, employees):
        values = self.env['llp.payroll.rule.value']
        for emp in employees:
            values.invalidate_model(['value', 'char_value'])
            try:
                with self.cr.savepoint():
                    value = self._evaluate(rule, emp)
                    if not emp['is_edited']:
                        self._store(rule, emp, value)
                        self._flush()
            except Exception as e:
                self.pending = {'value': [], 'char_value': []}
                self._register_error(rule, emp, e)
                self._store_fallback(rule, emp)
                self._flush()
            # Томьёо дотроос дуудсан метод утга өөрчилсөн байж болно
            self._load_values(emp['line_id'])

    def _in_failed_transaction(self):
        cr = self.cr
        connection = getattr(cr, '_cnx', None) or cr._cursor._cnx
        return connection.info.transaction_status == TRANSACTION_STATUS_INERROR

    def _check_transaction(self):
        """Томьёо SQL алдааг өөрөө нуусан бол тухайн ажилтны алдаа болгож гаргана."""
        if self._in_failed_transaction():
            self.cr.execute('SELECT 1')

    # ------------------------------------------------------------------
    # Дүрмийн утгууд
    # ------------------------------------------------------------------
    def _load_values(self, line_id=None):
        """Нэг код (жиш нь MIT) ижил ажилтны line дээр олон rule_value мөртэй
        байж болно (structure дотор тэр rule олон удаа ашиглагдсан тул). Ийм үед
        НИЙЛБЭРЛЭХГҮЙ, payroll sheet (get_line_values) болон Import wizard-тай
        ЯГ АДИЛ зарчмаар хамгийн сүүлд үүссэн мөрийг л авна."""
        where, param = ('A.line_id = %s', line_id) if line_id else ('L.payroll_id = %s', self.payroll.id)
        self.cr.execute("""
            SELECT A.id, A.line_id, B.code, B.rulefield_type, A.value, A.char_value
              FROM llp_payroll_rule_value A
              JOIN llp_payroll_rule B ON A.payroll_rule_id = B.id
              JOIN llp_payroll_line L ON L.id = A.line_id
             WHERE """ + where + """
          ORDER BY A.create_date DESC, A.id DESC
        """, (param,))
        if line_id:
            self.latest.pop(line_id, None)
        else:
            self.latest.clear()
            self.entries.clear()
        for position, (value_id, line, code, kind, value, char_value) in enumerate(self.cr.fetchall()):
            entry = [position, kind, value, char_value]
            self.entries[value_id] = entry
            self.latest.setdefault(line, {}).setdefault(code, entry)

    def _store(self, rule, emp, value):
        kind = rule['rulefield_type']
        if kind == 'digit' or kind == 'from_previous_payroll':
            if type(value) in (int, float) and math.isfinite(value):
                self.pending['value'].append((emp['rule_value_id'], value))
            else:
                self._store_now('value', emp['rule_value_id'], value)
        elif kind == 'sign':
            if type(value) is str and self._is_storable_text(value):
                self.pending['char_value'].append((emp['rule_value_id'], value))
            else:
                self._store_now('char_value', emp['rule_value_id'], value if value is not None else False)

    @staticmethod
    def _is_storable_text(value):
        try:
            value.encode()
        except UnicodeEncodeError:
            return False
        return '\x00' not in value

    def _store_now(self, column, value_id, value):
        """Ердийн бус утгыг ганцаар нь бичнэ: PostgreSQL татгалзвал зөвхөн
        тухайн ажилтны алдаа болно."""
        with self.cr.savepoint(flush=False):
            self.cr.execute(
                'UPDATE llp_payroll_rule_value SET ' + column + ' = %s WHERE id = %s RETURNING ' + column,
                (value, value_id))
            stored = self.cr.fetchone()
        if stored:
            self._remember(column, value_id, stored[0])
        if self.savepoint:
            # Дараагийн ажилтны алдаа энэ бичилтийг буцаахгүй байх ёстой
            self.savepoint.close(rollback=False)
            self.savepoint = self.cr.savepoint(flush=False)

    def _store_fallback(self, rule, emp):
        if rule['rulefield_type'] == 'digit' and not emp['is_edited']:
            self.pending['value'].append((emp['rule_value_id'], 0))

    def _remember(self, column, value_id, value):
        entry = self.entries.get(value_id)
        if entry:
            entry[2 if column == 'value' else 3] = value

    def _flush(self):
        for column, cast in (('value', 'numeric'), ('char_value', 'text')):
            rows = self.pending[column]
            for start in range(0, len(rows), UPDATE_CHUNK):
                chunk = rows[start:start + UPDATE_CHUNK]
                self.cr.execute(
                    'UPDATE llp_payroll_rule_value A SET ' + column + ' = N.val '
                    'FROM (VALUES ' + ', '.join(['(%s, %s::' + cast + ')'] * len(chunk)) + ') AS N(id, val) '
                    'WHERE A.id = N.id RETURNING A.id, A.' + column,
                    [item for row in chunk for item in row])
                for value_id, stored in self.cr.fetchall():
                    self._remember(column, value_id, stored)
            self.pending[column] = []

    # ------------------------------------------------------------------
    # Томьёо бодох
    # ------------------------------------------------------------------
    def _evaluate(self, rule, emp):
        payroll = self.payroll
        python_code = rule['python_code']
        obj, iteration_objects, line_ids, balance_lines = self._get_object(rule, emp, python_code)
        python_code = self._substitute(python_code, emp['line_id'])

        if rule['rulefield_type'] == 'from_previous_payroll':
            try:
                value = payroll.get_from_previous_payroll(
                    emp['employee'], python_code, self.start_date, self.end_date)
            except Exception as e_prev:
                _logger.info(
                    "Payroll: from_previous_payroll error (харуулахгүй) - rule: %s, employee: %s, error: %s",
                    rule['code'], emp['employee'], e_prev
                )
                value = 0
            return 0 if value is None else value

        base = {
            'rule': self.env['llp.payroll.rule.value'].browse(emp['rule_value_id']),
            'payroll': payroll,
            'payroll_start_date': self.start_date,
            'payroll_end_date': self.end_date,
            'prev_salary': partial(payroll._get_prev_salary, emp['employee']),
            # Дүрэм дээр тохируулсан "Өмнөх сарын тоо"
            'month_count': self.rule_by_id[rule['rule_id']].prev_month_count,
        }
        if iteration_objects is not None:
            value = 0
            for contract, planing_lines, contract_line_ids, contract_balance_lines in iteration_objects:
                local_dict = dict(
                    base, object=contract, planing_lines=planing_lines,
                    line_ids=contract_line_ids, balance_lines=contract_balance_lines)
                safe_eval(python_code, local_dict, mode="exec", nocopy=True)
                iter_value = local_dict.get('result')
                self._check_scalar(iter_value)
                value += (iter_value or 0)
        else:
            local_dict = dict(
                base, object=obj, planing_lines=self.env['time.planing.lines'],
                line_ids=line_ids, balance_lines=balance_lines)
            safe_eval(python_code, local_dict, mode="exec", nocopy=True)
            value = local_dict.get('result')
        self._check_scalar(value)
        if rule['rulefield_type'] == 'digit' and not value:
            value = 0
        return value

    @staticmethod
    def _check_scalar(value):
        if isinstance(value, (tuple, list)):
            raise UserError(_("The formula returned a tuple/list value: %r") % (value,))

    def _substitute(self, python_code, line_id):
        """Томьёон дахь дүрмийн кодуудыг тухайн ажилтны утгаар солино."""
        # prev_salary('КОД' хэсгүүдийг код солилтоос хамгаалж түр тэмдэгтээр орлуулна.
        prev_salary_calls = PREV_SALARY_RE.findall(python_code or '')
        for index, call in enumerate(prev_salary_calls):
            python_code = python_code.replace(call, chr(0xE000 + index))

        entries = self.latest.get(line_id, {})
        found = [(code, entries[code]) for code in set(IDENTIFIER_RE.findall(str(python_code))) if code in entries]
        if found:
            # Урт кодоос эхэлнэ, урт тэнцүү бол сүүлд үүссэн нь түрүүлнэ
            for code, (_position, kind, value, char_value) in sorted(
                    found, key=lambda item: (-len(item[0]), item[1][0])):
                if kind == 'sign':
                    new_val = repr(char_value or '')
                else:
                    new_val = str(value if value is not None else 0)
                # Зөвхөн бүтэн үгийг солино: D код ADD15 доторх D-г солихгүй
                python_code = re.sub(r'\b%s\b' % re.escape(code), lambda m, v=new_val: v, python_code)
            for code in PLACEHOLDER_RE.findall(str(python_code)):
                python_code = python_code.replace(code, str(0))

        for index, call in enumerate(prev_salary_calls):
            python_code = python_code.replace(chr(0xE000 + index), call)
        return python_code

    # ------------------------------------------------------------------
    # object, planing_lines, balance_lines
    # ------------------------------------------------------------------
    def _once(self, key, function, *args):
        if key not in self.memo:
            self.memo[key] = function(*args)
        return self.memo[key]

    def _get_object(self, rule, emp, python_code):
        """(object, iteration_objects, line_ids, balance_lines)"""
        employee_id = emp['employee']
        kind = self.object_types.get(rule['object_type'], rule['object_type'])
        no_balance = self.env['time.balance.line']
        if kind == 'contract':
            # Нэг ажилтан сарын дундуур гэрээ солигдсон бол цагийн томьёог гэрээ тус бүрээр бодно
            per_contract = rule['rulefield_type'] == 'digit' and bool(PER_CONTRACT_RE.search(python_code))
            if per_contract:
                iteration_objects = self._once(('per_contract', emp['line_id']), self._contract_lines, emp['line_id'])
                if iteration_objects:
                    return {}, iteration_objects, [], no_balance
            obj = self._once(('contract', emp['line_id'], employee_id), self._contract, emp['line_id'], employee_id)
            return obj, None, [], no_balance
        if kind == 'vacation':
            return self._once(('vacation', employee_id), self._vacation, employee_id), None, [], no_balance
        if kind == 'debt':
            return self._once(('debt', employee_id), self._debt, employee_id), None, [], no_balance
        if kind == 'attendance':
            obj, line_ids, balance_lines = self._once(('attendance', employee_id), self._attendance, employee_id)
            return obj, None, list(line_ids), balance_lines
        if kind == 'employee' or (kind != 'kpi' and rule['object_type'] == 'employee'):
            return self.env['hr.employee'].browse(employee_id), None, [], no_balance
        return {}, None, [], no_balance

    def _additional_lines(self, line_id):
        return self.env['llp.payroll.line'].browse(line_id).line_ids.filtered('contract_id')

    def _contract_lines(self, line_id):
        return [
            (line.contract_id, line.planing_lines, line.planing_lines.ids, line.balance_lines)
            for line in self._additional_lines(line_id)
        ]

    def _contract(self, line_id, employee_id):
        open_lines = self._additional_lines(line_id).filtered(lambda l: l.contract_id.state == 'open')
        if open_lines:
            return SummedRecordset(open_lines.mapped('contract_id'))
        return self.env['hr.contract'].search([
            ('employee_id', '=', employee_id),
            ('date_start', '<=', self.end_date),
            '|',
                ('date_end', '=', False),
                ('date_end', '>=', self.start_date),
        ], limit=1)

    def _fetch_ids(self, key, query, params, employee_column, employee_id):
        """Бүх ажилтны id-г нэг query-ээр татна. Нэг ажилтанд олон мөр олдвол
        аль нь түрүүлэхийг өмнөхтэй адил байлгахын тулд түүнийг дангаар нь асууна."""
        if key not in self.memo:
            self.cr.execute(
                query % (employee_column + ',', employee_column + ' = ANY(%s)'),
                params + (self.employee_ids,))
            grouped = {}
            for employee, record_id in self.cr.fetchall():
                grouped.setdefault(employee, []).append(record_id)
            self.memo[key] = grouped
        ids = self.memo[key].get(employee_id, [])
        if len(ids) > 1:
            self.cr.execute(query % ('', employee_column + ' = %s'), params + (employee_id,))
            ids = [row[0] for row in self.cr.fetchall()]
        return ids

    def _vacation(self, employee_id):
        ids = self._fetch_ids(
            'vacation_ids',
            "select %s B.id from llp_payroll_employee_vacation A "
            "inner join llp_payroll_employee_vacation_line B ON A.id=B.vacation_id "
            "where A.state = 'done' and A.month BETWEEN %%s AND %%s and A.struct_type=%%s and %s",
            (self.start_date, self.end_date, self.struct_type), 'B.employee_id', employee_id)
        return self.env['llp.payroll.employee.vacation.line'].browse(ids[0]) if ids else {}

    def _debt(self, employee_id):
        ids = self._fetch_ids(
            'debt_ids',
            "select %s A.id from llp_payroll_employee_debt_line A "
            "inner join llp_payroll_employee_debt B ON A.debt_id=B.id "
            "where B.month BETWEEN %%s AND %%s and B.struct_type=%%s and B.state in ('done') and %s",
            (self.start_date, self.end_date, self.struct_type), 'A.employee_id', employee_id)
        return self.env['llp.payroll.employee.debt.line'].sudo().browse(ids[0]) if ids else {}

    def _planing_line_ids(self, employee_id):
        if 'planing' not in self.memo:
            self.cr.execute(
                "select tpls.employee_id, tpls.id from time_planing_lines tpls "
                "inner join time_planing_line tpl ON tpl.id = tpls.parent_id "
                "where tpls.employee_id = ANY(%s) and tpl.state in ('done','lock') "
                "and tpl.date_from <= %s and tpl.date_to >= %s order by tpls.id",
                (self.employee_ids, self.end_date, self.start_date))
            grouped = {}
            for employee, record_id in self.cr.fetchall():
                grouped.setdefault(employee, []).append(record_id)
            self.memo['planing'] = grouped
        return self.memo['planing'].get(employee_id, [])

    def _attendance(self, employee_id):
        balance = self.env['time.balance.line']
        if self.struct_type not in ('salary_late', 'salary_advance'):
            return {}, [], balance
        query = (
            "select %s tbl.id from time_balance tb "
            "inner join time_balance_line tbl ON tb.id=tbl.balance_id "
            "where tb.state = 'accountant' and tb.date_from <= %%s and tb.date_to >= %%s ")
        if self.struct_type == 'salary_late':
            # planing_lines-аас шууд бодохгүй, батлагдсан (state='accountant') time_balance-аас авна.
            ids = self._fetch_ids('balance_full', query + "and %s",
                                  (self.start_date, self.end_date), 'tbl.employee_id', employee_id)
            if not ids:
                # Бүтэн хугацааг хамарсан батлагдсан time_balance олдоогүй бол
                # хугацаа давхацсан ямар ч батлагдсан time_balance-аас авна.
                ids = self._fetch_ids('balance_overlap', query + "and %s",
                                      (self.end_date, self.start_date), 'tbl.employee_id', employee_id)
        else:
            ids = self._fetch_ids('balance_advance', query + "and tb.type = 'advance' and %s",
                                  (self.end_date, self.start_date), 'tbl.employee_id', employee_id)
        if ids:
            balance = balance.browse(ids)
        return SummedRecordset(balance) if ids else {}, self._planing_line_ids(employee_id), balance

    # ------------------------------------------------------------------
    # Томьёонд хэрэгтэй талбаруудыг бүх ажилтанд нэг дор урьдчилан унших
    # ------------------------------------------------------------------
    def _warm_cache(self):
        """Зөвхөн хурдны төлөө: амжилтгүй болбол талбарууд хуучнаараа нэг нэгээр уншигдана."""
        codes = [rule['python_code'] or '' for formula in self.formulas.values()
                 for rule in formula['rules'].values() if rule['rule_type'] == 'code']
        names = {name for code in codes for name in IDENTIFIER_RE.findall(code)}
        lines = self.env['llp.payroll.line'].browse(self.line_ids)
        self._fetch(lines, ['employee_id', 'line_ids'])
        additional = lines.line_ids
        self._fetch(additional, ['contract_id'] + [n for n in ('planing_lines', 'balance_lines') if n in names])
        self._warm(additional.contract_id, names | {'state'}, 2)
        self._warm(self.env['hr.employee'].browse(self.employee_ids), names, 2)
        for name in ('planing_lines', 'balance_lines'):
            if name in names:
                self._warm(additional[name], names, 0)
        if any('rule.line_id' in code for code in codes):
            self._fetch(self.env['llp.payroll.rule.value'].browse(list(self.entries)), ['line_id'])

    def _warm(self, records, names, depth):
        if not records:
            return
        fields = [f for n, f in records._fields.items() if n in names and f.store and f.type != 'binary']
        self._fetch(records, [f.name for f in fields])
        if depth:
            for field in fields:
                if field.relational:
                    try:
                        related = records[field.name]
                    except Exception:  # эрхгүй талбар: томьёо өөрөө уншихдаа алдаагаа мэдээлнэ
                        continue
                    self._warm(related, names, depth - 1)

    def _fetch(self, records, names):
        if not records or not names:
            return
        try:
            with self.cr.savepoint(flush=False):
                records.fetch(names)
        except Exception:
            if len(names) > 1:
                for name in names:
                    self._fetch(records, [name])

    # ------------------------------------------------------------------
    # Алдаа
    # ------------------------------------------------------------------
    def _register_error(self, rule, emp, e):
        base_type = self.object_types.get(rule['object_type'], rule['object_type'])
        if isinstance(e, ZeroDivisionError):
            _logger.info(
                "Payroll: zero division (хэвийн, харуулахгүй) - rule: %s, employee: %s",
                rule['code'], emp['employee']
            )
        elif base_type in ('attendance', 'vacation', 'debt'):
            _logger.info(
                "Payroll: %s object error (хэвийн, харуулахгүй) - rule: %s, employee: %s, error: %s",
                base_type, rule['code'], emp['employee'], e
            )
        elif isinstance(e, (NameError, SyntaxError, TypeError, UserError)):
            self.errors_by_rule.setdefault(rule['code'], {
                'error': str(e),
                'python_code': rule['python_code'],
                'name': rule.get('name') or '',
            })
            _logger.error(
                "Payroll compute error (rule)\n"
                "  Дүрэм: %s\n"
                "  Ажилтан: %s\n"
                "  Алдаа: %s\n"
                "  Томьёо: %s",
                rule['code'], emp['employee'], e, rule['python_code']
            )
        else:
            try:
                emp_name = self.env['hr.employee'].browse(emp['employee']).name or ('ID %s' % emp['employee'])
            except Exception:
                emp_name = 'ID %s' % emp['employee']
            self.employee_errors.append({
                'rule': rule['code'],
                'rule_name': rule.get('name') or '',
                'employee': emp_name,
                'error': str(e),
                'python_code': rule['python_code'],
            })
            _logger.error(
                "Payroll compute error (employee)\n"
                "  Дүрэм: %s\n"
                "  Ажилтан: %s\n"
                "  Алдаа: %s\n"
                "  Томьёо: %s",
                rule['code'], emp_name, e, rule['python_code']
            )
