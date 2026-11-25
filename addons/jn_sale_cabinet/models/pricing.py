# Derived from Odoo; LGPL-3.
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
_logger = logging.getLogger(__name__)
from .cabinet_rules import _cabinet_door_options, _normalize_cabinet_values, _cabinet_accessory_allocations, _CABINET_DOORS

_SELECTION_PRICING_WORKER = "import ast, builtins, copy, hashlib, importlib, json, math, symtable, sys\nfrom pathlib import Path\nsys.dont_write_bytecode = True\nsource = Path(sys.argv[1])\nsys.path.insert(0, str(source))\ndata = json.load(sys.stdin)\n\nclass OriginalFunctions:\n    # Reuse only requested non-UI functions from the mixed client modules.\n    # No Qt import, application construction, or replacement pricing formula.\n    def __init__(self, name):\n        self.path = source / (name + '.py')\n        self.text = self.path.read_text(encoding='utf-8-sig')\n        self.nodes = {}\n        self.prior = {}\n        self.ns = {'__name__': 'odoo_quote_original_functions', '__builtins__': builtins.__dict__}\n        body = ast.parse(self.text).body\n        nodes = [child for node in body for child in (node.body if isinstance(node, ast.Try) else [node])]\n        for node in nodes:\n            names = []\n            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):\n                names = [node.name]\n            elif isinstance(node, ast.Assign):\n                names = [n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name)]\n            elif isinstance(node, ast.ImportFrom):\n                names = [n.asname or n.name for n in node.names]\n            elif isinstance(node, ast.Import):\n                names = [n.asname or n.name.split('.')[0] for n in node.names]\n            for key in names:\n                if key in self.nodes:\n                    self.prior[key] = self.nodes[key]\n                self.nodes[key] = node\n        self.loading = set()\n    def get(self, name):\n        if name in self.ns:\n            return self.ns[name]\n        if hasattr(builtins, name):\n            return getattr(builtins, name)\n        if name in self.loading:\n            return None\n        node = self.nodes.get(name)\n        if node is None:\n            raise ValueError('原规则依赖缺失：' + name)\n        if isinstance(node, ast.ClassDef):\n            raise ValueError('计价路径不允许加载界面类：' + name)\n        if isinstance(node, ast.ImportFrom) and (node.module or '').startswith(('PySide6', 'shiboken6')):\n            raise ValueError('计价路径不允许加载界面依赖')\n        if isinstance(node, ast.Assign) and name in self.prior and any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id == name for n in ast.walk(node.value)):\n            self.nodes[name] = self.prior[name]\n            self.get(name)\n            self.nodes[name] = node\n        self.loading.add(name)\n        if not isinstance(node, (ast.Import, ast.ImportFrom)):\n            table = symtable.symtable(ast.unparse(node), str(self.path), 'exec')\n            deps = set()\n            def visit(table):\n                for symbol in table.get_symbols():\n                    if symbol.is_referenced() and symbol.is_global():\n                        deps.add(symbol.get_name())\n                for child in table.get_children():\n                    visit(child)\n            visit(table)\n            for dependency in deps - {name}:\n                if dependency not in self.ns and not hasattr(builtins, dependency):\n                    self.get(dependency)\n        unit = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), node], type_ignores=[])\n        ast.fix_missing_locations(unit)\n        exec(compile(unit, str(self.path), 'exec'), self.ns)\n        self.loading.remove(name)\n        return self.ns[name]\n\noperation = data['operation']\nif operation == 'defaults':\n    original = OriginalFunctions('scheme2_ui')\n    document = ast.parse(original.text)\n    definition = next(node for node in ast.walk(document) if isinstance(node, ast.Assign)\n                      and any(isinstance(target, ast.Attribute) and target.attr == 'scheme2_defaults' for target in node.targets))\n    if not isinstance(definition.value, ast.Dict):\n        raise ValueError('原程序默认计价参数结构已变化，请核对版本')\n    names = {node.id for node in ast.walk(definition.value) if isinstance(node, ast.Name)}\n    for name in names:\n        original.get(name)\n    output = eval(compile(ast.Expression(body=definition.value), str(original.path), 'eval'), original.ns)\n    surfaces = original.get('SURFACE_DEFAULT_PRICES')\n    output['surface_prices'] = {key: surfaces[label] for key, label in [('orange', '橘纹'), ('gloss', '平光'), ('none', '无')]}\nelif operation == 'match':\n    original = OriginalFunctions('attachment_v2_client')\n    match = original.get('match_catalog_attachment')\n    selected_input = original.get('selected_input')\n    selected, explanations = [], []\n    for allocation in data['allocations']:\n        if not allocation.get('selected', True):\n            continue\n        index = allocation.get('cabinet_index')\n        if allocation.get('scope') == 'cabinet':\n            if type(index) is not int or index < 0 or index >= len(data['cabinets']):\n                raise ValueError('附件柜位无效：' + allocation['name'])\n            target = data['cabinets'][index]\n        else:\n            target = data['environment']\n        family = target['product_code'].split('_')[0]\n        box_products = OriginalFunctions('scheme2_ui').get('CONTROL_BOX_ATTACHMENT_PRODUCTS')\n        choices = [row for row in data['catalog']['items'] if row['item_name'] == allocation['name']\n                   and not (row.get('category_level1') == '控制箱附件' and family not in box_products)\n                   and not (row.get('category_level1') == '控制柜附件' and family not in {'JS', 'JP', 'JM'})]\n        categories = {row.get('category_level1', '') for row in choices}\n        if len(categories) > 1 and not allocation.get('category_level1'):\n            raise ValueError('附件有多个适用分类，请明确分类后计价：' + allocation['name'])\n        selection = {'item_name': allocation['name'], 'category_level1': allocation.get('category_level1') or (next(iter(categories)) if len(categories) == 1 else ''),\n                     'quantity': allocation['quantity'], 'attachment_price_sign': 1,\n                     'manual_inputs': allocation.get('manual_inputs') or {}}\n        if allocation.get('model_code'):\n            selection['model_code'] = allocation['model_code']\n        dimensions = tuple(target[key] for key in ('width_mm', 'height_mm', 'depth_mm'))\n        found = match(selection, data['catalog']['items'], dimensions, target['product_code'],\n                      target.get('base_height_mm'), target['material_code'])\n        if not found:\n            raise ValueError('附件未匹配到唯一有效规格，请完善规格/型号：' + allocation['name'])\n        if original.get('installation_board')(selection) or original.get('is_base_attachment')(selection):\n            resolved = original.get('resolve_installation_board')(selection, found, data['catalog']['data_version'])\n        elif original.get('size_match_attachment_name')(selection):\n            resolved = original.get('resolve_size_matched_attachment')(selection, found, data['catalog']['data_version'])\n        else:\n            resolved = {**found, **selection, 'catalog_version': data['catalog']['data_version']}\n        if allocation.get('scope') == 'cabinet' and len(data['cabinets']) > 1:\n            resolved['ganged_cabinet_index'] = index\n        selected.append(selected_input(resolved, target.get('base_height_mm')))\n        explanations.append(resolved)\n    output = {'selected': selected, 'matched': explanations}\nelif operation == 'finish':\n    original = OriginalFunctions('scheme2_ui')\n    item = data['item']\n    response = data['response']\n    item.update(formula=copy.deepcopy(response['formula_cost']), quick=copy.deepcopy(response['quick_quote']),\n                attachments=copy.deepcopy(response.get('attachments') or []),\n                quote_line_id=response.get('quote_line_id'), attachment_contract=2,\n                manufacturing_cost_basis='quoted_unit_4pct_v1', tax_cost_basis='quoted_less_display_costs_15pct_v1',\n                gross_margin_basis='production_plus_cost_freight_v1')\n    # The server owns formula prices. Only validated size-generated sale overrides\n    # from the original matcher are merged, using the original client function.\n    matcher = OriginalFunctions('attachment_v2_client')\n    if len(item['attachments']) != len(data['matched']):\n        raise ValueError('附件计算结果数量与选择不一致')\n    remaining = list(item['attachments'])\n    merged = []\n    for selected in data['matched']:\n        costs = [row for row in remaining if row.get('attachment_price_id') == selected.get('attachment_price_id')\n                 and row.get('ganged_cabinet_index') == selected.get('ganged_cabinet_index')\n                 and float(row.get('quantity', 1)) == float(selected.get('quantity', 1))]\n        if not costs:\n            raise ValueError('附件结果与匹配规格不一致：' + str(selected.get('item_name', '')))\n        cost = costs[0]\n        remaining.remove(cost)\n        merged.append(matcher.get('merge_cost')(selected, cost))\n    item['attachments'] = merged\n    if item.get('freight_mode') == 'AUTO':\n        import freight_state\n        item['freight_basis'] = freight_state.AUTO_FREIGHT_BASIS\n        freight_state.sync_item_freight(item)\n    original.get('_recalculate_item_management')(item)\n    if item['formula'].get('tax_cost_error') or item['formula'].get('total_cost') is None:\n        raise ValueError(item['formula'].get('tax_cost_error') or '成本结果不完整')\n    values = original.get('_row_values')(item)\n    headings = original.get('HEADERS')\n    order = original.get('COST_DISPLAY_ORDER')\n    money_columns = original.get('MONEY_COLUMNS')\n    frozen = {heading: (original.get('_money')(values[order[column]]) if column in money_columns else str(values[order[column]]))\n              for column, heading in enumerate(headings)}\n    item['quote_cost_display'] = {'schema': 1, 'values': frozen,\n                                 'price_breakdown': original.get('_cost_price_components')(item)}\n    item['quote_display'] = {'unit_price': values[15], 'total': values[16], 'quantity': item['quantity']}\n    output = {'item': item, 'price_unit': values[15], 'line_total': values[16]}\nelse:\n    raise ValueError('未知计价处理步骤')\noutput['source_sha256'] = hashlib.sha256(original.path.read_bytes()).hexdigest()\nprint(json.dumps(output, ensure_ascii=False, allow_nan=False))\n"
_SELECTION_PRICING_DEFAULT_CACHE = {}


