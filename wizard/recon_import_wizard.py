import base64
import csv
import io
import re
from decimal import Decimal

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.vivo_stock_count.models.recon_report import SUBMITTED_STATES


class VivoCountReconImportWizard(models.TransientModel):
    """Upload an edited Recon Report, preview a diff, apply corrected counts.

    Safety: the upload NEVER writes on import — it parses into transient preview
    lines. Nothing changes until Apply, which snapshots first (uploaded file +
    pre-apply counts as session attachments, timestamped, never overwritten).
    No inventory posting, no product creation.
    """

    _name = "vivo.count.recon.import.wizard"
    _description = "Recon Report Import Review"

    session_id = fields.Many2one(
        "vivo.count.session", required=True, readonly=True, ondelete="cascade"
    )
    upload_file = fields.Binary(string="Edited Recon Report", required=True)
    filename = fields.Char()
    state = fields.Selection(
        [("upload", "Upload"), ("preview", "Preview")], default="upload"
    )
    line_ids = fields.One2many(
        "vivo.count.recon.import.line", "wizard_id", string="Rows"
    )
    n_unchanged = fields.Integer(readonly=True)
    n_changed = fields.Integer(readonly=True)
    n_attention = fields.Integer(readonly=True)

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def _norm_text(v):
        """Cell -> plain string, undoing Excel's numeric mangling of barcodes
        (float/scientific-notation -> digits). Deterministic; never invents
        digits — a non-exact match is left UNMATCHED by the caller."""
        if v is None:
            return ""
        if isinstance(v, float):
            return str(int(v)) if v.is_integer() else repr(v)
        s = str(v).strip()
        if re.fullmatch(r"[0-9]+(\.[0-9]+)?[eE]\+?[0-9]+", s):
            try:
                d = Decimal(s)
                if d == d.to_integral_value():
                    s = str(int(d))
            except Exception:
                pass
        return s

    def _session_lines(self, product):
        return self.env["vivo.count.line"].search(
            [
                ("section_id.session_id", "=", self.session_id.id),
                ("product_id", "=", product.id),
                ("section_id.state", "in", list(SUBMITTED_STATES)),
            ]
        )

    def _all_session_lines(self):
        return self.env["vivo.count.line"].search(
            [
                ("section_id.session_id", "=", self.session_id.id),
                ("section_id.state", "in", list(SUBMITTED_STATES)),
            ]
        )

    def _match(self, sku, barcode_raw):
        """Return (product, reason). Matched requires a product whose
        default_code AND barcode both agree with the row; else UNMATCHED."""
        bc = self._norm_text(barcode_raw)
        prod = (
            self.env["product.product"].search([("default_code", "=", sku)], limit=1)
            if sku
            else self.env["product.product"].browse()
        )
        if not prod:
            return False, _("SKU not found")
        if not (prod.barcode and self._norm_text(prod.barcode) == bc):
            return False, _("SKU and barcode disagree")
        if not self._session_lines(prod):
            return False, _("Not counted in this session")
        return prod, ""

    def _parse(self):
        data = base64.b64decode(self.upload_file or b"")
        name = (self.filename or "").lower()
        if name.endswith(".csv"):
            text = data.decode("utf-8-sig", errors="replace")
            rows = list(csv.reader(io.StringIO(text)))
        elif name.endswith(".xlsx"):
            try:
                from openpyxl import load_workbook
            except ImportError:
                raise UserError(_("openpyxl is required to read .xlsx files."))
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            rows = [list(r) for r in wb.active.iter_rows(values_only=True)]
        else:
            raise UserError(_("Upload a .xlsx or .csv file."))
        if not rows:
            return []
        header = [self._norm_text(h).lower() for h in rows[0]]

        def col(*names):
            for i, h in enumerate(header):
                if any(n in h for n in names):
                    return i
            return None

        i_sku = col("default_code", "sku", "internal reference", "reference")
        i_bc = col("barcode")
        i_qty = col("counted")
        if i_sku is None or i_bc is None or i_qty is None:
            raise UserError(
                _("File must have SKU, Barcode and Counted Qty columns.")
            )
        out = []
        for r in rows[1:]:
            cell = lambda i: r[i] if i is not None and i < len(r) else ""
            sku = self._norm_text(cell(i_sku))
            m = re.match(r"\[(.+?)\]", sku)  # "[CODE] Name" export -> CODE
            if m:
                sku = m.group(1)
            raw_bc = cell(i_bc)
            try:
                qty = float(cell(i_qty)) if cell(i_qty) not in (None, "") else 0.0
            except (TypeError, ValueError):
                qty = 0.0
            if not sku and not self._norm_text(raw_bc):
                continue
            out.append((sku, raw_bc, qty))
        return out

    # ---- actions ---------------------------------------------------------
    def action_preview(self):
        self.ensure_one()
        if not self.upload_file:
            raise UserError(_("Upload a file first."))
        rows = self._parse()
        self.line_ids.unlink()
        cmds, nu, nc, na = [], 0, 0, 0
        for sku, raw_bc, qty in rows:
            sci = bool(re.search(r"[eE]\+?[0-9]", str(raw_bc or "")))
            prod, reason = self._match(sku, raw_bc)
            if not prod:
                na += 1
                if sci:
                    reason = _("Barcode looks corrupted (scientific notation); ") + reason
                cmds.append((0, 0, {
                    "sku": sku, "barcode": self._norm_text(raw_bc),
                    "new_qty": qty, "status": "attention", "reason": reason,
                }))
                continue
            old = sum(self._session_lines(prod).mapped("counted_qty"))
            changed = abs((qty or 0.0) - old) > 1e-6
            nc, nu = (nc + 1, nu) if changed else (nc, nu + 1)
            cmds.append((0, 0, {
                "product_id": prod.id, "sku": sku,
                "barcode": self._norm_text(raw_bc),
                "old_qty": old, "new_qty": qty,
                "status": "changed" if changed else "unchanged",
                "apply": changed,
            }))
        self.write({
            "line_ids": cmds, "n_unchanged": nu, "n_changed": nc,
            "n_attention": na, "state": "preview",
        })
        return self._reopen()

    def action_apply(self):
        self.ensure_one()
        if self.state != "preview":
            raise UserError(_("Preview the file before applying."))
        self._snapshot()  # SNAPSHOT FIRST — reversible, never overwritten
        applied = 0
        touched_sections = self.env["vivo.count.section"].browse()
        for line in self.line_ids.filtered(
            lambda l: l.status == "changed" and l.apply and l.product_id
        ):
            lines = self._session_lines(line.product_id).sorted(
                key=lambda l: l.counted_qty or 0.0, reverse=True
            )
            if not lines:
                continue
            # Corrected total is authoritative at product level: put it on the
            # primary (largest) rack line, zero the rest so the merged count
            # equals the corrected value.
            lines[0].counted_qty = line.new_qty
            (lines - lines[0]).write({"counted_qty": 0.0})
            touched_sections |= lines.mapped("section_id")
            applied += 1
        if touched_sections:
            touched_sections.env.flush_all()
            touched_sections.invalidate_recordset(["scan_total_qty"])
            for sec in touched_sections:
                sec.physical_total_qty = sec.scan_total_qty
        self.session_id.message_post(
            body=_("Recon import applied by %(u)s — %(n)s corrected line(s); "
                   "%(a)s row(s) flagged for attention.")
            % {"u": self.env.user.name, "n": applied, "a": self.n_attention}
        )
        return {"type": "ir.actions.act_window_close"}

    def _snapshot(self):
        Att = self.env["ir.attachment"].sudo()
        stamp = re.sub(r"[^0-9]", "", fields.Datetime.to_string(fields.Datetime.now()))
        who = self.env.user.login or str(self.env.uid)
        Att.create({
            "name": "recon_import_%s_%s_%s" % (stamp, who, self.filename or "upload"),
            "datas": self.upload_file,
            "res_model": "vivo.count.session", "res_id": self.session_id.id,
        })
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["line_id", "section", "default_code", "barcode", "counted_qty"])
        for l in self._all_session_lines():
            w.writerow([
                l.id, l.section_id.name or "",
                l.product_id.default_code or "",
                l.product_id.barcode or (l.scanned_barcode or ""),
                l.counted_qty,
            ])
        Att.create({
            "name": "recon_preapply_counts_%s_%s.csv" % (stamp, who),
            "datas": base64.b64encode(buf.getvalue().encode()),
            "res_model": "vivo.count.session", "res_id": self.session_id.id,
        })

    def _reopen(self):
        return {
            "type": "ir.actions.act_window", "res_model": self._name,
            "res_id": self.id, "view_mode": "form", "target": "new",
        }


class VivoCountReconImportLine(models.TransientModel):
    _name = "vivo.count.recon.import.line"
    _description = "Recon Report Import Line"

    wizard_id = fields.Many2one(
        "vivo.count.recon.import.wizard", required=True, ondelete="cascade"
    )
    product_id = fields.Many2one("product.product", readonly=True)
    sku = fields.Char(string="SKU", readonly=True)
    barcode = fields.Char(readonly=True)
    old_qty = fields.Float(
        string="Old Qty", readonly=True, digits="Product Unit of Measure"
    )
    new_qty = fields.Float(
        string="Uploaded Qty", readonly=True, digits="Product Unit of Measure"
    )
    status = fields.Selection(
        [("unchanged", "Unchanged"), ("changed", "Changed"),
         ("attention", "Needs attention")],
        readonly=True,
    )
    reason = fields.Char(readonly=True)
    apply = fields.Boolean(string="Apply")
