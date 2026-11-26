from pathlib import Path
from collections import defaultdict
from hashlib import sha256
import json
from odoo import api, models
from odoo.exceptions import ValidationError

ACCESSORY_CATALOG_MODULE = "jn_sale_catalog"


class ProductTemplate(models.Model):
    _inherit = "product.template"

    @api.model
    def _load_jingneng_accessory_catalog(self):
        configured = self.env["ir.config_parameter"].sudo().get_str("sale.selection_accessory_catalog_path")
        bundled = Path(__file__).resolve().parents[1] / "data" / "accessory-catalog.json"
        path = Path(configured) if configured and Path(configured).is_file() else bundled
        try:
            saved = json.loads(path.read_text(encoding="utf-8-sig"))
            if saved.get("schema") != 1 or not isinstance(saved.get("items"), list):
                raise ValueError("Invalid accessory catalog schema")
            if not saved["items"] or any(not isinstance(row, dict) or not str(row.get("item_name") or "").strip()
                                         for row in saved["items"]):
                raise ValueError("Empty or invalid accessory names")
            return saved
        except (OSError, ValueError, TypeError) as error:
            raise ValidationError("附件目录读取失败，请检查已交接的附件数据文件。") from error

    @api.model
    def _jingneng_accessory_groups(self, saved):
        groups = defaultdict(list)
        for row in saved["items"]:
            groups[(row.get("category_level1") or "附件", row["item_name"].strip())].append(row)
        return groups

    @api.model
    def _jingneng_accessory_specification(self, rows):
        descriptions = set()
        for row in rows:
            spec = row.get("specification") or {}
            if not isinstance(spec, dict):
                continue
            values = [str(row["model_code"])] if row.get("model_code") else []
            for key, label in (("width_mm", "宽"), ("depth_mm", "深"), ("height_mm", "高")):
                if spec.get(key) is not None:
                    values.append(f"{label}{spec[key]} mm")
            if spec.get("color"):
                values.append(str(spec["color"]))
            if values:
                descriptions.add(" · ".join(values))
        if len(descriptions) > 1:
            return "多种规格，按尺寸选配"
        return next(iter(descriptions), "")

    @api.model
    def _sync_jingneng_accessory_catalog(self):
        """Publish catalogue identities; never substitute them for priced SKUs.

        Each name/category is one visible entry. All original rule variants stay
        in the source catalogue for exact selection and original-service pricing.
        Re-running an upgrade preserves existing products and commercial values.
        """
        saved = self._load_jingneng_accessory_catalog()
        groups = self._jingneng_accessory_groups(saved)
        category = self.env.ref(ACCESSORY_CATALOG_MODULE + ".jingneng_product_category_attachment")
        products = self.sudo().with_context(active_test=False)
        metadata = self.env["ir.model.data"].sudo()
        created = 0
        for (classification, name), rows in sorted(groups.items()):
            digest = sha256(json.dumps([classification, name], ensure_ascii=False).encode()).hexdigest()[:20]
            identifier = "accessory_" + digest
            binding = metadata.search([("module", "=", ACCESSORY_CATALOG_MODULE), ("name", "=", identifier)], limit=1)
            if binding:
                if binding.model != "product.template" or not products.browse(binding.res_id).exists():
                    raise ValidationError("附件目录关联无效，请核对：" + name)
                continue
            product = products.search([
                ("name", "=", name), ("categ_id", "=", category.id),
                ("jingneng_catalog_series", "in", [False, classification]),
                ("company_id", "in", [False, self.env.company.id]),
            ], limit=2)
            if len(product) > 1:
                raise ValidationError("同名附件存在多个产品，请先核对分类：" + name)
            if not product:
                product = products.create({
                    "name": name, "default_code": "JN-ATT-" + digest[:12].upper(),
                    "categ_id": category.id, "jingneng_catalog_series": classification,
                    "jingneng_catalog_specification": self._jingneng_accessory_specification(rows),
                    "type": "consu", "company_id": False, "purchase_ok": False,
                    "sale_ok": classification not in ("门变形", "配置变形", "并柜件"),
                    "list_price": 0,
                })
                created += 1
            metadata.create({"module": ACCESSORY_CATALOG_MODULE, "name": identifier,
                             "model": "product.template", "res_id": product.id, "noupdate": True})
        return {"entries": len(groups), "rule_rows": len(saved["items"]), "created": created}

    @api.model
    def _accessory_catalog_for_company(self, company):
        saved = self._load_jingneng_accessory_catalog()
        catalog = {}
        # Always retain the rule variants, also after product entries exist.
        for row in saved["items"]:
            name = row["item_name"].strip()
            item = catalog.setdefault(name, {"name": name, "category": row.get("category_level1") or "附件",
                "product_ids": [], "catalog_rows": [], "catalog_version": saved.get("source", {}).get("catalog_version")})
            item["catalog_rows"].append(row)
        category = self.env.ref(ACCESSORY_CATALOG_MODULE + ".jingneng_product_category_attachment", raise_if_not_found=False)
        categories = category or self.env["product.category"].search([("name", "=", "附件")])
        products = self.search([("categ_id", "child_of", categories.ids), ("active", "=", True),
                                ("company_id", "in", [False, company.id])], order="name,id") if categories else self.browse()
        for product in products:
            item = catalog.setdefault(product.name, {"name": product.name,
                "category": product.jingneng_catalog_series or "附件", "product_ids": [], "catalog_rows": []})
            item["product_ids"].append(product.id)
        return catalog