class SaleOrder(models.Model):
    _inherit = "sale.order"

    saved_quote_linked = fields.Boolean(compute="_compute_saved_quote_linked")

    @api.depends("client_order_ref")
    def _compute_saved_quote_linked(self):
        for order in self:
            order.saved_quote_linked = bool(re.fullmatch(r"AIQUOTE:(BJ-\d{8}-\d+)/V([1-9]\d*)", order.client_order_ref or ""))

    def _attach_saved_quote_case(self, case, read_at):
        self.ensure_one()
        self.check_access("write")
        if not self.env.user.has_group("base.group_user"):
            raise AccessError("原报价结果仅供内部读取。")
        expected_ref = f"AIQUOTE:{case['scheme_no']}/V{case['version']}"
        if self.client_order_ref != expected_ref or self.currency_id.name != "CNY":
            raise ValidationError("原报价编号、版本或币种不一致，未读取结果。")
        lines = self.order_line.filtered(lambda line: not line.display_type).sorted(lambda line: (line.sequence, line.id))
        rows, items = case["lines"], case["items"]
        if len(lines) != len(rows) or len(rows) != len(items):
            raise ValidationError("当前报价产品行数与原版本不一致，未读取结果。")
        from decimal import Decimal
        for line, row, item in zip(lines, rows, items, strict=True):
            expected_name = f"{row['name']}\n规格：{row['specification']}"
            # Match the same frozen commercial rows used by the original demo
            # importer. Ordinal identity remains necessary for duplicate names.
            if (line.name != expected_name
                    or Decimal(str(line.product_uom_qty)) != Decimal(str(row["quantity"]))
                    or self.currency_id.compare_amounts(line.price_unit, float(row["quick_unit"]))
                    or self.currency_id.compare_amounts(line.price_subtotal, float(row["quick_total"]))
                    or line.product_uom_id.name != row["unit"]):
                raise ValidationError("当前报价的产品、规格、单位、数量或售价与原版本不一致，原结果已保留。")
            selected = line.selection_values or {}
            for key, source_key in (("width_mm", "width_mm"), ("depth_mm", "depth_mm"),
                                    ("height_mm", "height_mm"), ("thickness_mm", "cabinet_body_thickness_mm")):
                if key in selected and selected[key] and item.get(source_key) is not None:
                    if Decimal(str(selected[key])) != Decimal(str(item[source_key])):
                        raise ValidationError("当前选型尺寸或料厚已变化，不能套用原版本成本。")
            if selected.get("material") and item.get("material_code") and selected["material"] != item["material_code"]:
                raise ValidationError("当前材质已变化，不能套用原版本成本。")
            previous = line.saved_result_snapshot or {}
            if previous and previous.get("signature") != line._saved_result_signature():
                raise ValidationError("当前参数与上次读取时不同，请先核对原报价版本，原结果已保留。")
        for ordinal, (line, item) in enumerate(zip(lines, items, strict=True), 1):
            line._store_saved_result(case, item, ordinal, read_at)
        return len(lines)

    def action_read_saved_quote_results(self):
        self.ensure_one()
        self.check_access("write")
        if not self.env.user.has_group("base.group_user"):
            raise AccessError("原报价结果仅供内部读取。")
        match = re.fullmatch(r"AIQUOTE:(BJ-\d{8}-\d+)/V([1-9]\d*)", self.client_order_ref or "")
        if not match:
            raise UserError("当前报价尚未关联原报价编号和版本，未读取结果。")
        from runpy import run_path
        from ..services import quote_client
        helper = vars(quote_client)
        number, version = match[1], int(match[2])
        selected = None
        try:
            with helper["QuoteClient"]() as client:
                header = next((row for row in client.list_quotes() if row["scheme_no"] == number), None)
                if header is None:
                    raise UserError("原报价记录不可见或已移除，原结果已保留。")
                detail = client.detail(number)
                for found, company, date, items, total, provenance in helper["formal_versions"](header, detail):
                    if found == version:
                        selected = helper["normalize"](number, version, company, date, items, total)
                        selected.update(items=items, provenance=provenance, lock_version=detail.get("lock_version"),
                                        source_path="snapshot/contract_quote_snapshot" if provenance == "formal_snapshot" else f"snapshot/quote_management/versions[version={version}]")
                        break
        except UserError:
            raise
        except Exception:
            raise UserError("原报价结果暂未读取成功，请稍后重试，原结果已保留。") from None
        if selected is None:
            raise UserError("原报价未找到对应已确认版本，未使用当前草稿或其他版本代替。")
        count = self._attach_saved_quote_case(selected, fields.Datetime.to_string(fields.Datetime.now()))
        return {"type": "ir.actions.client", "tag": "display_notification", "params": {
            "title": "读取完成", "message": f"已读取 {count} 个产品的原报价结果。", "type": "success",
            "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}

    selection_pricing_error = fields.Char(string="最近计价错误", copy=False, groups="base.group_user")

    selection_quote_snapshot = fields.Json(string="选型报价计算快照", copy=False)

    selection_quote_stale = fields.Boolean(compute="_compute_selection_quote_stale")

    @api.depends("selection_quote_snapshot", "selection_price_settings", "order_line", "order_line.selection_values",
                 "order_line.product_id", "order_line.product_uom_qty", "order_line.price_unit",
                 "order_line.discount", "order_line.tax_ids", "drawing_recognition_version",
                 "pricelist_id", "currency_id", "partner_id")
    def _compute_selection_quote_stale(self):
        for order in self:
            snapshot = order.selection_quote_snapshot or {}
            order.selection_quote_stale = bool(snapshot and (
                snapshot.get("signature") != order._selection_quote_signature()))

    def _selection_quote_signature(self):
        self.ensure_one()
        inputs = {
            "partner": self.partner_id.id, "company": self.company_id.id, "price_settings": self.selection_price_settings,
            "currency": self.currency_id.id, "pricelist": self.pricelist_id.id,
            "lines": [{"id": line.id, "product": line.product_id.id,
                       "values": line.selection_values, "quantity": line.product_uom_qty,
                       "price": line.price_unit, "discount": line.discount,
                       "taxes": line.tax_ids.ids, "text": line.name,
                       "type": line.display_type, "sequence": line.sequence}
                      for line in self.order_line.sorted("id")],
            "drawings": [{"id": drawing.id, "token": drawing.recognition_token,
                          "state": drawing.state, "recognition": drawing.recognition_state,
                          "values": {name: drawing[name] for name in drawing._selection_field_names()
                                     if name != "product_template_id"},
                          "candidates": [{"id": c.id, "state": c.review_state,
                                          "excluded": c.excluded_from_quote,
                                          "values": c.review_values or c.suggested_values}
                                         for c in drawing._current_recognition_candidates()]}
                         for drawing in self.drawing_ids.sorted("id")],
        }
        return sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True,
                                 default=str).encode()).hexdigest()

    def _selection_quote_issues(self, rows):
        issues = []
        for row in rows:
            if row.get("display_type"):
                continue
            missing = []
            if not row.get("product_id") or not row.get("product_series"):
                missing.append("产品")
            for key, label in (("width_mm", "宽度"), ("depth_mm", "深度"),
                               ("height_mm", "高度"), ("quantity", "数量"),
                               ("thickness_mm", "料厚")):
                try:
                    value = float(row.get(key) or 0)
                except (TypeError, ValueError):
                    value = 0
                if not math.isfinite(value) or value <= 0:
                    missing.append(label)
            if not row.get("material"):
                missing.append("材质")
            allocations = (row.get("accessory_selection_data") or {}).get("allocations", [])
            if any(item.get("selected", True) and (item.get("scope") == "unassigned" or item.get("quantity") is None)
                   for item in allocations):
                missing.append("附件对象或数量")
            if row.get("source") == "drawing" and row.get("state") != "confirmed":
                missing.append("确认选型")
            if row.get("recognition_state") in ("queued", "processing"):
                missing.append("图纸仍在识别")
            if missing:
                issues.append({"key": row["key"], "missing": missing})
        return issues

    selection_price_settings = fields.Json(string="材料与计价参数", copy=True, groups="base.group_user",
        default=lambda self: self._selection_pricing_defaults())

    def _selection_pricing_defaults(self):
        client = self.env['ir.config_parameter'].sudo().get_str('sale.drawing_recognition.client')
        if not client or not (Path(client) / 'scheme2_ui.py').is_file():
            return {}
        key = (client, (Path(client) / 'scheme2_ui.py').stat().st_mtime_ns)
        if key not in _SELECTION_PRICING_DEFAULT_CACHE:
            _SELECTION_PRICING_DEFAULT_CACHE[key] = self._selection_pricing_worker('defaults', {})
        return json.loads(json.dumps(_SELECTION_PRICING_DEFAULT_CACHE[key]))

    @api.constrains('selection_price_settings')
    def _check_selection_price_settings(self):
        for order in self:
            settings = order.selection_price_settings or {}
            for key in ('galvanized_price', 'carbon_price', 'stainless_304_price', 'stainless_316_price', 'waste_factor'):
                if key in settings and (isinstance(settings[key], bool) or not isinstance(settings[key], (int, float))
                    or not math.isfinite(settings[key]) or settings[key] <= 0):
                    raise ValidationError('材料单价和废料系数必须为有效正数。')

    def _selection_pricing_worker(self, operation, payload):
        client_path = self.env['ir.config_parameter'].sudo().get_str('sale.drawing_recognition.client')
        if not client_path or not (Path(client_path) / 'scheme2_ui.py').is_file():
            raise UserError('原报价规则目录未配置，当前价格未修改。')
        try:
            completed = subprocess.run([sys.executable, '-c', _SELECTION_PRICING_WORKER, client_path],
                input=json.dumps({'operation': operation, **payload}, ensure_ascii=False, allow_nan=False, default=str).encode('utf-8'),
                capture_output=True, timeout=35,
                env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1'},
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if completed.returncode:
                lines = completed.stderr.decode('utf-8', errors='replace').strip().splitlines()
                message = lines[-1] if lines else '原规则处理失败'
                raise UserError(message.removeprefix('ValueError: ')[:350])
            return json.loads(completed.stdout.decode('utf-8'))
        except (subprocess.SubprocessError, OSError, ValueError):
            raise UserError('原报价规则处理未完成，当前价格未修改。') from None

    def _selection_pricing_request(self, client, path, payload=None):
        from urllib.request import Request
        from urllib.error import HTTPError, URLError
        allowed = {'/api/products/catalog', '/api/attachments/catalog?v=2',
                   '/api/attachments/preview', '/api/quotes/calculate-dual', '/api/quotes/calculate-ganged'}
        if path not in allowed:
            raise ValidationError('无效的计价请求。')
        body = None if payload is None else json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        try:
            with client.opener.open(Request(client.origin + path, data=body, headers=client.headers), timeout=180) as response:
                return json.load(response)
        except HTTPError as error:
            try:
                detail = json.loads(error.read(262144)).get('message', '')
            except (ValueError, OSError):
                detail = ''
            if detail and re.search('[\u4e00-\u9fff]', detail) and not re.search('postgres|password|connection|SELECT |INSERT |UPDATE ', detail, re.I):
                raise UserError(f'原计价服务：{detail[:280]}。当前订单金额未修改。') from None
            raise UserError(f'原计价服务返回 HTTP {error.code}，当前订单金额未修改。') from None
        except (URLError, TimeoutError, ValueError, OSError):
            raise UserError('原计价服务连接未完成。当前金额已保留，请勿连续点击；稍后重新计算。') from None

    def _selection_pricing_plan(self, row, products, catalog):
        line = self.env['sale.order.line'].browse(row['line_id'])
        values = dict(line.selection_values or {})
        settings = dict(self.selection_price_settings or self._selection_pricing_defaults())
        series = row['product_series']
        if self.currency_id.name != 'CNY':
            raise UserError('原报价服务以人民币计价，请先使用人民币价目表。')
        quantity = float(row['quantity'])
        if quantity != int(quantity) or quantity <= 0:
            raise ValidationError('原报价规则要求订单数量为正整数。')
        material = str(row['material']).strip().upper()
        if material not in ('SECC', 'SUS304', 'SUS316'):
            raise ValidationError('请选择 SECC、SUS304 或 SUS316 材质后重新计算。')
        cabinets = row['cabinet_configuration']['cabinets']
        children = []
        available = {entry['product_code'] for entry in products['items']}
        for cabinet in cabinets:
            single, double = cabinet['single_door_count'], cabinet['double_door_count']
            variant = 'SINGLE' if single else 'DOUBLE'
            code = ({'JC': 'JC_EXP', 'JQ': 'JQ_EXP', 'JP WIDE': 'JP_WIDE_EXP',
                     'JS WIDE': 'JS_WIDE_EXP', '操作台': 'OP_TABLE_EXP'}.get(series)
                    or ('JA_SINGLE' if series == 'JA' else f'{series}_{variant}' if series in ('JE', 'JP', 'JS') else series))
            if code not in available:
                raise ValidationError(f'原价格目录中没有当前产品及门型：{series}。')
            profile = values.get('variant_code') or ('WIDE' if 'WIDE' in series else variant)
            model = str(values.get('model_code') or '')
            if series == 'JC' and profile not in ('LUXURY', 'STANDARD') and not re.search(r'-[12]$', model):
                raise ValidationError('JC 需要明确豪华型(-1)或标配型(-2)型号，不能自动选择其中一个价格。')
            child = {'quote_id': 'ODOO_' + uuid.uuid4().hex, 'product_code': code, 'variant_code': profile,
                'model_code': model, 'material_code': material, 'width_mm': cabinet['width_mm'],
                'height_mm': row['height_mm'], 'depth_mm': row['depth_mm'],
                'single_door_count': single, 'double_door_count': double, 'door_position': cabinet['door_position'],
                'cabinet_body_thickness_mm': row['thickness_mm'], 'waste_factor': float(settings.get('waste_factor', 1.2)),
                'coating_type': {'orange': '橘纹', 'gloss': '平光', 'none': '不喷塑'}.get(row.get('coating_type'), row.get('coating_type') or '橘纹'),
                'quote_date': fields.Date.to_string(fields.Date.context_today(self)),
                'pricing_basis': 'per_unit_set_v1', 'attachments': []}
            material_key = {'SECC': 'carbon_price', 'SUS304': 'stainless_304_price', 'SUS316': 'stainless_316_price'}[material]
            child.update(galvanized_sheet_unit_price_override=settings.get('galvanized_price'),
                carbon_steel_unit_price_override=settings.get('carbon_price'),
                material_unit_price_override=settings.get(material_key),
                surface_treatment_unit_price_override=(settings.get('surface_prices') or {}).get(row.get('coating_type'), settings.get('surface_price')))
            for key in ('galvanized_sheet_unit_price_override', 'carbon_steel_unit_price_override',
                        'material_unit_price_override', 'surface_treatment_unit_price_override', 'base_height_mm'):
                if values.get(key) is not None:
                    child[key] = values[key]
            children.append(child)
        if not children:
            raise ValidationError('请先填写有效的柜体宽度。')
        environment = {**children[0], 'width_mm': row['width_mm'], 'attachment_contract': 2,
                       'attachment_material_price_contract': 1, 'ganged_cabinet_count': len(children)}
        dimensions = [{key: child[key] for key in ('product_code', 'material_code', 'width_mm', 'height_mm',
                      'depth_mm', 'single_door_count', 'double_door_count', 'door_position', 'cabinet_body_thickness_mm')}
                      for child in children]
        if len(children) > 1:
            environment.update(ganged_cabinets=dimensions, ganged_cabinet_inputs=dimensions)
        allocations = (row.get('accessory_selection_data') or {}).get('allocations', [])
        if any(a.get('selected', True) and a.get('scope') not in ('cabinet', 'group') for a in allocations):
            raise ValidationError('请先为所选附件明确柜位或整组归属。')
        matched = self._selection_pricing_worker('match', {'catalog': catalog, 'allocations': allocations,
            'cabinets': children, 'environment': environment})
        if len(matched['selected']) > 100:
            raise ValidationError('一行最多支持100项附件，请合并重复项目。')
        environment['attachments'] = matched['selected']
        item = {**environment, 'name': line.quotation_name or row['product_name'],
                'specification': line.quotation_specification or '', 'quantity': int(quantity),
                'quick_discount': line.selection_discount_coefficient,
                'freight_mode': values.get('freight_mode', 'AUTO'),
                'freight_fee': float(values.get('freight_fee', 0)),
                'quick_freight_basis': 'separate_unit_freight_v1',
                'quick_freight_mode': values.get('quick_freight_mode', 'FOLLOW_COST'),
                'scheme2_cost_settings': settings}
        if item['quick_freight_mode'] == 'MANUAL':
            item['quick_freight_fee'] = values.get('quick_freight_fee')
        endpoint = '/api/quotes/calculate-dual'
        payload = environment
        if len(children) > 1:
            endpoint = '/api/quotes/calculate-ganged'
            payload = {'cabinets': children, 'attachment_total': 0, 'attachment_payload': environment}
        return {'line_id': line.id, 'endpoint': endpoint, 'payload': payload,
                'environment': environment, 'matched': matched['matched'], 'item': item,
                'catalog_version': catalog['data_version'], 'matcher_sha256': matched['source_sha256']}

    def _calculate_selection_prices(self, rows):
        self.ensure_one()
        if not self.env.user.has_group('base.group_user'):
            raise AccessError('计价仅供内部用户使用。')
        from runpy import run_path
        helper = run_path(r'G:\京能\Odoo\京能板件演示\私有导入\复核正式报价来源.py')
        try:
            with helper['QuoteClient']() as client:
                products = self._selection_pricing_request(client, '/api/products/catalog')
                catalog = self._selection_pricing_request(client, '/api/attachments/catalog?v=2')
                if catalog.get('status') != 'ACTIVE' or catalog.get('attachment_contract') != 2:
                    raise UserError('原报价附件目录尚未启用，当前金额已保留。')
                plans = [self._selection_pricing_plan(row, products, catalog) for row in rows]
                # Validate every attachment before any persistent calculation request.
                for plan in plans:
                    if not plan['environment']['attachments']:
                        continue
                    preview = self._selection_pricing_request(client, '/api/attachments/preview', plan['environment'])
                    self._selection_validate_pricing_response(preview, plan, attachments_only=True)
                results = {}
                for plan in plans:
                    response = self._selection_pricing_request(client, plan['endpoint'], plan['payload'])
                    resolved_risks = self._selection_validate_pricing_response(response, plan)
                    finished = self._selection_pricing_worker('finish', {'item': plan['item'], 'response': response, 'matched': plan['matched']})
                    finished.update(response=response, request=plan['payload'], catalog_version=plan['catalog_version'],
                                    matcher_sha256=plan['matcher_sha256'], account=helper['ACCOUNT'], resolved_risks=resolved_risks)
                    results[plan['line_id']] = finished
                return results
        except (UserError, ValidationError, AccessError):
            raise
        except Exception:
            _logger.exception('Original quotation calculation did not complete')
            raise UserError('原报价计算未完成，当前订单价格和历史结果已保留。') from None

    def _selection_validate_pricing_response(self, response, plan, attachments_only=False):
        attachments = response.get('attachments') or []
        if len(attachments) != len(plan['matched']):
            raise ValidationError('原服务返回的附件数量不一致，当前金额未修改。')
        for attachment in attachments:
            if attachment.get('status') in ('ERROR', 'PENDING_MANUAL') or attachment.get('pending_manual_dimensions'):
                line = self.env['sale.order.line'].browse(plan['line_id'])
                values = json.loads(json.dumps(line.selection_values or {}))
                for allocation in (values.get('accessory_selection_data') or {}).get('allocations', []):
                    if allocation.get('name') == attachment.get('item_name') and (len(plan['item'].get('ganged_cabinets') or []) <= 1 or allocation.get('cabinet_index') == attachment.get('ganged_cabinet_index')):
                        allocation['manual_parameters'] = [p for p in attachment.get('required_parameters', []) if p.get('source') == 'MANUAL']
                line.selection_values = values
                raise ValidationError('附件需要补充实际尺寸：' + str(attachment.get('item_name') or '') + '。请在配置内填写后重新计算，当前金额已保留。')
            if attachment.get('catalog_version') != plan['catalog_version']:
                raise ValidationError('附件目录版本已变化，请重新匹配，当前金额未修改。')
            for key in ('quick_amount', 'formula_amount'):
                if key == 'formula_amount' and attachment.get('status') == 'QUICK_ONLY':
                    continue  # Explicit original rule: sale-only attachments have no formula cost.
                value = attachment.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValidationError('附件计算结果不完整，当前金额未修改。')
        if attachments_only:
            return
        for section, keys in (('formula_cost', ('material_cost', 'auxiliary_cost', 'labor_cost', 'spray_cost', 'total_cost')),
                              ('quick_quote', ('base_price', 'total_cost'))):
            for key in keys:
                value = (response.get(section) or {}).get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValidationError('原价格库未命中完整计价规则，当前金额未修改。')
        if not response.get('quote_line_id'):
            raise ValidationError('原服务没有返回完整计算快照，当前金额未修改。')
        resolved = []
        children = response.get('ganged_cabinet_results') or [response]
        expected = plan['payload'].get('cabinets') or [plan['payload']]
        summaries = (response.get('formula_cost') or {}).get('ganged_cabinet_costs') or []
        context_matches = len(children) == len(expected) and response.get('quote_id') == expected[0].get('quote_id')
        if len(expected) > 1:
            context_matches = context_matches and len(summaries) == len(expected)
            for summary, submitted, child in zip(summaries, expected, children):
                context_matches = context_matches and child.get('quote_id') == submitted.get('quote_id') and all(
                    str(summary.get(key)) == str(submitted.get(key)) for key in ('product_code',)) and all(
                    float(summary.get(key, -1)) == float(submitted[key]) for key in ('width_mm', 'height_mm', 'depth_mm'))
        def verified_material(child, submitted):
            from decimal import Decimal, ROUND_HALF_UP
            formula = child.get('formula_cost') or {}
            parts = formula.get('cabinet_material_part_details') or []
            if formula.get('cabinet_material_method') != 'AREA_FORMULA' or not formula.get('cabinet_material_version') or not parts:
                return False
            total, weight = Decimal(0), Decimal(0)
            for part in parts:
                material = part.get('material_code')
                if material != (part.get('fixed_material_code') or submitted['material_code']):
                    return False
                key = 'galvanized_sheet_unit_price_override' if material == 'SGCC' else 'carbon_steel_unit_price_override' if material == 'SECC' else 'material_unit_price_override'
                numbers = [part.get(key) for key in ('material_unit_price','billable_weight_kg','material_cost','area_m2','internal_quantity','density_g_cm3','net_weight_kg','sheet_thickness_mm','waste_factor')] + [submitted.get(key)]
                if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) for v in numbers):
                    return False
                price, billable, cost, area, quantity, density, net, thickness, waste, selected_price = numbers
                if not part.get('rule_id') or not part.get('source_sheet') or min(area,quantity,billable,cost,net) < 0 or min(price,density,thickness,waste) <= 0:
                    return False
                if abs(price-selected_price)>1e-8 or abs(waste-submitted['waste_factor'])>1e-8 or abs(cost-price*billable)>1e-5 or abs(net-area*thickness*quantity*density)>1e-5 or abs(billable-net*waste)>1e-5:
                    return False
                total += Decimal(str(cost)); weight += Decimal(str(billable))
            return total.quantize(Decimal('.01'),rounding=ROUND_HALF_UP) == Decimal(str(formula['material_cost'])).quantize(Decimal('.01')) and abs(float(weight)-formula.get('corrected_material_weight_kg',-1))<1e-7
        material_replaced = context_matches and all(verified_material(child, submitted) for child,submitted in zip(children,expected))
        original_flags = [(index,flag) for index,child in enumerate(children) for flag in child.get('risk_flags',[])]
        for risk_index,flag in enumerate(response.get('risk_flags',[])):
            if not (flag.get('severity') in ('blocker','error') or flag.get('blocking')):
                continue
            if flag.get('code') == 'formula_material_cost_missing' and material_replaced and risk_index < len(original_flags) and original_flags[risk_index][1] == flag:
                child_index=original_flags[risk_index][0]
                resolved.append({'code':flag['code'],'reason':'verified_versioned_cabinet_material_replaces_legacy',
                    'risk_index':risk_index,'child_index':child_index,'quote_id':children[child_index]['quote_id'],
                    'version':children[child_index]['formula_cost']['cabinet_material_version'],
                    'checked_at':fields.Datetime.to_string(fields.Datetime.now()),
                    'basis':'submitted_context_and_part_prices_density_area_quantity_weight_cost_verified'})
            else:
                raise ValidationError('原服务计价问题：'+str(flag.get('message') or flag.get('code') or '缺少完整规则')+'，当前金额未修改。')
        return resolved

    def calculate_selection_quote(self):
        self._check_selection_table_editable()
        self.env.cr.execute("SELECT id FROM sale_order WHERE id = %s FOR UPDATE", [self.id])
        self.invalidate_recordset()
        if not self.selection_price_settings:
            self.selection_price_settings = self._selection_pricing_defaults()
        data = self.get_selection_table()
        rows = [row for row in data["rows"] if not row.get("display_type")]
        if not rows:
            return {"ok": False, "issues": [], "message": "请先添加产品或上传图纸。"}
        issues = self._selection_quote_issues(rows)
        if issues:
            return {"ok": False, "issues": issues,
                    "message": f"还有 {len(issues)} 个产品需要完善，暂未更新报价明细。"}
        before = self._selection_quote_signature()
        try:
            prices = self._calculate_selection_prices(rows)
            if self._selection_quote_signature() != before:
                raise ValidationError("产品参数已变化，请重新计算报价。")
            if not isinstance(prices, dict) or set(prices) != {row["line_id"] for row in rows}:
                raise ValidationError("报价结果与产品行不一致，本次未更新报价明细。")
            for row in rows:
                result = prices[row["line_id"]]
                value = result.get("price_unit") if isinstance(result, dict) else result
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                    raise ValidationError("报价返回了无效单价，本次未更新报价明细。")
                if isinstance(result, dict) and (not result.get("item", {}).get("quote_cost_display") or not result.get("response", {}).get("quote_line_id")):
                    raise ValidationError("报价缺少完整计算快照，本次未更新报价明细。")
        except (UserError, ValidationError) as error:
            message = str(error)
            self.selection_pricing_error = message
            self.order_line.filtered(lambda l: not l.display_type).write({"selection_pricing_error": message})
            return {"ok": False, "issues": [], "message": message}
        now = fields.Datetime.to_string(fields.Datetime.now())
        for ordinal, row in enumerate(rows, 1):
            current = self.order_line.filtered(lambda l: l.id == row["line_id"])
            result = prices[row["line_id"]]
            if not isinstance(result, dict):
                current.write({"price_unit": result})
                continue
            coefficient = result["item"]["quick_discount"]
            selection = {**(current.selection_values or {}), "quote_discount_coefficient": coefficient}
            # The original rule has already applied the selective discount.
            # Store the final unit price, with no second native line discount.
            current.write({"price_unit": result["price_unit"], "discount": 0,
                           "selection_values": selection, "selection_pricing_error": False})
            case = {"scheme_no": self.name, "version": "实时", "provenance": "current_pricing_service",
                    "source_path": result["response"]["quote_line_id"]}
            snapshot = current._saved_result_from_item(case, result["item"], ordinal, now)
            snapshot.update(service_response=result["response"], request=result["request"],
                catalog_version=result["catalog_version"], matcher_sha256=result["matcher_sha256"],
                original_rule_sha256=result["source_sha256"], account=result["account"],
                resolved_risks=result.get("resolved_risks", []), kind="current_calculation")
            current.selection_pricing_result = snapshot
        self.selection_pricing_error = False
        self.selection_quote_snapshot = {"signature": self._selection_quote_signature(),
            "calculated_at": now, "total": self.amount_total, "currency_id": self.currency_id.id,
            "count": len(rows), "source": "original_quote_service"}
        return {"ok": True, "calculation": self.get_selection_table()["calculation"]}
