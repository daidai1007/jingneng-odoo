"""Build private cabinet material, coating and labour references from the source workbooks."""

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re

from openpyxl import load_workbook


FORMULA_SERIES = {"JA", "JE", "JK", "JM", "JP", "JS"}
SHEET_SERIES = {
    "JC（豪华型）": ("JC", "豪华型"), "JC（标配型）": ("JC", "标配型"),
    "JC（标配版）": ("JC", "标配型"), "JP超宽柜": ("JP WIDE", ""),
    "JS超宽柜": ("JS WIDE", ""), "JQ": ("JQ", ""), "操作台": ("操作台", ""),
    **{name: (name, "") for name in FORMULA_SERIES},
    **{f"{name}{door}": (name, door) for name in ("JS", "JP") for door in ("单门", "双门")},
}


def cell(value):
    return "" if value is None else str(value).strip()


def money(value):
    return f"{value:,.2f}" if isinstance(value, (int, float)) else cell(value)


def sheets(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook:
            yield sheet.title, list(sheet.values)
    finally:
        workbook.close()


def origin(path, sheet, line, column=""):
    return f"{path.name} / {sheet} / 第{line}行{column}"


def specifications(path, kind, method, names=None):
    for title, table in sheets(path):
        if names is not None and title not in names:
            continue
        series, configuration = SHEET_SERIES[title]
        headers = table[1]
        for line, cells in enumerate(table[2:], 3):
            if type(cells[0]) is not int:
                continue
            values = dict(zip(headers, cells))
            dimensions = tuple(values[col] for col in ("宽度", "深度", "高度"))
            if not all(isinstance(value, (int, float)) and value > 0 for value in dimensions):
                raise ValueError(f"无有效尺寸：{origin(path, title, line)}")
            material = cell(values.get("材质"))
            quantity, formula, weight = "", "", None
            if kind == "plate":
                amount = None
                weight = values.get("材料重量")
                if not isinstance(weight, (int, float)) or not math.isfinite(weight) or weight <= 0:
                    raise ValueError(f"无有效重量：{origin(path, title, line)}")
            elif kind == "coating":
                amount = values.get("喷塑成本", values.get("塑粉费用"))
                quantity = cell(values.get("材料面积"))
                formula = money(values.get("喷塑公式值"))
            elif method == "核对值":
                # JE has duplicate headers for the reference and formula columns.
                index = next(i for i, name in enumerate(headers) if name in {"人工", "人工（台/元）"})
                amount, result = cells[index:index + 2]
                formula = money(result)
                quantity = cell(cells[index - 1])
            else:
                amount = values.get("人工（台/元）")
            row = {
                "kind": kind, "entry_type": "specification", "cabinet_series": series,
                "configuration": configuration, "item": cell(values.get("型号")), "material": material,
                "specification": " × ".join(f"{value:g}" for value in dimensions),
                "quantity": quantity, "reference_cost": money(amount), "formula_cost": formula,
                "basis": method, "note": cell(values.get("备注")),
                "source": origin(path, title, line),
            }
            if weight is not None:
                row["weight_kg"] = weight
            yield (series, dimensions, material, amount), row


def formula_sections(rows, offset, columns):
    variant, configuration = "", ""
    for index, row in enumerate(rows):
        cells = [cell(value) for value in row[offset:offset + columns]]
        cells.extend([""] * (columns - len(cells)))
        door, item, expression = cells[:3]
        if "明细与公式" in door:
            variant = "柜体料厚 2 mm" if "料厚改2" in door else "原表常规"
        if not expression or expression == "面积公式" or not item:
            continue
        if door == "单门/双门" and index + 1 < len(rows):
            code = re.fullmatch(r"(\d+)/(\d+)", cell(rows[index + 1][offset]))
            configuration = f"单门 {code[1]} / 双门 {code[2]}" if code else door
        yield index + 1, variant, configuration, cells[1:]


def coating_rules(path):
    for title, rows in sheets(path):
        series, _ = SHEET_SERIES[title]
        for offset, column in ((0, ""), (6, "（G–J列）")) if title == "JS" else ((0, ""),):
            for line, variant, configuration, (item, expression, quantity) in formula_sections(rows, offset, 4):
                yield {"kind": "coating", "entry_type": "rule", "cabinet_series": series,
                       "configuration": configuration, "item": item, "basis": variant,
                       "quantity": quantity, "expression": expression,
                       "source": origin(path, title, line, column)}


def plate_rules(path):
    for title, rows in sheets(path):
        series, _ = SHEET_SERIES[title]
        sections = ((0, ""), (7, "（H–M列）")) if title in {"JS", "JP"} else ((0, ""),)
        for offset, column in sections:
            for line, variant, configuration, cells in formula_sections(rows, offset, 6):
                item, expression, thickness, quantity, material = cells
                yield {"kind": "plate", "entry_type": "rule", "cabinet_series": series,
                       "configuration": configuration, "item": item, "basis": variant,
                       "thickness": thickness, "quantity": quantity, "material": material,
                       "expression": expression, "source": origin(path, title, line, column)}


def labour_rules(path):
    for title, rows in sheets(path):
        if title not in FORMULA_SERIES:
            continue
        for line, row in enumerate(rows[2:], 3):
            material, expression = map(cell, row[:2])
            if material and expression.startswith("人工"):
                yield {"kind": "labor", "entry_type": "rule", "cabinet_series": title,
                       "material": material, "expression": expression,
                       "source": origin(path, title, line)}


def build(cost):
    paint = cost / "喷塑成本"
    labour = cost / "人工成本"
    rules = [*coating_rules(paint / "JS,JP,JA,JE,JK,JM面积公式.xlsx"),
             *labour_rules(labour / "人工公式xlsx.xlsx")]
    coat = [row for _, row in specifications(paint / "喷塑成本公式核对表xlsx.xlsx", "coating", "核对值", FORMULA_SERIES)]
    coat += [row for _, row in specifications(paint / "产品喷塑经验值表.xlsx", "coating", "经验值")]

    checked = defaultdict(list)
    for key, row in specifications(labour / "人工公式表xlsx.xlsx", "labor", "核对值", FORMULA_SERIES):
        checked[key].append(row)
    counts = defaultdict(int)
    experience = list(specifications(labour / "人工经验值表.xlsx", "labor", "经验值"))
    for key, _ in experience:
        counts[key] += 1
    labor = []
    for key, row in experience:
        matches = checked.get(key, [])
        if len(matches) == counts[key] == 1:
            matched = checked.pop(key)[0]
            row.update(quantity=matched["quantity"], formula_cost=matched["formula_cost"],
                       formula_source=matched["source"], note=matched["note"])
        labor.append(row)
    labor.extend(row for unmatched in checked.values() for row in unmatched)
    materials = cost / "材料重量"
    parts = plate_rules(materials / "JS,JP,JA,JE,JK,JM材料明细-面积公式.xlsx")
    weights = specifications(materials / "JC,JQ,JP超宽，JS超宽，操作台重量表.xlsx", "plate", "重量表")
    result = [*rules, *coat, *labor, *parts, *(row for _, row in weights)]
    if not result or len(result) != len({row["source"] for row in result}):
        raise ValueError("成本资料为空或存在重复来源。")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cost", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    local = Path(__file__).resolve().parents[1] / "jingneng/local"
    if not args.output.resolve().is_relative_to(local.resolve()):
        parser.error(f"输出必须位于 {local}")
    rows = build(args.cost)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rows, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    for kind in ("coating", "labor", "plate"):
        selected = [row for row in rows if row["kind"] == kind]
        print(kind, len(selected), "series", len({row["cabinet_series"] for row in selected}))
