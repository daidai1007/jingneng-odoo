from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSalesCatalogue(TransactionCase):
    def test_eleven_selection_series(self):
        from ..models.selection_series import DRAWING_PRODUCT_SERIES
        products = self.env["product.template"].search([
            ("categ_id", "=", self.env.ref("jn_sale_catalog.jingneng_product_category_cabinet").id),
        ])
        self.assertEqual(len(DRAWING_PRODUCT_SERIES), 11)
        self.assertEqual(set(products.mapped("jingneng_catalog_series")), {code for code, _ in DRAWING_PRODUCT_SERIES})

    def test_attachment_variants_are_not_lost_or_priced(self):
        catalogue = self.env["product.template"]._accessory_catalog_for_company(self.env.company)
        self.assertIn("侧门", catalogue)
        variants = [row for item in catalogue.values() for row in item.get("catalog_rows", [])]
        self.assertEqual(len(variants), 234)
        self.assertTrue(all("price" not in row and "cost" not in row for row in variants))

    def test_product_picker_uses_cabinet_category(self):
        domain = self.env["sale.order.line"]._domain_product_id()
        products = self.env["product.product"].search(domain)
        self.assertEqual(len(products), 11)
        self.assertEqual(products.categ_id, self.env.ref("jn_sale_catalog.jingneng_product_category_cabinet"))

    def test_existing_series_is_reused_without_changing_product(self):
        from ..hooks import ensure_selection_series
        metadata = self.env["ir.model.data"].search([("module", "=", "jn_sale_catalog"), ("name", "=", "series_js")])
        product = self.env.ref("jn_sale_catalog.series_js")
        product.write({"default_code": "EXISTING-JS", "list_price": 123.45})
        metadata.unlink()
        ensure_selection_series(self.env)
        self.assertEqual(self.env.ref("jn_sale_catalog.series_js"), product)
        self.assertEqual(product.default_code, "EXISTING-JS")
        self.assertEqual(product.list_price, 123.45)

    def test_legacy_identifier_alias_is_idempotent(self):
        from ..hooks import alias_legacy_xmlids
        category = self.env.ref("jn_sale_catalog.jingneng_product_category_attachment")
        self.env["ir.model.data"].create({"module": "sale", "name": "jn_migration_fixture",
                                          "model": "product.category", "res_id": category.id})
        pairs = {"sale.jn_migration_fixture": "jn_sale_catalog.migration_fixture"}
        alias_legacy_xmlids(self.env, pairs)
        alias_legacy_xmlids(self.env, pairs)
        self.assertEqual(self.env.ref("sale.jn_migration_fixture"), self.env.ref("jn_sale_catalog.migration_fixture"))
