# Copyright 2026 Golok Technology. License OPL-1.
import binascii
import csv
import hashlib
import io
import json
import re
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.binary import BinaryBytes
from .collection import Collection, IDENTITY, PROTECTED
from .common import number, physical_quality

REQUIRED = ('farmer_code', 'collection_date', 'shift', 'milk_type', 'quantity_basis', 'quantity', 'fat_percentage', 'snf_percentage')
OPTIONAL = ('source_reference', 'notes')
MAX_BYTES, MAX_ROWS, MAX_FIELD = 2 * 1024 * 1024, 5000, 2048


class CollectionImport(models.Model):
    _name = 'gt.dairy.collection.import'
    _description = 'Validated Milk Collection CSV Batch'
    _inherit = 'gt.dairy.mixin'
    _check_company_auto = True
    _order = 'id desc'
    name = fields.Char(required=True, readonly=True, default='/', copy=False)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    center_id = fields.Many2one('gt.dairy.center', required=True, check_company=True, ondelete='restrict', index=True)
    source_filename = fields.Char(required=True)
    source_file = fields.Binary(required=True, attachment=False, help='UTF-8 CSV, maximum 2 MiB, 5,000 rows, 2,048 characters per field.')
    source_checksum = fields.Char(readonly=True, index=True)
    imported_by = fields.Many2one('res.users', readonly=True)
    imported_at = fields.Datetime(readonly=True)
    total_rows = fields.Integer(readonly=True)
    valid_rows = fields.Integer(readonly=True)
    invalid_rows = fields.Integer(readonly=True)
    duplicate_rows = fields.Integer(readonly=True)
    created_rows = fields.Integer(readonly=True)
    state = fields.Selection([(s, label) for s, label in [('draft', 'Draft'), ('validated', 'Validated'),
        ('failed', 'Validation Failed'), ('imported', 'Imported'), ('cancelled', 'Cancelled')]], default='draft', required=True, readonly=True)
    error_summary = fields.Text(readonly=True)
    line_ids = fields.One2many('gt.dairy.collection.import.line', 'batch_id', readonly=True)
    audit_ids = fields.One2many('gt.dairy.audit', 'import_id', readonly=True)
    diagnostic_file = fields.Binary(readonly=True, attachment=False)
    diagnostic_filename = fields.Char(readonly=True, default='collection-diagnostics.csv')
    template_file = fields.Binary(compute='_template')
    template_filename = fields.Char(default='milk-collection-template.csv', readonly=True)

    @api.depends('company_id')
    def _template(self):
        data = (','.join(REQUIRED + OPTIONAL) + '\n').encode('utf-8-sig')
        for r in self: r.template_file = BinaryBytes(data)

    def _lock(self):
        self.check_access('write')
        self.env['gt.dairy.collection']._operator()
        self.env['gt.dairy.collection']._company_lock(self.company_id)
        if self:
            self.env.cr.execute('UPDATE gt_dairy_collection_import SET write_date=write_date WHERE id IN %s', [tuple(sorted(self.ids))])
            self.invalidate_recordset()
            self.line_ids.invalidate_recordset()

    @api.model_create_multi
    def create(self, vals_list):
        self.env['gt.dairy.collection']._operator()
        clean = []
        allowed = {'company_id', 'center_id', 'source_filename', 'source_file'}
        safe = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_') or k[8:] in allowed})
        for v in vals_list:
            if set(v) - allowed: raise AccessError(_('Import metadata is server controlled.'))
            vals = safe.default_get(list(allowed)) | dict(v)
            vals = self._file_values(vals)
            company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
            self.env['gt.dairy.collection']._company_lock(company)
            vals.update(name=self._next_code(company, 'import'), company_id=company.id, state='draft')
            clean.append(vals)
        records = super(CollectionImport, safe).create(clean)
        records._configuration()
        return records

    def _configuration(self):
        self._check_company()
        for r in self:
            r.center_id.check_access('read')
            if not r.center_id.active or r.center_id.company_id != r.company_id:
                raise ValidationError(_('Select an active centre in the batch company.'))

    def write(self, vals):
        self._lock()
        if set(vals) - {'center_id', 'source_filename', 'source_file'}:
            raise AccessError(_('Import lifecycle, company and staging are server controlled.'))
        if any(r.state not in ('draft', 'validated', 'failed') for r in self):
            raise UserError(_('Imported or cancelled batches are immutable.'))
        vals = self._file_values(vals)
        self.line_ids._remove()
        result = super().write(vals | {'state': 'draft', 'source_checksum': False, 'error_summary': False,
            'total_rows': 0, 'valid_rows': 0, 'invalid_rows': 0, 'duplicate_rows': 0, 'diagnostic_file': False})
        self._configuration()
        return result

    def unlink(self):
        raise UserError(_('Cancel import batches to retain audit evidence.'))

    def copy(self, default=None):
        raise UserError(_('Upload a new batch explicitly.'))

    @api.model
    def _file_values(self, vals):
        vals = dict(vals)
        if 'source_file' in vals:
            incoming = vals['source_file']
            encoded = incoming.get('content') if isinstance(incoming, dict) else incoming
            if isinstance(encoded, str) and len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
                raise ValidationError(_('Upload a nonempty CSV file of at most 2 MiB.'))
            try:
                binary = self._fields['source_file'].convert_to_cache(vals['source_file'], self)
                if not binary or binary.size > MAX_BYTES:
                    raise ValidationError(_('Upload a nonempty CSV file of at most 2 MiB.'))
                vals['source_file'] = binary
            except (ValueError, TypeError, binascii.Error):
                raise ValidationError(_('Invalid encoded upload.')) from None
        return vals

    def _parse(self):
        self.ensure_one()
        try:
            if self.source_file.size > MAX_BYTES:
                raise ValidationError(_('CSV exceeds the 2 MiB upload limit.'))
            raw = self.source_file.content
            if len(raw) > MAX_BYTES: raise ValidationError(_('CSV exceeds the 2 MiB upload limit.'))
            content = raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
            if '\x00' in content: raise ValidationError(_('NUL characters are prohibited.'))
            reader = csv.reader(io.StringIO(content, newline=''), strict=True)
            headers = next(reader, [])
            if len(set(headers)) != len(headers) or not set(REQUIRED) <= set(headers) or set(headers) - set(REQUIRED + OPTIONAL):
                raise ValidationError(_('CSV requires unique documented headers, without company overrides.'))
            rows = []
            for n, row in enumerate(reader, 2):
                if n > MAX_ROWS + 1: raise ValidationError(_('CSV exceeds the 5,000-row limit.'))
                if len(row) != len(headers):
                    rows.append((n, {}, _('Malformed row: column count differs from header.')))
                elif any(len(v) > MAX_FIELD for v in row):
                    rows.append((n, {}, _('Field exceeds 2,048 characters.')))
                else: rows.append((n, dict(zip(headers, row)), False))
            if not rows: raise ValidationError(_('CSV contains no data rows.'))
            # Canonical parsed representation ignores BOM, newline and column order.
            normalized = json.dumps([sorted(v.items()) if not error else [n, error] for n, v, error in rows], ensure_ascii=False, separators=(',', ':'))
            return rows, hashlib.sha256(normalized.encode('utf-8')).hexdigest()
        except (UnicodeDecodeError, binascii.Error, csv.Error, ValueError) as exc:
            raise ValidationError(_('Malformed CSV or invalid UTF-8 encoding: %s', str(exc))) from None

    def _normalized(self, raw, farmers):
        # Validate exact CSV decimals before float conversion can underflow or
        # round a physically invalid negative/summed reading into valid values.
        fat = number(raw['fat_percentage'].strip(), 'FAT') if raw['fat_percentage'].strip() else None
        snf = number(raw['snf_percentage'].strip(), 'SNF') if raw['snf_percentage'].strip() else None
        if fat is not None: physical_quality(fat, snf)
        elif snf is not None: physical_quality(snf)
        code = raw['farmer_code'].strip().upper()
        farmer = farmers.get(code)
        if not farmer: raise ValidationError(_('Unknown farmer code: %s', code))
        date = raw['collection_date'].strip()
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
            raise ValidationError(_('Date must use YYYY-MM-DD.'))
        try: fields.Date.to_date(date)
        except ValueError: raise ValidationError(_('Invalid calendar date.')) from None
        vals = {'company_id': self.company_id.id, 'center_id': self.center_id.id, 'farmer_id': farmer.id,
            'collection_date': date, 'collection_datetime': str(fields.Datetime.now()),
            'source_type': 'csv', 'source_reference': raw.get('source_reference', '').strip() or False,
            'notes': raw.get('notes', ''), 'currency_id': self.company_id.currency_id.id,
            'partner_id': farmer.partner_id.id,
            'farmer_identity': {'id': farmer.id, 'code': farmer.farmer_code, 'partner_id': farmer.partner_id.id, 'name': farmer.partner_id.name},
            'center_identity': {'id': self.center_id.id, 'code': self.center_id.code, 'name': self.center_id.name}}
        for k in ('shift', 'milk_type', 'quantity_basis'): vals[k] = raw[k].strip().lower()
        for k in ('quantity', 'fat_percentage', 'snf_percentage'):
            text = raw[k].strip()
            if k != 'quantity': vals['fat_provided' if k == 'fat_percentage' else 'snf_provided'] = bool(text)
            if text:
                if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)', text):
                    raise ValidationError(_('Use finite decimal numbers with a period: %s', k))
                vals[k] = float(number(text, k))
            elif k == 'quantity': raise ValidationError(_('Quantity is required.'))
        return self.env['gt.dairy.collection']._raw(vals)

    def _validate_rows(self, rows):
        codes = {raw.get('farmer_code', '').strip().upper() for _, raw, _ in rows}
        farmers = {f.farmer_code: f for f in self.env['gt.dairy.farmer'].search([
            ('company_id', '=', self.company_id.id), ('farmer_code', 'in', list(codes))])}
        dates = set()
        for row_number, raw, parse_error in rows:
            try:
                if date := fields.Date.to_date(raw.get('collection_date', '').strip()): dates.add(str(date))
            except (ValueError, TypeError): pass
        source_refs = {raw.get('source_reference', '').strip() for _, raw, _ in rows} - {''}
        CollectionModel = self.env['gt.dairy.collection']
        domain = [('company_id', '=', self.company_id.id), ('center_id', '=', self.center_id.id), '|', '&',
            ('farmer_id', 'in', [f.id for f in farmers.values()]), ('collection_date', 'in', list(dates)), '&',
            ('source_type', '=', 'csv'), ('source_reference', 'in', list(source_refs))]
        existing, last = CollectionModel.browse(), 0
        while chunk := CollectionModel.search(domain + [('id', '>', last)], order='id', limit=1000):
            existing |= chunk
            last = chunk[-1].id
        keys, sources = {}, {}
        for r in existing:
            if r.state == 'approved' or (r.state in ('draft', 'submitted') and not r.correction_of_id):
                key = tuple(str(r[k].id if k.endswith('_id') else r[k]) for k in IDENTITY)
                keys[key] = r.name
            if r.source_type == 'csv' and r.source_reference: sources[r.source_reference] = r.name
        seen, seen_sources, cache, results = set(), set(), {}, []
        for n, raw, error in rows:
            vals, duplicate, calculation = {}, False, {}
            try:
                if error: raise ValidationError(error)
                vals = self._normalized(raw, farmers)
                key = tuple(str(vals[k]) for k in IDENTITY)
                source = vals['source_reference']
                duplicate = key in keys or key in seen or bool(source and (source in sources or source in seen_sources))
                seen.add(key)
                if source: seen_sources.add(source)
                if duplicate:
                    raise ValidationError(_('Duplicate collection or source reference: %s', keys.get(key) or sources.get(source) or _('another uploaded row')))
                probe = self.env['gt.dairy.collection'].new(vals)
                calculation = probe._calculate(cache)
                status, message = 'valid', ''
            except (ValidationError, UserError, AccessError) as exc:
                status, message = ('duplicate' if duplicate else 'invalid'), str(exc)
            results.append({'batch_id': self.id, 'row_number': n, 'raw_values': raw,
                'normalized_values': vals, 'calculation': calculation, 'validation_status': status,
                'validation_messages': message, 'duplicate_information': message if duplicate else False})
        return results

    def _diagnostics(self, lines):
        out = io.StringIO(newline=''); writer = csv.writer(out)
        writer.writerow(['row', 'status', 'message', 'farmer_code'])
        def safe(value):
            text = str(value)
            return "'" + text if text.lstrip().startswith(('=', '+', '-', '@', '\t', '\r', '\n')) else text
        for v in lines:
            writer.writerow([v['row_number'], v['validation_status'], safe(v['validation_messages']), safe(v['raw_values'].get('farmer_code', ''))])
        return BinaryBytes(out.getvalue().encode('utf-8-sig'))

    def _store_validation(self, results, checksum=False, error=False):
        self.line_ids._remove()
        if results: self.env['gt.dairy.collection.import.line']._stage(results)
        valid = sum(v['validation_status'] == 'valid' for v in results)
        duplicates = sum(v['validation_status'] == 'duplicate' for v in results)
        super(CollectionImport, self).write({'state': 'validated' if results and valid == len(results) and not error else 'failed',
            'source_checksum': checksum, 'total_rows': len(results), 'valid_rows': valid,
            'invalid_rows': len(results) - valid - duplicates, 'duplicate_rows': duplicates,
            'created_rows': 0, 'error_summary': error or '\n'.join('%s: %s' % (v['row_number'], v['validation_messages']) for v in results if v['validation_messages'])[:16000],
            'diagnostic_file': self._diagnostics(results)})

    def action_validate(self):
        self.ensure_one(); self._lock()
        if self.state not in ('draft', 'validated', 'failed'):
            raise UserError(_('Only unimported batches may be validated.'))
        old = self.state
        try:
            self._configuration()
            rows, checksum = self._parse()
            repeated = self.search([('id', '!=', self.id), ('company_id', '=', self.company_id.id), ('center_id', '=', self.center_id.id),
                ('source_checksum', '=', checksum), ('state', '=', 'imported')], limit=1)
            results = self._validate_rows(rows)
            self._store_validation(results, checksum, _('File already imported as %s.', repeated.name) if repeated else False)
        except (ValidationError, UserError) as exc:
            self._store_validation([], error=str(exc))
        self.env['gt.dairy.audit']._event(self, old, self.state, 'CSV validation', {'total': self.total_rows, 'valid': self.valid_rows, 'duplicates': self.duplicate_rows})
        return True

    def action_confirm(self):
        self.ensure_one(); self._lock()
        if self.state != 'validated': raise UserError(_('Validate every row successfully before importing.'))
        # Validation is persisted outside the creation savepoint. Business failures
        # return normally so row diagnostics survive the RPC transaction commit.
        self.action_validate()
        if self.state != 'validated': return True
        try:
            with self.env.cr.savepoint():
                vals_list = [{k: v for k, v in line.normalized_values.items() if k not in PROTECTED} for line in self.line_ids]
                collections = self.env['gt.dairy.collection'].create(vals_list)
                super(Collection, collections).write({'import_batch_id': self.id})
                for line, record in zip(self.line_ids, collections): line._link(record)
                super(CollectionImport, self).write({'state': 'imported', 'created_rows': len(collections),
                    'imported_by': self.env.uid, 'imported_at': fields.Datetime.now()})
                self.env['gt.dairy.audit']._event(self, 'validated', 'imported', 'CSV import completed', {'created_rows': len(collections), 'checksum': self.source_checksum})
        except (ValidationError, UserError, AccessError) as exc:
            super(CollectionImport, self).write({'state': 'failed', 'created_rows': 0, 'error_summary': str(exc)})
        return True

    def action_cancel(self):
        self._lock()
        for r in self:
            if r.state == 'imported': raise UserError(_('Imported batches cannot be cancelled.'))
            super(CollectionImport, r).write({'state': 'cancelled'})
        return True


