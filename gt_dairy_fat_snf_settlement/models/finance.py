# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .common import number

PREFIX = 'gt_dairy_fat_snf_settlement.group_'
FIN = ','.join(PREFIX + role for role in ('manager', 'settlement', 'accountant'))
SOURCE = 'gt.dairy.recovery.source'
ADV = 'gt.dairy.advance'
ADJ = 'gt.dairy.adjustment'
CAT = ADJ + '.category'
DOC = 'gt.dairy.finance.document'
LINK = {SOURCE: 'source_id', ADV: 'advance_id', ADJ: 'adjustment_id'}
KINDS = [('advance', 'Advance Recovery'), ('feed', 'Animal Feed Recovery'),
         ('other', 'Other Receivable Recovery')]
TYPES = [('deduction', 'Deduction'), ('bonus', 'Bonus')]
STATES = [('draft', 'Draft'), ('submitted', 'Submitted'), ('approved', 'Approved'),
          ('rejected', 'Rejected'), ('cancelled', 'Cancelled')]


def clean(record):
    return record.with_context({
        'allowed_company_ids': record.env.companies.ids, 'lang': record.env.lang,
        'tracking_disable': True, 'mail_activity_quick_update': True})


def normalized(value):
    value = ' '.join((value or '').split()).upper()
    if not value:
        raise ValidationError(_('A nonempty reference is required.'))
    return value


def guard(env, company):
    company.ensure_one()
    env['gt.dairy.collection']._company_lock(company)


