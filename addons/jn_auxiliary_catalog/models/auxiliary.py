from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import ValidationError


PRICE_DIGITS = (16, 6)
COST_GROUP = "sales_team.group_sale_manager"


def price_text(value):
    return f"¥ {value:,.6f}".rstrip("0").rstrip(".")


class AuxiliaryBomLine(models.Model):
    _name = "jn.auxiliary.bom.line"
    _description = "京能辅材 BOM 用量"
    _rec_name = "source"
    _order = "id"

    product_tmpl_id = fields.Many2one("product.template", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="product_tmpl_id.company_id", store=True, index=True)
    active = fields.Boolean(default=True)
    source_key = fields.Char(required=True, copy=False)
    source = fields.Char(string="表页 / 行号", required=True)
    cabinet_series = fields.Char(string="柜型", required=True)
    configuration = fields.Char(string="门型配置")
    source_name = fields.Char(string="原表物料名称", required=True)
    material_code = fields.Char(related="product_tmpl_id.jn_auxiliary_source_code", string="物料编码")
    specification = fields.Char(string="规格及型号")
    material = fields.Char(string="材料")
    pieces_per_unit = fields.Char(string="件/台")
    quantity = fields.Char(string="BOM 数量")
    coating_area = fields.Char(string="喷塑面积")
    has_unit_price = fields.Boolean(groups=COST_GROUP)
    unit_price = fields.Float(string="BOM 参考单价（元）", digits=PRICE_DIGITS, groups=COST_GROUP)
    has_line_total = fields.Boolean(groups=COST_GROUP)
    line_total = fields.Float(string="原表合计（元）", digits=PRICE_DIGITS, groups=COST_GROUP)
    note = fields.Text(string="原表备注")

    _line_unique = models.Constraint("UNIQUE(product_tmpl_id, source_key)", "同一辅材的来源行不能重复。")


