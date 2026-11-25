# LGPL-3. Preserve the original M/N presentation for quote snapshots.
from odoo import api, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    @api.depends("margin", "order_line.saved_result_snapshot", "order_line.selection_pricing_result")
    def _compute_extra_total_fields(self):
        for order in self:
            if any(order.order_line.mapped("saved_result_snapshot")) or any(order.order_line.mapped("selection_pricing_result")):
                # Skip only sale_margin's display contribution. The standard
                # totals remain calculated by the lower base implementation.
                from odoo.addons.sale_margin.models.sale_order import SaleOrder as MarginOrder
                super(MarginOrder, order)._compute_extra_total_fields()
            else:
                super(SaleOrder, order)._compute_extra_total_fields()
