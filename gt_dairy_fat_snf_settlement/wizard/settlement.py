# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from ..models.finance import ADJ, guard, clean
from ..models.settlement import (GEN, DECISION, BATCH, SET, REC, MILK, LINE, ITEM, PERIODS, MODES,
                                 link, money, calculate, eligible_milk, snapshot, lock)


class Generate(models.TransientModel):
    _name = GEN
    _inherit = 'gt.dairy.mixin'
    _description = 'Generate farmer settlements'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    currency_id = fields.Many2one(related='company_id.currency_id')
    center_id = link('gt.dairy.center', required=True)
    farmer_ids = fields.Many2many('gt.dairy.farmer', check_company=True)
    period_type = fields.Selection(PERIODS, default='custom', required=True)
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    batch_type = fields.Selection(MODES, default='regular', required=True)
    original_batch_id = link(BATCH)
    supplemental_reason = fields.Text()
    original_id = link(SET)
    replacement_reason = fields.Text()
    notes = fields.Text()
    farmer_count = fields.Integer(compute='_preview')
    collection_count = fields.Integer(compute='_preview')
    quantity_kg = fields.Float(compute='_preview')
    quantity_litre = fields.Float(compute='_preview')
    gross_milk_amount = money(compute='_preview')
    bonus_amount = money(compute='_preview')
    deduction_amount = money(compute='_preview')
    net_payable = money(compute='_preview')
    excluded_collections = fields.Integer(compute='_preview')
    excluded_adjustments = fields.Integer(compute='_preview')
    exceptions = fields.Text(compute='_preview')

    @api.onchange('company_id')
    def _company(self):
        if self.center_id.company_id != self.company_id:
            self.center_id = False

    @api.onchange('center_id')
    def _center(self):
        self.farmer_ids = self.farmer_ids.filtered(lambda f: f.center_id == self.center_id)
        if self.original_batch_id.center_id != self.center_id:
            self.original_batch_id = False

    def _plan(self, reserve):
        self._require_role('settlement')
        c, center, start, end = self.company_id, self.center_id, self.date_from, self.date_to
        if c not in self.env.companies:
            raise AccessError(_('Company is not authorized.'))
        center.check_access('read')
        self.farmer_ids.check_access('read')
        if not center.active or center.company_id != c or any(
                f.center_id != center or f.company_id != c or not f.active for f in self.farmer_ids):
            raise ValidationError(_('Check the company, centre and selected farmers.'))
        if not start or not end or end < start or end > center._business_today():
            raise ValidationError(_('Use an ordered inclusive period ending no later than today.'))
        days = (end - start).days + 1
        if (self.period_type in ('daily', 'weekly', 'fortnightly')
                and days != {'daily': 1, 'weekly': 7, 'fortnightly': 14}[self.period_type]
                or self.period_type == 'monthly' and not 28 <= days <= 31):
            raise ValidationError(_('Check the inclusive period length or choose Custom.'))
        if reserve:
            guard(self.env, c)
            lock(self.original_batch_id | self.original_id.batch_id, self.original_id)
        b, original = self.original_batch_id, self.original_id
        if self.batch_type == 'supplemental':
            if (not b or b.company_id != c or b.center_id != center or b.date_from != start or b.date_to != end
                    or not b.approved_settlement_count or not (self.supplemental_reason or '').strip()):
                raise ValidationError(_('Select the original approved period and enter the supplemental reason.'))
        elif b:
            raise ValidationError(_('Select supplemental mode for a supplemental reference.'))
        if original and (original.state not in ('cancelled', 'reversed') or original.farmer_id != self.farmer_ids
                         or original.company_id != c or original.center_id != center or original.date_from != start
                         or original.date_to != end or not (self.replacement_reason or '').strip()
                         or self.env[SET].search_count([('original_id', '=', original.id)])):
            raise ValidationError(_('Check the original settlement, period, farmer and replacement reason.'))
        base = [('company_id', '=', c.id), ('center_id', '=', center.id)]
        if self.farmer_ids:
            base.append(('farmer_id', 'in', self.farmer_ids.ids))
        md = base + [('collection_date', '>=', start), ('collection_date', '<=', end)]
        ad = base + [('eligible_from_date', '<=', end)]
        def candidates(model, domain):
            rows = self.env[model].search(domain + [('state', '=', 'approved')], order='id', limit=50001)
            if len(rows) > 50000:
                raise ValidationError(_('Select a smaller period or farmer subset.'))
            return rows
        milk, adjustments = candidates(MILK, md), candidates(ADJ, ad)
        if reserve:
            sources = adjustments.recovery_source_id
            lock(milk, adjustments, sources)
            ledger = sources.sudo().source_move_line_id
            lock(ledger.move_id, ledger)
        used = self.env[LINE].search([('collection_id', 'in', milk.ids), ('state', '!=', 'released')])
        allocated = self.env[ITEM].search([('adjustment_id', 'in', adjustments.ids), ('state', '!=', 'released')])
        if reserve:
            lock(used, allocated)
        milk = (milk - used.collection_id).filtered(eligible_milk)
        adjustments -= allocated.adjustment_id
        if original:
            prior = original.collection_line_ids.collection_id.filtered(lambda m: m.state == 'approved')
            if prior - milk or original.adjustment_line_ids.filtered(
                    lambda i: not i.deferred and i.adjustment_id.state == 'approved').adjustment_id - adjustments:
                raise ValidationError(_('Original sources have already been reserved or are unavailable.'))
        groups = milk.grouped('farmer_id')
        extras = adjustments.grouped('farmer_id')
        plans, issues = [], []
        for farmer, entries in groups.items():
            selected = extras.get(farmer, self.env[ADJ])
            if (not farmer.active or not farmer.partner_id.active or farmer.center_id != center
                    or farmer.partner_id.company_id and farmer.partner_id.company_id != c
                    or any(m.partner_id != farmer.partner_id or m.currency_id != c.currency_id for m in entries)
                    or any(not a._settleable(center, end) for a in selected)):
                issues.append(_('Check farmer, supporting evidence and residuals for %s.', farmer.farmer_code))
                if reserve:
                    raise ValidationError(issues[-1])
                continue
            values = calculate(c.currency_id, entries, selected)
            if values['shortfall']:
                issues.append(_('%s shortfall %s', farmer.farmer_code, values['shortfall']))
            plans.append((farmer, entries, selected, values))
        if reserve:
            return plans
        return plans, dict(exceptions='\n'.join(issues), farmer_count=len(plans),
            excluded_collections=self.env[MILK].search_count(md) - sum(len(p[1]) for p in plans),
            excluded_adjustments=self.env[ADJ].search_count(ad) - sum(len(p[2]) for p in plans))

    @api.depends('company_id', 'center_id', 'farmer_ids', 'date_from', 'date_to', 'batch_type',
                 'original_batch_id', 'supplemental_reason', 'original_id', 'replacement_reason')
    def _preview(self):
        for w in self:
            plans, summary = [], {}
            if w.center_id and w.date_from and w.date_to:
                try:
                    plans, summary = w._plan(False)
                except ValidationError as exc:
                    summary['exceptions'] = str(exc)
            for key in ('collection_count', 'quantity_kg', 'quantity_litre', 'gross_milk_amount', 'bonus_amount',
                        'deduction_amount', 'net_payable'):
                w[key] = sum(p[3][key] for p in plans)
            for key in ('farmer_count', 'excluded_collections', 'excluded_adjustments', 'exceptions'):
                w[key] = summary.get(key, False)

    def action_generate(self):
        self.ensure_one()
        self.check_access('read')
        with self.env.cr.savepoint():
            batch = clean(self)._generate()
        return dict(type='ir.actions.act_window', res_model=BATCH, res_id=batch.id, views=[(False, 'form')])

    def _generate(self):
        plans = self._plan(True)
        if not plans:
            raise ValidationError(_('No eligible milk remains in the selected period.'))
        c, now = self.company_id, fields.Datetime.now()
        base = dict(company_id=c.id, currency_id=c.currency_id.id, center_id=self.center_id.id)
        period = dict(base, date_from=self.date_from, date_to=self.date_to)
        batch = self.env[BATCH]._insert(dict(period, name=self._next_code(c, 'batch'),
            period_type=self.period_type, batch_type=self.batch_type, generated_by=self.env.uid,
            generated_at=now, notes=self.notes, original_batch_id=self.original_batch_id.id,
            supplemental_reason=self.supplemental_reason))
        sequence = self._code_sequence(c, 'settlement').with_company(c)
        rows = self.env[SET]._insert([dict(period, **values, farmer_id=f.id, partner_id=f.partner_id.id,
            name=sequence._next(), batch_id=batch.id, original_id=self.original_id.id,
            replacement_reason=self.replacement_reason, notes=self.notes) for f, _, _, values in plans])
        lines, items = [], []
        for s, (farmer, milk, adjustments, values) in zip(rows, plans):
            owner = dict(base, settlement_id=s.id, farmer_id=farmer.id, reserved_by=self.env.uid, reserved_at=now)
            lines.extend(dict(owner, collection_id=m.id, source_reference=m.name, business_date=m.collection_date,
                original_amount=m.gross_amount, allocated_amount=m.gross_amount, source_snapshot=m.pricing_snapshot)
                for m in milk)
            items.extend(dict(owner, adjustment_id=a.id, source_reference=a.name, business_date=a.adjustment_date,
                adjustment_type=a.adjustment_type, original_amount=a.amount, allocated_amount=a.amount,
                source_snapshot=snapshot(a)) for a in adjustments)
        self.env[LINE]._insert(lines)
        if items:
            allocations = self.env[ITEM]._insert(items)
            recoveries = []
            for line in allocations.filtered(lambda i: i.adjustment_type == 'deduction'):
                a = line.adjustment_id
                recoveries.append(dict(company_id=c.id, currency_id=c.currency_id.id,
                    name=line.settlement_id.name + '/' + a.name, settlement_id=line.settlement_id.id,
                    settlement_adjustment_line_id=line.id, farmer_id=a.farmer_id.id, partner_id=a.partner_id.id,
                    recovery_source_id=a.recovery_source_id.id, advance_id=a.advance_id.id,
                    source_move_line_id=a.recovery_source_id.sudo().source_move_line_id.id,
                    committed_amount=a.amount, reserved_at=now))
            if recoveries:
                self.env[REC]._insert(recoveries)
        self.env['gt.dairy.audit']._settlement_event(batch, 'new', self.supplemental_reason or 'Batch generated')
        for s in rows:
            s._audit('Sources reserved', 'new', original=self.original_id.name, replacement=self.replacement_reason)
            if s.shortfall:
                s._notify_review()
        return batch


