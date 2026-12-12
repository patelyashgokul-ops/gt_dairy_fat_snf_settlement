# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .finance import SOURCE, ADV, ADJ, CAT, DOC, STATES, TYPES


class Request(models.AbstractModel):
    _name = 'gt.dairy.finance.request'
    _inherit = 'gt.dairy.finance'
    _description = 'Independent financial approval'
    recovery_source_id = fields.Many2one(SOURCE, check_company=True, ondelete='restrict', index=True)
    requested_by = fields.Many2one('res.users', default=lambda s: s.env.uid, readonly=True, required=True)
    submitted_by = fields.Many2one('res.users', readonly=True)
    submitted_at = fields.Datetime(readonly=True)
    approved_by = fields.Many2one('res.users', readonly=True)
    approved_at = fields.Datetime(readonly=True)
    rejected_by = fields.Many2one('res.users', readonly=True)
    rejected_at = fields.Datetime(readonly=True)
    rejection_reason = fields.Text(readonly=True)
    eligible_residual = fields.Monetary(related='recovery_source_id.eligible_residual', aggregator=False)
    outstanding_receivable_amount = fields.Monetary(related='recovery_source_id.outstanding_receivable_amount', aggregator=False)
    approved_recovery_amount = fields.Monetary(related='recovery_source_id.approved_recovery_amount', aggregator=False)
    available_for_new_recovery = fields.Monetary(related='recovery_source_id.available_for_new_recovery', aggregator=False)
    review_required = fields.Boolean(related='recovery_source_id.review_required')

    def _validate(self, final=False):
        super()._validate(final)
        amount = self.amount if self._name == ADJ else self.advance_amount
        if amount <= 0 or self.currency_id.round(amount) != amount:
            raise ValidationError(_('A positive amount in company currency is required.'))
        source = self.recovery_source_id
        if source:
            source.check_access('read')
            if (source.farmer_id != self.farmer_id or source.company_id != self.company_id
                    or source.center_id != self.center_id or source.partner_id != self.partner_id
                    or source.state != 'verified'):
                raise ValidationError(_('Choose this farmer’s verified receivable.'))

    def action_submit(self):
        self._draft()
        self._validate(True)
        self._transition('submitted', 'Submitted for independent approval',
                         submitted_by=self.env.uid, submitted_at=fields.Datetime.now())
        self._todo('Review advance' if self._name == ADV else 'Review ' + self.adjustment_type)
        return True

    def _submitted(self):
        self._require_role('manager')
        self._lock()
        if self.state != 'submitted':
            raise ValidationError(_('Expected a submitted request.'))

    def action_approve(self):
        self._submitted()
        if self.env.uid in (self.create_uid.id, self.requested_by.id, self.submitted_by.id):
            raise AccessError(_('An independent manager must approve.'))
        self._validate(True)
        return self._transition('approved', 'Approved', approved_by=self.env.uid, approved_at=fields.Datetime.now())

    def action_reject(self, reason=None):
        self._submitted()
        if reason is None:
            return self._dialog('reject')
        if not reason.strip():
            raise ValidationError(_('Enter a rejection reason.'))
        return self._transition('rejected', reason, rejected_by=self.env.uid, rejected_at=fields.Datetime.now(),
                                rejection_reason=reason)

    def action_return(self, reason=None):
        self._submitted()
        if reason is None:
            return self._dialog('return')
        if not reason.strip():
            raise ValidationError(_('Enter a review reason.'))
        return self._transition('draft', reason)


