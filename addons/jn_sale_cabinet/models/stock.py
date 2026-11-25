# LGPL-3. Sales hands logistics to the technical department.
from odoo import fields, models


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    customer_lead = fields.Integer(readonly=True, exportable=False)

    def _action_launch_stock_rule(self, previous_product_uom_qty=False):
        if self.env.context.get("skip_procurement"):
            return True
        if not self.env["ir.config_parameter"].sudo().get_bool("sale.automatic_stock_procurement", True):
            return True
        return super()._action_launch_stock_rule(previous_product_uom_qty=previous_product_uom_qty)
