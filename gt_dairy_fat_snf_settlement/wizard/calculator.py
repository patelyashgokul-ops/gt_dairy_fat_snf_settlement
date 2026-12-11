# Copyright 2026 Golok Technology. License OPL-1.
import json
from odoo import _, api, fields, models
from . import __name__ as _unused
from ..models.common import MILK, BASIS, METHOD
from odoo.exceptions import AccessError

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
    snf_provided = fields.Boolean(default=True, string='SNF reading available', help='Uncheck when SNF was not measured. A measured zero is a valid explicit reading.')
    currency_id = fields.Many2one(related='company_id.currency_id')
    chart_id = fields.Many2one('gt.dairy.rate.chart', readonly=True, check_company=True)
    revision_number = fields.Integer(readonly=True)
    pricing_method = fields.Selection(METHOD, readonly=True)
    matrix_cell_id = fields.Many2one('gt.dairy.rate.line', readonly=True, check_company=True)
    unit_rate = fields.Float(readonly=True, digits=(16, 6))
    gross_amount = fields.Monetary(readonly=True)
    result_json = fields.Text(readonly=True, string='Calculation details')

    @api.onchange('company_id')
    def _onchange_company_id(self):
        self.center_id = False
        self.chart_id = False

    @api.onchange('center_id', 'milk_type', 'business_date', 'quantity_basis', 'quantity', 'fat', 'snf', 'snf_provided')
    def _clear_result(self):
        self.chart_id = False
        self.result_json = False
        self.unit_rate = self.gross_amount = 0

    def action_calculate(self):
        self.ensure_one()
        self.check_access('write')
        result = self.env['gt.dairy.pricing'].calculate(self.company_id.id, self.center_id.id, self.milk_type,
            self.business_date, self.quantity_basis, self.quantity, self.fat, self.snf if self.snf_provided else None)
        self.write({k: result[k] for k in ('chart_id', 'revision_number', 'pricing_method', 'matrix_cell_id', 'unit_rate', 'gross_amount')} | {'result_json': json.dumps(result, indent=2)})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'new'}
