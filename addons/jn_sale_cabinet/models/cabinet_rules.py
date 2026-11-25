import json
import math
import re
import unicodedata
import logging
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import timedelta
from tempfile import TemporaryDirectory
from io import BytesIO
from hashlib import sha256
from itertools import groupby
from pathlib import Path, PurePath
from psycopg2.errors import SerializationFailure
from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command, Domain
from odoo.http import request
from odoo.tools import SQL, OrderedSet, float_is_zero, float_round, format_amount, is_html_empty
from odoo.tools.mail import html_keep_url
from odoo.tools.urls import urljoin
from odoo.addons.payment import utils as payment_utils
from odoo.addons.jn_sale_catalog.models.selection_series import DRAWING_PRODUCT_SERIES


_CABINET_DOORS = ("前单开门后背板", "前双开门后背板", "前后单开门",
                  "前单开门后双开门", "前双开门后单开门", "前后双开门")

_CABINET_DOOR_POSITIONS = (("SINGLE", "PANEL", 1, 0), ("DOUBLE", "PANEL", 0, 1),
                           ("SINGLE", "SINGLE", 2, 0), ("SINGLE", "DOUBLE", 1, 1),
                           ("DOUBLE", "SINGLE", 1, 1), ("DOUBLE", "DOUBLE", 0, 2))

_CABINET_SIZED_ACCESSORIES = {"安装板", "JK安装板", "固定底座", "活动底座", "防雨顶",
                              "分段板", "内门", "玻璃门", "通风顶罩"}

def _cabinet_door_options(series):
    if series in ("JP", "JS", "JP WIDE", "JS WIDE"):
        return _CABINET_DOORS
    return _CABINET_DOORS[:2] if series in ("JA", "JE") else _CABINET_DOORS[:1]

