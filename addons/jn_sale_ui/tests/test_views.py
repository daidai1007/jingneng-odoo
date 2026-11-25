from lxml import etree

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSalesInterfaceMigration(TransactionCase):
    def test_order_form_compiles_with_all_extensions(self):
        form = self.env["sale.order"].get_view(self.env.ref("sale.view_order_form").id, "form")
        arch = etree.fromstring(form["arch"])
        self.assertTrue(arch.xpath("//field[@widget='sale_quote_selection']"))
        self.assertTrue(arch.xpath("//field[@name='quotation_status']"))
        self.assertNotIn("len(selection_values", form["arch"])

    def test_drawing_and_cost_dialogs_compile(self):
        for xml_id, model in (("jn_sale_ui.sale_order_drawing_selection_form", "sale.order.drawing"),
                              ("jn_sale_ui.sale_order_saved_result_form", "sale.order.line")):
            form = self.env[model].get_view(self.env.ref(xml_id).id, "form")
            self.assertTrue(form["arch"])

    def test_replaced_javascript_can_be_transpiled(self):
        from pathlib import Path
        from odoo.tools.js_transpiler import transpile_javascript
        root = Path(__file__).resolve().parents[1]
        for path in (root / "static/src").rglob("*.js"):
            source = path.read_text(encoding="utf-8")
            result = transpile_javascript("/jn_sale_ui/" + path.relative_to(root).as_posix(), source)
            self.assertIn("odoo.define", result)

    def test_customer_quote_template_has_no_cost_fields(self):
        view = self.env.ref("jn_sale_ui.quotation_customer_table")
        self.assertNotIn("saved_cost", view.arch_db)
        self.assertNotIn("saved_gross_margin", view.arch_db)

    def test_backend_and_portal_asset_replacements_resolve(self):
        for bundle in ("web.assets_backend", "web.assets_frontend"):
            paths = self.env["ir.asset"]._get_asset_paths(bundle=bundle, assets_params={})
            self.assertTrue(paths)
