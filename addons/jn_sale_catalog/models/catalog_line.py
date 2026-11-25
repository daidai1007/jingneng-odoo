from odoo import api, models


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    def _domain_product_id(self):
        # Every sales product picker uses the same eleven selection series.
        from .selection_series import DRAWING_PRODUCT_SERIES

        cabinet = self.env.ref("jn_sale_catalog.jingneng_product_category_cabinet", raise_if_not_found=False)
        return [
            ("active", "=", True), ("sale_ok", "=", True),
            ("categ_id", "=", cabinet.id if cabinet else 0),
            ("jingneng_catalog_series", "in", [series for series, _ in DRAWING_PRODUCT_SERIES]),
        ]
