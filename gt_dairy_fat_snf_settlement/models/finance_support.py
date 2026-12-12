# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .common import Audit
from .finance import ADJ, ADV, SOURCE, LINK, FIN, DOC, clean, guard


class FinanceCompany(models.Model):
    _inherit = 'res.company'

    def write(self, vals):
        if 'currency_id' in vals:
            self.check_access('write')
            for company in self.sorted('id'):
                if company.currency_id.id == vals['currency_id']:
                    continue
                guard(self.env, company)
                # Bonuses may predate the first milk chart and journal entry.
                if any(self.env[model].sudo().search_count([('company_id', '=', company.id)], limit=1)
                       for model in LINK):
                    raise ValidationError(_('Company currency cannot change while dairy financial records exist.'))
        return super().write(vals)


class Document(models.Model):
    _name = DOC
    _description = 'Private farmer financial attachment'
    name = fields.Char(required=True)
    content = fields.Binary(attachment=False, required=True)
    company_id = fields.Many2one('res.company', required=True, index=True)
    source_id = fields.Many2one(SOURCE, ondelete='restrict', index=True)
    advance_id = fields.Many2one(ADV, ondelete='restrict', index=True)
    adjustment_id = fields.Many2one(ADJ, ondelete='restrict', index=True)

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for v in vals_list:
            owners = [self.env[m].browse(v[k]) for m, k in LINK.items() if v.get(k)]
            if len(owners) != 1 or not v.get('content') or not v.get('name', '').strip():
                raise ValidationError(_('Upload a named document to a single draft.'))
            owner, = owners
            owner._draft()
            prepared.append({'company_id': owner.company_id.id, LINK[owner._name]: owner.id,
                             'name': v['name'], 'content': v['content']})
        return super(Document, clean(self)).create(prepared)

    def write(self, vals):
        raise AccessError(_('Upload a new document instead.'))

    def unlink(self):
        self.check_access('unlink')
        for r in self:
            (r.source_id or r.advance_id or r.adjustment_id)._draft()
        return super().unlink()


class FinanceAudit(models.Model):
    _inherit = 'gt.dairy.audit'
    source_id = fields.Many2one(SOURCE, ondelete='restrict', index=True)
    advance_id = fields.Many2one(ADV, ondelete='restrict', index=True)
    adjustment_id = fields.Many2one(ADJ, ondelete='restrict', index=True)

    @api.model
    def _financial(self, record, old, reason):
        source = record if record._name == SOURCE else record.recovery_source_id
        amount = record[{ADJ: 'amount', ADV: 'advance_amount', SOURCE: 'original_receivable_amount'}[record._name]]
        evidence = dict(reference=record.name, amount=amount, currency=record.currency_id.name,
                        source=source.name, capacity=source.available_for_new_recovery,
                        committed=source.approved_recovery_amount, residual=source.eligible_residual)
        if record._name == ADJ:
            evidence.update(original=record.correction_of_id.name, direction=record.adjustment_type)
            if source and (record.state == 'approved' or old == 'approved'):
                evidence['commitment'] = 'released' if old == 'approved' else 'created'
        return super(Audit, clean(self.sudo())).create({
            LINK[record._name]: record.id, 'company_id': record.company_id.id,
            'user_id': self.env.uid, 'occurred_at': fields.Datetime.now(), 'previous_state': old,
            'new_state': record.state, 'reason': reason, 'evidence': evidence})


class Reason(models.TransientModel):
    _name = 'gt.dairy.finance.reason'
    _description = 'Financial decision'
    record_model = fields.Selection([(k, k) for k in LINK], required=True)
    record_id = fields.Integer(required=True)
    operation = fields.Selection([(k, k.title()) for k in ('reject', 'return', 'cancel', 'replace')], required=True)
    original_id = fields.Many2one(ADJ, readonly=True, ondelete='cascade')
    currency_id = fields.Many2one(related='original_id.currency_id', compute_sudo=False)
    capacity = fields.Monetary(related='original_id.available_for_new_recovery', compute_sudo=False)
    replacement_amount = fields.Monetary()
    reason = fields.Text(required=True)

    def action_confirm(self):
        self.ensure_one()
        self.check_access('read')
        record = self.env[self.record_model].browse(self.record_id)
        if self.record_model == SOURCE and self.operation != 'cancel':
            raise ValidationError(_('Invalid decision.'))
        if not self.reason.strip():
            raise ValidationError(_('Enter a reason for this decision.'))
        if self.operation == 'replace':
            if self.record_model != ADJ or self.original_id != record:
                raise ValidationError(_('Select the original adjustment.'))
            return record._replace(self.replacement_amount, self.reason)
        getattr(record, 'action_' + self.operation)(self.reason)
        return {'type': 'ir.actions.act_window_close'}