class ImportLine(models.Model):
    _name = 'gt.dairy.collection.import.line'
    _description = 'Protected CSV Staging Row'
    _check_company_auto = True
    _order = 'row_number, id'
    batch_id = fields.Many2one('gt.dairy.collection.import', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='batch_id.company_id', store=True, index=True)
    row_number = fields.Integer(required=True)
    raw_values = fields.Json(readonly=True)
    normalized_values = fields.Json(readonly=True)
    calculation = fields.Json(readonly=True)
    validation_status = fields.Selection([(s, s.title()) for s in ('valid', 'invalid', 'duplicate')], readonly=True)
    validation_messages = fields.Text(readonly=True)
    duplicate_information = fields.Text(readonly=True)
    collection_id = fields.Many2one('gt.dairy.collection', readonly=True, check_company=True, ondelete='restrict')

    @api.model_create_multi
    def create(self, vals_list): raise AccessError(_('Staging rows are generated by batch validation.'))
    def write(self, vals): raise AccessError(_('Re-upload the file to change staged input and invalidate validation.'))
    def unlink(self): raise AccessError(_('Staging rows are protected.'))
    @api.model
    def _stage(self, vals_list):
        safe = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        return super(ImportLine, safe).create(vals_list)
    def _remove(self): return super().unlink()
    def _link(self, record): return super().write({'collection_id': record.id})
