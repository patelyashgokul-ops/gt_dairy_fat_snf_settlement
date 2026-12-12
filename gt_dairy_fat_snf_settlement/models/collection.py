# Copyright 2026 Golok Technology. License OPL-1.
import json
from datetime import datetime
import pytz
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from .common import MILK, BASIS, METHOD, number, physical_quality

ACTIVE = ['draft', 'submitted', 'approved']
IDENTITY = ('company_id', 'farmer_id', 'center_id', 'collection_date', 'shift', 'milk_type', 'quantity_basis')
INPUTS = set(IDENTITY) | {'collection_datetime', 'quantity', 'fat_percentage', 'snf_percentage',
    'fat_provided', 'snf_provided', 'notes', 'source_type', 'source_reference'}
PROTECTED = {'name', 'currency_id', 'partner_id', 'farmer_identity', 'center_identity', 'state',
    'rate_chart_id', 'rate_chart_reference', 'rate_revision', 'pricing_method', 'unit_rate', 'gross_amount',
    'collected_by', 'submitted_by', 'submitted_at', 'approved_by', 'approved_at', 'rejected_by',
    'rejected_at', 'rejection_reason', 'correction_of_id', 'replacement_collection_id', 'correction_reason',
    'submitted_snapshot', 'pricing_snapshot', 'import_batch_id'}


