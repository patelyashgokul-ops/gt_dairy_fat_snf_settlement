# Copyright 2026 Golok Technology. License OPL-1.
from odoo import fields, models
from odoo.exceptions import AccessError


class CollectionAction(models.TransientModel):
    _name = 'gt.dairy.collection.action'
    _description = 'Documented Collection Decision'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    collection_id = fields.Many2one('gt.dairy.collection', required=True, check_company=True, ondelete='cascade')
    operation = fields.Selection([(s, s.title()) for s in ('reject', 'return', 'cancel', 'correct')], required=True)
    reason = fields.Text(required=True)

    def action_apply(self):
        self.ensure_one(); self.check_access('read')
        if self.company_id not in self.env.companies or self.collection_id.company_id != self.company_id:
            raise AccessError('Company is not authorized.')
        return self.collection_id._reason_action(self.operation, self.reason)
