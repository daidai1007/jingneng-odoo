from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

from ..models.cabinet_rules import _normalize_cabinet_values


@tagged("post_install", "-at_install")
class TestCabinetMigration(TransactionCase):
    def values(self, width):
        return {"product_series": "JS", "width_expression": width, "depth_mm": 600,
                "height_mm": 2000, "material": "SECC", "thickness_mm": 1.5}

    def test_single_accessories_need_no_ownership_choice(self):
        values = self.values("800")
        values["accessory_selection_data"] = {"choices": {"侧门": True}}
        result = _normalize_cabinet_values(values)
        allocation = result["accessory_selection_data"]["allocations"][0]
        self.assertEqual((allocation["scope"], allocation["cabinet_index"], allocation["quantity"]), ("cabinet", 0, 1))

    def test_ganged_widths_preserve_order_and_require_side_door_ownership(self):
        values = self.values("800+600")
        values["accessory_selection_data"] = {"choices": {"侧门": True}}
        result = _normalize_cabinet_values(values)
        self.assertEqual(result["width_mm"], 1400)
        self.assertEqual([c["width_mm"] for c in result["cabinet_configuration"]["cabinets"]], [800, 600])
        self.assertEqual(result["accessory_selection_data"]["allocations"][0]["scope"], "unassigned")

    def test_invalid_width_is_rejected(self):
        for width in ("800+0", "800+-600", "800;600", "nan"):
            with self.assertRaises(ValidationError):
                _normalize_cabinet_values(self.values(width))

    def test_price_is_not_recomputed_by_native_product_pricelist(self):
        partner = self.env["res.partner"].create({"name": "迁移回归客户"})
        product = self.env.ref("jn_sale_catalog.series_js").product_variant_id
        order = self.env["sale.order"].create({"partner_id": partner.id})
        line = self.env["sale.order.line"].create({"order_id": order.id, "product_id": product.id, "price_unit": 3846.81})
        line.selection_pricing_result = {"schema": 1, "test": "preserve original calculated amount"}
        line._compute_price_unit()
        self.assertEqual(line.price_unit, 3846.81)

    def test_sales_does_not_launch_stock_procurement(self):
        self.assertFalse(self.env["ir.config_parameter"].sudo().get_bool("sale.automatic_stock_procurement", True))
        self.assertTrue(self.env["sale.order.line"]._action_launch_stock_rule())
