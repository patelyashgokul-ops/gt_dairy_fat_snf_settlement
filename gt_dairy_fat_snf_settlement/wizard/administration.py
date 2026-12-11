# Copyright 2026 Golok Technology. License OPL-1.
from odoo import _, fields, models, Command
from odoo.exceptions import AccessError, ValidationError

ROLES = ['operator', 'supervisor', 'settlement', 'manager', 'accountant', 'administrator']

class Retirement(models.TransientModel):
    _name = 'gt.dairy.retirement'
    _description = 'Retire Dairy Rate Chart'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    chart_id = fields.Many2one('gt.dairy.rate.chart', required=True, check_company=True)
    reason = fields.Text(required=True)

    def action_retire(self):
        self.ensure_one()
        self.check_access('write')
        self.chart_id.action_retire(self.reason)
        return {'type': 'ir.actions.act_window_close'}

class DairyAccess(models.TransientModel):
    _name = 'gt.dairy.access'
    _description = 'Dairy Role Assignment'
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    user_id = fields.Many2one('res.users', required=True, domain=[('share', '=', False)])
    role = fields.Selection([(r, r.title()) for r in ROLES], required=True)
    remove_access = fields.Boolean(string='Remove all dairy roles')

    def action_apply(self):
        self.ensure_one()
        self.check_access('write')
        if not self.env.user.has_group('gt_dairy_fat_snf_settlement.group_administrator'):
            raise AccessError(_('Only Dairy Administrators may assign dairy roles.'))
        target = self.user_id
        target.check_access('read')
        if not target.has_group('base.group_user') or target.share or target.id == 1:
            raise ValidationError(_('Select a regular internal user.'))
        if self.company_id not in self.env.companies or not set(target.company_ids.ids) <= set(self.env.user.company_ids.ids):
            raise AccessError(_('You may manage only users whose companies are all authorized to you. Dairy roles apply to all of a user’s companies.'))
        groups = self.env['res.groups'].browse([self.env.ref('gt_dairy_fat_snf_settlement.group_'+r).id for r in ROLES])
        commands = [Command.unlink(g.id) for g in target.group_ids & groups]
        if not self.remove_access:
            commands.append(Command.link(self.env.ref('gt_dairy_fat_snf_settlement.group_'+self.role).id))
        target.sudo().write({'group_ids': commands})
        return {'type': 'ir.actions.act_window_close'}
