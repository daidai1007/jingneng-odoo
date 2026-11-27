"""Prepare a private snapshot of the quote engine's rules and material densities."""

import argparse
import json
from pathlib import Path

from openpyxl import load_workbook


def build(bundle, density_sheet):
    original = json.loads(bundle.read_text(encoding="utf-8-sig"))
    workbook = load_workbook(density_sheet, read_only=True, data_only=True)
    try:
        headers, *rows = workbook.active.values
        densities = {}
        for row in rows:
            values = dict(zip(headers, row))
            if values.get("状态") != "当前有效":
                continue
            material = values["材质"]
            if material in densities:
                raise ValueError(f"{material} 有多条有效密度记录")
            densities[material] = values["密度"]
    finally:
        workbook.close()
    return {
        "version": original["data_version"],
        "waste_factor": original["default_waste_factor"],
        "densities": densities,
        "rules": original["rules"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("density_sheet", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    local = Path(__file__).resolve().parents[1] / "jingneng/local"
    if not args.output.resolve().is_relative_to(local.resolve()):
        parser.error(f"输出必须位于 {local}")
    data = build(args.bundle, args.density_sheet)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    print(data["version"], len(data["rules"]), "rules and", len(data["densities"]), "densities")
