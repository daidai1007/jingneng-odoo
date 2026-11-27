from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from .auxiliary import COST_GROUP


class CabinetCostLine(models.Model):
    _name = "jn.cabinet.cost.line"
    _description = "京能机柜板材、喷塑与人工参考资料"
    _rec_name = "source"
    _order = "sequence, id"

    company_id = fields.Many2one("res.company", required=True, index=True, ondelete="cascade")
    cabinet_series = fields.Char(string="柜型", required=True, index=True)
    kind = fields.Selection([("coating", "喷塑"), ("labor", "人工"), ("plate", "板材")], required=True)
    entry_type = fields.Selection([("rule", "公式规则"), ("specification", "规格参考")], required=True)
    sequence = fields.Integer()
    active = fields.Boolean(default=True)
    item = fields.Char(string="零件 / 型号")
    configuration = fields.Char(string="适用配置")
    material = fields.Char(string="材质")
    thickness = fields.Char(string="料厚（mm）")
    weight_kg = fields.Float(string="材料重量（kg）", digits=(16, 3))
    specification = fields.Char(string="宽×深×高（mm）")
    basis = fields.Char(string="依据")
    quantity = fields.Char(string="计算用量")
    expression = fields.Char(string="原表公式")
    reference_cost = fields.Char(string="原表参考（元/台）")
    formula_cost = fields.Char(string="公式核对（元/台）")
    source = fields.Char(string="来源", required=True)
    formula_source = fields.Char(string="核对表来源")
    note = fields.Text(string="原表备注")

    _source_unique = models.Constraint("UNIQUE(company_id, source)", "同一公司不能重复导入相同来源行。")

    @api.model
    def _sync_cabinet_cost_lists(self, rows):
        """Refresh the current company's reference rows without changing quotation prices."""
        if not rows or len({row["source"] for row in rows}) != len(rows):
            raise ValidationError("机柜成本清单为空或存在重复来源。")
        company = self.env.company
        records = self.with_context(active_test=False).search([
            ("company_id", "=", company.id), ("kind", "in", list({row["kind"] for row in rows})),
        ])
        existing = {line.source: line for line in records}
        fields_to_copy = (
            "cabinet_series", "kind", "entry_type", "item", "configuration", "material", "specification",
            "basis", "quantity", "thickness", "weight_kg", "expression", "reference_cost", "formula_cost",
            "formula_source", "note",
        )
        new = []
        updated = 0
        for sequence, row in enumerate(rows, 1):
            values = {field: row.get(field) or False for field in fields_to_copy}
            values.update(sequence=sequence, active=True)
            previous = existing.pop(row["source"], None)
            if previous is None:
                new.append(dict(values, source=row["source"], company_id=company.id))
                continue
            changed = {key: value for key, value in values.items() if previous[key] != value}
            if changed:
                previous.write(changed)
                updated += 1
        self.create(new)
        stale = self.browse([line.id for line in existing.values() if line.active])
        stale.write({"active": False})
        return {"rows": len(rows), "new": len(new), "updated": updated, "archived": len(stale)}


class ProductTemplate(models.Model):
    _inherit = "product.template"

    jn_cabinet_plate_rule_ids = fields.Many2many(
        "jn.cabinet.cost.line", compute="_compute_cabinet_cost_lists", groups=COST_GROUP,
    )
    jn_cabinet_material_weight_ids = fields.Many2many(
        "jn.cabinet.cost.line", compute="_compute_cabinet_cost_lists", groups=COST_GROUP,
    )
    jn_cabinet_coating_rule_ids = fields.Many2many(
        "jn.cabinet.cost.line", compute="_compute_cabinet_cost_lists", groups=COST_GROUP,
    )
    jn_cabinet_coating_spec_ids = fields.Many2many(
        "jn.cabinet.cost.line", compute="_compute_cabinet_cost_lists", groups=COST_GROUP,
    )
    jn_cabinet_labor_rule_ids = fields.Many2many(
        "jn.cabinet.cost.line", compute="_compute_cabinet_cost_lists", groups=COST_GROUP,
    )
    jn_cabinet_labor_spec_ids = fields.Many2many(
        "jn.cabinet.cost.line", compute="_compute_cabinet_cost_lists", groups=COST_GROUP,
    )

    @api.depends(lambda model: ["categ_id", "company_id"] + (
        ["jingneng_catalog_series"] if "jingneng_catalog_series" in model._fields else []
    ))
    @api.depends_context("company", "uid")
    def _compute_cabinet_cost_lists(self):
        model = self.env["jn.cabinet.cost.line"]
        keys = self._cabinet_catalog_keys()
        by_cabinet = defaultdict(list)
        if keys:
            company_ids, series = zip(*keys.values())
            for line in model.search([
                ("company_id", "in", list(set(company_ids))),
                ("cabinet_series", "in", list(set(series))),
                ("active", "=", True),
            ]):
                by_cabinet[line.company_id.id, line.cabinet_series, line.kind, line.entry_type].append(line.id)
        for product in self:
            key = keys.get(product, (False, False))
            product.jn_cabinet_plate_rule_ids = model.browse(by_cabinet[key + ("plate", "rule")])
            product.jn_cabinet_material_weight_ids = model.browse(by_cabinet[key + ("plate", "specification")])
            product.jn_cabinet_coating_rule_ids = model.browse(by_cabinet[key + ("coating", "rule")])
            product.jn_cabinet_coating_spec_ids = model.browse(by_cabinet[key + ("coating", "specification")])
            product.jn_cabinet_labor_rule_ids = model.browse(by_cabinet[key + ("labor", "rule")])
            product.jn_cabinet_labor_spec_ids = model.browse(by_cabinet[key + ("labor", "specification")])
