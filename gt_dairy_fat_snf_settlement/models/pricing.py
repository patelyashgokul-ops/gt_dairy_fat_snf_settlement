# Copyright 2026 Golok Technology. License OPL-1.
from decimal import Decimal, ROUND_HALF_UP, DecimalException
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError, AccessError
from .common import number, MILK, BASIS, physical_quality


class Pricing(models.AbstractModel):
    _name = 'gt.dairy.pricing'
    _description = 'Historical dairy pricing service'

    @api.model
    def calculate(self, company_id, center_id, milk_type, business_date, quantity_basis, quantity, fat, snf=None):
        return self._calculate(company_id, center_id, milk_type, business_date, quantity_basis, quantity, fat, snf)

    @api.model
    def _calculate(self, company_id, center_id, milk_type, business_date, quantity_basis, quantity, fat, snf=None, chart_cache=None):
        company = self.env['res.company'].browse(company_id)
        if company not in self.env.companies:
            raise AccessError(_('Company is not authorized.'))
        center_key = ('center', center_id)
        center = chart_cache.get(center_key) if chart_cache is not None else None
        if center is None:
            center = self.env['gt.dairy.center'].browse(center_id).exists()
            center.check_access('read')
            if chart_cache is not None:
                chart_cache[center_key] = center
        if not center or center.company_id != company:
            raise ValidationError(_('Select a collection centre in the requested company.'))
        if milk_type not in dict(MILK) or quantity_basis not in dict(BASIS):
            raise ValidationError(_('Select a supported milk type and quantity basis.'))
        try:
            date = fields.Date.to_date(business_date)
        except (ValueError, TypeError):
            date = None
        if not date:
            raise ValidationError(_('A valid collection business date is required.'))
        q = number(quantity, 'Quantity')
        physical_quality(fat, snf)
        f = number(fat, 'FAT', '.01')
        s = number(snf, 'SNF', '.01') if snf is not None and snf is not False else None
        if q <= 0 or not 0 <= f <= 100 or (s is not None and (not 0 <= s <= 100 or f+s > 100)):
            raise ValidationError(_('Quantity must be positive and quality readings physically valid.'))
        key = (company.id, center.id, milk_type, quantity_basis, date)
        charts = chart_cache.get(key) if chart_cache is not None else None
        if charts is None:
            charts = self.env['gt.dairy.rate.chart'].search([('company_id', '=', company.id), ('center_id', '=', center.id), ('milk_type', '=', milk_type), ('quantity_basis', '=', quantity_basis), ('state', 'in', ['approved', 'retired']), ('effective_from', '<=', date), ('effective_to', '>=', date)])
            if chart_cache is not None:
                chart_cache[key] = charts
        if len(charts) != 1:
            raise ValidationError(_('Exactly one historically approved chart is required for this date, centre, milk type and quantity basis.'))
        c = charts
        if not number(c.fat_minimum, 'FAT', '.01') <= f <= number(c.fat_maximum, 'FAT', '.01'):
            raise ValidationError(_('FAT is outside the configured chart limits.'))
        if c.pricing_method != 'fat' and s is None:
            raise ValidationError(_('SNF is required for this pricing method.'))
        if s is not None and not number(c.snf_minimum, 'SNF', '.01') <= s <= number(c.snf_maximum, 'SNF', '.01'):
            raise ValidationError(_('SNF is outside the configured chart limits.'))
        cell = None
        cell_details = None
        coefficients = {}
        if c.pricing_method == 'matrix':
            cells = c.line_ids.filtered(lambda l: number(l.fat_from, 'FAT', '.01') <= f < number(l.fat_to, 'FAT', '.01') and number(l.snf_from, 'SNF', '.01') <= s < number(l.snf_to, 'SNF', '.01'))
            if len(cells) != 1:
                raise ValidationError(_('No exact eligible FAT/SNF matrix cell exists; upper boundaries are exclusive.'))
            cell = cells.id
            raw = number(cells.rate, 'Rate')
            cell_details = {'id': cell, 'rate': str(raw)} | {k: str(number(cells[k], k, '.01')) for k in ('fat_from', 'fat_to', 'snf_from', 'snf_to')}
        else:
            fr = number(c.fat_point_rate, 'FAT point rate')
            sr = number(c.snf_point_rate, 'SNF point rate')
            raw = f * fr
            coefficients['fat_point_rate'] = str(fr)
            if c.pricing_method == 'fat_snf':
                raw += s * sr
                coefficients['snf_point_rate'] = str(sr)
        if raw < 0:
            raise ValidationError(_('Calculated rate cannot be negative.'))
        quantum = Decimal(1).scaleb(-c.rate_precision)
        try:
            unit = raw.quantize(quantum, rounding=ROUND_HALF_UP)
            rounding = number(company.currency_id.rounding, 'Currency rounding')
            if not company.currency_id or rounding <= 0:
                raise ValidationError(_('The company requires a currency with positive rounding.'))
            gross = ((q * unit) / rounding).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * rounding
        except DecimalException as exc:
            raise ValidationError(_('Numbers exceed supported calculation precision.')) from exc
        return {'chart_id': c.id, 'reference': c.reference, 'revision_number': c.revision_number,
                'pricing_method': c.pricing_method, 'company_id': company.id, 'center_id': center.id,
                'business_date': str(date), 'milk_type': milk_type, 'quantity': str(q), 'quantity_basis': quantity_basis,
                'fat': str(f), 'snf': str(s) if s is not None else None, 'matrix_cell_id': cell,
                'matrix_cell': cell_details, 'coefficients': coefficients, 'unit_rate': str(unit), 'gross_amount': str(gross),
                'currency_id': company.currency_id.id,
                'rounding': {'measurement_quantum': '0.01', 'unit_rate_quantum': str(quantum),
                             'currency_quantum': str(rounding), 'mode': 'ROUND_HALF_UP'}}
