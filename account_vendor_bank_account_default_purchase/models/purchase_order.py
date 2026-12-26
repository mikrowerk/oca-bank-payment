# Copyright 2024 Alberto Martínez <alberto.martinez@sygel.es>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).


from odoo import models


class PurchaseOrder(models.Model):
    _inherit = "purchase.order"

    def _get_default_supplier_partner_bank(self, partner):
        if not partner.has_default_bank_id:
            return False
        elif partner.default_bank_id:
            return partner.default_bank_id.id
        else:
            return super()._get_default_supplier_partner_bank(partner)
