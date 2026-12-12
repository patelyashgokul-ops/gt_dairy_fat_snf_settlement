# Copyright 2026 Golok Technology. License OPL-1.
from math import fsum

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import SQL

from .common import Audit
from .finance import ADJ, ADV, SOURCE, TYPES, PREFIX, clean, guard

SET = 'gt.dairy.settlement'
BATCH = SET + '.batch'
LINE = SET + '.line'
ITEM = SET + '.adjustment.line'
REC = 'gt.dairy.recovery'
MILK = 'gt.dairy.collection'
GEN = SET + '.generate'
DECISION = SET + '.decision'
CONFIG = SET + '.config'
PRIVATE = SET + '.protected'
ACCOUNTANT = PREFIX + 'accountant'
PERIODS = [('daily', 'Daily'), ('weekly', 'Weekly'), ('fortnightly', 'Fortnightly'),
           ('monthly', 'Monthly'), ('custom', 'Custom')]
MODES = [('regular', 'Regular'), ('supplemental', 'Supplemental')]
LIFE = [('reserved', 'Reserved'), ('committed', 'Committed'), ('applied', 'Applied'), ('released', 'Released')]
STATES = [('draft', 'Draft'), ('submitted', 'Submitted'), ('approved', 'Approved'),
          ('cancelled', 'Cancelled'), ('reversed', 'Reversed')]


def link(model, **kw):
    return fields.Many2one(model, ondelete='restrict', index=True, check_company=True, **kw)


def money(**kw):
    return fields.Monetary(aggregator=False, **kw)


def lock(*sets):
    for records in sets:
        if records:
            records.flush_recordset()
            records.env.cr.execute(SQL('SELECT id FROM %s WHERE id IN %s ORDER BY id FOR UPDATE',
                                       SQL.identifier(records._table), tuple(records.ids)))
            records.invalidate_recordset()


def calculate(currency, milk, adjustments):
    total = currency.round
    gross = total(fsum(milk.mapped('gross_amount')))
    bonus, deductions = [total(fsum(a.amount for a in adjustments if a.adjustment_type == kind))
                         for kind in ('bonus', 'deduction')]
    earnings = total(gross + bonus)
    net = total(earnings - deductions)
    values = dict(collection_count=len(milk), gross_milk_amount=gross, bonus_amount=bonus,
                  total_earnings=earnings, deduction_amount=deductions, net_payable=net, shortfall=max(0, -net))
    for unit in ('kg', 'litre'):
        rows = milk.filtered(lambda m: m.quantity_basis == unit)
        values['quantity_' + unit] = fsum(rows.mapped('quantity'))
        for key in ('fat', 'snf'):
            measured = rows.filtered(key + '_provided')
            qty = fsum(measured.mapped('quantity'))
            values['weighted_average_' + key + '_' + unit] = (
                fsum(m.quantity * m[key + '_percentage'] for m in measured) / qty if qty else 0)
    return values


def eligible_milk(m):
    try:
        m._validate_snapshot(m.pricing_snapshot)
        return (m.state == 'approved' and not m.replacement_collection_id and m.fat_provided
                and m.pricing_snapshot['currency_id'] == m.currency_id.id
                and m.pricing_snapshot['chart_id'] == m.rate_chart_id.id
                and m.pricing_snapshot['business_date'] == str(m.collection_date)
                and m.pricing_snapshot['farmer_identity'] == m.farmer_identity
                and m.pricing_snapshot['center_identity'] == m.center_identity
                and m.pricing_snapshot['quantity_basis'] == m.quantity_basis
                and float(m.pricing_snapshot['quantity']) == m.quantity
                and m.pricing_snapshot['approved_by'] == m.approved_by.id
                and m.pricing_snapshot['collection_reference'] == m.name
                and float(m.pricing_snapshot['gross_amount']) == m.gross_amount)
    except (ValidationError, ValueError, TypeError):
        return False


def snapshot(a):
    return dict(reference=a.name, external=a.external_reference, amount=a.amount, category=a.category_id.id,
                direction=a.adjustment_type, eligible=str(a.eligible_from_date), source=a.recovery_source_id.id,
                advance=a.advance_id.id, evidence=a.evidence_attachment_ids.ids,
                approver=a.approved_by.id, approved=str(a.approved_at))


