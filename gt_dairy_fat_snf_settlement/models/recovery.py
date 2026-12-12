# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from .finance import SOURCE, ADJ, ADV, DOC, KINDS, PREFIX


class Source(models.Model):
    _name = SOURCE
    _inherit = 'gt.dairy.finance'
    _description = 'Farmer receivable verification'
    _documents = 'evidence_attachment_ids'
    _inputs = {'source_type', 'source_move_line_id', 'source_reference', 'notes', _documents}
    source_type = fields.Selection(KINDS, required=True, index=True)
    source_move_line_id = fields.Many2one('account.move.line', required=True, ondelete='restrict',
                                         groups=PREFIX+'accountant', index=True)
    source_move_id = fields.Many2one('account.move', related='source_move_line_id.move_id',
                                    groups=PREFIX+'accountant')
    source_reference = fields.Char(required=True)
    source_date = fields.Date(readonly=True)
    original_receivable_amount = fields.Monetary(readonly=True, aggregator=False)
    verified_residual_amount = fields.Monetary(readonly=True, aggregator=False)
    verified_by = fields.Many2one('res.users', readonly=True)
    verified_at = fields.Datetime(readonly=True)
    state = fields.Selection([('draft', 'Draft'), ('verified', 'Verified'), ('closed', 'Closed'),
                              ('cancelled', 'Cancelled')], required=True, default='draft', readonly=True, index=True)
    evidence_attachment_ids = fields.One2many(DOC, 'source_id')
    commitment_ids = fields.One2many(ADJ, 'recovery_source_id')
    advance_ids = fields.One2many(ADV, 'recovery_source_id')
    outstanding_receivable_amount = fields.Monetary(compute='_balances', aggregator=False, search='_search_outstanding')
    eligible_residual = fields.Monetary(compute='_balances', aggregator=False)
    approved_recovery_amount = fields.Monetary(compute='_balances', aggregator=False)
    available_for_new_recovery = fields.Monetary(compute='_balances', aggregator=False, search='_search_available')
    review_required = fields.Boolean(compute='_balances', search='_search_review')
    recovery_ids = fields.One2many('gt.dairy.recovery', 'recovery_source_id')
    reserved_amount = fields.Monetary(compute='_balances', aggregator=False)
    committed_amount = fields.Monetary(compute='_balances', aggregator=False)
    applied_amount = fields.Monetary(compute='_balances', aggregator=False)
    exception_open = fields.Boolean(readonly=True)
    audit_ids = fields.One2many('gt.dairy.audit', 'source_id')
    _line_unique = models.Constraint('UNIQUE(source_move_line_id)', 'This journal item is already registered.')

    def _prepare(self, vals, company):
        vals = super()._prepare(vals, company)
        if 'source_move_line_id' in vals:
            line = self.env['account.move.line'].browse(vals['source_move_line_id'])
            line.check_access('read')
            if line.company_id != company:
                raise ValidationError(_('Select a journal item from the same company.'))
        return vals

    def _eligible(self, line):
        return (line.move_id.state == 'posted' and line.company_id == self.company_id
                and line.partner_id == self.partner_id and line.currency_id == self.currency_id
                and line.move_id.currency_id == self.currency_id
                and self.company_id.currency_id == self.currency_id and line.account_id.reconcile
                and line.account_id.active and self.company_id in line.account_id.company_ids
                and (not line.account_id.currency_id or line.account_id.currency_id == self.currency_id)
                and line.account_id.account_type == 'asset_receivable' and line.debit > 0
                and not line.move_id.reversal_move_ids.filtered(lambda m: m.state == 'posted')
                and not line.move_id.reversed_entry_id
                and (not self.verified_at or (line.debit == self.original_receivable_amount
                     and line.date == self.source_date)))

    def action_verify(self):
        self._require_role('accountant')
        self._draft()
        self._validate(True)
        line = self.source_move_line_id
        line.check_access('read')
        if not self._eligible(line) or line.amount_residual <= 0 or line.amount_residual > line.debit:
            raise ValidationError(_('Verify a posted, unreversed, matching company-currency receivable debit with positive residual.'))
        return self._transition('verified', 'Accountant verified obligation and supporting evidence',
            verified_by=self.env.uid, verified_at=fields.Datetime.now(), source_date=line.date,
            original_receivable_amount=line.debit, verified_residual_amount=line.amount_residual)

    @api.depends('state', 'source_move_line_id.amount_residual', 'source_move_line_id.move_id.state',
                 'source_move_line_id.move_id.reversal_move_ids.state', 'source_move_line_id.partner_id',
                 'source_move_line_id.account_id.reconcile', 'source_move_line_id.account_id.account_type',
                 'source_move_line_id.debit', 'source_move_line_id.currency_id', 'source_move_line_id.date',
                 'source_move_line_id.move_id.currency_id', 'source_move_line_id.move_id.reversed_entry_id',
                 'commitment_ids.state', 'commitment_ids.amount', 'recovery_ids.state',
                 'recovery_ids.actual_recovered_amount', 'source_move_line_id.account_id.active')
    def _balances(self):
        self.check_access('read')
        totals = {s.id: total for s, total in self.env[ADJ]._read_group(
            [('recovery_source_id', 'in', self.ids), ('state', '=', 'approved')],
            ['recovery_source_id'], ['amount:sum'])}
        # Only verified, company-rule checked sources expose scalar balances.
        line_ids = self.filtered('verified_at').sudo().mapped('source_move_line_id').ids
        for r in self:
            recs = r.recovery_ids
            r.reserved_amount = sum(x.committed_amount for x in recs if x.state == 'reserved')
            r.committed_amount = sum(x.committed_amount for x in recs if x.state == 'committed')
            r.applied_amount = r.currency_id.round(sum(recs.mapped('actual_recovered_amount')))
            broken = any(x.state in ('applied', 'exception') and not x.actual_recovered_amount for x in recs)
            committed = r.currency_id.round(totals.get(r.id, 0) - r.applied_amount)
            line = r.sudo().source_move_line_id.with_prefetch(line_ids) if r.verified_at else False
            valid = bool(line and r._eligible(line))
            current = line.amount_residual if line and line.company_id == r.company_id and line.partner_id == r.partner_id and line.currency_id == r.currency_id else 0
            eligible = current if valid and r.state == 'verified' and 0 <= current <= r.original_receivable_amount else 0
            r.outstanding_receivable_amount = current
            r.eligible_residual = eligible
            r.approved_recovery_amount = committed
            r.available_for_new_recovery = max(0, r.currency_id.round(eligible - committed))
            r.review_required = bool(r.verified_at and (broken or not valid or committed > eligible or current < 0
                                     or current > r.original_receivable_amount or (r.state == 'closed' and current)))

    def _scan(self, field, operator, value):
        ids, last = [], 0
        while batch := self.search([('id', '>', last), ('verified_at', '!=', False)], order='id', limit=500):
            ids.extend(batch.filtered_domain([(field, operator, value)]).ids)
            last = batch[-1].id
        return [('id', 'in', ids)]

    def _search_review(self, operator, value):
        return self._scan('review_required', operator, value)

    def _search_outstanding(self, operator, value):
        return self._scan('outstanding_receivable_amount', operator, value)

    def _search_available(self, operator, value):
        return self._scan('available_for_new_recovery', operator, value)

    def _check_capacity(self, amount):
        if self.review_required or amount > self.available_for_new_recovery:
            raise ValidationError(_('Requested %s. Eligible residual %s. Approved commitments %s. Available %s. Review required.',
                amount, self.eligible_residual, self.approved_recovery_amount, self.available_for_new_recovery))

    def _monitor(self):
        from .finance import Finance
        for r in self:
            if r.exception_open != r.review_required:
                super(Finance, r.sudo()).write({'exception_open': r.review_required})
                r.env['gt.dairy.audit']._financial(r, r.state, 'Review required' if r.review_required else 'Review cleared')
                r._todo('Review financial exception' if r.review_required else False)

    @api.model
    def _cron_review(self):
        last = 0
        while batch := self.search([('verified_at', '!=', False), ('id', '>', last)], order='id', limit=500):
            batch._monitor()
            last = batch[-1].id

    def action_close(self):
        self._require_role('accountant')
        self._lock()
        if (self.state != 'verified' or self.review_required or self.outstanding_receivable_amount
                or self.approved_recovery_amount or self.advance_ids.filtered(lambda a: a.state in ('approved','submitted'))):
            raise ValidationError(_('Resolve the receivable, commitments and advance first.'))
        return self._transition('closed', 'Receivable resolved')