class Category(models.Model):
    _name = CAT
    _description = 'Dairy adjustment category'
    _inherit = 'gt.dairy.mixin'
    _order = 'sequence, name'
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    name = fields.Char(required=True)
    code = fields.Char(required=True)
    adjustment_type = fields.Selection(TYPES, required=True)
    recovery_type = fields.Selection(KINDS)
    description = fields.Text()
    requires_evidence = fields.Boolean(default=True, readonly=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    _unique_code = models.Constraint('UNIQUE(company_id, code)', 'Duplicate company category code.')

    @api.constrains('name', 'adjustment_type', 'recovery_type', 'requires_evidence')
    def _validate(self):
        for r in self:
            if not r.name.strip() or not r.requires_evidence or bool(r.recovery_type) != (r.adjustment_type == 'deduction'):
                raise ValidationError(_('Enter a name, require evidence and specify recovery only for deductions.'))

    @api.model_create_multi
    def create(self, vals_list):
        return super(Category, clean(self)).create([dict(v, code=normalized(v.get('code'))) for v in vals_list])

    def write(self, vals):
        self.check_access('write')
        for c in self.company_id.sorted('id'):
            guard(self.env, c)
        if 'company_id' in vals or (set(vals) - {'sequence', 'active'} and
                self.env[ADJ].sudo().search_count([('category_id', 'in', self.ids)])):
            raise ValidationError(_('Archive used categories and create a new category.'))
        if 'code' in vals:
            vals = dict(vals, code=normalized(vals['code']))
        return super().write(vals)

    @api.model
    def action_defaults(self):
        self._require_role('administrator')
        guard(self.env, self.env.company)
        existing = self.with_context(active_test=False).search([('company_id', '=', self.env.company.id)]).mapped('code')
        for code, name in KINDS + [('quality', 'Milk Quality Bonus'), ('loyalty', 'Farmer Loyalty Bonus'),
                                   ('seasonal', 'Seasonal Incentive'), ('bonus', 'Other Approved Bonus')]:
            if code.upper() not in existing:
                recovery = code if code in dict(KINDS) else False
                self.create(dict(name=name, code=code, adjustment_type='deduction' if recovery else 'bonus',
                                 recovery_type=recovery))
        return {'type': 'ir.actions.client', 'tag': 'reload'}


class Finance(models.AbstractModel):
    _name = 'gt.dairy.finance'
    _description = 'Dairy financial record'
    _inherit = ['gt.dairy.mixin', 'mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'id desc'
    name = fields.Char(required=True, readonly=True, index=True, default='/')
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    currency_id = fields.Many2one('res.currency', required=True, readonly=True, default=lambda s: s.env.company.currency_id)
    farmer_id = fields.Many2one('gt.dairy.farmer', required=True, check_company=True, ondelete='restrict', index=True)
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, readonly=True, ondelete='restrict')
    center_id = fields.Many2one('gt.dairy.center', required=True, check_company=True, readonly=True, index=True)
    notes = fields.Text()
    cancellation_reason = fields.Text(readonly=True)
    _unique_name = models.Constraint('UNIQUE(company_id, name)', 'Duplicate financial sequence.')

    @api.onchange('farmer_id')
    def _farmer_defaults(self):
        self.center_id = self.farmer_id.center_id
        self.partner_id = self.farmer_id.partner_id
        self.currency_id = self.company_id.currency_id

    def _lock(self):
        self.ensure_one()
        self.check_access('write')
        guard(self.env, self.company_id)
        self.invalidate_recordset()
        source = self if self._name == SOURCE else self.recovery_source_id
        if source:
            source.check_access('read')
            source.invalidate_recordset()
            if source.state == 'verified' or self._name == SOURCE:
                line = source.sudo().source_move_line_id
                line.flush_recordset()
                self.env.cr.execute('SELECT id FROM account_move_line WHERE id=%s FOR UPDATE', [line.id])
                line.invalidate_recordset()
                line.move_id.invalidate_recordset()

    def _draft(self):
        self._lock()
        if self.state != 'draft':
            raise AccessError(_('Only drafts may be edited.'))

    def _prepare(self, vals, company):
        vals = dict(vals)
        if set(vals) - self._inputs:
            raise AccessError(_('Workflow and derived fields are protected.'))
        for key in ('external_reference', 'disbursement_reference', 'source_reference'):
            if key in vals:
                vals[key] = normalized(vals[key])
        for key in ('advance_amount', 'amount'):
            if key in vals:
                amount = number(vals[key], key)
                if amount <= 0 or amount > 10**14 or number(company.currency_id.round(float(amount)), key) != amount:
                    raise ValidationError(_('Use a positive amount at company currency precision.'))
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        return self._create_records(vals_list)

    def _create_records(self, vals_list, original=None):
        self.check_access('create')
        prepared = []
        for raw in vals_list:
            vals = dict(raw)
            company = self.env['res.company'].browse(vals.pop('company_id', self.env.company.id))
            guard(self.env, company)
            farmer = self.env['gt.dairy.farmer'].browse(vals.pop('farmer_id', False))
            farmer.check_access('read')
            if not farmer or farmer.company_id != company:
                raise ValidationError(_('Select a farmer in this company.'))
            vals = self._prepare(vals, company)
            vals.update(state='draft', company_id=company.id, farmer_id=farmer.id, partner_id=farmer.partner_id.id,
                        center_id=farmer.center_id.id, currency_id=company.currency_id.id,
                        name=self._next_code(company, LINK[self._name][:-3]))
            if self._name != SOURCE:
                vals['requested_by'] = self.env.uid
            if original:
                vals['correction_of_id'] = original.id
            prepared.append(vals)
        records = super(Finance, clean(self)).create(prepared)
        for r in records:
            r._validate()
            if r._name == SOURCE:
                r._todo('Verify receivable', 'accountant')
        return records

    def write(self, vals):
        for r in self:
            r._draft()
            super(Finance, clean(r)).write(r._prepare(vals, r.company_id))
            r._validate()
        return True

    def unlink(self):
        raise AccessError(_('Keep financial history. Cancel the draft instead.'))

    def copy(self, default=None):
        raise AccessError(_('Use the correction workflow.'))

    def _validate(self, final=False):
        f = self.farmer_id
        if (not f.active or not f.center_id.active or not f.partner_id.active or self.company_id != f.company_id
                or f.center_id != self.center_id or self.partner_id != f.partner_id
                or self.currency_id != self.company_id.currency_id):
            raise ValidationError(_('Farmer, partner, centre and currency must be current and eligible.'))
        if final and not self[self._documents]:
            raise ValidationError(_('Attach supporting evidence before proceeding.'))

    def _todo(self, title=False, role='manager'):
        safe = clean(self.sudo())
        todo = self.env.ref('mail.mail_activity_data_todo')
        tasks = safe.activity_ids.filtered(lambda a: a.automated and a.activity_type_id == todo)
        if title:
            users = self.env.ref(PREFIX + role).sudo().all_user_ids
            for user in users.sorted('id'):
                if user.active and not user.share and self.company_id in user.company_ids:
                    if self._name != SOURCE and user in (self.requested_by, self.submitted_by):
                        continue
                    if role == 'accountant':
                        item = safe.source_move_line_id.with_user(user).with_context(allowed_company_ids=self.company_id.ids)
                        if not item.has_access('read'):
                            continue
                    if len(tasks) == 1 and tasks.user_id == user and tasks.summary == title:
                        return
                    tasks.unlink()
                    safe.activity_schedule('mail.mail_activity_data_todo', summary=title, user_id=user.id)
                    return
        tasks.unlink()

    def _transition(self, state, reason, **values):
        old = self.state
        super(Finance, clean(self)).write(dict(values, state=state))
        if self._name == ADJ and 'approved' in (old, state):
            # A different manager can cancel a bonus cached by the officer's
            # private transient preview in this same transaction.
            self.env['gt.dairy.finance.preview'].invalidate_model(
                ['gross', 'bonuses', 'earnings', 'deductions', 'net', 'shortfall'])
        self._todo()
        self.env['gt.dairy.audit']._financial(self, old, reason)
        return True

    def action_cancel(self, reason=None):
        self._lock()
        if self.state == 'approved' and self._name == ADJ:
            self._require_role('manager')
            if self._allocated():
                raise ValidationError(_('Use settlement reversal for allocated adjustments.'))
        elif self.state != 'draft':
            raise ValidationError(_('Cancellation is unavailable.'))
        if reason is None:
            return self._dialog('cancel')
        if not reason.strip():
            raise ValidationError(_('Enter the cancellation reason.'))
        result = self._transition('cancelled', reason, cancellation_reason=reason)
        if self._name == ADJ and self.recovery_source_id:
            self.recovery_source_id._monitor()
        return result

    def _dialog(self, operation):
        return dict(type='ir.actions.act_window', res_model='gt.dairy.finance.reason', target='new',
                    views=[(False, 'form')], context={'default_operation': operation,
                    'default_record_id': self.id, 'default_record_model': self._name})



