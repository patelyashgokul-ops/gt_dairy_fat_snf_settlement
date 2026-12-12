# Copyright 2026 Golok Technology. License OPL-1.
from collections import defaultdict
from functools import wraps

from odoo import api, fields, models, Command, _
from odoo.exceptions import AccessError, ValidationError

from .finance import PREFIX, SOURCE, ADV, clean, guard
from .settlement import SET, REC, ITEM, PRIVATE, CONFIG, ACCOUNTANT, LIFE, link, money, dialog, snapshot

# Identity is process local. RPC contexts cannot manufacture this capability.
_INTERNAL = object()
DOC = {'dairy_settlement_id', 'dairy_role'}
ACCESS = ACCOUNTANT + ',account.group_account_invoice,account.group_account_readonly'


def valid_account(account, company, types):
    return (account and account.active and company in account.company_ids and account.account_type in types
            and (not account.currency_id or account.currency_id == company.currency_id))


def check_date(company, date, journal):
    date = fields.Date.to_date(date)
    if not date or date > fields.Date.today() or company._get_violated_lock_dates(date, False, journal):
        raise ValidationError(_('Review the posting date. Future and locked accounting dates are unsupported.'))
    return date


def payable(move):
    return move.line_ids.filtered(lambda l: l.account_id.account_type == 'liability_payable')


def pairs(lines):
    return lines.matched_debit_ids | lines.matched_credit_ids


def matching(debit, credit, amount):
    links = pairs(debit).filtered(lambda p: p.debit_move_id == debit and p.credit_move_id == credit)
    if len(links) != 1 or links.amount != amount or links.exchange_move_id:
        raise ValidationError(_('The exact journal items and reconciliation amount could not be verified.'))
    return links


def accounting(method):
    @wraps(method)
    def run(self, *a, **kw):
        self.ensure_one()
        with self.env.cr.savepoint():
            s = self._locked('accountant')
            s._account_rights()
            if s.state != 'approved':
                raise ValidationError(_('Approve the settlement before accounting.'))
            return method(s, *a, **kw)
    return run


class Config(models.Model):
    _name = CONFIG
    _description = 'Company dairy accounting checklist'
    _inherit = 'gt.dairy.mixin'
    _rec_name = 'company_id'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    milk_account_id = link('account.account')
    bonus_account_id = link('account.account')
    purchase_journal_id = link('account.journal')
    recovery_journal_id = link('account.journal')
    responsible_id = link('res.users')
    approver_id = link('res.users')
    tax_free_confirmed = fields.Boolean(string='Tax-free purchases and no statutory withholding confirmed')
    sequence_id = fields.Many2one('ir.sequence', compute='_checklist')
    ready = fields.Boolean(compute='_checklist')
    checklist = fields.Text(compute='_checklist')
    _one = models.Constraint('UNIQUE(company_id)', 'Only one setup per company.')

    def _problems(self):
        c = self.company_id
        issues = []
        for account in (self.milk_account_id, self.bonus_account_id):
            if not valid_account(account, c, ('expense', 'expense_direct_cost')) or account.tax_ids:
                issues.append(_('Select active company expense accounts without taxes.'))
                break
        for journal, kind in [(self.purchase_journal_id, 'purchase'), (self.recovery_journal_id, 'general')]:
            if (not journal.active or journal.company_id != c or journal.type != kind
                    or journal.currency_id and journal.currency_id != c.currency_id):
                issues.append(_('Select an active company-currency %s journal.', kind))
        for user, role in [(self.responsible_id, 'settlement'), (self.approver_id, 'manager')]:
            if (not user.active or user.share or c not in user.company_ids
                    or user not in self.env.ref(PREFIX + role).sudo().all_user_ids):
                issues.append(_('Assign an active company user with role %s.', role))
        if self.approver_id == self.responsible_id:
            issues.append(_('Assign separate responsible and approval users.'))
        if not self.tax_free_confirmed:
            issues.append(_('Confirm tax-free treatment and absence of withholding before billing.'))
        return issues

    @api.depends('company_id', 'milk_account_id', 'bonus_account_id', 'purchase_journal_id',
                 'recovery_journal_id', 'responsible_id', 'approver_id', 'tax_free_confirmed')
    def _checklist(self):
        for cfg in self:
            issues = cfg.sudo()._problems()
            cfg.ready = not issues
            cfg.checklist = '\n'.join(issues) or _('Ready. The farmer payable and tax policy are checked per bill.')
            cfg.sequence_id = self.env['ir.sequence'].sudo().search([
                ('company_id', '=', cfg.company_id.id), ('code', '=', 'gt.dairy.settlement')], limit=1)

    @api.model_create_multi
    def create(self, vals_list):
        self._require_role('administrator')
        rows = super().create(vals_list)
        for cfg in rows:
            cfg._code_sequence(cfg.company_id, 'settlement')
        return rows

    def write(self, vals):
        self._require_role('administrator')
        if 'company_id' in vals:
            raise AccessError(_('Create a separate configuration per company.'))
        for c in self.company_id.sorted('id'):
            guard(self.env, c)
        return super().write(vals)


