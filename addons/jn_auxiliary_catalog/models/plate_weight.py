import ast
import json
import math
import operator
import sys

from odoo import _, api, models
from odoo.exceptions import AccessError, UserError

from .auxiliary import COST_GROUP


VARIABLES = ("宽度", "高度", "深度")
FLEXIBLE_THICKNESS = {"JA", "JE", "JM", "JP", "JS"}
DOORS = {
    "1/0": ((1, 0), "前单开门后背板"),
    "0/1": ((0, 1), "前双开门后背板"),
    "2/0": ((2, 0), "前后单开门"),
    "1/1": ((1, 1), "前单开门后双开门"),
    "1/1-reverse": ((1, 1), "前双开门后单开门"),
    "0/2": ((0, 2), "前后双开门"),
}
BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def evaluate_area(expression, dimensions):
    """Interpret arithmetic from the material rules without executing source text."""
    def number(node):
        if isinstance(node, ast.Constant) and type(node.value) in (float, int):
            return node.value
        if isinstance(node, ast.Name) and node.id in dimensions:
            return dimensions[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in BINARY:
            return BINARY[type(node.op)](number(node.left), number(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return number(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "MIN" and node.args and not node.keywords):
            return min(number(arg) for arg in node.args)
        raise ValueError("Unsupported area formula")

    if not isinstance(expression, str) or not 0 < len(expression) <= 4096:
        raise ValueError("Invalid area formula")
    try:
        area = number(ast.parse(expression, mode="eval").body)
    except (ArithmeticError, SyntaxError, RecursionError) as error:
        raise ValueError("Invalid area formula") from error
    if not math.isfinite(area) or not 0 <= area <= 1e15:
        raise ValueError("Area outside supported range")
    return area


def quantity(rule, width, height, depth):
    kind = rule["kind"]
    if kind == "CONSTANT":
        return rule["value"]
    if kind == "JS_DEPTH_HEIGHT":
        condition = 350 <= depth <= 1000 and height < 1000
    elif kind == "HEIGHT_GT":
        condition = height > rule["threshold"]
    elif kind == "WIDTH_GT":
        condition = width > rule["threshold"]
    elif kind == "JE_REINFORCEMENT":
        condition = (width > 600 and height > 1000) or (width > 800 and height > 600)
    else:
        raise ValueError("Unsupported material quantity rule")
    return rule["when_true"] if condition else rule["when_false"]


def weight_round(value):
    # Match round(value, 8) in the original quote engine for nonnegative weights.
    adjusted = value + sys.float_info.epsilon * max(1, value)
    return math.floor(adjusted * 10**8 + 0.5) / 10**8


def baseline_rules(rules, series, door):
    candidates = [rule for rule in rules if rule["family"] == series and
                  (rule["single_door_count"], rule["double_door_count"]) == door]
    if series not in FLEXIBLE_THICKNESS:
        return candidates
    return ([rule for rule in candidates if rule["body_thickness_profile_mm"] == 1.5]
            or [rule for rule in candidates if rule["body_thickness_profile_mm"] is None])


def positive(value, label, maximum, minimum=0):
    if type(value) not in (int, float) or not minimum <= value <= maximum or value == 0:
        raise UserError(_("%s须为有效数值，范围为 %s 至 %s。", label, minimum, maximum))
    return value


class CabinetCostLine(models.Model):
    _inherit = "jn.cabinet.cost.line"

    @api.model
    def _import_cabinet_weight_rules(self, snapshot):
        for density in snapshot["densities"].values():
            positive(density, "密度", 30)
        positive(snapshot["waste_factor"], "废料系数", 10)
        if not snapshot["version"] or not snapshot["rules"] or not snapshot["densities"]:
            raise UserError(_("板材重量规则、版本或密度为空。"))
        for rule in snapshot["rules"]:
            evaluate_area(rule["area_formula"], dict(zip(VARIABLES, (1000, 1800, 600))))
            count = quantity(rule["quantity_rule"], 1000, 1800, 600)
            if type(count) is not int or count < 0:
                raise UserError(_("板件数量规则无效。"))
            positive(rule["sheet_thickness_mm"], "料厚", 20)
            material = rule["fixed_material_code"]
            if material and material not in snapshot["densities"]:
                raise UserError(_("缺少板件固定材质 %s 的密度。", material))
        self.env["ir.config_parameter"].sudo().set_str(
            f"jn_auxiliary_catalog.weight_rules.{self.env.company.id}",
            json.dumps(snapshot, ensure_ascii=False, allow_nan=False),
        )


class ProductTemplate(models.Model):
    _inherit = "product.template"

    def _cabinet_weight_snapshot(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group(COST_GROUP):
            raise AccessError(_("仅销售主管可查看板材重量计算。"))
        company, series = self._cabinet_catalog_keys().get(self, (False, False))
        if not series or company not in self.env.companies.ids:
            raise UserError(_("请打开本公司对应的机柜产品。"))
        raw = self.env["ir.config_parameter"].sudo().get_str(f"jn_auxiliary_catalog.weight_rules.{company}")
        if not raw:
            raise UserError(_("当前公司尚未导入报价软件的板材重量规则。"))
        return series, company, json.loads(raw)

    def jn_plate_weight_options(self):
        series, company, snapshot = self._cabinet_weight_snapshot()
        doors = [{"code": code, "label": label} for code, (pair, label) in DOORS.items()
                 if baseline_rules(snapshot["rules"], series, pair)]
        specs = []
        if "jingneng.catalog.price" in self.env:
            rows = self.env["jingneng.catalog.price"].search([
                ("product_tmpl_id", "=", self.id), ("company_id", "=", company),
                ("width_mm", ">", 0), ("depth_mm", ">", 0), ("height_mm", ">", 0),
            ])
            for row in rows:
                label = " · ".join(filter(None, (row.model_code, row.specification, row.material)))
                specs.append({"id": row.id, "label": label, "width": row.width_mm, "depth": row.depth_mm,
                              "height": row.height_mm, "material": row.material or ""})
        return {"doors": doors, "specifications": specs, "materials": list(snapshot["densities"]),
                "flexible_thickness": series in FLEXIBLE_THICKNESS,
                "waste_factor": snapshot["waste_factor"], "version": snapshot["version"]}

    def jn_calculate_plate_weight(self, inputs):
        series, _company, snapshot = self._cabinet_weight_snapshot()
        if not isinstance(inputs, dict):
            raise UserError(_("请填写实际柜体参数。"))
        width, height, depth = (positive(inputs.get(key), label, 10**7)
                                for key, label in zip(("width", "height", "depth"), VARIABLES))
        door = next((pair for code, (pair, _) in DOORS.items() if inputs.get("door") == code), None)
        rules = baseline_rules(snapshot["rules"], series, door)
        if not rules:
            raise UserError(_("此柜型的报价规则没有对应门型的板件明细。"))
        densities = snapshot["densities"]
        material = inputs.get("material")
        if not isinstance(material, str) or material not in densities:
            raise UserError(_("请选择有密度资料的材质。"))
        thickness = positive(inputs.get("thickness"), "柜体料厚", 20, 1.5) if series in FLEXIBLE_THICKNESS else 1.5
        waste = positive(inputs.get("waste_factor"), "废料系数", 10)
        dimensions = dict(zip(VARIABLES, (width, height, depth)))
        parts = []
        for rule in rules:
            try:
                area = evaluate_area(rule["area_formula"], dimensions)
            except ValueError:
                raise UserError(_("%s 的展开面积无效，请核对输入尺寸。", rule["part_name"])) from None
            count = quantity(rule["quantity_rule"], width, height, depth)
            code = rule["fixed_material_code"] or material
            sheet = rule["sheet_thickness_mm"]
            if series in FLEXIBLE_THICKNESS and sheet == 1.5:
                sheet = thickness
            unit_weight = area * sheet * densities[code]
            subtotal = area * sheet * count * densities[code]
            parts.append({"item": rule["part_name"], "material": code, "thickness": sheet, "quantity": count,
                          "unit_weight": weight_round(unit_weight), "net_weight": weight_round(subtotal),
                          "billable_weight": weight_round(subtotal * waste)})
        return {"parts": parts, "net_weight": weight_round(sum(row["net_weight"] for row in parts)),
                "billable_weight": weight_round(sum(row["billable_weight"] for row in parts)),
                "waste_factor": waste}