class Collection(models.Model):
    _name = 'gt.dairy.collection'
    _description = 'Daily Milk Collection'
    _inherit = 'gt.dairy.mixin'
    _check_company_auto = True
    _order = 'collection_date desc, id desc'

    name = fields.Char(required=True, readonly=True, copy=False, index=True, default='/')
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    currency_id = fields.Many2one('res.currency', required=True, readonly=True, default=lambda s: s.env.company.currency_id)
    center_id = fields.Many2one('gt.dairy.center', required=True, check_company=True, ondelete='restrict', index=True)
    farmer_id = fields.Many2one('gt.dairy.farmer', required=True, check_company=True, ondelete='restrict', index=True)
    partner_id = fields.Many2one('res.partner', required=True, readonly=True, ondelete='restrict', check_company=True)
    farmer_identity = fields.Json(readonly=True)
    center_identity = fields.Json(readonly=True)
    collection_date = fields.Date(required=True, index=True, default=fields.Date.today)
    collection_datetime = fields.Datetime(required=True, default=fields.Datetime.now)
    shift = fields.Selection([('morning', 'Morning'), ('evening', 'Evening')], required=True, default='morning', index=True)
    milk_type = fields.Selection(MILK, required=True, default='cow')
    quantity_basis = fields.Selection(BASIS, required=True, default='kg')
    quantity = fields.Float(required=True, default=1, aggregator=False, digits=(16, 6))
    fat_percentage = fields.Float(digits=(16, 6))
    snf_percentage = fields.Float(digits=(16, 6))
    fat_provided = fields.Boolean(string='FAT measured')
    snf_provided = fields.Boolean(string='SNF measured')
    quality_status = fields.Selection([('pending', 'Pending'), ('passed', 'Passed'), ('exception', 'Exception'), ('rejected', 'Rejected')], compute='_preview', search='_search_quality')
    quality_exception_reason = fields.Text(compute='_preview')
    source_type = fields.Selection([('manual', 'Manual'), ('csv', 'CSV'), ('external', 'External')], required=True, default='manual')
    source_reference = fields.Char(index=True)
    import_batch_id = fields.Many2one('gt.dairy.collection.import', readonly=True, check_company=True, ondelete='restrict', index=True)
    rate_chart_id = fields.Many2one('gt.dairy.rate.chart', readonly=True, check_company=True, ondelete='restrict', index=True)
    rate_chart_reference = fields.Char(readonly=True, index=True)
    rate_revision = fields.Integer(readonly=True)
    pricing_method = fields.Selection(METHOD, readonly=True)
    unit_rate = fields.Float(digits=(16, 6), readonly=True, aggregator=False)
    gross_amount = fields.Monetary(readonly=True, aggregator=False)
    preview_unit_rate = fields.Float(compute='_preview', digits=(16, 6), aggregator=False)
    preview_gross_amount = fields.Monetary(compute='_preview', aggregator=False)
    preview_chart_id = fields.Many2one('gt.dairy.rate.chart', compute='_preview')
    display_unit_rate = fields.Float(string='Unit Rate', compute='_display_price', digits=(16, 6), aggregator=False)
    display_gross_amount = fields.Monetary(string='Gross Amount', compute='_display_price', aggregator=False)
    state = fields.Selection([(s, s.title()) for s in ACTIVE + ['rejected', 'superseded', 'cancelled']], required=True, default='draft', readonly=True, copy=False, index=True)
    collected_by = fields.Many2one('res.users', readonly=True)
    submitted_by = fields.Many2one('res.users', readonly=True)
    submitted_at = fields.Datetime(readonly=True)
    approved_by = fields.Many2one('res.users', readonly=True)
    approved_at = fields.Datetime(readonly=True)
    rejected_by = fields.Many2one('res.users', readonly=True)
    rejected_at = fields.Datetime(readonly=True)
    rejection_reason = fields.Text(readonly=True)
    correction_of_id = fields.Many2one('gt.dairy.collection', readonly=True, check_company=True, ondelete='restrict', index=True)
    replacement_collection_id = fields.Many2one('gt.dairy.collection', readonly=True, check_company=True, ondelete='restrict')
    correction_reason = fields.Text(readonly=True)
    submitted_snapshot = fields.Json(readonly=True, copy=False)
    pricing_snapshot = fields.Json(readonly=True, copy=False)
    snapshot_text = fields.Text(compute='_snapshot_text')
    notes = fields.Text()
    audit_ids = fields.One2many('gt.dairy.audit', 'collection_id', readonly=True)
    _reference_unique = models.Constraint('UNIQUE(company_id, name)', 'Collection reference must be unique per company.')

    def init(self):
        self.env.cr.execute("""CREATE UNIQUE INDEX IF NOT EXISTS gt_dairy_collection_active_identity
            ON gt_dairy_collection (company_id,farmer_id,center_id,collection_date,shift,milk_type,quantity_basis)
            WHERE state = 'approved' OR (state IN ('draft','submitted') AND correction_of_id IS NULL)""")
        self.env.cr.execute("""CREATE UNIQUE INDEX IF NOT EXISTS gt_dairy_collection_open_correction
            ON gt_dairy_collection (correction_of_id) WHERE correction_of_id IS NOT NULL AND state IN ('draft','submitted')""")
        self.env.cr.execute("""CREATE UNIQUE INDEX IF NOT EXISTS gt_dairy_collection_source_identity
            ON gt_dairy_collection (company_id,center_id,source_type,source_reference)
            WHERE source_reference IS NOT NULL AND source_reference <> ''""")

    @api.model
    def _operator(self):
        self._require_role('operator', 'supervisor', 'manager', 'administrator')
        if not self.env.su and not self.env.user.has_group('gt_dairy_fat_snf_settlement.group_supervisor') and any(
                self.env.user.has_group('gt_dairy_fat_snf_settlement.group_' + r) for r in ('accountant', 'settlement')):
            raise AccessError(_('This role has read-only collection access.'))

    @api.model
    def _company_lock(self, companies):
        if any(c not in self.env.companies for c in companies):
            raise AccessError(_('Company is not authorized.'))
        if companies:
            self.env.cr.execute('UPDATE res_company SET write_date=write_date WHERE id IN %s', [tuple(sorted(companies.ids))])

    def _lock(self):
        self.check_access('write')
        self._company_lock(self.company_id)
        if self:
            self.env.cr.execute('UPDATE gt_dairy_collection SET write_date=write_date WHERE id IN %s', [tuple(sorted(self.ids))])
            self.invalidate_recordset()

    @api.model
    def _raw(self, vals):
        vals = dict(vals)
        if 'quantity' in vals and number(vals['quantity'], 'Quantity') <= 0:
            raise ValidationError(_('Quantity must be positive.'))
        for key in ('fat_percentage', 'snf_percentage'):
            if key in vals:
                physical_quality(vals[key] if vals[key] is not False else 0)
        if all(k in vals for k in ('fat_percentage', 'snf_percentage')):
            physical_quality(vals['fat_percentage'] or 0, vals['snf_percentage'] or 0)
        if 'source_reference' in vals:
            vals['source_reference'] = (vals['source_reference'] or '').strip() or False
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        self._operator()
        result, seen, seen_sources = [], set(), set()
        # Ignore forged context defaults for every protected field.
        safe = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_') or k[8:] in INPUTS})
        defaults = safe.default_get(list(INPUTS))
        companies = self.env['res.company'].browse(sorted({v.get('company_id') or defaults.get('company_id') or self.env.company.id for v in vals_list}))
        self._company_lock(companies)
        sequences = {c.id: self._code_sequence(c, 'collection').with_company(c) for c in companies}
        # Prefetch all masters once; do not issue one exists/read query per CSV row.
        farmers = self.env['gt.dairy.farmer'].browse(list({v.get('farmer_id') or defaults.get('farmer_id') for v in vals_list} - {False, None})).exists()
        centers = self.env['gt.dairy.center'].browse(list({v.get('center_id') or defaults.get('center_id') for v in vals_list} - {False, None})).exists()
        farmers.check_access('read'); centers.check_access('read')
        farmer_map = {r.id: r for r in farmers}
        center_map = {r.id: r for r in centers}
        for supplied in vals_list:
            if set(supplied) - INPUTS:
                raise AccessError(_('Collection lifecycle and pricing fields are server controlled.'))
            vals = defaults | dict(supplied)
            vals = self._raw(vals)
            company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
            farmer = farmer_map.get(vals.get('farmer_id'))
            center = center_map.get(vals.get('center_id'))
            if not farmer or not center:
                raise ValidationError(_('Select a farmer and collection centre.'))
            vals.update(name=sequences[company.id]._next(), company_id=company.id,
                currency_id=company.currency_id.id, partner_id=farmer.partner_id.id,
                farmer_identity={'id': farmer.id, 'code': farmer.farmer_code, 'partner_id': farmer.partner_id.id, 'name': farmer.partner_id.name},
                center_identity={'id': center.id, 'code': center.code, 'name': center.name},
                state='draft', collected_by=self.env.uid)
            if 'fat_provided' not in supplied and 'default_fat_provided' not in self.env.context:
                vals['fat_provided'] = 'fat_percentage' in supplied
            if 'snf_provided' not in supplied and 'default_snf_provided' not in self.env.context:
                vals['snf_provided'] = 'snf_percentage' in supplied
            if 'collection_date' not in supplied and 'default_collection_date' not in self.env.context:
                vals['collection_date'] = center._business_today()
            # Explicitly overwrite all protected defaults including related metadata.
            vals = {k: False for k in PROTECTED - {'currency_id', 'name', 'partner_id', 'state'}} | vals
            probe = safe.new(vals)
            probe._validate_inputs()
            key = tuple(probe[k].id if k.endswith('_id') else probe[k] for k in IDENTITY)
            source = (company.id, center.id, probe.source_type, probe.source_reference)
            if key in seen or (probe.source_reference and source in seen_sources):
                raise ValidationError(_('Duplicate collection or source reference within the requested rows.'))
            seen.add(key)
            if probe.source_reference: seen_sources.add(source)
            result.append(vals)
        # One bounded set of lookups for the complete request, followed by the
        # authoritative partial unique indexes. All writers hold the company lock.
        # A preceding cancellation may still be dirty in this transaction. Flush
        # lifecycle changes before inserting against the partial unique index.
        self.flush_model()
        candidates = self._conflicting_records(result)
        for record in candidates:
            key = tuple(record[k].id if k.endswith('_id') else record[k] for k in IDENTITY)
            source = (record.company_id.id, record.center_id.id, record.source_type, record.source_reference)
            if ((record.state == 'approved' or (record.state in ('draft', 'submitted') and not record.correction_of_id)) and key in seen) or (record.source_reference and source in seen_sources):
                raise ValidationError(_('Duplicate collection or source reference: %s', record.name))
        records = super(Collection, safe).create(result)
        return records

    @api.model
    def _conflicting_records(self, values):
        if not values: return self.browse()
        domain = [('company_id', 'in', list({v['company_id'] for v in values})),
            ('center_id', 'in', list({v['center_id'] for v in values})), '|', '&',
            ('farmer_id', 'in', list({v['farmer_id'] for v in values})),
            ('collection_date', 'in', list({v['collection_date'] for v in values})),
            ('source_reference', 'in', list({v.get('source_reference') for v in values} - {False, None, ''}))]
        records, last = self.browse(), 0
        while chunk := self.search(domain + [('id', '>', last)], order='id', limit=1000):
            records |= chunk
            last = chunk[-1].id
        return records

    def write(self, vals):
        self._operator()
        self._lock()
        if set(vals) - INPUTS:
            raise AccessError(_('Only draft business inputs may be edited.'))
        if any(r.state != 'draft' for r in self):
            raise UserError(_('Only draft collections may be edited. Use a controlled correction.'))
        if 'company_id' in vals and any(r.company_id.id != vals['company_id'] for r in self):
            raise ValidationError(_('Create a separate collection for another company.'))
        vals = self._raw(vals)
        for r in self:
            merged = {k: r[k] for k in ('quantity', 'fat_percentage', 'snf_percentage')} | vals
            self._raw(merged)
            prospective = {k: r[k].id if k.endswith('_id') else r[k] for k in INPUTS}
            prospective.update(currency_id=r.currency_id.id, partner_id=r.partner_id.id,
                correction_of_id=r.correction_of_id.id, state='draft')
            probe = self.new(prospective | vals)
            probe._validate_inputs()
            probe._duplicates(exclude=r.ids)
        result = super().write(vals)
        for r in self:
            if {'farmer_id', 'center_id'} & vals.keys():
                super(Collection, r).write({'partner_id': r.farmer_id.partner_id.id,
                    'farmer_identity': {'id': r.farmer_id.id, 'code': r.farmer_id.farmer_code, 'partner_id': r.farmer_id.partner_id.id, 'name': r.farmer_id.partner_id.name},
                    'center_identity': {'id': r.center_id.id, 'code': r.center_id.code, 'name': r.center_id.name}})
            r._validate_inputs(); r._duplicates()
        return result

    def unlink(self):
        raise UserError(_('Cancel collections with a reason to preserve the audit trail.'))

    def copy(self, default=None):
        raise UserError(_('Create a new collection or use Create Correction.'))

    def _validate_inputs(self):
        for r in self:
            r._check_company()
            if not r.farmer_id.active or not r.center_id.active or r.farmer_id.center_id != r.center_id:
                raise ValidationError(_('The farmer must be active and authorized for the active collection centre.'))
            if r.farmer_id.company_id != r.company_id or r.center_id.company_id != r.company_id:
                raise ValidationError(_('Farmer and centre must belong to the collection company.'))
            if not r.collection_date or r.collection_date > r.center_id._business_today():
                raise ValidationError(_('Collection business date cannot be empty or in the future (centre timezone).'))
            if not r.collection_datetime:
                raise ValidationError(_('Collection timestamp is required.'))
            if r.shift not in ('morning', 'evening') or r.milk_type not in dict(MILK) or r.quantity_basis not in dict(BASIS):
                raise ValidationError(_('Unsupported shift, milk type or quantity basis.'))
            r._raw({k: r[k] for k in ('quantity', 'fat_percentage', 'snf_percentage')})

    def _duplicates(self, exclude=None):
        for r in self:
            excluded_ids = (r._origin.ids or []) + (exclude or [])
            domain = [(k, '=', r[k].id if k.endswith('_id') else r[k]) for k in IDENTITY]
            domain += [('state', 'in', ACTIVE), ('id', 'not in', excluded_ids)]
            if r.correction_of_id:
                domain += [('id', '!=', r.correction_of_id.id)]
            domain += ['|', ('correction_of_id', '=', False), ('state', '=', 'approved')]
            existing = self.search(domain, limit=1)
            if existing:
                raise ValidationError(_('Duplicate collection: %s', existing.name))
            if r.source_reference:
                existing = self.search([('company_id', '=', r.company_id.id), ('center_id', '=', r.center_id.id),
                    ('source_type', '=', r.source_type), ('source_reference', '=', r.source_reference),
                    ('id', 'not in', excluded_ids)], limit=1)
                if existing:
                    raise ValidationError(_('Source reference already used by %s.', existing.name))

    def _calculate(self, pricing_cache=None):
        self.ensure_one()
        self._validate_inputs()
        result = self.env['gt.dairy.pricing']._calculate(self.company_id.id, self.center_id.id, self.milk_type,
            self.collection_date, self.quantity_basis, self.quantity,
            self.fat_percentage if self.fat_provided else None, self.snf_percentage if self.snf_provided else None, chart_cache=pricing_cache)
        chart = self.env['gt.dairy.rate.chart'].browse(result['chart_id'])
        if chart.currency_id != self.company_id.currency_id or self.currency_id != self.company_id.currency_id:
            raise ValidationError(_('Chart and collection currency must match company currency.'))
        return result | {'effective_from': str(chart.effective_from), 'effective_to': str(chart.effective_to),
            'rate_precision': chart.rate_precision, 'policy': 'gt.dairy.decimal.half_up.v1',
            'farmer_identity': self.farmer_identity, 'center_identity': self.center_identity,
            'fat_provided': self.fat_provided, 'snf_provided': self.snf_provided,
            'shift': self.shift}

    @api.depends('state', 'company_id', 'company_id.currency_id.rounding', 'center_id', 'center_id.active', 'farmer_id', 'farmer_id.active', 'farmer_id.center_id', 'collection_date', 'shift', 'milk_type',
        'quantity_basis', 'quantity', 'fat_percentage', 'snf_percentage', 'fat_provided', 'snf_provided')
    def _preview(self):
        cache = {}
        for r in self:
            r.preview_unit_rate = r.preview_gross_amount = 0
            r.preview_chart_id = False
            r.quality_exception_reason = False
            if r.state in ('approved', 'superseded'):
                r.quality_status = 'passed'
            elif r.state == 'rejected':
                r.quality_status = 'rejected'
            else:
                try:
                    result = r._calculate(cache)
                    r.preview_unit_rate = float(result['unit_rate'])
                    r.preview_gross_amount = float(result['gross_amount'])
                    r.preview_chart_id = result['chart_id']
                    r.quality_status = 'passed'
                except (ValidationError, UserError) as exc:
                    r.quality_status = 'pending' if not r.fat_provided else 'exception'
                    r.quality_exception_reason = str(exc)

    @api.depends('state', 'unit_rate', 'gross_amount', 'preview_unit_rate', 'preview_gross_amount')
    def _display_price(self):
        for r in self:
            r.display_unit_rate = r.preview_unit_rate if r.state == 'draft' else r.unit_rate
            r.display_gross_amount = r.preview_gross_amount if r.state == 'draft' else r.gross_amount

    @api.model
    def _search_quality(self, operator, value):
        # Quality depends on current historical configuration. Bound evaluation in
        # chunks; no sudo, so inaccessible collections never enter this result.
        if operator not in ('=', '!=', 'in', 'not in'):
            raise ValidationError(_('Unsupported quality search operator.'))
        expected = set(value if operator in ('in', 'not in') else [value])
        ids, last = [], 0
        # Historical approved quality is immutable and can be selected in SQL.
        # Only provisional/void entries require current configuration evaluation.
        while rows := self.search([('state', 'in', ['draft', 'submitted', 'cancelled']), ('id', '>', last)], order='id', limit=500):
            ids.extend(r.id for r in rows if r.quality_status in expected)
            last = rows[-1].id
        states = (['approved', 'superseded'] if 'passed' in expected else []) + (['rejected'] if 'rejected' in expected else [])
        domain = ['|', ('state', 'in', states), ('id', 'in', ids)]
        return ['!'] + domain if operator in ('!=', 'not in') else domain

    @api.depends('pricing_snapshot', 'submitted_snapshot')
    def _snapshot_text(self):
        for r in self:
            r.snapshot_text = json.dumps(r.pricing_snapshot or r.submitted_snapshot or {}, indent=2, ensure_ascii=False)

    @api.onchange('center_id')
    def _onchange_center(self):
        if self.center_id:
            self.collection_date = self.center_id._business_today()
            if self.farmer_id.center_id != self.center_id:
                self.farmer_id = False

    @api.onchange('farmer_id')
    def _onchange_farmer(self):
        self.partner_id = self.farmer_id.partner_id

    @api.onchange('company_id')
    def _onchange_company(self):
        self.currency_id = self.company_id.currency_id
        if self.center_id.company_id != self.company_id:
            self.center_id = False
            self.farmer_id = False

    def _event(self, old, new, reason):
        self.env['gt.dairy.audit']._event(self, old, new, reason, {
            'name': self.name, 'original': self.correction_of_id.name,
            'replacement': self.replacement_collection_id.name,
            'snapshot': self.pricing_snapshot or self.submitted_snapshot})

    def action_submit(self):
        self._operator(); self._lock()
        for r in self:
            if r.state != 'draft':
                raise UserError(_('Only drafts can be submitted.'))
            r._duplicates()
            result = r._calculate()
            super(Collection, r).write(r._pricing_values(result) | {'state': 'submitted', 'submitted_snapshot': result,
                'submitted_by': self.env.uid, 'submitted_at': fields.Datetime.now()})
            r._event('draft', 'submitted', 'Submitted for quality and pricing review')
        return True

    def _pricing_values(self, result):
        return {'rate_chart_id': result['chart_id'], 'rate_chart_reference': result['reference'],
            'rate_revision': result['revision_number'], 'pricing_method': result['pricing_method'],
            'unit_rate': float(result['unit_rate']), 'gross_amount': float(result['gross_amount'])}

    def _check_settlement_correction_allowed(self):
        if self.env['gt.dairy.settlement.line'].sudo().search_count([
                ('collection_id', 'in', self.ids), ('state', '!=', 'released')], limit=1):
            raise ValidationError(_('Release this settlement allocation before correcting the collection.'))
        return True

    def action_approve(self):
        self._require_role('supervisor', 'manager', 'administrator')
        (self | self.correction_of_id)._lock()
        with self.env.cr.savepoint():
            for r in self:
                if r.state != 'submitted':
                    raise UserError(_('Only submitted collections can be approved.'))
                result = r._calculate()
                if result != r.submitted_snapshot:
                    raise ValidationError(_('Pricing changed. Return for review and submit again.'))
                r._duplicates()
                original = r.correction_of_id
                if original:
                    if original.state != 'approved' or original.replacement_collection_id:
                        raise ValidationError(_('The original is no longer eligible for replacement.'))
                    original._check_settlement_correction_allowed()
                    super(Collection, original).write({'state': 'superseded', 'replacement_collection_id': r.id})
                    original.flush_recordset(['state'])
                    original._event('approved', 'superseded', r.correction_reason)
                now = fields.Datetime.now()
                snapshot = result | {'approved_by': self.env.uid, 'approved_at': str(now), 'collection_reference': r.name}
                r._validate_snapshot(snapshot)
                super(Collection, r).write(r._pricing_values(result) | {'state': 'approved', 'pricing_snapshot': snapshot,
                    'approved_by': self.env.uid, 'approved_at': now})
                r.flush_recordset()
                r._event('submitted', 'approved', r.correction_reason or 'Quality and pricing approved')
        return True

    def _validate_snapshot(self, snapshot):
        required = {'chart_id', 'reference', 'revision_number', 'effective_from', 'effective_to', 'quantity',
            'quantity_basis', 'business_date', 'milk_type', 'fat', 'snf', 'fat_provided', 'snf_provided',
            'currency_id', 'unit_rate', 'gross_amount', 'rounding', 'policy', 'rate_precision',
            'farmer_identity', 'center_identity', 'approved_by', 'approved_at', 'shift', 'collection_reference'}
        if not snapshot or required - snapshot.keys() or not snapshot['farmer_identity'] or not snapshot['center_identity']:
            raise ValidationError(_('Complete immutable pricing and identity evidence is required.'))
        if not snapshot.get('matrix_cell') and not snapshot.get('coefficients'):
            raise ValidationError(_('Pricing calculation evidence is missing.'))

    def _reason_action(self, operation, reason=None):
        self.ensure_one()
        if operation == 'cancel': self._operator()
        elif operation == 'correct': self._require_role('manager', 'administrator')
        else: self._require_role('supervisor', 'manager', 'administrator')
        self._lock()
        expected = {'cancel': 'draft', 'reject': 'submitted', 'return': 'submitted', 'correct': 'approved'}[operation]
        if self.state != expected:
            raise UserError(_('This action is not available in the current state.'))
        if reason is None:
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.dairy.collection.action', 'view_mode': 'form',
                'target': 'new', 'context': {'default_company_id': self.company_id.id,
                    'default_collection_id': self.id, 'default_operation': operation}}
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError(_('A documented reason is required.'))
        if operation == 'correct':
            self._check_settlement_correction_allowed()
            if self.search_count([('correction_of_id', '=', self.id), ('state', 'in', ['draft', 'submitted'])]):
                raise ValidationError(_('An open correction already exists.'))
            vals = {k: self[k].id if k.endswith('_id') else self[k] for k in INPUTS - {'source_reference', 'source_type'}}
            # Create a provisional linked draft through private ORM entry, retaining
            # original identity. The unique index excludes unapproved replacements.
            vals.update(name=self._next_code(self.company_id, 'collection'), currency_id=self.currency_id.id,
                partner_id=self.partner_id.id, farmer_identity=self.farmer_identity, center_identity=self.center_identity,
                source_type='manual', correction_of_id=self.id, correction_reason=reason.strip(),
                collected_by=self.env.uid, state='draft')
            safe = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
            new = super(Collection, safe).create(vals)
            new._event('approved', 'draft', reason.strip())
            return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': new.id, 'view_mode': 'form'}
        new_state = {'cancel': 'cancelled', 'reject': 'rejected', 'return': 'draft'}[operation]
        vals = {'state': new_state}
        if operation == 'reject':
            vals.update(rejected_by=self.env.uid, rejected_at=fields.Datetime.now(), rejection_reason=reason.strip())
        if operation == 'return':
            vals.update(submitted_snapshot=False, submitted_by=False, submitted_at=False,
                rate_chart_id=False, rate_chart_reference=False, rate_revision=0, pricing_method=False, unit_rate=0, gross_amount=0)
        super(Collection, self).write(vals)
        self._event(expected, new_state, reason.strip())
        return True

    def action_reject(self, reason=None): return self._reason_action('reject', reason)
    def action_return(self, reason=None): return self._reason_action('return', reason)
    def action_cancel(self, reason=None): return self._reason_action('cancel', reason)
    def action_correct(self, reason=None): return self._reason_action('correct', reason)

    @api.model
    def settlement_eligible(self, company_id, date_from, date_to):
        company = self.env['res.company'].browse(company_id)
        if company not in self.env.companies:
            raise AccessError(_('Company is not authorized.'))
        start, end = fields.Date.to_date(date_from), fields.Date.to_date(date_to)
        if not start or not end or start > end:
            raise ValidationError(_('Select an ordered business period.'))
        records = self.search([('company_id', '=', company.id), ('state', '=', 'approved'),
            ('replacement_collection_id', '=', False), ('collection_date', '>=', start), ('collection_date', '<=', end)])
        used = self.env['gt.dairy.settlement.line'].sudo().search([
            ('collection_id', 'in', records.ids), ('state', '!=', 'released')])
        records -= used.collection_id
        for r in records: r._validate_snapshot(r.pricing_snapshot)
        return records