class Advance(models.Model):
    _name = ADV
    _description = 'Farmer advance'
    _inherit = 'gt.dairy.finance.request'
    _documents = 'disbursement_evidence_ids'
    _inputs = {'advance_date', 'advance_amount', 'recovery_source_id', 'purpose', 'notes',
               'disbursement_reference', 'disbursement_date', _documents}
    state = fields.Selection(STATES + [('closed', 'Closed')], default='draft', readonly=True, required=True, index=True)
    advance_date = fields.Date(default=fields.Date.context_today, required=True, index=True)
    advance_amount = fields.Monetary(required=True, aggregator=False)
    disbursement_reference = fields.Char(required=True, index=True)
    disbursement_date = fields.Date(required=True)
    disbursement_evidence_ids = fields.One2many(DOC, 'advance_id')
    purpose = fields.Text(required=True)
    commitment_ids = fields.One2many(ADJ, 'advance_id')
    audit_ids = fields.One2many('gt.dairy.audit', 'advance_id')
    recovered_through_settlement_amount = fields.Monetary(compute='_reductions', aggregator=False)
    other_reductions = fields.Monetary(compute='_reductions', aggregator=False)
    _source_unique = models.UniqueIndex("(recovery_source_id) WHERE state IN ('approved','closed')")
    _reference_unique = models.UniqueIndex(
        "(company_id, disbursement_reference) WHERE state NOT IN ('rejected','cancelled')")

    @api.depends('state', 'outstanding_receivable_amount', 'advance_amount', 'review_required', 'recovery_source_id.applied_amount')
    def _reductions(self):
        for r in self:
            r.recovered_through_settlement_amount = r.recovery_source_id.applied_amount
            r.other_reductions = (r.advance_amount - r.outstanding_receivable_amount - r.recovered_through_settlement_amount
                                  if r.approved_at and not r.review_required else 0)

    def _validate(self, final=False):
        super()._validate(final)
        source = self.recovery_source_id
        if (not self.purpose.strip() or max(self.advance_date, self.disbursement_date) > self.center_id._business_today()
                or (final and not source)):
            raise ValidationError(_('Enter purpose, valid dates and a verified source before submitting.'))
        if source and (source.source_type != 'advance' or self.advance_amount != source.original_receivable_amount
                       or source.source_reference != self.disbursement_reference
                       or self.disbursement_date != source.source_date or not source.eligible_residual
                       or source.review_required or self.search_count([('recovery_source_id', '=', source.id),
                           ('id', '!=', self.id), ('state', 'in', ['approved', 'closed'])])):
            raise ValidationError(_('Match the verified, outstanding, unused advance principal, disbursement date and reference.'))

    def _has_active_recovery(self):
        return bool(self.approved_recovery_amount or self.review_required)

    def action_close(self):
        self._require_role('manager')
        self._lock()
        if self.state != 'approved' or self.review_required or self.outstanding_receivable_amount or self._has_active_recovery():
            raise ValidationError(_('Clear the obligation and commitments before closing.'))
        return self._transition('closed', 'Obligation resolved')