class ProductTemplate(models.Model):
    _inherit = "product.template"

    jn_auxiliary_key = fields.Char(index=True, copy=False, readonly=True)
    jn_auxiliary_source_code = fields.Char(string="物料编码", readonly=True)
    jn_auxiliary_specs = fields.Char(string="规格及型号", readonly=True)
    jn_auxiliary_material = fields.Char(string="材料", readonly=True)
    jn_auxiliary_series = fields.Char(string="适用柜型", readonly=True)
    jn_auxiliary_bom_ids = fields.One2many("jn.auxiliary.bom.line", "product_tmpl_id", string="BOM 用量",
                                           groups="sales_team.group_sale_salesman")
    jn_auxiliary_price = fields.Char(string="BOM 参考单价", compute="_compute_auxiliary_price", groups=COST_GROUP)
    jn_has_cabinet_auxiliary_catalog = fields.Boolean(
        compute="_compute_cabinet_auxiliary", groups="sales_team.group_sale_salesman",
    )
    jn_cabinet_auxiliary_ids = fields.Many2many(
        "jn.auxiliary.bom.line", compute="_compute_cabinet_auxiliary", string="辅材清单",
        groups="sales_team.group_sale_salesman",
    )

    _auxiliary_key_unique = models.Constraint(
        "UNIQUE(company_id, jn_auxiliary_key)", "同一公司不能有重复的辅材标识。"
    )

    def _cabinet_catalog_keys(self):
        catalogue = self.env.ref("jn_sale_catalog.jingneng_product_category_cabinet", raise_if_not_found=False)
        if not catalogue:
            catalogue = self.env.ref("sale.jingneng_product_category_cabinet", raise_if_not_found=False)
        if not catalogue or "jingneng_catalog_series" not in self._fields:
            return {}
        return {
            product: ((product.company_id or self.env.company).id, product.jingneng_catalog_series)
            for product in self if product.categ_id == catalogue
        }

    @api.depends(lambda model: ["categ_id", "company_id"] + (
        ["jingneng_catalog_series"] if "jingneng_catalog_series" in model._fields else []
    ))
    @api.depends_context("company", "uid")
    def _compute_cabinet_auxiliary(self):
        lines = self.env["jn.auxiliary.bom.line"]
        cabinet_keys = self._cabinet_catalog_keys()
        for product in self:
            product.jn_has_cabinet_auxiliary_catalog = product in cabinet_keys
            product.jn_cabinet_auxiliary_ids = lines
        keys = {product: key for product, key in cabinet_keys.items() if key[1]}
        if not keys:
            return
        company_ids, series = zip(*keys.values())
        by_cabinet = defaultdict(list)
        for line in lines.search([
            ("company_id", "in", list(set(company_ids))),
            ("cabinet_series", "in", list(set(series))),
            ("active", "=", True),
        ]):
            by_cabinet[(line.company_id.id, line.cabinet_series)].append(line.id)
        for product, key in keys.items():
            product.jn_cabinet_auxiliary_ids = lines.browse(by_cabinet[key])

    @api.depends("jn_auxiliary_bom_ids.has_unit_price", "jn_auxiliary_bom_ids.unit_price",
                 "jn_auxiliary_bom_ids.active")
    def _compute_auxiliary_price(self):
        for product in self:
            amounts = product.jn_auxiliary_bom_ids.filtered("has_unit_price").mapped("unit_price")
            if not amounts:
                product.jn_auxiliary_price = "—"
            elif min(amounts) == max(amounts):
                product.jn_auxiliary_price = price_text(amounts[0])
            else:
                product.jn_auxiliary_price = f"{price_text(min(amounts))} – {price_text(max(amounts))}"

    @api.model
    def _sync_jingneng_auxiliary_catalog(self, products):
        """Load BOM references without writing sale prices or inventory costs."""
        if not products or len({item["key"] for item in products}) != len(products):
            raise ValidationError("辅材清单为空或存在重复物料标识。")
        category = self.env.ref("jn_auxiliary_catalog.category_auxiliary")
        company = self.env.company
        templates = self.with_context(active_test=False, lang="zh_CN")
        lines = self.env["jn.auxiliary.bom.line"].with_context(active_test=False)
        existing = templates.search([("company_id", "=", company.id), ("jn_auxiliary_key", "!=", False)])
        by_key = {product.jn_auxiliary_key: product for product in existing}
        new_products = new_rows = updated_rows = 0
        for item in products:
            key = item["key"]
            product = by_key.get(key)
            metadata = {
                "jn_auxiliary_source_code": item["source_code"] or False,
                "jn_auxiliary_specs": item["specifications"] or False,
                "jn_auxiliary_material": item["materials"] or False,
                "jn_auxiliary_series": item["series"],
            }
            if not product:
                siblings = templates.search([
                    ("default_code", "=", item["internal_code"]),
                    ("company_id", "in", [False, company.id]),
                ])
                if siblings:
                    raise ValidationError(f"辅材编码 {item['internal_code']} 与已有产品重复，请核对该物料。")
                product = templates.create({
                    **metadata, "jn_auxiliary_key": key, "name": item["name"],
                    "default_code": item["internal_code"], "company_id": company.id,
                    "categ_id": category.id, "type": "consu", "list_price": 0,
                    "sale_ok": False, "purchase_ok": False,
                })
                new_products += 1
            else:
                changed = {name: value for name, value in metadata.items() if product[name] != value}
                if changed:
                    product.write(changed)

            previous = lines.search([("product_tmpl_id", "=", product.id)])
            by_source = {row.source_key: row for row in previous}
            seen = set()
            for row in item["bom_rows"]:
                source_key = row["source_key"]
                if source_key in seen:
                    raise ValidationError(f"重复 BOM 来源：{row['source']}")
                seen.add(source_key)
                values = {
                    **{field: row[field] or False for field in (
                        "source_key", "source", "cabinet_series", "configuration", "source_name",
                        "specification", "material", "pieces_per_unit", "quantity", "coating_area", "note",
                    )},
                    "has_unit_price": row["unit_price"] is not None,
                    "unit_price": round(row["unit_price"] or 0, 6),
                    "has_line_total": row["line_total"] is not None,
                    "line_total": round(row["line_total"] or 0, 6),
                    "active": True,
                }
                current = by_source.get(source_key)
                if not current:
                    lines.create({**values, "product_tmpl_id": product.id})
                    new_rows += 1
                else:
                    changed = {name: value for name, value in values.items() if current[name] != value}
                    if changed:
                        current.write(changed)
                        updated_rows += 1
            previous.filtered(lambda row: row.active and row.source_key not in seen).write({"active": False})

        incoming_keys = {item["key"] for item in products}
        stale_products = existing.filtered(lambda product: product.jn_auxiliary_key not in incoming_keys)
        if stale_products:
            self.env["jn.auxiliary.bom.line"].search([
                ("product_tmpl_id", "in", stale_products.ids),
            ]).write({"active": False})
        return {"products": len(products), "bom_rows": sum(len(item["bom_rows"]) for item in products),
                "new_products": new_products, "new_rows": new_rows, "updated_rows": updated_rows}