class Center(models.Model):
    _inherit = 'gt.dairy.center'
    timezone = fields.Selection([(tz, tz) for tz in pytz.all_timezones], required=True, default='UTC',
        help='Business-date defaults and future-date validation use this timezone, independent of the user timezone.')

    def _business_today(self):
        self.ensure_one()
        return datetime.now(pytz.timezone(self.timezone or 'UTC')).date()

    def write(self, vals):
        self.check_access('write')
        self.env['gt.dairy.collection']._company_lock(self.company_id)
        self.invalidate_recordset()
        return super().write(vals)

    def _has_operational_use(self):
        return super()._has_operational_use() or bool(self.env['gt.dairy.collection'].sudo().search_count([('center_id', 'in', self.ids)]))


class Chart(models.Model):
    _inherit = 'gt.dairy.rate.chart'

    def _check_locked_business_usage(self):
        super()._check_locked_business_usage()
        if self.env['gt.dairy.collection'].sudo().search_count([('rate_chart_id', 'in', self.ids), ('state', 'in', ['approved', 'superseded'])]):
            raise ValidationError(_('This chart belongs to immutable collection history.'))

    def action_approve(self):
        result = super().action_approve()
        self.env['gt.dairy.collection'].invalidate_model(['quality_status', 'quality_exception_reason',
            'preview_unit_rate', 'preview_gross_amount', 'preview_chart_id'])
        return result


