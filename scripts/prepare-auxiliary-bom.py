"""Read the local workbook and build an Odoo auxiliary catalogue payload."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from openpyxl import load_workbook


def text(value):
    if value is None:
        return ""
    if isinstance(value, float):
        return format(value, ".12g")
    return str(value).strip()


def amount(value, field, point):
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{point} 的{field}不是数字") from error
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{point} 的{field}不是有效的非负金额")
    return result


def join_values(items):
    return " / ".join(sorted(filter(None, set(items))))


def read_bom(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    grouped = defaultdict(list)
    try:
        for sheet in workbook:
            rows = iter(sheet.values)
            heading = next(rows)
            headers = [text(value) for value in next(rows)]
            if not {"物料名称", "物料编码", "价格（元）"} <= set(headers):
                raise ValueError(f"{sheet.title} 缺少物料编码、物料名称或价格列")
            prefix = re.match(r"[A-Z]+", sheet.title)
            if prefix is None:
                raise ValueError(f"{sheet.title} 未注明柜型")
            series = prefix[0]
            configuration = text(heading[heading.index("门型") + 1]) if "门型" in heading else ""
            if not configuration:
                configuration = "单门" if "单门" in sheet.title else "双门" if "双门" in sheet.title else ""
            for line, row in enumerate(rows, 3):
                values = dict(zip(headers, row))
                name = text(values.get("物料名称"))
                code = text(values.get("物料编码"))
                if not name:
                    if code:
                        raise ValueError(f"{sheet.title} 第{line}行有编码但缺少物料名称")
                    continue
                point = f"{sheet.title} / 第{line}行"
                spec = text(values.get("规格及型号"))
                material = text(values.get("材料"))
                # Uncoded parts are grouped by the name, specification and material in the workbook.
                identity = ("code", code) if code else ("uncoded", name, spec, material)
                grouped[identity].append({
                    "source_key": f"{sheet.title}:{line}", "source": point,
                    "cabinet_series": series, "configuration": configuration, "source_name": name,
                    "specification": spec, "material": material,
                    "pieces_per_unit": text(values.get("件/台")), "quantity": text(values.get("数量")),
                    "coating_area": text(values.get("喷塑面积")), "note": text(values.get("备注")),
                    "unit_price": amount(values.get("价格（元）"), "单价", point),
                    "line_total": amount(values.get("合计价格（元）"), "合计价格", point),
                })
    finally:
        workbook.close()

    products = []
    for identity, rows in sorted(grouped.items()):
        code = identity[1] if identity[0] == "code" else ""
        digest = sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()
        products.append({
            "key": digest, "source_code": code, "internal_code": code or f"JN-AUX-{digest[:10].upper()}",
            "name": join_values(row["source_name"] for row in rows),
            "specifications": join_values(row["specification"] for row in rows),
            "materials": join_values(row["material"] for row in rows),
            "series": join_values(row["cabinet_series"] for row in rows),
            "bom_rows": rows,
        })
    return products


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    local = Path(__file__).resolve().parents[1] / "jingneng/local"
    output = args.output.resolve()
    if not output.is_relative_to(local.resolve()):
        parser.error(f"Output must be stored under {local}")
    data = read_bom(args.workbook)
    if not data:
        parser.error("No BOM materials were found")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    print(len(data), "materials,", sum(len(item["bom_rows"]) for item in data), "BOM lines;",
          sum(not item["source_code"] for item in data), "without an original code")