class Decision(models.TransientModel):
    _name = DECISION
    _description = 'Review settlement action'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True)
    settlement_id = link(SET)
    batch_id = link(BATCH)
    line_id = link(ITEM)
    operation = fields.Selection([('cancel', 'Cancel'), ('return', 'Return'), ('defer', 'Defer'),
        ('bill', 'Create vendor bill'), ('discard', 'Discard draft'), ('recover', 'Execute offset'),
        ('authorize', 'Authorize reversal'), ('reverse', 'Execute reversal')], required=True)
    reason = fields.Text()
    accounting_date = fields.Date()
    reviewed = fields.Boolean(string='I reviewed the date, accounting evidence and reversal reason')
    authorized_by = fields.Many2one(related='settlement_id.reversal_authorized_by')
    authorization_reason = fields.Text(related='settlement_id.reversal_reason')

    def action_confirm(self):
        self.ensure_one()
        self.check_access('read')
        s, op = self.settlement_id, self.operation
        if bool(s) == bool(self.batch_id) or self.batch_id and op != 'cancel':
            raise ValidationError(_('Select a single matching target.'))
        if op not in ('bill', 'recover', 'reverse') and not (self.reason or '').strip():
            raise ValidationError(_('Enter a reason.'))
        if op == 'cancel':
            return (s or self.batch_id).action_cancel(self.reason)
        if op == 'return':
            return s.action_return(self.reason)
        if op == 'defer':
            return s.action_defer(self.line_id.id, self.reason)
        if op == 'discard':
            return s.action_discard(self.reason)
        if op == 'authorize':
            return s.action_authorize(self.reason)
        if not self.accounting_date:
            raise ValidationError(_('Review the accounting date.'))
        if op == 'bill':
            return s.action_bill(self.accounting_date)
        if op == 'recover':
            return s.action_recover(self.accounting_date)
        return s.action_reverse(self.accounting_date, self.reviewed)