def dialog(operation, settlement=None, batch=None, line=None):
    return dict(type='ir.actions.act_window', res_model=DECISION, target='new', views=[(False, 'form')],
                context=dict(default_operation=operation, default_settlement_id=settlement and settlement.id,
                             default_batch_id=batch and batch.id, default_line_id=line and line.id,
                             default_company_id=(settlement or batch).company_id.id))


class Protected(models.AbstractModel):
    _name = PRIVATE
    _description = 'Workflow-owned settlement evidence'
    _inherit = 'gt.dairy.mixin'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, index=True)
    currency_id = fields.Many2one('res.currency', required=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use settlement generation.'))

    def write(self, vals):
        raise AccessError(_('Use an authorized settlement action.'))

    def unlink(self):
        raise AccessError(_('Preserve settlement history.'))

    def copy(self, default=None):
        raise AccessError(_('Use settlement replacement.'))

    @api.model
    def _insert(self, values):
        return super(Protected, clean(self.sudo())).create(values).with_env(self.env)

    def _change(self, **values):
        if self:
            super(Protected, clean(self.sudo())).write(values)


class Allocation(models.AbstractModel):
    _name = SET + '.allocation'
    _inherit = PRIVATE
    _description = 'Historical settlement allocation'
    _rec_name = 'source_reference'
    settlement_id = link(SET, required=True)
    farmer_id = link('gt.dairy.farmer', required=True)
    center_id = link('gt.dairy.center', required=True)
    source_reference = fields.Char(required=True)
    business_date = fields.Date(required=True, index=True)
    original_amount = money(required=True)
    allocated_amount = money(required=True)
    source_snapshot = fields.Json(required=True)
    state = fields.Selection(LIFE, required=True, index=True, default='reserved')
    reserved_by = fields.Many2one('res.users', required=True)
    reserved_at = fields.Datetime(required=True)
    released_by = fields.Many2one('res.users')
    released_at = fields.Datetime()
    release_reason = fields.Text()
    _full = models.Constraint('CHECK(allocated_amount = original_amount)', 'Allocate the entire source.')

    def _release(self, reason):
        self._change(state='released', released_by=self.env.uid, released_at=fields.Datetime.now(),
                     release_reason=reason)


class MilkAllocation(models.Model):
    _name = LINE
    _inherit = SET + '.allocation'
    _description = 'Allocated milk collection'
    collection_id = link(MILK, required=True)
    _active = models.UniqueIndex("(collection_id) WHERE state != 'released'")


class AdjustmentAllocation(models.Model):
    _name = ITEM
    _inherit = SET + '.allocation'
    _description = 'Allocated farmer adjustment'
    adjustment_id = link(ADJ, required=True)
    adjustment_type = fields.Selection(TYPES, required=True)
    deferred = fields.Boolean()
    _active = models.UniqueIndex("(adjustment_id) WHERE state != 'released'")

    def action_defer(self):
        self.ensure_one()
        self._require_role('settlement')
        return dialog('defer', self.settlement_id, line=self)


class SettlementAudit(models.Model):
    _inherit = 'gt.dairy.audit'
    settlement_id = link(SET)
    batch_id = link(BATCH)

    @api.model
    def _settlement_event(self, obj, old, reason, **details):
        individual = obj._name == SET
        batch = obj.batch_id if individual else obj
        if individual:
            details.update(milk=obj.gross_milk_amount, bonus=obj.bonus_amount, deduction=obj.deduction_amount,
                           net=obj.net_payable, currency=obj.currency_id.name, farmer=obj.farmer_id.id,
                           collections=obj.collection_line_ids.mapped('source_reference'),
                           adjustments=obj.adjustment_line_ids.mapped('source_reference'))
        return super(Audit, clean(self.sudo())).create(dict(
            company_id=obj.company_id.id, batch_id=batch.id, settlement_id=obj.id if individual else False,
            occurred_at=fields.Datetime.now(), user_id=self.env.uid, previous_state=old,
            new_state=obj.state, reason=reason, evidence=dict(details, reference=obj.name)))


class Batch(models.Model):
    _name = BATCH
    _description = 'Settlement period'
    _inherit = PRIVATE
    _order = 'id desc'
    name = fields.Char(required=True, index=True)
    center_id = link('gt.dairy.center', required=True)
    date_from = fields.Date(required=True, index=True)
    date_to = fields.Date(required=True, index=True)
    period_type = fields.Selection(PERIODS, required=True)
    batch_type = fields.Selection(MODES, required=True, index=True)
    original_batch_id = link(BATCH)
    supplemental_reason = fields.Text()
    cancellation_reason = fields.Text()
    notes = fields.Text()
    generated_by = fields.Many2one('res.users', required=True)
    generated_at = fields.Datetime(required=True)
    submitted_by = fields.Many2one('res.users')
    submitted_at = fields.Datetime()
    approved_by = fields.Many2one('res.users')
    approved_at = fields.Datetime()
    settlement_ids = fields.One2many(SET, 'batch_id')
    audit_ids = fields.One2many('gt.dairy.audit', 'batch_id')
    farmer_count = fields.Integer(compute='_summary')
    collection_count = fields.Integer(compute='_summary')
    quantity_kg = fields.Float(compute='_summary')
    quantity_litre = fields.Float(compute='_summary')
    total_milk_amount = money(compute='_summary')
    total_bonus_amount = money(compute='_summary')
    total_deduction_amount = money(compute='_summary')
    total_net_payable = money(compute='_summary')
    exception_count = fields.Integer(compute='_summary')
    approved_settlement_count = fields.Integer(compute='_summary')
    accounting_document_count = fields.Integer(compute='_summary')
    fully_settled_count = fields.Integer(compute='_summary')
    state = fields.Selection([('draft', 'Draft'), ('review', 'Under Review'), ('approved', 'Approved'),
        ('progress', 'Accounting In Progress'), ('completed', 'Completed'),
        ('partial', 'Partially Reversed'), ('reversed', 'Reversed'), ('cancelled', 'Cancelled')],
        compute='_summary')
    _name_unique = models.Constraint('UNIQUE(company_id,name)', 'Duplicate batch reference.')

    @api.depends('settlement_ids.state', 'settlement_ids.accounting_status', 'settlement_ids.payment_status',
                 'settlement_ids.exception_status', 'settlement_ids.deduction_amount', 'settlement_ids.document_ids')
    def _summary(self):
        for b in self:
            rows = b.settlement_ids
            active = rows.filtered(lambda s: s.state not in ('cancelled', 'reversed'))
            states = set(rows.mapped('state')) - {'cancelled'}
            b.farmer_count = len(active)
            for key in ('collection_count', 'quantity_kg', 'quantity_litre'):
                b[key] = sum(active.mapped(key))
            for target, key in [('milk_amount', 'gross_milk_amount'), ('bonus_amount', 'bonus_amount'),
                                ('deduction_amount', 'deduction_amount'), ('net_payable', 'net_payable')]:
                b['total_' + target] = b.currency_id.round(fsum(active.mapped(key)))
            b.exception_count = len(rows.filtered('exception_status'))
            b.approved_settlement_count = len(rows.filtered(lambda s: s.state == 'approved'))
            b.accounting_document_count = len(rows.sudo().document_ids)
            b.fully_settled_count = len(active.filtered(lambda s: s.payment_status in ('settled', 'offset')))
            if not states:
                b.state = 'cancelled'
            elif 'reversed' in states:
                b.state = 'partial' if active else 'reversed'
            elif states == {'draft'}:
                b.state = 'draft'
            elif states != {'approved'}:
                b.state = 'review'
            elif not b.exception_count and all(s.accounting_status in ('posted', 'completed') for s in active):
                b.state = 'completed'
            elif any(s.accounting_status != 'none' for s in active):
                b.state = 'progress'
            else:
                b.state = 'approved'

    def _process(self, operation, reason=None):
        self.ensure_one()
        self.check_access('read')
        self._require_role('settlement' if operation == 'submit' else 'manager')
        with self.env.cr.savepoint():
            guard(self.env, self.company_id)
            lock(self)
            rows = self.settlement_ids.filtered(lambda r: r.state != 'cancelled')
            if not rows or any(s.state == 'reversed' for s in rows):
                raise ValidationError(_('No eligible batch.'))
            if operation == 'submit':
                drafts = rows.filtered(lambda s: s.state == 'draft')
                if not drafts:
                    raise ValidationError(_('No drafts to submit.'))
                drafts.action_submit()
            elif operation == 'approve':
                if not rows.filtered(lambda s: s.state == 'submitted'):
                    raise ValidationError(_('Submit the settlements first.'))
                (rows - rows.filtered(lambda s: s.state == 'approved')).action_approve()
            else:
                rows.action_cancel(reason)
                self._change(cancellation_reason=reason)
        return True

    def action_submit(self):
        return self._process('submit')

    def action_approve(self):
        return self._process('approve')

    def action_cancel(self, reason=None):
        self._require_role('manager')
        return self._process('cancel', reason) if reason is not None else dialog('cancel', batch=self)


class Settlement(models.Model):
    _name = SET
    _inherit = [PRIVATE, 'mail.thread', 'mail.activity.mixin']
    _description = 'Farmer settlement'
    _order = 'id desc'
    name = fields.Char(required=True, index=True)
    batch_id = link(BATCH, required=True)
    center_id = link('gt.dairy.center', required=True)
    farmer_id = link('gt.dairy.farmer', required=True)
    partner_id = link('res.partner', required=True)
    date_from = fields.Date(required=True, index=True)
    date_to = fields.Date(required=True, index=True)
    collection_count = fields.Integer()
    quantity_kg = fields.Float()
    quantity_litre = fields.Float()
    weighted_average_fat_kg = fields.Float()
    weighted_average_fat_litre = fields.Float()
    weighted_average_snf_kg = fields.Float()
    weighted_average_snf_litre = fields.Float()
    gross_milk_amount = money()
    bonus_amount = money()
    total_earnings = money()
    deduction_amount = money()
    net_payable = money()
    shortfall = money()
    state = fields.Selection(STATES, default='draft', required=True, index=True)
    collection_line_ids = fields.One2many(LINE, 'settlement_id')
    adjustment_line_ids = fields.One2many(ITEM, 'settlement_id')
    bonus_ids = fields.One2many(ITEM, 'settlement_id', domain=[('adjustment_type', '=', 'bonus')])
    deduction_ids = fields.One2many(ITEM, 'settlement_id', domain=[('adjustment_type', '=', 'deduction'), ('deferred', '=', False)])
    deferred_ids = fields.One2many(ITEM, 'settlement_id', domain=[('deferred', '=', True)])
    recovery_ids = fields.One2many(REC, 'settlement_id')
    audit_ids = fields.One2many('gt.dairy.audit', 'settlement_id')
    submitted_by = fields.Many2one('res.users')
    submitted_at = fields.Datetime()
    approved_by = fields.Many2one('res.users')
    approved_at = fields.Datetime()
    review_snapshot = fields.Json()
    approval_snapshot = fields.Json()
    cancelled_by = fields.Many2one('res.users')
    cancelled_at = fields.Datetime()
    cancellation_reason = fields.Text()
    reversal_authorized_by = fields.Many2one('res.users')
    reversal_authorized_at = fields.Datetime()
    reversal_reason = fields.Text()
    reversed_by = fields.Many2one('res.users')
    reversed_at = fields.Datetime()
    original_id = link(SET)
    replacement_reason = fields.Text()
    notes = fields.Text()
    _farmer_unique = models.Constraint('UNIQUE(batch_id, farmer_id)', 'One settlement per farmer per batch.')
    _original_unique = models.Constraint('UNIQUE(original_id)', 'Use the latest replacement.')
    _name_unique = models.Constraint('UNIQUE(company_id,name)', 'Duplicate settlement reference.')

    def _audit(self, reason, old=None, **details):
        self.env['gt.dairy.audit']._settlement_event(self, old or self.state, reason, **details)

    def _locked(self, role):
        self.check_access('read')
        self._require_role(role)
        if not self or len(self.company_id) != 1:
            raise ValidationError(_('Select settlements from one company.'))
        guard(self.env, self.company_id)
        lock(self.batch_id, self)
        lines, items, recoveries = self.collection_line_ids, self.adjustment_line_ids, self.recovery_ids
        sources = recoveries.recovery_source_id
        lock(lines.collection_id, items.adjustment_id, sources)
        ledger = sources.sudo().source_move_line_id | self.sudo().document_ids.line_ids
        lock(ledger.move_id, ledger, lines, items, recoveries)
        return clean(self).with_company(self.company_id)

    def _review(self, expected):
        lines = self.collection_line_ids
        items = self.adjustment_line_ids.filtered(lambda a: not a.deferred)
        milk, adjustments = lines.collection_id, items.adjustment_id
        if (not milk or self.currency_id != self.company_id.currency_id or not self.farmer_id.active
                or self.farmer_id.center_id != self.center_id or not self.center_id.active
                or self.farmer_id.partner_id != self.partner_id or not self.partner_id.active
                or self.partner_id.company_id and self.partner_id.company_id != self.company_id):
            raise ValidationError(_('Check the active farmer, partner, centre and currency.'))
        for line in lines:
            m = line.collection_id
            if (line.state != expected or not eligible_milk(m) or m.pricing_snapshot != line.source_snapshot
                    or m.farmer_id != self.farmer_id or m.partner_id != self.partner_id or m.center_id != self.center_id
                    or not self.date_from <= m.collection_date <= self.date_to or m.currency_id != self.currency_id
                    or m.gross_amount != line.allocated_amount or m.company_id != self.company_id):
                raise ValidationError(_('Milk reservation or approved pricing evidence changed.'))
        for item in items:
            a = item.adjustment_id
            if (item.state != expected or item.allocated_amount != a.amount or snapshot(a) != item.source_snapshot
                    or not a._settleable(self.center_id, self.date_to) or a.farmer_id != self.farmer_id):
                raise ValidationError(_('Review the adjustment reservation, approval, evidence or residual.'))
        recs = self.recovery_ids.filtered(lambda r: r.state != 'released')
        if (recs.settlement_adjustment_line_id != items.filtered(lambda a: a.adjustment_type == 'deduction')
                or any(r.state != expected or r.committed_amount != r.settlement_adjustment_line_id.allocated_amount
                       for r in recs)):
            raise ValidationError(_('Recovery reservations do not match the deductions.'))
        values = calculate(self.currency_id, milk, adjustments)
        if any(values[k] != self[k] for k in values) or self.shortfall or self.total_earnings <= 0:
            raise ValidationError(_('Review totals and resolve the shortfall of %s before proceeding.', self.shortfall))
        return dict(values, farmer=self.farmer_id.id, farmer_code=self.farmer_id.farmer_code,
                    partner=self.partner_id.id, partner_name=self.partner_id.name, currency=self.currency_id.id,
                    start=str(self.date_from), end=str(self.date_to), center=self.center_id.id,
                    milk=sorted(milk.ids), adjustments=sorted(adjustments.ids),
                    deferrals={str(a.id): a.release_reason for a in self.deferred_ids})

    def _transition(self, state, reason, **values):
        old = self.state
        self._change(state=state, **values)
        self._audit(reason, old)
        self._notify_review()

    def action_submit(self):
        with self.env.cr.savepoint():
            rows = self._locked('settlement')
            for s in rows:
                if s.state != 'draft':
                    raise ValidationError(_('Submit only draft settlements.'))
                s._transition('submitted', 'Submitted for approval', review_snapshot=s._review('reserved'),
                              submitted_by=self.env.uid, submitted_at=fields.Datetime.now())
            rows.batch_id._change(submitted_by=self.env.uid, submitted_at=fields.Datetime.now())
        return True

    def action_approve(self):
        with self.env.cr.savepoint():
            rows = self._locked('manager')
            for s in rows:
                if s.state != 'submitted':
                    raise ValidationError(_('All selected settlements must be submitted.'))
                if self.env.uid in (s.batch_id.generated_by.id, s.submitted_by.id, *s.deferred_ids.released_by.ids):
                    raise AccessError(_('Approval requires an independent manager.'))
                if s.review_snapshot != s._review('reserved'):
                    raise ValidationError(_('The submitted values changed. Return for new review.'))
            rows.collection_line_ids._change(state='committed')
            rows.adjustment_line_ids.filtered(lambda a: not a.deferred)._change(state='committed')
            rows.recovery_ids.filtered(lambda r: r.state == 'reserved')._change(
                state='committed', committed_at=fields.Datetime.now())
            for s in rows:
                s._transition('approved', 'Approved including documented deferrals', approval_snapshot=s.review_snapshot,
                              approved_by=self.env.uid, approved_at=fields.Datetime.now())
            for b in rows.batch_id:
                if all(s.state in ('approved', 'cancelled') for s in b.settlement_ids):
                    b._change(approved_by=self.env.uid, approved_at=fields.Datetime.now())
        return True

    def action_return(self, reason=None):
        self.ensure_one()
        s = self._locked('manager')
        if reason is None:
            return dialog('return', s)
        if s.state != 'submitted' or not reason.strip():
            raise ValidationError(_('Return a submitted settlement with a reason.'))
        s._transition('draft', reason)
        return True

    def action_defer(self, line_id, reason):
        self.ensure_one()
        with self.env.cr.savepoint():
            s = self._locked('settlement')
            line = s.deduction_ids.filtered(lambda a: a.id == line_id)
            if not reason.strip() or s.state != 'draft' or not line or line.state != 'reserved':
                raise ValidationError(_('Select an entire reserved draft deduction and document the deferral.'))
            line._release(reason)
            line._change(deferred=True)
            s.recovery_ids.filtered(lambda r: r.settlement_adjustment_line_id == line)._change(
                state='released', released_at=fields.Datetime.now())
            s._change(**calculate(s.currency_id, s.collection_line_ids.collection_id,
                                  (s.adjustment_line_ids.filtered(lambda a: not a.deferred)).adjustment_id))
            s._audit('Deferred ' + line.source_reference + ' — ' + reason)
            s._notify_review()
        return True

    def _release(self, reason, reverse=False):
        self.collection_line_ids._release(reason)
        self.adjustment_line_ids.filtered(lambda a: not a.deferred)._release(reason)
        self.recovery_ids.filtered(lambda r: r.state != 'released')._change(
            state='reversed' if reverse else 'released', released_at=fields.Datetime.now())

    def action_cancel(self, reason=None):
        self._require_role('manager')
        if reason is None:
            return dialog('cancel', self)
        with self.env.cr.savepoint():
            for s in self._locked('manager'):
                if (not reason.strip() or s.state not in ('draft', 'submitted', 'approved')
                        or s.sudo().vendor_bill_id or any(m.state != 'cancel' or m.posted_before
                                                          for m in s.sudo().document_ids)):
                    raise ValidationError(_('Enter a reason. Discard drafts first and reverse all posted obligations.'))
                s._release(reason)
                s._transition('cancelled', 'Released allocations — ' + reason, cancellation_reason=reason,
                              cancelled_by=self.env.uid, cancelled_at=fields.Datetime.now())
        return True

    def _statement_rows(self):
        """Phase 5 input, scoped to a caller-selected company and explicit records."""
        self.check_access('read')
        self._require_role('manager', 'settlement', 'accountant')
        if len(self.company_id) > 1 or len(self) > 1000:
            raise ValidationError(_('Read at most 1,000 settlements in a single company.'))
        for s in self:
            yield dict(reference=s.name, company=s.company_id.id, currency=s.currency_id.id,
                       center=s.center_id.id, farmer=s.farmer_id.id, state=s.state,
                       approved=s.approval_snapshot, accounting=s.accounting_status,
                       payment=s.payment_status, residual=s.accounting_residual if s.sudo().vendor_bill_id.state == 'posted' else None,
                       recovered=s.actual_recovered_amount, exception=s.exception_reason,
                       milk=s.collection_line_ids.mapped('source_snapshot'),
                       adjustments=[(i.source_snapshot, i.state, i.release_reason) for i in s.adjustment_line_ids],
                       recoveries=[(r.name, r.state, r.actual_recovered_amount) for r in s.recovery_ids],
                       original=s.original_id.name, reversed_at=s.reversed_at, reversal=s.reversal_reason,
                       cancellation=s.cancellation_reason)

    def action_replace(self):
        self.ensure_one()
        self._require_role('settlement')
        if self.state not in ('cancelled', 'reversed'):
            raise ValidationError(_('Replace a cancelled or reversed settlement.'))
        return dict(type='ir.actions.act_window', res_model=GEN, target='new', views=[(False, 'form')],
                    context=dict(default_original_id=self.id, default_center_id=self.center_id.id,
                                 default_company_id=self.company_id.id, default_date_from=self.date_from,
                                 default_date_to=self.date_to, default_period_type=self.batch_id.period_type,
                                 default_farmer_ids=[(6, 0, self.farmer_id.ids)]))
