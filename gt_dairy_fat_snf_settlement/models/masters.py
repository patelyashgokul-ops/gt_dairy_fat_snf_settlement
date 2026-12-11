# Copyright 2026 Golok Technology. License OPL-1.
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError, UserError
from .common import MILK

class Center(models.Model):
    _name = 'gt.dairy.center'
    _description = 'Dairy Collection Centre'
    _inherit = ['mail.thread', 'gt.dairy.mixin']
    _check_company_auto = True
    name = fields.Char(required=True, tracking=True)
    code = fields.Char(required=True, tracking=True, index=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    responsible_user_id = fields.Many2one('res.users', check_company=True, tracking=True)
    partner_id = fields.Many2one('res.partner', check_company=True)
    active = fields.Boolean(default=True, tracking=True)
    notes = fields.Text()
    _code_unique = models.Constraint('UNIQUE(company_id, code)', 'Centre code must be unique per company.')

    @api.model_create_multi
    def create(self, vals_list):
        self._require_role('supervisor', 'manager', 'administrator')
        clean = [self._clean(self.default_get(['name', 'code']) | dict(v)) for v in vals_list]
        if any(not v.get('name') or not v.get('code') for v in clean):
            raise ValidationError(_('A centre name and code are required.'))
        return super().create(clean)

    @api.model
    def _clean(self, vals):
        vals = dict(vals)
        for field in ('name', 'code'):
            if field in vals:
                vals[field] = (vals[field] or '').strip()
                if not vals[field]:
                    raise ValidationError(_('Name and code cannot be blank.'))
        if 'code' in vals:
            vals['code'] = vals['code'].upper()
        return vals

    def _has_operational_use(self):
        self.ensure_one()
        return bool(self.env['gt.dairy.farmer'].sudo().with_context(active_test=False).search_count([('center_id', '=', self.id)]) or
                    self.env['gt.dairy.rate.chart'].sudo().search_count([('center_id', '=', self.id)]))

    def write(self, vals):
        self._require_role('supervisor', 'manager', 'administrator')
        if 'company_id' in vals and any(c.company_id.id != vals['company_id'] and c._has_operational_use() for c in self):
            raise ValidationError(_('A used centre cannot change company.'))
        return super().write(self._clean(vals))

    def unlink(self):
        raise UserError(_('Archive collection centres to preserve history.'))

class Farmer(models.Model):
    _name = 'gt.dairy.farmer'
    _description = 'Dairy Farmer Profile'
    _inherit = ['mail.thread', 'gt.dairy.mixin']
    _rec_name = 'farmer_code'
    _check_company_auto = True
    farmer_code = fields.Char(required=True, copy=False, default='/', tracking=True, index=True)
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, ondelete='restrict', tracking=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    center_id = fields.Many2one('gt.dairy.center', required=True, check_company=True, ondelete='restrict', tracking=True)
    registration_date = fields.Date(required=True, default=fields.Date.context_today)
    milk_type = fields.Selection(MILK, required=True, default='cow', tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    notes = fields.Text()
    _code_unique = models.Constraint('UNIQUE(company_id, farmer_code)', 'Farmer code must be unique per company.')
    _partner_unique = models.Constraint('UNIQUE(company_id, partner_id)', 'A partner may have only one farmer profile per company.')

    @api.model_create_multi
    def create(self, vals_list):
        self._require_role('supervisor', 'manager', 'administrator')
        result = []
        for vals in vals_list:
            vals = dict(vals)
            company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
            if company not in self.env.companies:
                from odoo.exceptions import AccessError
                raise AccessError(_('Company is not authorized.'))
            code = (vals.get('farmer_code') or '/').strip().upper()
            vals['company_id'] = company.id
            vals['farmer_code'] = self._next_code(company, 'farmer') if code in ('', '/') else code
            result.append(vals)
        return super().create(result)

    def _has_locked_usage(self):
        """Phase 2 must extend this hook for immutable collection references."""
        return False

    def write(self, vals):
        self._require_role('supervisor', 'manager', 'administrator')
        if 'company_id' in vals and any(f.company_id.id != vals['company_id'] for f in self):
            raise ValidationError(_('Create a separate farmer profile for another company.'))
        if {'partner_id', 'center_id'} & vals.keys() and self._has_locked_usage():
            raise ValidationError(_('Historical farmer identity is locked.'))
        vals = dict(vals)
        if 'farmer_code' in vals:
            vals['farmer_code'] = (vals['farmer_code'] or '').strip().upper()
            if not vals['farmer_code']:
                raise ValidationError(_('Farmer code cannot be blank.'))
        return super().write(vals)

    def unlink(self):
        raise UserError(_('Archive farmer profiles to preserve history.'))