class Farmer(models.Model):
    _inherit = 'gt.dairy.farmer'
    approved_collection_count = fields.Integer(compute='_collection_stats')
    collection_count = fields.Integer(compute='_collection_stats')
    quality_exception_count = fields.Integer(compute='_collection_stats')
    last_approved_collection_date = fields.Date(compute='_collection_stats')

    def write(self, vals):
        self.check_access('write')
        self.env['gt.dairy.collection']._company_lock(self.company_id)
        self.invalidate_recordset()
        return super().write(vals)

    def _has_locked_usage(self):
        return bool(self.env['gt.dairy.collection'].sudo().search_count([('farmer_id', 'in', self.ids)]))

    def _collection_stats(self):
        CollectionModel = self.env['gt.dairy.collection']
        # Native form onchanges use NewId records. Query only persisted origins;
        # entirely new farmers have no operational history yet.
        origins = self._origin
        groups = CollectionModel._read_group([('farmer_id', 'in', origins.ids)], ['farmer_id', 'state'], ['__count', 'collection_date:max'])
        values = {r.id: [0, 0, False] for r in origins}
        for farmer, state, count, last in groups:
            values[farmer.id][0] += count
            if state == 'approved':
                values[farmer.id][1] += count
                values[farmer.id][2] = max(values[farmer.id][2] or last, last)
        # No per-row list queries: stats are computed for the whole farmer set.
        candidates = CollectionModel.search([('farmer_id', 'in', origins.ids), ('state', 'in', ['draft', 'submitted'])])
        exception_counts = dict.fromkeys(origins.ids, 0)
        for c in candidates:
            if c.quality_status == 'exception': exception_counts[c.farmer_id.id] += 1
        for r in self:
            origin_id = r._origin.id
            r.collection_count, r.approved_collection_count, r.last_approved_collection_date = values.get(origin_id, [0, 0, False])
            r.quality_exception_count = exception_counts.get(origin_id, 0)

    def action_collections(self, scope='all'):
        self.ensure_one(); self.check_access('read')
        if scope not in ('all', 'approved', 'exception'):
            raise ValidationError(_('Unsupported collection filter.'))
        domain = [('farmer_id', '=', self.id)]
        if scope == 'approved': domain += [('state', '=', 'approved')]
        if scope == 'exception': domain += [('quality_status', '=', 'exception')]
        return {'type': 'ir.actions.act_window', 'name': _('Milk Collections'), 'res_model': 'gt.dairy.collection',
            'view_mode': 'list,form', 'domain': domain, 'context': {'default_farmer_id': self.id, 'default_center_id': self.center_id.id, 'default_company_id': self.company_id.id}}

    def action_approved_collections(self): return self.action_collections('approved')
    def action_quality_exceptions(self): return self.action_collections('exception')