class Adjustment(models.Model):
    _name = ADJ
    _description = 'Farmer financial adjustment'
    _inherit = 'gt.dairy.finance.request'
    _documents = 'evidence_attachment_ids'
    _inputs = {'category_id', 'adjustment_date', 'eligible_from_date', 'amount', 'external_reference',
               'recovery_source_id', 'advance_id', 'description', 'notes', _documents}
    state = fields.Selection(STATES, default='draft', readonly=True, required=True, index=True)
    category_id = fields.Many2one(CAT, required=True, ondelete='restrict', check_company=True, index=True)
    adjustment_type = fields.Selection(related='category_id.adjustment_type', store=True, index=True)
    recovery_type = fields.Selection(related='category_id.recovery_type')
    adjustment_date = fields.Date(required=True, default=fields.Date.context_today, index=True)
    eligible_from_date = fields.Date(required=True, default=fields.Date.context_today, index=True)
    amount = fields.Monetary(required=True, aggregator=False)
    advance_id = fields.Many2one(ADV, check_company=True, ondelete='restrict', index=True)
    external_reference = fields.Char(required=True, index=True)
    description = fields.Text(required=True)
    evidence_attachment_ids = fields.One2many(DOC, 'adjustment_id')
    correction_of_id = fields.Many2one(ADJ, readonly=True, ondelete='restrict', check_company=True)
    replacement_ids = fields.One2many(ADJ, 'correction_of_id')
    audit_ids = fields.One2many('gt.dairy.audit', 'adjustment_id')
    _reference_unique = models.Constraint('UNIQUE(company_id,external_reference)', 'Duplicate adjustment reference.')
    _original_unique = models.Constraint('UNIQUE(correction_of_id)', 'A replacement already exists.')

    @api.onchange('category_id', 'farmer_id')
    def _reset_links(self):
        self.advance_id = self.recovery_source_id = False

    @api.onchange('advance_id')
    def _select_source(self):
        if self.advance_id:
            self.recovery_source_id = self.advance_id.recovery_source_id

    def _validate(self, final=False):
        super()._validate(final)
        self.category_id.check_access('read')
        if (not self.category_id.active or self.category_id.company_id != self.company_id
                or not self.description.strip() or self.adjustment_date > self.center_id._business_today()
                or self.eligible_from_date < self.adjustment_date):
            raise ValidationError(_('Check category, justification, adjustment and eligibility dates.'))
        source, advance = self.recovery_source_id, self.advance_id
        if self.adjustment_type == 'bonus':
            if source or advance:
                raise ValidationError(_('Bonuses cannot reference receivables.'))
            return
        if not source or source.source_type != self.recovery_type:
            raise ValidationError(_('Select the verified receivable matching this deduction.'))
        if self.recovery_type == 'advance':
            if not advance or advance.state != 'approved' or advance.farmer_id != self.farmer_id or advance.recovery_source_id != source:
                raise ValidationError(_('Select the matching approved advance.'))
        elif advance:
            raise ValidationError(_('Only advance recoveries may reference advances.'))
        source._check_capacity(self.amount)

    def _allocated(self):
        self.ensure_one()
        return bool(self.settlement_line_ids.filtered(lambda a: a.state != 'released'))

    settlement_line_ids = fields.One2many('gt.dairy.settlement.adjustment.line', 'adjustment_id')

    def _settleable(self, center, end):
        source = self.recovery_source_id
        return (self.state == 'approved' and self.approved_by and self.center_id == center
                and self.company_id == center.company_id and self.currency_id == self.company_id.currency_id
                and self.partner_id == self.farmer_id.partner_id and self.evidence_attachment_ids
                and self.eligible_from_date <= end and self.amount > 0
                and (self.adjustment_type == 'bonus' or (
                    source.state == 'verified' and not source.review_required and source.evidence_attachment_ids
                    and source.farmer_id == self.farmer_id and source.partner_id == self.partner_id
                    and source.company_id == self.company_id and source.center_id == center
                    and source.source_type == self.recovery_type
                    and (source.source_type != 'advance' or self.advance_id.state == 'approved'
                         and self.advance_id.recovery_source_id == source and self.advance_id.disbursement_evidence_ids))))

    def action_replace(self):
        return self._replace()

    def _replace(self, amount=None, reason=None):
        self._require_role('manager')
        self._lock()
        if self.state != 'cancelled' or not self.approved_at or self.replacement_ids or self._allocated():
            raise ValidationError(_('Replace only a cancelled, previously approved, unused adjustment once.'))
        if amount is None and self.recovery_source_id and self.amount > self.available_for_new_recovery:
            if not self.available_for_new_recovery:
                raise ValidationError(_('No recovery capacity remains. Review the source before replacing this deduction.'))
            dialog = self._dialog('replace')
            dialog['context']['default_original_id'] = self.id
            return dialog
        vals = {k: self[k].id if self._fields[k].type == 'many2one' else self[k]
                for k in self._inputs - {self._documents}}
        today = self.center_id._business_today()
        vals.update(amount=self.amount if amount is None else amount,
                    farmer_id=self.farmer_id.id, company_id=self.company_id.id,
                    adjustment_date=today, eligible_from_date=max(today, self.eligible_from_date),
                    external_reference='REPLACEMENT/' + self.name)
        draft = self._create_records([vals], original=self)
        self.env['gt.dairy.audit']._financial(draft, 'new', 'Replacement for ' + self.name + (' — ' + reason if reason else ''))
        self.env['gt.dairy.audit']._financial(self, self.state, 'Replacement ' + draft.name)
        return dict(type='ir.actions.act_window', res_model=ADJ, res_id=draft.id, views=[(False, 'form')])

    @api.model
    def _eligible_adjustments(self, farmer, center, end, kind=None):
        farmer.check_access('read')
        if farmer.center_id != center or farmer.company_id not in self.env.companies:
            raise AccessError(_('Invalid farmer or centre.'))
        domain = [('company_id', '=', farmer.company_id.id), ('farmer_id', '=', farmer.id),
                  ('center_id', '=', center.id), ('state', '=', 'approved'), ('eligible_from_date', '<=', end)]
        if kind:
            domain.append(('adjustment_type', '=', kind))
        rows = self.search(domain).filtered(lambda a: not a._allocated())
        if rows.filtered('review_required'):
            raise ValidationError(_('Review the affected recovery sources before settlement.'))
        return rows