class Recovery(models.Model):
    _name = REC
    _description = 'Settlement recovery allocation'
    _inherit = PRIVATE
    name = fields.Char(required=True, index=True)
    settlement_id = link(SET, required=True)
    settlement_adjustment_line_id = link(ITEM, required=True)
    farmer_id = link('gt.dairy.farmer', required=True)
    partner_id = link('res.partner', required=True)
    recovery_source_id = link(SOURCE, required=True)
    advance_id = link(ADV)
    source_move_line_id = link('account.move.line', required=True, groups=ACCOUNTANT)
    committed_amount = money(required=True)
    actual_recovered_amount = money(compute='_evidence', compute_sudo=True)
    recovery_move_id = link('account.move', groups=ACCOUNTANT)
    recovery_move_line_id = link('account.move.line', groups=ACCOUNTANT)
    recovery_payable_id = link('account.move.line', groups=ACCOUNTANT)
    bill_payable_id = link('account.move.line', groups=ACCOUNTANT)
    reconciliation_reference_ids = fields.Many2many('account.partial.reconcile', groups=ACCOUNTANT)
    evidence = fields.Json(groups=ACCOUNTANT)
    state = fields.Selection(LIFE + [('reversed', 'Reversed'), ('exception', 'Exception')],
                             required=True, default='reserved', index=True)
    reserved_at = fields.Datetime(required=True)
    committed_at = fields.Datetime()
    applied_at = fields.Datetime()
    released_at = fields.Datetime()
    reversal_move_id = link('account.move', groups=ACCOUNTANT)
    exception_reason = fields.Text(compute='_evidence', compute_sudo=True)
    _once = models.Constraint('UNIQUE(settlement_adjustment_line_id)', 'Duplicate recovery allocation.')

    @api.depends('state', 'reconciliation_reference_ids.amount', 'reconciliation_reference_ids.debit_move_id',
                 'reconciliation_reference_ids.credit_move_id', 'source_move_line_id.move_id.state',
                 'source_move_line_id.move_id.reversal_move_ids.state', 'recovery_move_id.state',
                 'recovery_move_id.reversal_move_ids.state', 'bill_payable_id.move_id.state',
                 'bill_payable_id.move_id.reversal_move_ids.state', 'recovery_move_line_id.amount_residual',
                 'recovery_payable_id.amount_residual', 'recovery_move_line_id.matched_debit_ids',
                 'recovery_payable_id.matched_credit_ids', 'source_move_line_id.account_id',
                 'source_move_line_id.partner_id', 'source_move_line_id.debit', 'source_move_line_id.currency_id',
                 'source_move_line_id.account_id.active', 'source_move_line_id.account_id.reconcile',
                 'recovery_move_line_id.balance', 'recovery_move_line_id.partner_id', 'recovery_move_line_id.account_id',
                 'bill_payable_id.partner_id', 'recovery_payable_id.partner_id', 'bill_payable_id.balance')
    def _evidence(self):
        for r in self:
            r.actual_recovered_amount = 0
            r.exception_reason = False
            if r.state not in ('applied', 'exception'):
                continue
            bill, entry = r.bill_payable_id.move_id, r.recovery_move_id
            credit, debit, source = r.recovery_move_line_id, r.recovery_payable_id, r.source_move_line_id
            try:
                refs = matching(source, credit, r.committed_amount) | matching(debit, r.bill_payable_id,
                                                                             r.settlement_id.deduction_amount)
                if (r.state == 'exception' or refs != r.reconciliation_reference_ids or sorted(refs.ids) != r.evidence['partials']
                        or not r.recovery_source_id._eligible(source) or credit.account_id != source.account_id
                        or bill.state != 'posted' or entry.state != 'posted' or credit.move_id != entry
                        or debit.account_id != r.bill_payable_id.account_id or debit.balance != r.settlement_id.deduction_amount
                        or r.bill_payable_id.balance != -r.settlement_id.total_earnings or credit.credit != r.committed_amount
                        or any(l.partner_id != r.partner_id or l.currency_id != r.currency_id
                               for l in (credit | debit | r.bill_payable_id))
                        or debit.move_id != entry or debit.amount_residual or credit.amount_residual
                        or (bill | entry).reversal_move_ids.filtered(lambda m: m.state == 'posted')):
                    raise ValidationError(_('Changed accounting evidence.'))
                r.actual_recovered_amount = r.committed_amount
            except ValidationError:
                r.exception_reason = _('Recovery evidence changed. Accountant review required.')


