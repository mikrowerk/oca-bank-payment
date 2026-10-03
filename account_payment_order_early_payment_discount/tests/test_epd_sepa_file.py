# Copyright 2026 mikrowerk - Guenther Froestl
# License AGPL-3 - See http://www.gnu.org/licenses/agpl-3.0.html

from datetime import timedelta

from lxml import etree

from odoo import Command, fields
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestEpdSepaFileAmounts(TransactionCase):
    """T17: end-to-end check of the amounts written to the SEPA Credit
    Transfer file for bills paid with early payment discount.

    Mirrors the production payment mode ("SEPA-Zahlung Hausbank"): SEPA CT,
    grouped lines, date "now", grouped accounting entries on upload, bills
    put into `payment_scheduled` (if `mikrowerk_account_payment` is
    installed) and payment lines created through the
    "Create Payment Lines from Journal Items" wizard.

    Every `InstdAmt` must equal the sum of the payment lines of its
    transaction, i.e. the discounted amount for discounted lines.

    Based on `TransactionCase` with the current company (not
    `AccountTestInvoicingCommon`), so it also runs on a copy of the
    production database with existing journal items.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(
            context=dict(
                cls.env.context,
                mail_create_nolog=True,
                mail_create_nosubscribe=True,
                mail_notrack=True,
                tracking_disable=True,
            )
        )
        cls.sct_method = cls.env["account.payment.method"].search(
            [("code", "=", "sepa_credit_transfer"), ("payment_type", "=", "outbound")]
        )
        if not cls.sct_method:
            return
        cls.company = cls.env.company
        cls.purchase_journal = cls.env["account.journal"].search(
            [("type", "=", "purchase"), ("company_id", "=", cls.company.id)], limit=1
        )
        if not cls.purchase_journal:
            cls.sct_method = False  # no chart of accounts -> skip
            return
        cls.tax_19 = cls.env["account.tax"].create(
            {
                "name": "Tax 19% T17",
                "amount": 19.0,
                "amount_type": "percent",
                "type_tax_use": "purchase",
            }
        )
        cls.pay_term_epd = cls.env["account.payment.term"].create(
            {
                "name": "2/14 net 30 T17",
                "company_id": cls.company.id,
                "early_discount": True,
                "discount_percentage": 2.0,
                "discount_days": 14,
                "line_ids": [
                    Command.create(
                        {"value": "percent", "value_amount": 100, "nb_days": 30}
                    )
                ],
            }
        )
        cls.pay_term_plain = cls.env["account.payment.term"].create(
            {
                "name": "Net 30 T17",
                "company_id": cls.company.id,
                "line_ids": [
                    Command.create(
                        {"value": "percent", "value_amount": 100, "nb_days": 30}
                    )
                ],
            }
        )
        cls.bank_journal = cls.env["account.journal"].create(
            {
                "name": "Test Bank Journal T17",
                "type": "bank",
                "code": "T17B",
                "bank_acc_number": "DE89370400440532013000",
            }
        )
        mode_vals = {
            "name": "SEPA-Zahlung Hausbank T17",
            "fixed_journal_id": cls.bank_journal.id,
            "bank_account_link": "fixed",
            "payment_method_id": cls.sct_method.id,
            "group_lines": True,
            "default_date_prefered": "now",
            "default_date_type": "due",
            "default_target_move": "posted",
            "default_invoice": False,
            "default_payment_mode": "same",
        }
        # fields of account_payment_order_grouped_output (installed in prod)
        mode_model = cls.env["account.payment.mode"]
        if "generate_move" in mode_model._fields:
            mode_vals.update({"generate_move": True, "post_move": True})
        cls.payment_mode = mode_model.create(mode_vals)
        cls.partner_multi = cls.env["res.partner"].create(
            {
                "name": "Vendor Multi T17",
                "bank_ids": [Command.create({"acc_number": "DE02120300000000202051"})],
            }
        )
        cls.partner_single = cls.env["res.partner"].create(
            {
                "name": "Vendor Single T17",
                "bank_ids": [Command.create({"acc_number": "DE02500105170137075030"})],
            }
        )
        cls.partner_expired = cls.env["res.partner"].create(
            {
                "name": "Vendor Expired T17",
                "bank_ids": [Command.create({"acc_number": "DE02100500000054540402"})],
            }
        )
        cls.bill_seq = 0

    def setUp(self):
        super().setUp()
        if not self.sct_method:
            self.skipTest("account_banking_sepa_credit_transfer is not installed")

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _create_bill(self, partner, price_unit, invoice_date=None, payment_term=None):
        self.bill_seq += 1
        invoice_date = invoice_date or fields.Date.today()
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "partner_id": partner.id,
                "invoice_date": invoice_date,
                "date": invoice_date,
                "ref": "T17-BILL-%d" % self.bill_seq,
                "journal_id": self.purchase_journal.id,
                "invoice_payment_term_id": (payment_term or self.pay_term_epd).id,
                "payment_mode_id": self.payment_mode.id,
                "invoice_line_ids": [
                    Command.create(
                        {
                            "name": "line",
                            "price_unit": price_unit,
                            "tax_ids": [Command.set(self.tax_19.ids)],
                        }
                    )
                ],
            }
        )
        bill.action_post()
        # production flow: bills are "scheduled" before they go into an order
        if hasattr(bill, "action_register_payment_schedule"):
            bill.action_register_payment_schedule()
        return bill

    @staticmethod
    def _payable_line(bill):
        return bill.line_ids.filtered(
            lambda line: line.account_id.account_type == "liability_payable"
        )

    def _create_order(self):
        return self.env["account.payment.order"].create(
            {
                "payment_mode_id": self.payment_mode.id,
                "payment_type": "outbound",
                "date_prefered": "now",
                "journal_id": self.bank_journal.id,
            }
        )

    def _add_lines_via_wizard(self, order, partners):
        """UI path: "Create Payment Lines from Journal Items" wizard."""
        wizard = (
            self.env["account.payment.line.create"]
            .with_context(active_model="account.payment.order", active_id=order.id)
            .create(
                {
                    "partner_ids": [Command.set(partners.ids)],
                    "due_date": fields.Date.today() + timedelta(days=60),
                    "journal_ids": [
                        Command.set(self.purchase_journal.ids)
                    ],
                }
            )
        )
        wizard.populate()
        wizard.create_payment_lines()
        return order.payment_line_ids

    @staticmethod
    def _parse_sepa(payment_file):
        root = etree.fromstring(payment_file)
        ns = {"ns": root.nsmap[None]}
        transactions = {}
        for tx in root.findall(".//ns:CdtTrfTxInf", ns):
            end2end = tx.find("ns:PmtId/ns:EndToEndId", ns).text
            transactions[end2end] = float(tx.find("ns:Amt/ns:InstdAmt", ns).text)
        grp_ctrl_sum = float(root.find("ns:CstmrCdtTrfInitn/ns:GrpHdr/ns:CtrlSum", ns).text)
        pmt_ctrl_sums = [
            float(el.text) for el in root.findall(".//ns:PmtInf/ns:CtrlSum", ns)
        ]
        return transactions, grp_ctrl_sum, pmt_ctrl_sums

    # ------------------------------------------------------------------
    # tests
    # ------------------------------------------------------------------

    def test_t17_sepa_instd_amt_uses_discounted_amounts(self):
        today = fields.Date.today()
        # Vendor Multi: 2 discounted bills + 1 bill without discount -> 1 grouped
        # transaction; Vendor Single: 1 discounted bill; Vendor Expired: discount
        # window passed -> full amount.
        bill_m1 = self._create_bill(self.partner_multi, 1000.0)
        bill_m2 = self._create_bill(self.partner_multi, 250.0)
        bill_m3 = self._create_bill(
            self.partner_multi, 100.0, payment_term=self.pay_term_plain
        )
        bill_s1 = self._create_bill(self.partner_single, 9705.88)
        bill_e1 = self._create_bill(
            self.partner_expired, 500.0, invoice_date=today - timedelta(days=20)
        )
        discounted_bills = bill_m1 | bill_m2 | bill_s1
        full_bills = bill_m3 | bill_e1

        order = self._create_order()
        paylines = self._add_lines_via_wizard(
            order, self.partner_multi | self.partner_single | self.partner_expired
        )
        self.assertEqual(len(paylines), 5)

        # 1. payment lines: discounted where eligible, full otherwise
        expected_line_amount = {}
        for bill in discounted_bills:
            aml = self._payable_line(bill)
            payline = paylines.filtered(lambda pl, aml=aml: pl.move_line_id == aml)
            self.assertTrue(payline.pay_with_discount, bill.ref)
            self.assertAlmostEqual(
                payline.amount_currency, -aml.discount_amount_currency, places=2
            )
            self.assertLess(payline.amount_currency, -aml.amount_residual_currency)
            expected_line_amount[bill] = -aml.discount_amount_currency
        for bill in full_bills:
            aml = self._payable_line(bill)
            payline = paylines.filtered(lambda pl, aml=aml: pl.move_line_id == aml)
            self.assertFalse(payline.pay_with_discount, bill.ref)
            self.assertAlmostEqual(
                payline.amount_currency, -aml.amount_residual_currency, places=2
            )
            expected_line_amount[bill] = -aml.amount_residual_currency
        # sanity: 1000 net + 19 % = 1190.00, -2 % (tax included mode) = 1166.20
        # or 1170.00 (tax excluded mode); never the full 1190.00
        self.assertNotAlmostEqual(expected_line_amount[bill_m1], 1190.0, places=2)

        # 2. confirm: account.payment amounts == sum of their payment lines
        order.draft2open()
        self.assertTrue(all(pl.pay_with_discount for pl in paylines.filtered(
            lambda pl: pl.move_line_id.move_id in discounted_bills
        )), "discount must survive the re-check on confirmation")
        payments = order.payment_ids
        self.assertEqual(len(payments), 3)
        for payment in payments:
            self.assertAlmostEqual(
                payment.amount,
                sum(payment.payment_line_ids.mapped("amount_currency")),
                places=2,
            )
        payment_multi = payments.filtered(lambda p: p.partner_id == self.partner_multi)
        self.assertAlmostEqual(
            payment_multi.amount,
            expected_line_amount[bill_m1]
            + expected_line_amount[bill_m2]
            + expected_line_amount[bill_m3],
            places=2,
        )

        # 3. SEPA file: every InstdAmt equals the payment (= discounted) amount
        order.open2generated()
        self.assertEqual(order.state, "generated")
        attachment = self.env["ir.attachment"].search(
            [("res_model", "=", order._name), ("res_id", "=", order.id)],
            order="id desc",
            limit=1,
        )
        self.assertTrue(attachment, "no SEPA file attached to the order")
        transactions, grp_ctrl_sum, pmt_ctrl_sums = self._parse_sepa(attachment.raw)
        self.assertEqual(len(transactions), 3)
        expected_total = sum(expected_line_amount.values())
        for payment in payments:
            instd_amt = transactions[str(payment.move_id.id)]
            self.assertAlmostEqual(
                instd_amt,
                sum(payment.payment_line_ids.mapped("amount_currency")),
                places=2,
                msg="InstdAmt of %s differs from its payment lines"
                % payment.partner_id.name,
            )
        self.assertAlmostEqual(
            transactions[str(payment_multi.move_id.id)],
            expected_line_amount[bill_m1]
            + expected_line_amount[bill_m2]
            + expected_line_amount[bill_m3],
            places=2,
        )
        self.assertAlmostEqual(grp_ctrl_sum, expected_total, places=2)
        self.assertAlmostEqual(sum(pmt_ctrl_sums), expected_total, places=2)

        # 4. upload: bills fully paid (discount written off), amounts unchanged
        order.generated2uploaded()
        for payment in payments:
            self.assertAlmostEqual(
                payment.amount,
                sum(payment.payment_line_ids.mapped("amount_currency")),
                places=2,
            )
        for bill in discounted_bills | full_bills:
            self.assertTrue(bill.currency_id.is_zero(bill.amount_residual), bill.ref)
        if "grouped_move_ids" in order._fields:
            grouped_move = order.grouped_move_ids
            self.assertEqual(len(grouped_move), 1)
            bank_line = grouped_move.line_ids.filtered(lambda line: line.credit)
            self.assertAlmostEqual(sum(bank_line.mapped("credit")), expected_total, places=2)