def _normalize_cabinet_values(original):
    """Ordered widths and door positions; a set remains one native sale line."""
    values = dict(original)
    expression = str(values.get("width_expression") or "").strip()
    if not expression and values.get("width_mm"):
        expression = f"{float(values['width_mm']):g}"
    widths = []
    if expression:
        if len(expression) > 1000 or not re.fullmatch(r"\d+(?:\.\d+)?(?:\s*\+\s*\d+(?:\.\d+)?)*", expression):
            raise ValidationError("宽度请填写正数，多个柜位用半角 + 分隔，例如 600+600。")
        widths = [float(part.strip()) for part in expression.split("+")]
        if len(widths) > 20 or any(not math.isfinite(w) or w <= 0 for w in widths) or not math.isfinite(sum(widths)):
            raise ValidationError("每个柜位宽度必须大于零，一组最多支持 20 个柜位。")
    previous = values.get("cabinet_configuration") or {}
    if not isinstance(previous, dict) or previous.get("version", 1) != 1 or not isinstance(previous.get("cabinets", []), list):
        raise ValidationError("柜位配置无效，请重新选择门型。")
    old = previous.get("cabinets", [])
    if len(old) > 20 or any(not isinstance(item, dict) for item in old):
        raise ValidationError("柜位配置无效。")
    allowed = _cabinet_door_options(values.get("product_series"))
    cabinets = []
    for index, width in enumerate(widths):
        prior = old[index] if index < len(old) else {}
        manual = prior.get("door_manual") is True
        door = prior.get("door_type") if manual else None
        if not old and len(widths) == 1 and values.get("door_type") in allowed:
            door, manual = values["door_type"], True
        if manual and door not in allowed:
            raise ValidationError(f"{index + 1}号柜门型不适用于当前产品系列，请重新选择。")
        door = door or (allowed[1] if width > 800 and len(allowed) > 1 else allowed[0])
        front, rear, single, double = _CABINET_DOOR_POSITIONS[_CABINET_DOORS.index(door)]
        cabinets.append({"index": index, "width_mm": width, "door_type": door,
                         "door_manual": manual, "door_position": {"front": front, "rear": rear},
                         "single_door_count": single, "double_door_count": double})
    values.update(width_expression="+".join(f"{w:g}" for w in widths), width_mm=sum(widths),
                  cabinet_configuration={"version": 1, "cabinets": cabinets},
                  door_type=cabinets[0]["door_type"] if cabinets else values.get("door_type") or False)
    basis = {key: values.get(key) for key in ("product_series", "width_expression", "depth_mm", "height_mm",
             "material", "thickness_mm", "coating_type")}
    basis["doors"] = [item["door_type"] for item in cabinets]
    signature = sha256(json.dumps(basis, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
    values["cabinet_configuration"]["signature"] = signature
    if values.get("accessory_selection_data"):
        values["accessory_selection_data"] = _cabinet_accessory_allocations(
            values["accessory_selection_data"], cabinets, signature)
    return values

def _cabinet_accessory_allocations(data, cabinets, signature):
    """Assign known sized items to cabinets; never infer arbitrary manual multipliers."""
    if not isinstance(data, dict):
        raise ValidationError("附件选配数据无效。")
    data = dict(data)
    names = set(data.get("choices", {})) | set(data.get("manual_names", []))
    previous = data.get("allocations", [])
    if not isinstance(previous, list) or len(previous) > 1000:
        raise ValidationError("附件柜位配置无效。")
    allocations, existing = [], set()
    for raw in previous:
        if not isinstance(raw, dict) or raw.get("name") not in names:
            raise ValidationError("附件柜位不属于当前附件清单。")
        item = dict(raw)
        scope = item.get("scope")
        index = item.get("cabinet_index")
        if scope not in ("cabinet", "group", "unassigned"):
            raise ValidationError("请为附件指定柜位或整组。")
        if scope == "cabinet" and (type(index) is not int or index < 0):
            raise ValidationError("附件柜号无效。")
        if scope == "cabinet" and index >= len(cabinets):
            if item.get("automatic") and not item.get("quantity_manual"):
                continue
            scope, index = "unassigned", None
        if scope != "cabinet":
            index = None
        quantity = item.get("quantity")
        if len(cabinets) == 1:
            scope, index = "cabinet", 0
            if quantity is None and item.get("scope") == "unassigned" and not item.get("quantity_manual"):
                quantity = 1
        if quantity is not None and (isinstance(quantity, bool) or not isinstance(quantity, (int, float))
                                     or not math.isfinite(quantity) or quantity <= 0):
            raise ValidationError("附件数量必须是大于零的有效数字。")
        key = (item["name"], scope, index)
        if key in existing:
            if len(cabinets) == 1:
                previous = next(a for a in allocations if a["name"] == item["name"])
                previous["quantity"] = previous["quantity"] + quantity if previous["quantity"] is not None and quantity is not None else None
                previous["selected"] = previous["selected"] or item.get("selected", True)
                previous["quantity_manual"] = previous["quantity_manual"] or item.get("quantity_manual") is True
                continue
            raise ValidationError("同一附件在同一柜位或整组中重复，请合并数量。")
        if type(item.get("selected", True)) is not bool:
            raise ValidationError("附件选择状态无效。")
        existing.add(key)
        manual = item.get("manual_inputs") or {}
        if not isinstance(manual, dict) or len(manual) > 30 or any(not isinstance(k, str) or len(k) > 80 or isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for k, v in manual.items()):
            raise ValidationError("附件实际尺寸必须为有效正数。")
        parameters = item.get("manual_parameters") or []
        if not isinstance(parameters, list) or len(parameters) > 30 or any(not isinstance(p, dict) or not isinstance(p.get("name"), str) or len(p["name"]) > 80 for p in parameters):
            raise ValidationError("附件尺寸参数无效，请重新匹配。")
        allocations.append({"manual_inputs": manual, "manual_parameters": parameters,
                            **({"category_level1": item["category_level1"]} if item.get("category_level1") else {}),
                            "name": item["name"], "scope": scope, "cabinet_index": index,
                            "quantity": quantity, "selected": item.get("selected", True),
                            "automatic": item.get("automatic") is True,
                            "quantity_manual": item.get("quantity_manual") is True})
    for name in sorted(names):
        if any(item["name"] == name for item in allocations):
            # Keep explicit object/quantity choices, including deselection.
            if name in _CABINET_SIZED_ACCESSORIES and all(item["automatic"] for item in allocations if item["name"] == name):
                for cabinet in cabinets:
                    key = (name, "cabinet", cabinet["index"])
                    if key not in existing:
                        allocations.append({"name": name, "scope": "cabinet", "cabinet_index": cabinet["index"],
                                            "quantity": 1, "selected": data.get("choices", {}).get(name, True),
                                            "automatic": True, "quantity_manual": False})
            continue
        targets = cabinets if name in _CABINET_SIZED_ACCESSORIES or len(cabinets) == 1 else []
        if targets:
            allocations.extend({"name": name, "scope": "cabinet", "cabinet_index": c["index"],
                                "quantity": 1, "selected": data.get("choices", {}).get(name, True),
                                "automatic": True, "quantity_manual": False} for c in targets)
        else:
            allocations.append({"name": name, "scope": "unassigned", "cabinet_index": None,
                                "quantity": None, "selected": data.get("choices", {}).get(name, True),
                                "automatic": False, "quantity_manual": False})
    data.update(allocations=allocations, configuration_signature=signature)
    return data