class SettlementAccounting(models.Model):
    _inherit = SET
    vendor_bill_id = link('account.move', groups=ACCOUNTANT)
    document_ids = fields.One2many('account.move', 'dairy_settlement_id', groups=ACCOUNTANT)
    recovery_move_ids = fields.One2many('account.move', 'dairy_settlement_id', groups=ACCOUNTANT,
                                        domain=[('dairy_role', '=', 'offset')])
    reversal_move_id = link('account.move', groups=ACCOUNTANT)
    bill_snapshot = fields.Json(groups=ACCOUNTANT)
    accounting_residual = money(compute='_status', store=True, index=True)
    actual_recovered_amount = money(compute='_status', store=True)
    accounting_status = fields.Selection([('none', 'Not Generated'), ('draft', 'Draft Bill'),
        ('posted', 'Posted Bill'), ('pending', 'Recovery Pending'), ('completed', 'Recovery Completed'),
        ('reversing', 'Reversal Pending'), ('reversed', 'Reversed'), ('exception', 'Accounting Exception')],
        compute='_status', store=True, index=True)
    payment_status = fields.Selection([('none', 'Accounting Not Generated'), ('draft', 'Bill Draft'),
        ('unpaid', 'Unpaid'), ('partial', 'Partially Settled'), ('settled', 'Fully Settled'),
        ('offset', 'Fully Offset'), ('exception', 'Payment or Reconciliation Exception'), ('reversed', 'Reversed')],
        compute='_status', store=True, index=True)
    standard_payment_state = fields.Selection(string="Standard bill payment state", related='vendor_bill_id.payment_state', groups=ACCOUNTANT)
    payment_ids = fields.Many2many(related='vendor_bill_id.reconciled_payment_ids', groups=ACCOUNTANT)
    payable_reconciliation_ids = fields.Many2many('account.partial.reconcile', compute='_payment_links', groups=ACCOUNTANT)
    exception_status = fields.Boolean(compute='_status', store=True, index=True)
    exception_reason = fields.Text(compute='_status', store=True)
    reported_exception = fields.Text()

    @api.depends('vendor_bill_id.line_ids.matched_debit_ids')
    def _payment_links(self):
        for s in self:
            s.payable_reconciliation_ids = pairs(payable(s.vendor_bill_id))

    @api.depends('vendor_bill_id.state', 'vendor_bill_id.amount_residual', 'vendor_bill_id.payment_state',
                 'vendor_bill_id.reversal_move_ids.state', 'vendor_bill_id.amount_total', 'vendor_bill_id.partner_id',
                 'vendor_bill_id.line_ids.amount_residual', 'recovery_ids.actual_recovered_amount',
                 'recovery_ids.recovery_source_id.review_required', 'recovery_ids.state', 'reversal_authorized_by',
                 'reversal_move_id.state', 'recovery_ids.reversal_move_id.state', 'state', 'shortfall', 'deduction_amount',
                 'reversal_move_id.line_ids.amount_residual', 'recovery_ids.reversal_move_id.line_ids.amount_residual',
                 'reversal_move_id.reversal_move_ids.state', 'recovery_ids.reversal_move_id.reversal_move_ids.state')
    def _status(self):
        for s in self:
            bill = s.vendor_bill_id
            residual = bill.amount_residual if bill.state == 'posted' else 0
            recs = s.recovery_ids.filtered(lambda r: r.state != 'released')
            actual = s.currency_id.round(sum(recs.mapped('actual_recovered_amount')))
            acc, payment, problem = 'none', 'none', False
            if s.state == 'reversed':
                acc = payment = 'reversed'
                if (s.reversal_move_id.state != 'posted' or bill.state != 'posted' or residual
                        or (s.reversal_move_id | recs.reversal_move_id).reversal_move_ids.filtered(lambda m: m.state == 'posted')
                        or any(l.amount_residual for l in (s.reversal_move_id | recs.reversal_move_id).line_ids
                               if l.account_id.reconcile)
                        or any(r.recovery_move_id and (r.reversal_move_id.state != 'posted' or r.recovery_move_id.state != 'posted')
                               for r in recs)):
                    problem = _('Reversal evidence changed.')
            elif s.state != 'cancelled':
                if bill:
                    if bill.state == 'draft' and not bill.posted_before:
                        acc = payment = 'draft'
                    elif (bill.state != 'posted' or bill.reversal_move_ids.filtered(lambda m: m.state == 'posted')
                          or bill.amount_total != s.total_earnings or bill.partner_id != s.partner_id):
                        problem = _('Vendor bill changed or reversed externally.')
                    else:
                        acc = 'posted' if not recs else 'completed' if actual == s.deduction_amount else 'pending'
                        if acc == 'pending' and residual < s.deduction_amount:
                            problem = _('Insufficient payable for the full offset.')
                        payment = ('offset' if actual == s.total_earnings and not residual else
                                   'settled' if not residual else 'partial' if residual < s.total_earnings else 'unpaid')
                if s.shortfall:
                    problem = _('Excess deductions. Shortfall %s', s.shortfall)
                elif any(r.exception_reason or r.recovery_source_id.review_required for r in recs):
                    problem = _('Review source residuals and reconciliation evidence.')
                if s.reversal_authorized_by:
                    acc = 'reversing'
            if problem and s.state in ('approved', 'reversed'):
                acc = payment = 'exception'
            s.accounting_status, s.payment_status = acc, payment
            s.actual_recovered_amount, s.accounting_residual = actual, residual
            s.exception_status, s.exception_reason = bool(problem), problem

    def _account_rights(self):
        self._require_role('accountant')
        self.env['account.move'].check_access('create')
        self.env['account.move.line'].check_access('create')

    def _setup(self):
        cfg = self.env[CONFIG].search([('company_id', '=', self.company_id.id)], limit=1)
        if not cfg:
            raise ValidationError(_('Configure dairy accounting for this company first.'))
        issues = cfg._problems()
        if issues:
            raise ValidationError('\n'.join(issues))
        partner = self.partner_id
        account = partner.property_account_payable_id
        if (partner != partner.commercial_partner_id or not partner.active
                or not valid_account(account, self.company_id, ('liability_payable',)) or not account.reconcile):
            raise ValidationError(_('Select an active commercial partner with a reconcilable company payable.'))
        if (self.env['account.fiscal.position']._get_fiscal_position(partner)
                or len(partner.property_supplier_payment_term_id.line_ids) > 1):
            raise ValidationError(_('Fiscal positions and installment terms require manual accounting review.'))
        return cfg

    def _expenses(self, cfg):
        lines = [(self.name + ' Milk', cfg.milk_account_id.id, self.gross_milk_amount)]
        if self.bonus_amount:
            lines.append((self.name + ' Bonus', cfg.bonus_account_id.id, self.bonus_amount))
        return lines

    def _validate_bill(self, bill, cfg=None):
        due = payable(bill)
        snap = self.bill_snapshot
        lines = bill.invoice_line_ids
        if (bill != self.vendor_bill_id or bill.dairy_settlement_id != self or bill.dairy_role != 'bill'
                or bill.move_type != 'in_invoice' or bill.partner_id != self.partner_id or bill.company_id != self.company_id
                or bill.currency_id != self.currency_id or bill.journal_id.id != snap['journal']
                or bill.ref != self.name or bill.invoice_origin != self.name or bill.amount_total != self.total_earnings
                or bill.amount_tax or bill.fiscal_position_id or bill.line_ids.tax_ids or bill.line_ids.tax_line_id
                or len(due) != 1 or due.display_type != 'payment_term' or due.balance != -self.total_earnings
                or due.account_id.id != snap['payable'] or not due.account_id.reconcile or not due.account_id.active
                or due.partner_id != self.partner_id or len(bill.line_ids) != len(lines) + 1
                or any(l.currency_id != self.currency_id or l.company_id != self.company_id for l in bill.line_ids)
                or any(l.product_id or l.quantity != 1 or l.discount or l.price_unit != l.balance
                       or l.display_type != 'product' or l.partner_id != self.partner_id for l in lines)
                or sorted([[l.name, l.account_id.id, l.balance] for l in lines]) != sorted(snap['expenses'])
                or cfg and (cfg.purchase_journal_id != bill.journal_id or self.partner_id.property_account_payable_id != due.account_id
                            or sorted([list(x) for x in self._expenses(cfg)]) != sorted(snap['expenses']))):
            raise ValidationError(_('Bill differs from approved milk, bonus, reference, accounts or single tax-free payable. Correct or discard the draft.'))
        return due

    @accounting
    def action_bill(self, date=None):
        if date is None:
            return dialog('bill', self)
        if self.vendor_bill_id or self.reversal_authorized_by or self.review_snapshot != self._review('committed'):
            raise ValidationError(_('Bill already exists or settlement needs review.'))
        cfg = self._setup()
        date = check_date(self.company_id, date, cfg.purchase_journal_id)
        expenses = self._expenses(cfg)
        bill = self.env['account.move'].with_context(_dairy=_INTERNAL).create(dict(
            move_type='in_invoice', partner_id=self.partner_id.id, journal_id=cfg.purchase_journal_id.id,
            company_id=self.company_id.id, currency_id=self.currency_id.id, date=date, invoice_date=date,
            dairy_settlement_id=self.id, dairy_role='bill', ref=self.name, invoice_origin=self.name,
            invoice_line_ids=[Command.create(dict(name=n, account_id=a, quantity=1, price_unit=v))
                              for n, a, v in expenses])).with_env(self.env)
        if bill.date != date or bill.state != 'draft':
            raise ValidationError(_('The reviewed accounting date must be preserved.'))
        self._change(vendor_bill_id=bill.id, bill_snapshot=dict(journal=bill.journal_id.id,
            payable=self.partner_id.property_account_payable_id.id, expenses=[list(x) for x in expenses]))
        self._validate_bill(bill, cfg)
        self._audit('Vendor bill generated', bill=bill.id, amounts=self.bill_snapshot)
        self._notify_review()
        return dict(type='ir.actions.act_window', res_model='account.move', res_id=bill.id, views=[(False, 'form')])

    @accounting
    def action_discard(self, reason=None):
        if reason is None:
            return dialog('discard', self)
        bill = self.vendor_bill_id
        if (not reason.strip() or bill.state != 'draft' or bill.posted_before or bill.matched_payment_ids
                or pairs(bill.line_ids) or self.recovery_move_ids):
            raise ValidationError(_('Only an untouched, never-posted draft may be discarded with a reason.'))
        bill.with_context(_dairy=_INTERNAL).button_cancel()
        if bill.state != 'cancel':
            raise ValidationError(_('Draft cancellation failed.'))
        self._change(vendor_bill_id=False)
        self._audit('Draft discarded — ' + reason, bill=bill.id)
        self._notify_review()
        return True

    @accounting
    def action_recover(self, date=None):
        if date is None:
            return dialog('recover', self)
        bill = self.vendor_bill_id
        rows = self.recovery_ids.filtered(lambda r: r.state == 'committed')
        if (bill.state != 'posted' or not rows or self.recovery_move_ids or self.reversal_authorized_by
                or bill.reversal_move_ids or self.exception_status):
            raise ValidationError(_('Require a posted, unreversed bill, pending deductions and valid residuals.'))
        cfg = self._setup()
        date = check_date(self.company_id, date, cfg.recovery_journal_id)
        due = self._validate_bill(bill, cfg)
        initial = due.amount_residual
        total = self.deduction_amount
        amount = self.currency_id.round
        if -initial < total or amount(sum(rows.mapped('committed_amount'))) != total:
            raise ValidationError(_('The remaining payable cannot support the full approved offset.'))
        before, required = {}, defaultdict(float)
        for r in rows:
            a, src, line = r.settlement_adjustment_line_id, r.recovery_source_id, r.source_move_line_id
            if (a.state != 'committed' or a.source_snapshot != snapshot(a.adjustment_id)
                    or not a.adjustment_id._settleable(self.center_id, self.date_to)
                    or line != src.source_move_line_id or not src._eligible(line) or line.partner_id != self.partner_id
                    or a.allocated_amount != r.committed_amount or r.recovery_move_id):
                raise ValidationError(_('Verify the committed receivable, account, identity and evidence.'))
            before[line] = line.amount_residual
            required[line] += r.committed_amount
        if any(before[l] < amount(v) for l, v in required.items()):
            raise ValidationError(_('Combined deductions exceed an outstanding receivable.'))
        def entry(name, account, balance):
            return Command.create(dict(name=name, partner_id=self.partner_id.id, account_id=account.id, balance=balance))
        move = self.env['account.move'].with_context(_dairy=_INTERNAL).create(dict(
            company_id=self.company_id.id, journal_id=cfg.recovery_journal_id.id,
            date=date, ref=self.name, dairy_role='offset', dairy_settlement_id=self.id,
            line_ids=[entry(self.name, due.account_id, total)] + [
                entry(r.name, r.source_move_line_id.account_id, -r.committed_amount) for r in rows]))
        move.action_post()
        move = move.with_env(self.env)
        debit = payable(move)
        if (move.state != 'posted' or move.date != date or len(debit) != 1 or debit.balance != total
                or debit.account_id != due.account_id or len(move.line_ids) != 1 + len(rows)
                or move.line_ids.tax_ids or any(l.partner_id != self.partner_id or l.currency_id != self.currency_id
                                               for l in move.line_ids)):
            raise ValidationError(_('Unexpected recovery journal entry.'))
        (debit | due).reconcile()
        pay_ref = matching(debit, due, total)
        evidence = {}
        for r in rows:
            line = r.source_move_line_id
            credit = move.line_ids.filtered(lambda l: l.name == r.name)
            if len(credit) != 1 or credit.account_id != line.account_id or credit.credit != r.committed_amount:
                raise ValidationError(_('Unexpected recovery credit.'))
            (line | credit).reconcile()
            refs = matching(line, credit, r.committed_amount) | pay_ref
            evidence[r.name] = dict(partials=sorted(refs.ids), full=refs.full_reconcile_id.ids,
                source=line.id, credit=credit.id, debit=debit.id, bill=due.id, amount=r.committed_amount)
            r._change(state='applied', recovery_move_id=move.id, recovery_move_line_id=credit.id,
                      recovery_payable_id=debit.id, bill_payable_id=due.id, applied_at=fields.Datetime.now(),
                      reconciliation_reference_ids=[Command.set(refs.ids)], evidence=evidence[r.name])
        rows.settlement_adjustment_line_id._change(state='applied')
        self.env.flush_all()
        (due | debit | move.line_ids | rows.source_move_line_id).invalidate_recordset()
        if (due.amount_residual != amount(initial + total) or bill.amount_residual != -due.amount_residual
                or any(l.amount_residual != amount(before[l] - v) for l, v in required.items())
                or any(l.amount_residual for l in move.line_ids) or self.actual_recovered_amount != total):
            raise ValidationError(_('Recovery reconciliation failed verification. The offset was rolled back.'))
        self._audit('Recovery posted and reconciled', bill=bill.id, move=move.id, reconciliations=evidence,
                    remaining=bill.amount_residual)
        self._notify_review()
        return True

    def action_authorize(self, reason=None):
        self.ensure_one()
        s = self._locked('manager')
        if reason is None:
            return dialog('authorize', s)
        if (s.state != 'approved' or s.sudo().vendor_bill_id.state != 'posted'
                or s.reversal_authorized_by or not reason.strip()):
            raise ValidationError(_('Authorize a posted settlement once, with a reason.'))
        s._change(reversal_authorized_by=self.env.uid, reversal_authorized_at=fields.Datetime.now(),
                  reversal_reason=reason)
        s._audit('Reversal authorized — ' + reason)
        s._notify_review()
        return True

    def _reverse_document(self, original, date, role):
        reverse = original.with_context(_dairy=_INTERNAL)._reverse_moves([dict(
            date=date, invoice_date=date if role == 'refund' else False, ref=self.name + ' reversal',
            dairy_settlement_id=self.id, dairy_role=role)], cancel=True).with_env(self.env)
        if (reverse.state != 'posted' or reverse.date != date or reverse.reversed_entry_id != original
                or reverse.company_id != self.company_id or reverse.currency_id != self.currency_id
                or sorted((l.account_id.id, l.partner_id.id, l.balance) for l in original.line_ids)
                != sorted((l.account_id.id, l.partner_id.id, -l.balance) for l in reverse.line_ids)):
            raise ValidationError(_('The posted reversal does not neutralize the original entry.'))
        combined = original.line_ids | reverse.line_ids
        for line in combined.filtered(lambda l: l.account_id.reconcile):
            links = pairs(line)
            if (line.amount_residual or not links or not line.full_reconcile_id
                    or (links.debit_move_id | links.credit_move_id) - combined):
                raise ValidationError(_('Reversal reconciliation could not be verified.'))
        return reverse

    @accounting
    def action_reverse(self, date=None, reviewed=False):
        if date is None:
            return dialog('reverse', self)
        bill, offset = self.vendor_bill_id, self.recovery_move_ids
        if (reviewed is not True or not self.reversal_authorized_by or self.reversal_authorized_by == self.env.user
                or bill.state != 'posted' or (bill | offset).reversal_move_ids or self.exception_status
                or bill.matched_payment_ids or bill.reconciled_payment_ids or (offset and offset.state != 'posted')):
            raise ValidationError(_('Require independent manager authorization, accountant review and no external payment or reversal.'))
        self._validate_bill(bill)
        for doc in bill | offset:
            date = check_date(self.company_id, date, doc.journal_id)
            check_date(self.company_id, doc.date, doc.journal_id)
        rows = self.recovery_ids.filtered(lambda r: r.state != 'released')
        applied = rows.filtered(lambda r: r.state == 'applied')
        refs = applied.reconciliation_reference_ids
        if (pairs((bill | offset).line_ids) != refs or refs.exchange_move_id
                or any(not r.actual_recovered_amount for r in applied) or bool(offset) != bool(applied)
                or any(r.recovery_source_id.state != 'verified' or r.advance_id and r.advance_id.state != 'approved'
                       for r in rows)):
            raise ValidationError(_('Resolve external reconciliations or closed obligations in Accounting first.'))
        restored = {}
        for line, group in applied.grouped('source_move_line_id').items():
            check_date(self.company_id, line.date, line.move_id.journal_id)
            restored[line] = self.currency_id.round(line.amount_residual + sum(group.mapped('committed_amount')))
        if refs:
            refs.unlink()
        if offset:
            reversal = self._reverse_document(offset, date, 'undo')
            applied._change(reversal_move_id=reversal.id)
        refund = self._reverse_document(bill, date, 'refund')
        if (refund.move_type != 'in_refund' or bill.amount_residual or refund.amount_residual
                or any(l.amount_residual != v for l, v in restored.items())):
            raise ValidationError(_('Reversal failed to restore the receivable or clear the obligation.'))
        self._release(self.reversal_reason, reverse=True)
        if any(src.review_required for src in rows.recovery_source_id):
            raise ValidationError(_('The restored commitments exceed capacity.'))
        self._transition('reversed', 'Reversal verified and sources released — ' + self.reversal_reason,
                         reversal_move_id=refund.id, reversed_by=self.env.uid, reversed_at=fields.Datetime.now())
        self._audit('Reversal documents', moves=self.document_ids.ids, restored={str(l.id): v for l, v in restored.items()})
        return True

    def _notify_review(self):
        safe = clean(self.sudo())
        cfg = safe.env[CONFIG].search([('company_id', '=', self.company_id.id)], limit=1)
        role, title = 'accountant', False
        if safe.exception_status:
            title = safe.exception_reason
            if self.state == 'draft':
                role = 'settlement'
        elif self.state == 'submitted':
            role, title = 'manager', 'Review settlement and deferrals'
        elif self.state == 'approved':
            if self.reversal_authorized_by:
                title = 'Review authorized reversal'
            elif not cfg or cfg._problems():
                role, title = 'administrator', 'Complete dairy accounting configuration'
            elif not safe.vendor_bill_id:
                title = 'Create approved settlement bill'
            elif safe.accounting_status == 'pending':
                title = 'Reconcile farmer deductions'
        tasks = safe.activity_ids.filtered(lambda t: t.automated and (t.summary or '').startswith('Dairy · '))
        if title:
            preferred = cfg.approver_id if role == 'manager' else cfg.responsible_id
            users = self.env.ref(PREFIX + role).sudo().all_user_ids
            for user in users.sorted(lambda u: (u != preferred, u.id)):
                if not user.active or user.share or self.company_id not in user.company_ids:
                    continue
                if role == 'manager' and user in (self.submitted_by | self.batch_id.generated_by | self.deferred_ids.released_by):
                    continue
                if role == 'accountant' and (user == self.reversal_authorized_by or
                        not self.env['account.move'].with_user(user).with_context(
                            allowed_company_ids=self.company_id.ids).has_access('create')):
                    continue
                summary = 'Dairy · ' + title
                if len(tasks) == 1 and tasks.user_id == user and tasks.summary == summary:
                    return
                tasks.unlink()
                safe.activity_schedule('mail.mail_activity_data_todo', user_id=user.id, summary=summary)
                return
        tasks.unlink()

    @api.model
    def _cron_settlement_review(self):
        last = 0
        while rows := self.search([('id', '>', last), ('state', '!=', 'cancelled')], order='id', limit=200):
            for s in rows:
                for r in s.recovery_ids.filtered(lambda r: r.state == 'applied' and r.exception_reason):
                    r._change(state='exception')
                if s.exception_reason != s.reported_exception:
                    s._audit(s.exception_reason or 'Accounting exception cleared', documents=s.document_ids.ids)
                    s._change(reported_exception=s.exception_reason)
                s._notify_review()
            last = rows[-1].id


