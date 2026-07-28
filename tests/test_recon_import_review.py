"""Recon Report import / review / correction (SELF-CONTAINED).

Does NOT use tests/common.py (its helpers call methods removed on main). Run:

    docker compose run --rm odoo odoo -d vivo_test -u vivo_stock_count \
      --test-enable --test-tags /vivo_stock_count:TestReconImportReview --stop-after-init

Upload NEVER writes: parse -> preview diff -> explicit Apply (snapshot first).
Rows match by BOTH default_code AND barcode; a disagreement or Excel-mangled
barcode is flagged for attention, never guessed. The merged unknown-SKU report
reuses the recon report (one row per scanned_barcode, summed across racks).
"""
import base64
import csv
import io

from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install", "vivo_count", "recon_import")
class TestReconImportReview(TransactionCase):

    WIZ = "vivo.count.recon.import.wizard"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Line = cls.env["vivo.count.line"]
        cls.Section = cls.env["vivo.count.section"]
        cls.Recon = cls.env["vivo.count.recon.report"]
        cls.location = cls.env["stock.location"].create(
            {"name": "Imp Store", "usage": "internal",
             "location_id": cls.env.ref("stock.stock_location_stock").id}
        )
        cls.zone = cls.env["vivo.count.zone"].create(
            {"name": "Imp Zone", "location_id": cls.location.id}
        )
        cls.p1 = cls.env["product.product"].create(
            {"name": "P1", "type": "consu", "default_code": "SKU1",
             "barcode": "600400000123"}
        )
        cls.p2 = cls.env["product.product"].create(
            {"name": "P2", "type": "consu", "default_code": "SKU2",
             "barcode": "700500000456"}
        )
        cls.session = cls.env["vivo.count.session"].create(
            {"location_id": cls.location.id}
        )

    # ---- helpers ----
    def _rack(self, name):
        return self.Section.create(
            {"session_id": self.session.id, "name": name,
             "zone_id": self.zone.id, "state": "scanning"}
        )

    def _scan(self, sec, product, qty, key, barcode=None):
        self.Line.record_scan(section_id=sec.id, product_id=product,
                              scanned_qty=qty, idempotency_key=key,
                              scanned_barcode=barcode)

    def _counted(self, product):
        return sum(self.Line.search(
            [("section_id.session_id", "=", self.session.id),
             ("product_id", "=", product.id)]).mapped("counted_qty"))

    @staticmethod
    def _csv(rows):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["default_code", "barcode", "counted"])
        for r in rows:
            w.writerow(r)
        return base64.b64encode(buf.getvalue().encode())

    def _wizard(self, rows):
        return self.env[self.WIZ].create(
            {"session_id": self.session.id, "filename": "recon.csv",
             "upload_file": self._csv(rows)}
        )

    def _p1_counted(self, qty=5):
        sec = self._rack("R1")
        self._scan(sec, self.p1.id, qty, "k1")
        sec.action_finish_scanning()
        return sec

    # ---- tests ----
    def test_preview_changed_writes_nothing(self):
        self._p1_counted(5)
        wiz = self._wizard([("SKU1", "600400000123", 8)])
        wiz.action_preview()
        self.assertEqual(wiz.state, "preview")
        self.assertEqual(wiz.n_changed, 1)
        line = wiz.line_ids
        self.assertEqual(line.status, "changed")
        self.assertEqual(line.old_qty, 5.0)
        self.assertEqual(line.new_qty, 8.0)
        # NOTHING written on preview.
        self.assertEqual(self._counted(self.p1), 5.0)

    def test_barcode_disagree_is_unmatched(self):
        self._p1_counted(5)
        wiz = self._wizard([("SKU1", "999999999999", 8)])  # sku ok, barcode wrong
        wiz.action_preview()
        self.assertEqual(wiz.n_attention, 1)
        line = wiz.line_ids
        self.assertEqual(line.status, "attention")
        self.assertFalse(line.product_id)

    def test_scientific_notation_barcode_flagged(self):
        self._p1_counted(5)
        wiz = self._wizard([("SKU1", "6.004E+11", 8)])  # Excel-mangled barcode
        wiz.action_preview()
        line = wiz.line_ids
        self.assertEqual(line.status, "attention")
        self.assertIn("scientific notation", (line.reason or "").lower())
        self.assertEqual(self._counted(self.p1), 5.0)  # untouched

    def test_apply_writes_only_confirmed_and_snapshots(self):
        self._p1_counted(5)
        sec2 = self._rack("R2")
        self._scan(sec2, self.p2.id, 5, "k2")
        sec2.action_finish_scanning()

        wiz = self._wizard([
            ("SKU1", "600400000123", 8),      # changed -> apply
            ("SKU2", "700500000456", 9),      # changed -> untick
            ("NOPE", "111111111111", 3),      # unmatched -> attention
        ])
        wiz.action_preview()
        self.assertEqual(wiz.n_changed, 2)
        self.assertEqual(wiz.n_attention, 1)
        wiz.line_ids.filtered(lambda l: l.sku == "SKU2").apply = False
        wiz.action_apply()

        self.assertEqual(self._counted(self.p1), 8.0, "confirmed change written")
        self.assertEqual(self._counted(self.p2), 5.0, "unticked change NOT written")

        atts = self.env["ir.attachment"].search(
            [("res_model", "=", "vivo.count.session"), ("res_id", "=", self.session.id)]
        )
        names = atts.mapped("name")
        self.assertTrue(any(n.startswith("recon_import_") for n in names),
                        "uploaded file snapshotted")
        self.assertTrue(any(n.startswith("recon_preapply_counts_") for n in names),
                        "pre-apply counts snapshotted")

    def test_unknown_report_merged_across_racks(self):
        a = self._rack("UA")
        b = self._rack("UB")
        self._scan(a, None, 2, "u1", barcode="BOGUSX")
        self._scan(b, None, 3, "u2", barcode="BOGUSX")
        (a | b).action_finish_scanning()
        self.env.flush_all()

        rows = self.Recon.search(
            [("session_id", "=", self.session.id), ("is_unknown", "=", True)]
        )
        self.assertEqual(len(rows), 1, "one row per unknown barcode")
        self.assertEqual(rows.scanned_barcode, "BOGUSX")
        self.assertEqual(rows.counted_qty, 5.0, "summed across racks (2 + 3)")

        # The session action just reuses the recon report with an unknown domain.
        action = self.session.action_open_unknown_skus()
        self.assertEqual(action["res_model"], "vivo.count.recon.report")
        self.assertIn(("is_unknown", "=", True), action["domain"])