class Preview(models.TransientModel):
    _name = 'gt.dairy.finance.preview'
    _description = 'Non-binding settlement estimate'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    currency_id = fields.Many2one(related='company_id.currency_id')
    farmer_id = fields.Many2one('gt.dairy.farmer', check_company=True, required=True)
    center_id = fields.Many2one('gt.dairy.center', check_company=True, required=True)
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    gross = fields.Monetary(compute='_estimate')
    bonuses = fields.Monetary(compute='_estimate')
    earnings = fields.Monetary(compute='_estimate')
    deductions = fields.Monetary(compute='_estimate')
    net = fields.Monetary(compute='_estimate')
    shortfall = fields.Monetary(compute='_estimate')

    @api.onchange('farmer_id')
    def _center(self):
        self.center_id = self.farmer_id.center_id

    @api.depends('company_id', 'farmer_id', 'center_id', 'date_from', 'date_to',
                 'farmer_id.finance_adjustment_ids.state', 'farmer_id.finance_source_ids.review_required')
    def _estimate(self):
        for r in self:
            r.gross = r.bonuses = r.earnings = r.deductions = r.net = r.shortfall = 0
            if not all((r.company_id, r.farmer_id, r.center_id, r.date_from, r.date_to)):
                continue
            if r.company_id != r.farmer_id.company_id or r.date_from > r.date_to:
                raise ValidationError(_('Check company and period.'))
            rows = self.env[ADJ]._eligible_adjustments(r.farmer_id, r.center_id, r.date_to)
            milk = self.env['gt.dairy.collection'].search([
                ('company_id', '=', r.company_id.id), ('farmer_id', '=', r.farmer_id.id),
                ('center_id', '=', r.center_id.id), ('state', '=', 'approved'),
                ('replacement_collection_id', '=', False), ('collection_date', '>=', r.date_from),
                ('collection_date', '<=', r.date_to)])
            milk -= self.env['gt.dairy.settlement.line'].search([
                ('collection_id', 'in', milk.ids), ('state', '!=', 'released')]).collection_id
            for entry in milk:
                entry._validate_snapshot(entry.pricing_snapshot)
            rounded = r.currency_id.round
            r.gross = rounded(sum(milk.mapped('gross_amount')))
            r.bonuses = rounded(sum(a.amount for a in rows if a.adjustment_type == 'bonus'))
            r.deductions = rounded(sum(a.amount for a in rows if a.adjustment_type == 'deduction'))
            r.earnings = rounded(r.gross + r.bonuses)
            r.net = rounded(r.earnings - r.deductions)
            r.shortfall = max(0, -r.net)


class Farmer(models.Model):
    _inherit = 'gt.dairy.farmer'
    finance_currency_id = fields.Many2one(related='company_id.currency_id', groups=FIN)
    historical_principal = fields.Monetary(compute='_finance', currency_field='finance_currency_id', groups=FIN)
    current_advance_residual = fields.Monetary(compute='_finance', currency_field='finance_currency_id', groups=FIN)
    approved_deductions = fields.Monetary(compute='_finance', currency_field='finance_currency_id', groups=FIN)
    approved_bonuses = fields.Monetary(compute='_finance', currency_field='finance_currency_id', groups=FIN)
    recovery_capacity = fields.Monetary(compute='_finance', currency_field='finance_currency_id', groups=FIN)
    financial_exceptions = fields.Integer(compute='_finance', groups=FIN)

    def _has_locked_usage(self):
        return super()._has_locked_usage() or any(self.env[m].sudo().search_count(
            [('farmer_id', 'in', self.ids)], limit=1) for m in LINK)

    @api.depends('finance_source_ids.available_for_new_recovery', 'finance_source_ids.review_required',
                 'finance_source_ids.eligible_residual',
                 'finance_adjustment_ids.state', 'finance_advance_ids.state', 'finance_source_ids.applied_amount',
                 'finance_adjustment_ids.settlement_line_ids.state')
    def _finance(self):
        domain = [('farmer_id', 'in', self.ids)]
        sources = self.env[SOURCE].search(domain).grouped('farmer_id')
        advances = self.env[ADV].search(domain + [('approved_at', '!=', False)]).grouped('farmer_id')
        totals = {(f, kind): total for f, kind, total in self.env[ADJ]._read_group(
            domain + [('state', '=', 'approved'), ('settlement_line_ids', 'not any',
                     [('state', '=', 'applied'), ('adjustment_type', '=', 'bonus')])], ['farmer_id', 'adjustment_type'], ['amount:sum'])}
        for f in self:
            rows = sources.get(f, self.env[SOURCE])
            loans = advances.get(f, self.env[ADV])
            f.historical_principal = sum(loans.mapped('advance_amount'))
            f.current_advance_residual = sum(loans.mapped('eligible_residual'))
            f.approved_deductions = sum(rows.mapped('approved_recovery_amount'))
            f.approved_bonuses = totals.get((f, 'bonus'), 0)
            f.financial_exceptions = len(rows.filtered('review_required'))
            f.recovery_capacity = sum(s.available_for_new_recovery for s in rows
                                      if s.source_type != 'advance' or s in loans.recovery_source_id)

    finance_source_ids = fields.One2many(SOURCE, 'farmer_id', groups=FIN)
    finance_adjustment_ids = fields.One2many(ADJ, 'farmer_id', groups=FIN)
    finance_advance_ids = fields.One2many(ADV, 'farmer_id', groups=FIN)

    def action_finance(self, scope='adjustments'):
        self.ensure_one()
        self.check_access('read')
        self._require_role('settlement', 'manager', 'accountant')
        model = {'advances': ADV, 'sources': SOURCE}.get(scope, ADJ)
        domain = [('farmer_id', '=', self.id), ('company_id', '=', self.company_id.id)]
        if scope in ('deduction', 'bonus'):
            domain.append(('adjustment_type', '=', scope))
        return dict(type='ir.actions.act_window', name=scope.title(), res_model=model, domain=domain,
                    views=[(False, 'list'), (False, 'form')],
                    context=dict(default_farmer_id=self.id, default_company_id=self.company_id.id,
                                 finance_kind=scope if scope in ('deduction', 'bonus') else False))