class AccountMove(models.Model):
    _inherit = 'account.move'
    dairy_settlement_id = link(SET, copy=False, readonly=True, groups=ACCESS)
    dairy_role = fields.Selection([('bill', 'Bill'), ('offset', 'Offset'), ('refund', 'Credit Note'),
                                   ('undo', 'Recovery Reversal')], readonly=True, copy=False, groups=ACCESS)
    _dairy_once = models.UniqueIndex("(dairy_settlement_id, dairy_role) WHERE state != 'cancel'")

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get('_dairy') is not _INTERNAL and (
                any(DOC.intersection(vals) for vals in vals_list)
                or any(self.env.context.get('default_' + k) for k in DOC)):
            raise AccessError(_('Use an authorized settlement to link accounting documents.'))
        return super().create(vals_list)

    def write(self, vals):
        if self.env.context.get('_dairy') is not _INTERNAL:
            if DOC.intersection(vals) or (('state' in vals or 'posted_before' in vals) and self.sudo().dairy_settlement_id):
                raise AccessError(_('Use controlled settlement posting, discard or reversal.'))
        return super().write(vals)

    def unlink(self):
        if self.sudo().dairy_settlement_id:
            raise AccessError(_('Preserve settlement accounting history.'))
        return super().unlink()

    def copy(self, default=None):
        if self.sudo().dairy_settlement_id and self.env.context.get('_dairy') is not _INTERNAL:
            if len(self) != 1 or (default or {}).get('reversed_entry_id') != self.id or self.state != 'posted' or (
                    self.move_type == 'in_invoice' and default.get('move_type') != 'in_refund'):
                raise AccessError(_('Do not duplicate a settlement obligation.'))
        return super().copy(default)

    def _post(self, soft=True):
        linked = self.filtered(lambda m: m.sudo().dairy_settlement_id)
        if not linked or self.env.context.get('_dairy') is _INTERNAL:
            return super()._post(soft=soft)
        with self.env.cr.savepoint():
            dates = {}
            for bill in linked.sorted(lambda m: (m.company_id.id, m.id)):
                s = bill.dairy_settlement_id._locked('accountant')
                s._account_rights()
                if (s.state != 'approved' or s.reversal_authorized_by or bill.state != 'draft'
                        or bill.posted_before or s._review('committed') != s.approval_snapshot):
                    raise ValidationError(_('The approved settlement is no longer eligible.'))
                s._validate_bill(bill, s._setup())
                dates[bill.id] = check_date(s.company_id, bill.date, bill.journal_id)
            posted = super(AccountMove, self.with_context(_dairy=_INTERNAL))._post(soft=soft).with_env(self.env)
            for bill in linked:
                s = bill.dairy_settlement_id.with_company(bill.company_id)
                if bill.state != 'posted' or bill.date != dates[bill.id]:
                    raise ValidationError(_('Review the actual accounting date and post explicitly.'))
                s._validate_bill(bill, s._setup())
                s.collection_line_ids._change(state='applied')
                s.bonus_ids._change(state='applied')
                s._audit('Vendor bill posting validated', bill=bill.id, number=bill.name)
                s._notify_review()
            return posted


class Farmer(models.Model):
    _inherit = 'gt.dairy.farmer'

    def action_settlements(self, scope='all'):
        self.ensure_one()
        self.check_access('read')
        self._require_role('manager', 'settlement', 'accountant')
        domain = [('farmer_id', '=', self.id), ('company_id', '=', self.company_id.id)]
        model = SET
        if scope == 'approved':
            domain.append(('state', '=', 'approved'))
        if scope == 'recoveries':
            model = REC
        if scope in ('bills', 'outstanding'):
            self._require_role('accountant')
            model = 'account.move'
            self.env[model].check_access('read')
            domain = [('company_id', '=', self.company_id.id), ('dairy_settlement_id.farmer_id', '=', self.id),
                      ('dairy_role', '=', 'bill')]
            if scope == 'outstanding':
                domain += [('state', '=', 'posted'), ('amount_residual', '>', 0)]
        return dict(type='ir.actions.act_window', name=scope.title(), res_model=model, domain=domain,
                    views=[(False, 'list'), (False, 'form')])
