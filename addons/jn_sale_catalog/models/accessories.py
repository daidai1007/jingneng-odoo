from pathlib import Path
import json
import logging
from odoo import api, models

_logger = logging.getLogger(__name__)


class ProductTemplate(models.Model):
    _inherit = "product.template"

    @api.model
    @api.model
    def _accessory_catalog_for_company(self, company):
        categories=self.env["product.category"].search([("name","=","附件")])
        products=self.env["product.template"].search([
            ("categ_id","child_of",categories.ids),("active","=",True),
            ("company_id","in",[False,company.id]),
        ],order="name,id") if categories else self.env["product.template"]
        catalog={}
        for product in products:
            item=catalog.setdefault(product.name,{
                "name":product.name,"category":product.jingneng_catalog_series or "附件","product_ids":[],
            })
            item["product_ids"].append(product.id)
        if not catalog:
            # Reuse the catalog already handed over for this installation.
            # Keep every variant as provenance; a name match is not a price match.
            path = self.env["ir.config_parameter"].sudo().get_str("sale.selection_accessory_catalog_path") or str(Path(__file__).resolve().parents[1] / "data" / "accessory-catalog.json")
            if path and Path(path).is_file():
                try:
                    saved = json.loads(Path(path).read_text(encoding="utf-8-sig"))
                    if saved.get("schema") != 1 or not isinstance(saved.get("items"), list):
                        raise ValueError("Invalid accessory catalog schema")
                    for row in saved["items"]:
                        name = str(row.get("item_name") or "").strip()
                        if not name:
                            continue
                        item = catalog.setdefault(name, {"name": name,
                            "category": row.get("category_level1") or "附件", "product_ids": [],
                            "catalog_version": saved.get("source", {}).get("catalog_version"),
                            "catalog_rows": []})
                        item["catalog_rows"].append(row)
                except (OSError, ValueError, TypeError):
                    _logger.exception("Unable to read the saved accessory catalog")
        return catalog
