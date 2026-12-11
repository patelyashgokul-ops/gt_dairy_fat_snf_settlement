# Copyright 2026 Golok Technology. License OPL-1.
import json
from odoo import _, api, fields, models
from ..models.common import MILK, BASIS, METHOD, number, physical_quality
from odoo.exceptions import AccessError, ValidationError

class Calculator(models.TransientModel):
    _name = 'gt.dairy.calculator'
    _description = 'Dairy Rate Calculator'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    center_id = fields.Many2one('gt.dairy.center', required=True, check_company=True)
    milk_type = fields.Selection(MILK, required=True, default='cow')
    business_date = fields.Date(required=True, default=fields.Date.context_today)
    quantity_basis = fields.Selection(BASIS, required=True, default='kg')
    quantity = fields.Float(required=True, default=1, digits=(16, 6))
    fat = fields.Float(digits=(6, 2), required=True)
    snf = fields.Float(digits=(6, 2))
    fat_provided = fields.Boolean(default=False, string='FAT reading entered', help='Check only after entering a measured FAT value, including an explicit zero.')
    snf_provided = fields.Boolean(default=False, string='SNF reading entered', help='Uncheck when SNF was not measured. A measured zero is a valid explicit reading.')
    currency_id = fields.Many2one(related='company_id.currency_id')
    chart_id = fields.Many2one('gt.dairy.rate.chart', readonly=True, check_company=True)
    revision_number = fields.Integer(readonly=True)
    pricing_method = fields.Selection(METHOD, readonly=True)
    matrix_cell_id = fields.Many2one('gt.dairy.rate.line', readonly=True, check_company=True)
    unit_rate = fields.Float(readonly=True, digits=(16, 6))
    gross_amount = fields.Monetary(readonly=True)
    result_json = fields.Text(readonly=True, string='Calculation details')

    _result_fields = frozenset({'chart_id', 'revision_number', 'pricing_method', 'matrix_cell_id', 'unit_rate', 'gross_amount', 'result_json', 'currency_id'})

    @api.model_create_multi
    def create(self, vals_list):
        clean = []
        for vals in vals_list:
            if self._result_fields & vals.keys():
                raise AccessError(_('Calculator results can only be set by the pricing service.'))
            vals = self.default_get(['fat', 'snf', 'quantity', 'fat_provided', 'snf_provided']) | dict(vals)
            self._validate_raw_inputs(vals)
            clean.append(vals | self._empty_result())
        return super().create(clean)

    @api.model
    def _empty_result(self):
        return {'chart_id': False, 'revision_number': 0, 'pricing_method': False,
                'matrix_cell_id': False, 'unit_rate': 0, 'gross_amount': 0, 'result_json': False}

    def write(self, vals):
        if self._result_fields & vals.keys():
            raise AccessError(_('Calculator results can only be set by the pricing service.'))
        if {'fat', 'snf', 'quantity', 'fat_provided', 'snf_provided'} & vals.keys():
            for record in self:
                inputs = {k: record[k] for k in ('fat', 'snf', 'quantity', 'fat_provided', 'snf_provided')}
                self._validate_raw_inputs(inputs | vals)
        return super().write(dict(vals) | self._empty_result())

    @api.model
    def _validate_raw_inputs(self, vals):
        for field in ('fat', 'snf'):
            # An empty float widget is stored as zero; availability flags retain
            # the distinction between an unmeasured reading and explicit zero.
            value = 0 if vals.get(field) is False or vals.get(field) is None else vals[field]
            physical_quality(value)
        if vals.get('fat_provided') and vals.get('snf_provided'):
            physical_quality(vals.get('fat') or 0, vals.get('snf') or 0)
        if 'quantity' in vals and number(vals['quantity'], 'Quantity') <= 0:
            raise ValidationError(_('Quantity must be positive.'))

    @api.onchange('company_id')
    def _onchange_company_id(self):
        self.center_id = False
        self.chart_id = False

    @api.onchange('center_id', 'milk_type', 'business_date', 'quantity_basis', 'quantity', 'fat', 'snf', 'fat_provided', 'snf_provided')
    def _clear_result(self):
        self.chart_id = False
        self.result_json = False
        self.unit_rate = self.gross_amount = 0

    def action_calculate(self):
        self.ensure_one()
        self.check_access('write')
        result = self.env['gt.dairy.pricing'].calculate(self.company_id.id, self.center_id.id, self.milk_type,
            self.business_date, self.quantity_basis, self.quantity, self.fat if self.fat_provided else None, self.snf if self.snf_provided else None)
        super(Calculator, self).write({k: result[k] for k in ('chart_id', 'revision_number', 'pricing_method', 'matrix_cell_id', 'unit_rate', 'gross_amount')} | {'result_json': json.dumps(result, indent=2)})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'new'}
