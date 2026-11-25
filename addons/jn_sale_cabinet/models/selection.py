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
from .drawing import SaleOrderDrawing
from .cabinet_rules import _cabinet_door_options, _normalize_cabinet_values, _cabinet_accessory_allocations, _CABINET_DOORS


class SaleOrder(models.Model):
    _inherit = "sale.order"

    drawing_ids = fields.One2many(
        "sale.order.drawing", "order_id", string="图纸与选型", copy=False,
    )

    drawing_recognition_pending = fields.Boolean(compute="_compute_drawing_recognition_progress")

    drawing_recognition_version = fields.Char(compute="_compute_drawing_recognition_progress")

    @api.depends("drawing_ids.recognition_state", "drawing_ids.recognition_token", "drawing_ids.recognition_completed_pages", "drawing_ids.state", "drawing_ids.orientation_state", "drawing_ids.orientation_data")
    def _compute_drawing_recognition_progress(self):
        for order in self:
            order.drawing_recognition_pending = any(
                (drawing.recognition_state in ("queued", "processing") or drawing.orientation_state in ("queued","processing")) for drawing in order.drawing_ids
            )
            order.drawing_recognition_version = ";".join(
                f"{drawing.id}:{drawing.recognition_state}:{drawing.recognition_token}:{drawing.recognition_completed_pages}:{drawing.orientation_state}:{len((drawing.orientation_data or {}).get("pages",{}))}:{drawing.state}"
                for drawing in order.drawing_ids
            )

    @api.readonly
    def get_drawing_recognition_progress(self):
        self.ensure_one()
        self.check_access("read")
        return {"version": self.drawing_recognition_version}

    def action_upload_drawing(self):
        self.ensure_one()
        self.check_access("write")
        if self.state not in ("draft", "sent") or self.quotation_status == "contract" or self.locked:
            raise UserError("请在可编辑的报价单中上传图纸。")
        if not self.drawing_ids and self.order_line.filtered(lambda line: not line.display_type):
            raise UserError("当前报价已添加无图纸产品，请在新的报价单中上传图纸。")
        return {
            "name": "上传图纸",
            "type": "ir.actions.act_window",
            "res_model": "sale.order.drawing",
            "views": [(self.env.ref("jn_sale_ui.sale_order_drawing_upload_form").id, "form")],
            "target": "new",
            "context": {**self.env.context, "default_order_id": self.id},
        }

    def _check_selection_table_editable(self):
        self.ensure_one()
        self.check_access("write")
        self.env["sale.order.drawing"]._check_orders_editable(self)

    def _selection_line_for_candidate(self, candidate):
        """Reuse an unambiguous prior result when the same drawing is recognized again."""
        self.ensure_one()
        direct = self.order_line.filtered(lambda line: line.selection_candidate_id == candidate)[:1]
        if direct:
            return direct
        previous = self.order_line.filtered(lambda line:
            line.selection_drawing_id == candidate.drawing_id
            and line.selection_candidate_id
            and line.selection_candidate_id.recognition_token != candidate.recognition_token
            and line.selection_candidate_id.page_number == candidate.page_number
            and line.selection_candidate_id.name == candidate.name)
        return previous if len(previous) == 1 else self.env["sale.order.line"]

    @api.readonly
    def get_selection_table(self):
        """One product table, backed by native sale lines and recognition candidates."""
        self.ensure_one()
        self.check_access("read")
        rows, used = [], set()
        names = self.env["sale.order.drawing"]._selection_field_names()

        def line_row(line):
            values = dict(line.selection_values or {})
            series = line.product_template_id.jingneng_catalog_series
            return {**values, "key": f"line_{line.id}", "line_id": line.id,
                    "product_id": line.product_id.id,
                    "product_name": line.product_id.with_context(display_default_code=False).display_name,
                    "product_series": values.get("product_series") or series or "",
                    "quantity": line.product_uom_qty, "display_type": line.display_type,
                    "text": line.name, "source": "drawing" if line.selection_drawing_id else "manual",
                    "drawing_id": line.selection_drawing_id.id,
                    "independent": bool(line.selection_drawing_id and (
                        line.selection_candidate_id and line.selection_candidate_id.recognition_token != line.selection_drawing_id.recognition_token
                        or not line.selection_candidate_id and line.selection_drawing_id.order_line_id != line)),
                    "candidate_id": line.selection_candidate_id.id, "state": "confirmed"}

        for drawing in self.drawing_ids.sorted("id"):
            candidates = drawing._current_recognition_candidates().filtered(lambda c: not c.excluded_from_quote)
            for candidate in candidates:
                line = self._selection_line_for_candidate(candidate)
                values = candidate.review_values or candidate.suggested_values or {}
                if drawing.active_recognition_id == candidate:
                    values = {name: drawing[name] for name in names
                              if name not in ("product_template_id",)}
                row = {**values, "key": f"candidate_{candidate.id}", "source": "drawing",
                       "product_name": dict(DRAWING_PRODUCT_SERIES).get(values.get("product_series"), "待选型"), "drawing_id": drawing.id,
                       "candidate_id": candidate.id, "line_id": line.id, "product_id": line.product_id.id,
                       "page": candidate.page_number, "state": candidate.review_state,
                       "recognition_state": drawing.recognition_state}
                if line:
                    used.add(line.id)
                    if line.selection_candidate_id == candidate:
                        row.update(line_row(line), key=f"candidate_{candidate.id}",
                                   recognition_state=drawing.recognition_state, page=candidate.page_number,
                                   state=candidate.review_state)
                rows.append(row)
            if not drawing._current_recognition_candidates() and not drawing.selection_row_hidden:
                line = drawing.order_line_id
                if line:
                    used.add(line.id)
                values = {name: drawing[name] for name in names if name != "product_template_id"}
                rows.append({**values, "key": f"drawing_{drawing.id}", "source": "drawing",
                             "drawing_id": drawing.id, "candidate_id": False,
                             "line_id": line.id, "product_id": line.product_id.id,
                             "product_name": line.product_id.with_context(display_default_code=False).display_name or (
                                 dict(DRAWING_PRODUCT_SERIES).get(drawing.product_series) or "待识别产品"),
                             "state": drawing.state, "recognition_state": drawing.recognition_state,
                             "placeholder": not bool(drawing.product_series or line)})
        for line in self.order_line.sorted("sequence"):
            if line.id not in used:
                rows.append(line_row(line))
        attachments = [{"id": drawing.id, "name": drawing.name, "pages": drawing.page_count,
                        "kind": drawing.file_kind,
                        "recognition_state": drawing.recognition_state,
                        "error": drawing.recognition_error or ""} for drawing in self.drawing_ids.sorted("id")]
        rows = [_normalize_cabinet_values(row) if not row.get("display_type") else row for row in rows]
        snapshot = self.selection_quote_snapshot or {}
        calculation = {"calculated": bool(snapshot),
                       "stale": bool(snapshot and snapshot.get("signature") != self._selection_quote_signature()),
                       "count": snapshot.get("count", 0),
                       "total": format_amount(self.env, snapshot.get("total", 0),
                                              self.env["res.currency"].browse(snapshot.get("currency_id")) or self.currency_id)}
        return {"rows": rows, "attachments": attachments, "calculation": calculation,
                "drawing": bool(self.drawing_ids),
                "total": format_amount(self.env, self.amount_total, self.currency_id),
                "editable": self.state in ("draft", "sent") and self.quotation_status != "contract" and not self.locked}

    @api.readonly
    def get_selection_accessory_catalog(self):
        self.ensure_one()
        self.check_access("read")
        return list(self.env["sale.order.drawing"]._accessory_catalog_for_company(self.company_id).values())

    def save_selection_line(self, payload):
        return self._save_selection_line(payload)

    def _save_selection_line(self, payload, from_drawing=False):
        self._check_selection_table_editable()
        if not isinstance(payload, dict):
            raise ValidationError("产品参数无效，请重新填写。")
        line = self.env["sale.order.line"].browse(int(payload.get("line_id") or 0)).exists()
        if line and line.order_id != self:
            raise AccessError("只能修改当前报价的产品。")
        display_type = payload.get("display_type") or False
        if display_type and display_type not in ("line_section", "line_note"):
            raise ValidationError("请选择有效的分组或备注。")
        if display_type:
            vals = {"name": str(payload.get("text") or ""), "display_type": display_type}
        else:
            product = self.env["product.product"].browse(int(payload.get("product_id") or 0)).exists()
            if not product or not product.sale_ok:
                raise ValidationError("请先选择可以销售的产品。")
            product.check_access("read")
            if (not line or product != line.product_id) and not product.filtered_domain(
                self.env["sale.order.line"]._domain_product_id()
            ):
                raise ValidationError("产品请选择机箱机柜目录中的 11 个系列；附件请在附件区域选择。")
            if product.company_id and product.company_id != self.company_id:
                raise ValidationError("请选择当前公司的产品。")
            allowed = self.env["sale.order.drawing"]._selection_field_names()
            values = dict(line.selection_values or {})
            values.update({name: payload[name] for name in allowed if name in payload
                           and name not in ("product_template_id", "dimension_assist_data")})
            accessory_data = values.get("accessory_selection_data")
            if accessory_data:
                self.env["sale.order.drawing"]._validate_accessory_selection_data(accessory_data)
                catalog = self.env["sale.order.drawing"]._accessory_catalog_for_company(self.company_id)
                previous = (line.selection_values or {}).get("accessory_selection_data") or {}
                previous_names = set(previous.get("choices", {})) | set(previous.get("manual_names", []))
                selected_names = {name for name, selected in accessory_data["choices"].items() if selected}
                if (selected_names | set(accessory_data.get("manual_names", []))) - set(catalog) - previous_names:
                    raise ValidationError("附件已不在当前附件库，请重新选择。")
            values["product_series"] = self.env["sale.order.drawing"]._series_from_product(product.product_tmpl_id)
            for key in ("quantity", "width_mm", "depth_mm", "height_mm", "thickness_mm"):
                try:
                    value = float(values.get(key) or 0)
                except (TypeError, ValueError):
                    raise ValidationError("数量、尺寸和料厚请填写有效数字。") from None
                if not math.isfinite(value) or value < 0 or (key == "quantity" and value <= 0):
                    raise ValidationError("数量必须大于零，尺寸和料厚不能为负数。")
                values[key] = value
            if "width_mm" in payload and "width_expression" not in payload:
                values["width_expression"] = f"{values['width_mm']:g}" if values["width_mm"] else ""
            values = _normalize_cabinet_values(values)
            if values.get("product_series") and values["product_series"] not in dict(DRAWING_PRODUCT_SERIES):
                raise ValidationError("请选择已有产品系列。")
            if not line and self.drawing_ids and not from_drawing:
                raise UserError("当前为图纸报价，请通过图纸选型添加产品。")
            vals = {"selection_values": values}
            if not line or line.product_id != product:
                vals["product_id"] = product.id
            if not line or line.product_uom_qty != values["quantity"]:
                vals["product_uom_qty"] = values["quantity"]
            if line and line.display_type:
                raise ValidationError("分组或备注不能转换为产品行。")
        if line:
            line.write(vals)
        else:
            line = self.env["sale.order.line"].create({"order_id": self.id, **vals})
        if not display_type:
            line._quotation_refresh_automatic_remark()
        return {"line_id": line.id,
                "product_name": line.product_id.with_context(display_default_code=False).display_name,
                "product_series": (line.selection_values or {}).get("product_series") or "",
                "values": dict(line.selection_values or {}),
                "total": format_amount(self.env, self.amount_total, self.currency_id)}

    def copy_selection_line(self, line_id):
        self._check_selection_table_editable()
        line = self.order_line.filtered(lambda l: l.id == line_id)
        if not line or line.display_type:
            raise UserError("请先保存产品后再复制。")
        copy = line.copy({"order_id": self.id, "selection_candidate_id": False,
                          "selection_drawing_id": line.selection_drawing_id.id})
        return {"line_id": copy.id}

    def remove_selection_row(self, line_id=0, drawing_id=0, candidate_id=0):
        self._check_selection_table_editable()
        if candidate_id:
            candidate = self.env["sale.order.drawing.candidate"].browse(candidate_id).exists()
            if not candidate or candidate.drawing_id.order_id != self:
                raise AccessError("识别项目不属于当前报价。")
            candidate.sudo().write({"excluded_from_quote": True})
        if line_id:
            line = self.order_line.filtered(lambda l: l.id == line_id)
            if not line:
                raise AccessError("产品不属于当前报价。")
            line.unlink()
        elif drawing_id and not candidate_id:
            drawing = self.drawing_ids.filtered(lambda d: d.id == drawing_id)
            if not drawing:
                raise AccessError("图纸不属于当前报价。")
            drawing.write({"selection_row_hidden": True})
        return True

    def open_selection_row(self, drawing_id, candidate_id=0):
        self.ensure_one()
        self.check_access("read")
        drawing = self.drawing_ids.filtered(lambda d: d.id == drawing_id)
        if not drawing:
            raise AccessError("图纸不属于当前报价。")
        if candidate_id and drawing.active_recognition_id.id != candidate_id:
            candidate = drawing._current_recognition_candidates().filtered(lambda c: c.id == candidate_id)
            if not candidate or candidate.excluded_from_quote:
                raise UserError("此识别项目已更新，请刷新后重试。")
            self._check_selection_table_editable()
            drawing._save_candidate_selection()
            drawing.write({"active_recognition_id": candidate.id})
            drawing.action_apply_recognition()
            if candidate.review_state == "confirmed":
                super(SaleOrderDrawing, drawing).write({"state": "confirmed"})
        return drawing.action_open_selection()

    def run_selection_recognition(self, drawing_id):
        self._check_selection_table_editable()
        drawing = self.drawing_ids.filtered(lambda d: d.id == drawing_id)
        if not drawing:
            raise AccessError("图纸不属于当前报价。")
        drawing.action_recognize()
        return True

    def remove_selection_attachment(self, drawing_id):
        self._check_selection_table_editable()
        drawing = self.drawing_ids.filtered(lambda d: d.id == drawing_id)
        if not drawing:
            raise AccessError("图纸不属于当前报价。")
        drawing.unlink()
        return True
