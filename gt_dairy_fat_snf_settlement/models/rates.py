# Copyright 2026 Golok Technology. License OPL-1.
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError, UserError, AccessError
from .common import MILK, BASIS, METHOD, number, normalize_configuration


class Chart(models.Model):
    _name = 'gt.dairy.rate.chart'
    _description = 'Dairy Rate Chart'
    _inherit = ['mail.thread', 'gt.dairy.mixin']
    _check_company_auto = True
    _order = 'effective_from desc, id desc'
    name = fields.Char(required=True, tracking=True)
    reference = fields.Char(required=True, default='/', copy=False, readonly=True, index=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    currency_id = fields.Many2one(related='company_id.currency_id', store=True)
    center_id = fields.Many2one('gt.dairy.center', required=True, check_company=True, ondelete='restrict')
    milk_type = fields.Selection(MILK, required=True, default='cow', tracking=True)
    quantity_basis = fields.Selection(BASIS, required=True, default='kg', tracking=True, help='No automatic kilogram/litre conversion.')
    pricing_method = fields.Selection(METHOD, required=True, default='fat', tracking=True)
    effective_from = fields.Date(required=True, tracking=True, help='Inclusive first business date.')
    effective_to = fields.Date(required=True, tracking=True, help='Inclusive last business date.')
    revision_number = fields.Integer(required=True, default=1, copy=False, readonly=True)
    previous_chart_id = fields.Many2one('gt.dairy.rate.chart', check_company=True, ondelete='restrict', copy=False, readonly=True)
    fat_point_rate_set = fields.Boolean(readonly=True, copy=False)
    snf_point_rate_set = fields.Boolean(readonly=True, copy=False)
    fat_point_rate = fields.Float(digits=(16, 6), tracking=True, help='Company currency per FAT percentage point per milk unit.')
    snf_point_rate = fields.Float(digits=(16, 6), tracking=True, help='Company currency per SNF percentage point per milk unit.')
    fat_minimum = fields.Float(default=0, digits=(6, 2), tracking=True)
    fat_maximum = fields.Float(default=15, digits=(6, 2), tracking=True)
    snf_minimum = fields.Float(default=0, digits=(6, 2), tracking=True)
    snf_maximum = fields.Float(default=20, digits=(6, 2), tracking=True)
    rate_precision = fields.Integer(default=4, required=True, help='Unit rate decimals (0–6), rounded half up.')
    state = fields.Selection([('draft', 'Draft'), ('approved', 'Approved'), ('retired', 'Retired')], default='draft', required=True, tracking=True, copy=False)
    approved_by = fields.Many2one('res.users', readonly=True, copy=False)
    approved_at = fields.Datetime(readonly=True, copy=False)
    approval_notes = fields.Text(help='Required reason for approval and retirement.')
    line_ids = fields.One2many('gt.dairy.rate.line', 'chart_id', copy=True)
    _reference_unique = models.Constraint('UNIQUE(company_id, reference)', 'Rate reference must be unique per company.')

    @api.model_create_multi
    def create(self, vals_list):
        self._require_role('manager', 'administrator')
        result = []
        for vals in vals_list:
            vals = self.default_get(['name', 'effective_from', 'effective_to']) | normalize_configuration(vals)
            if not (vals.get('name') or '').strip() or not vals.get('effective_from') or not vals.get('effective_to'):
                raise ValidationError(_('A name and both effective dates are required.'))
            if any(k in vals for k in ('approved_by', 'approved_at', 'previous_chart_id', 'revision_number', 'currency_id', 'fat_point_rate_set', 'snf_point_rate_set')) or vals.get('state', 'draft') != 'draft':
                raise AccessError(_('Approval and revision metadata are controlled by workflow actions.'))
            company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
            if company not in self.env.companies:
                raise AccessError(_('Company is not authorized.'))
            vals.update(fat_point_rate_set='fat_point_rate' in vals, snf_point_rate_set='snf_point_rate' in vals, company_id=company.id, state='draft', approved_by=False, approved_at=False, previous_chart_id=False, revision_number=1)
            vals['reference'] = self._next_code(company, 'chart')
            result.append(vals)
        return super().create(result)

    def _lock(self):
        # A row UPDATE, not just an advisory/search constraint: concurrent approvals
        # serialize or get PostgreSQL serialization failure under repeatable read.
        self.check_access('write')
        self.env.cr.execute('UPDATE res_company SET write_date=write_date WHERE id IN %s', [tuple(sorted(self.company_id.ids))])
        self.env.cr.execute('SELECT id FROM gt_dairy_rate_chart WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(sorted(self.ids))])
        self.invalidate_recordset()

    def write(self, vals):
        self._require_role('manager', 'administrator')
        self._lock()
        if any(key in vals and not vals[key] for key in ('name', 'effective_from', 'effective_to')):
            raise ValidationError(_('A name and both effective dates are required.'))
        if {'state', 'approved_by', 'approved_at', 'reference', 'revision_number', 'previous_chart_id', 'currency_id', 'fat_point_rate_set', 'snf_point_rate_set'} & vals.keys():
            raise AccessError(_('Use the authorized rate workflow actions.'))
        if any(c.state != 'draft' for c in self):
            raise UserError(_('Approved rate history is immutable. Create a new revision.'))
        if 'company_id' in vals and any(c.company_id.id != vals['company_id'] for c in self):
            raise ValidationError(_('Create a separate rate chart for another company.'))
        vals = normalize_configuration(vals)
        for key in ('fat_point_rate', 'snf_point_rate'):
            if key in vals:
                vals[key + '_set'] = True
        return super().write(vals)

    def unlink(self):
        self._require_role('manager', 'administrator')
        self._lock()
        if any(c.state != 'draft' for c in self):
            raise UserError(_('Historically approved charts cannot be deleted.'))
        return super().unlink()

    @api.constrains('name', 'effective_from', 'effective_to', 'fat_minimum', 'fat_maximum', 'snf_minimum', 'snf_maximum', 'fat_point_rate', 'snf_point_rate', 'rate_precision', 'line_ids')
    def _validate_configuration(self):
        for c in self:
            if not (c.name or '').strip() or not c.effective_from or not c.effective_to or c.effective_from > c.effective_to:
                raise ValidationError(_('A name and an ordered inclusive effective period are required.'))
            if not 0 <= c.rate_precision <= 6:
                raise ValidationError(_('Unit-rate precision must be between 0 and 6.'))
            for prefix in ('fat', 'snf'):
                lo = number(c[prefix + '_minimum'], prefix, '.01')
                hi = number(c[prefix + '_maximum'], prefix, '.01')
                if not 0 <= lo < hi <= 100:
                    raise ValidationError(_('Percentage domains must satisfy 0 <= minimum < maximum <= 100.'))
                if number(c[prefix + '_point_rate'], prefix) < 0:
                    raise ValidationError(_('Point rates cannot be negative.'))
            c.line_ids._validate_rectangles()

    def _check_locked_business_usage(self):
        """Phase 2 extension hook: reject revisions affecting locked collections."""
        return None

    def action_approve(self):
        self._require_role('manager', 'administrator')
        self._lock()
        for c in self:
            if c.state != 'draft':
                raise UserError(_('Only draft charts can be approved.'))
            c._check_company()
            c._validate_configuration()
            if not (c.approval_notes or '').strip():
                raise ValidationError(_('Enter an approval reason.'))
            if c.pricing_method in ('fat', 'fat_snf') and not c.fat_point_rate_set:
                raise ValidationError(_('Configure the FAT point rate explicitly; zero is permitted.'))
            if c.pricing_method == 'fat_snf' and not c.snf_point_rate_set:
                raise ValidationError(_('Configure the SNF point rate explicitly; zero is permitted.'))
            if c.pricing_method == 'matrix':
                c._validate_coverage()
            c._check_locked_business_usage()
            if self.sudo().search_count([('id', '!=', c.id), ('company_id', '=', c.company_id.id), ('center_id', '=', c.center_id.id), ('milk_type', '=', c.milk_type), ('quantity_basis', '=', c.quantity_basis), ('state', 'in', ['approved', 'retired']), ('effective_from', '<=', c.effective_to), ('effective_to', '>=', c.effective_from)]):
                raise ValidationError(_('The effective period overlaps historically approved rate history.'))
            super(Chart, c).write({'state': 'approved', 'approved_by': self.env.uid, 'approved_at': fields.Datetime.now()})
            self.env['gt.dairy.audit']._log(c, 'draft', 'approved', c.approval_notes)
        return True

    def action_retire(self, reason=None):
        self._require_role('manager', 'administrator')
        self._lock()
        if reason is None:
            self.ensure_one()
            if self.state != 'approved':
                raise UserError(_('Only approved charts can be retired.'))
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.dairy.retirement', 'view_mode': 'form', 'target': 'new', 'context': {'default_chart_id': self.id, 'default_company_id': self.company_id.id}}
        for c in self:
            if c.state != 'approved':
                raise UserError(_('Only approved charts can be retired.'))
            why = reason if isinstance(reason, str) else None
            if not (why or '').strip():
                raise ValidationError(_('A retirement reason is required.'))
            super(Chart, c).write({'state': 'retired'})
            self.env['gt.dairy.audit']._log(c, 'approved', 'retired', why)
        return True

    def copy(self, default=None):
        self.ensure_one()
        self._require_role('manager', 'administrator')
        defaults = dict(default or {})
        if {'state', 'approved_by', 'approved_at', 'revision_number', 'previous_chart_id'} & defaults.keys():
            raise AccessError(_('Revision metadata is controlled by the revision workflow.'))
        defaults.update(state='draft', approval_notes=False)
        # copy_data includes protected defaults; strip them before normal create.
        vals = self.copy_data(defaults)[0]
        for key in ('approved_by', 'approved_at', 'revision_number', 'previous_chart_id'):
            vals.pop(key, None)
        new = self.create(vals)
        super(Chart, new).write({'previous_chart_id': self.id, 'revision_number': self.revision_number + 1,
            'fat_point_rate_set': self.fat_point_rate_set or 'fat_point_rate' in (default or {}),
            'snf_point_rate_set': self.snf_point_rate_set or 'snf_point_rate' in (default or {})})
        return new

    def action_revision(self):
        new = self.copy()
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': new.id, 'view_mode': 'form', 'target': 'current'}

    def _validate_coverage(self):
        self.ensure_one()
        self.line_ids._validate_rectangles()
        # Non-overlapping rectangles contained in the domain cover it exactly
        # iff their Decimal areas sum to the domain area. This avoids an N^3 grid.
        area = sum((number(l.fat_to, 'FAT', '.01') - number(l.fat_from, 'FAT', '.01')) *
                   (number(l.snf_to, 'SNF', '.01') - number(l.snf_from, 'SNF', '.01')) for l in self.line_ids)
        domain = (number(self.fat_maximum, 'FAT', '.01') - number(self.fat_minimum, 'FAT', '.01')) * (number(self.snf_maximum, 'SNF', '.01') - number(self.snf_minimum, 'SNF', '.01'))
        if area != domain:
            raise ValidationError(_('Matrix must cover every cell of the declared domain exactly once.'))



class Line(models.Model):
    _name = 'gt.dairy.rate.line'
    _description = 'Dairy FAT/SNF Matrix Cell'
    _inherit = 'gt.dairy.mixin'
    _check_company_auto = True
    _order = 'sequence, id'
    chart_id = fields.Many2one('gt.dairy.rate.chart', required=True, ondelete='cascade', check_company=True)
    company_id = fields.Many2one(related='chart_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='chart_id.currency_id')
    fat_from = fields.Float(required=True, digits=(6, 2), help='Inclusive, normalized to 0.01 percentage point.')
    fat_to = fields.Float(required=True, digits=(6, 2), help='Exclusive upper boundary.')
    snf_from = fields.Float(required=True, digits=(6, 2))
    snf_to = fields.Float(required=True, digits=(6, 2))
    rate = fields.Float(required=True, digits=(16, 6))
    sequence = fields.Integer(default=10)

    def _editable(self, charts):
        self._require_role('manager', 'administrator')
        charts._lock()
        if any(c.state != 'draft' for c in charts):
            raise UserError(_('Matrix cells of approved or retired charts are immutable.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any({'company_id', 'currency_id'} & v.keys() for v in vals_list):
            raise AccessError(_('Matrix company and currency follow the parent chart.'))
        clean = []
        for vals in vals_list:
            vals = self.default_get(['chart_id']) | dict(vals)
            if not vals.get('chart_id'):
                raise ValidationError(_('A parent rate chart is required.'))
            if 'rate' not in vals:
                if 'default_rate' not in self.env.context:
                    raise ValidationError(_('Enter a matrix rate explicitly; zero is permitted.'))
                vals['rate'] = self.env.context['default_rate']
            clean.append(normalize_configuration(vals))
        self._editable(self.env['gt.dairy.rate.chart'].browse([v['chart_id'] for v in clean]))
        return super().create(clean)

    def write(self, vals):
        if {'company_id', 'currency_id'} & vals.keys():
            raise AccessError(_('Matrix company and currency follow the parent chart.'))
        self._editable(self.chart_id | self.env['gt.dairy.rate.chart'].browse(vals.get('chart_id', [])))
        return super().write(normalize_configuration(vals))

    def unlink(self):
        self._editable(self.chart_id)
        return super().unlink()

    @api.constrains('chart_id', 'fat_from', 'fat_to', 'snf_from', 'snf_to', 'rate')
    def _validate_rectangles(self):
        for c in self.chart_id:
            rectangles = []
            for l in c.line_ids:
                a,b,d,e = [number(l[k], k, '.01') for k in ('fat_from', 'fat_to', 'snf_from', 'snf_to')]
                if not (number(c.fat_minimum, 'FAT', '.01') <= a < b <= number(c.fat_maximum, 'FAT', '.01') and number(c.snf_minimum, 'SNF', '.01') <= d < e <= number(c.snf_maximum, 'SNF', '.01')) or number(l.rate, 'Rate') < 0:
                    raise ValidationError(_('Matrix ranges must be ordered inside the chart domain and rates nonnegative.'))
                if any(a < bb and aa < b and d < ee and dd < e for aa,bb,dd,ee in rectangles):
                    raise ValidationError(_('FAT/SNF matrix rectangles overlap.'))
                rectangles.append((a,b,d,e))
