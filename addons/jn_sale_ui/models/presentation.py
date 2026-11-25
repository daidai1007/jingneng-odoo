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


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _quotation_customer_rows(self):
        """An explicit customer-document whitelist; no classification or internal cost fields."""
        self.ensure_one()
        self.check_access("read")
        if any(line.selection_pricing_result and (line.saved_result_state != "calculated") for line in self.order_line.sudo()):
            raise UserError("当前报价参数已变化或计算未完成，请先重新计算，再预览或下载。")
        rows, number = [], 0
        for line in self._get_order_lines_to_report():
            if line.display_type:
                rows.append({"display_type": line.display_type, "name": line.name or ""})
                continue
            number += 1
            rows.append({"display_type": False, "number": number, "name": line.quotation_name or "",
                "specification": line.quotation_specification or "", "quantity": line.product_uom_qty,
                "unit": "组" if len((line.selection_values or {}).get("cabinet_configuration", {}).get("cabinets", [])) > 1 else line.product_uom_id.display_name or "", "unit_price": line.quotation_discounted_unit,
                "total": line.quotation_discounted_total, "remark": line.quotation_remark or "",
                "unit_price_text": format_amount(self.env, line.quotation_discounted_unit, self.currency_id),
                "total_text": format_amount(self.env, line.quotation_discounted_total, self.currency_id)})
        return rows

    def action_download_customer_xlsx(self):
        self.ensure_one()
        self.check_access("read")
        return {"type": "ir.actions.act_url", "url": f"/sale/customer-quotation/{self.id}/xlsx", "target": "download"}

    def _customer_quotation_xlsx(self):
        """Write the same eight whitelisted columns as the customer PDF and portal preview."""
        import io
        import xlsxwriter
        self.ensure_one()
        self.check_access("read")
        stream = io.BytesIO()
        book = xlsxwriter.Workbook(stream, {"in_memory": True})
        sheet = book.add_worksheet("报价单")
        common = {"font_name": "Microsoft YaHei", "font_size": 11, "valign": "top", "text_wrap": True}
        text = book.add_format(common)
        heading = book.add_format({**common, "bold": True, "bottom": 1})
        amount = book.add_format({**common, "num_format": "#,##0.00"})
        title = book.add_format({**common, "font_size": 20, "align": "center"})
        sheet.merge_range(0, 0, 0, 7, "报价单", title)
        sheet.merge_range(2, 0, 2, 3, "买方：" + self.partner_id.display_name, text)
        sheet.merge_range(2, 4, 2, 7, "卖方：" + self.company_id.name, text)
        sheet.merge_range(3, 0, 3, 3, "编号：" + self.name, text)
        sheet.merge_range(3, 4, 3, 7, "日期：" + fields.Date.to_string(self.date_order.date()), text)
        sheet.merge_range(4, 0, 4, 7, "付款条款：" + (self.payment_term_id.display_name or ""), text)
        sheet.merge_range(5, 0, 5, 7, "交付日期：" + (fields.Date.to_string(self.commitment_date.date()) if self.commitment_date else ""), text)
        headers = ("序号", "名称", "规格型号（W×D×H）", "数量", "单位", "折后单价", "折后总价", "备注")
        for col, label in enumerate(headers): sheet.write(7, col, label, heading)
        position, total = 8, 0
        for row in self._quotation_customer_rows():
            if row["display_type"]:
                sheet.merge_range(position, 0, position, 7, row["name"], heading)
            else:
                values = [row["number"], row["name"], row["specification"], row["quantity"], row["unit"], row["unit_price"], row["total"], row["remark"]]
                for col, value in enumerate(values):
                    if isinstance(value, (int, float)): sheet.write_number(position, col, value, amount if col in (5, 6) else text)
                    else: sheet.write_string(position, col, value, text)
                total += row["total"]
                sheet.set_row(position, max(54, 15 * (1 + len(row["remark"]) // 32 + row["remark"].count("\n"))))
            position += 1
        sheet.merge_range(position, 0, position, 5, "合计", heading)
        sheet.write_number(position, 6, total, amount)
        for col, width in enumerate((7, 18, 26, 10, 9, 16, 18, 52)): sheet.set_column(col, col, width)
        sheet.freeze_panes(8, 0)
        sheet.set_landscape(); sheet.fit_to_pages(1, 0); sheet.repeat_rows(7)
        book.close()
        return stream.getvalue()

    @api.model
    def get_import_templates(self):
        return [
            {
                "label": self.env._("Template for Quotations"),
                "template": "/jn_sale_ui/static/sale/xls/quotations_import_template.xlsx?v=jingneng-quote2-blank",
            }
        ]

    @api.model
    def _read_custom_import_xlsx(self, book, options):
        """Read the public A4 sheet exported by the Jingneng quote program."""
        sheet_name = options.get("sheet") or ("报价2" if "报价2" in book.sheetnames else None)
        if not sheet_name:
            return None
        sheet = book[sheet_name]
        quote_headers = ("序号", "名称", "规格型号(W*D*H)", "数量", "单位", "折后单价", "折后总价", "备注")
        if tuple(cell.value for cell in sheet[10][:8]) != quote_headers:
            return None
        number_label = sheet["D1"].value
        if number_label not in (None, "编号") or (sheet["D2"].value, sheet["A4"].value) != ("日期", "买方"):
            return None
        options["sheet"] = sheet_name

        def text(value):
            return "" if value is None else str(value).strip()

        number = text(sheet["E1"].value) if number_label else ""
        customer = text(sheet["B4"].value)
        if not customer or not sheet["E2"].value:
            raise ValueError("请在报价表的 E2 和 B4 分别填写日期和买方。")
        try:
            quote_date = fields.Date.to_date(sheet["E2"].value)
        except (TypeError, ValueError) as error:
            raise ValueError("报价日期 E2 应使用 YYYY-MM-DD 格式。") from error

        company = self.env.company
        currency = company.currency_id
        if currency.name != "CNY":
            raise ValueError("报价2 的金额以人民币计价，请在人民币公司中导入。")

        order_columns = ["partner_id", "date_order"]
        order_values = [customer, quote_date]
        if number:
            order_columns.append("client_order_ref")
            order_values.append(number)
        order_fields = self.fields_get([*order_columns, "order_line"], ["string"])
        detail_fields = self.env["sale.order.line"].fields_get(
            ["product_id", "name", "product_uom_qty", "price_unit"], ["string"],
        )
        order_caption = order_fields["order_line"]["string"]
        rows = [[order_fields[key]["string"] for key in order_columns] + [
            f"{order_caption}/{detail_fields[key]['string']}"
            for key in ("product_id", "name", "product_uom_qty", "price_unit")
        ]]
        products = {}
        amounts = []
        for row_number, cells in enumerate(sheet.iter_rows(min_row=11, max_col=8, values_only=True), 11):
            index, name, specification, quantity, unit, unit_price, total, remark = cells
            if not any(value is not None and value != "" for value in cells):
                continue
            if text(name) == "合计" and not text(index):
                break
            if not all(text(value) for value in (index, name, specification, unit)):
                raise ValueError(f"报价表第 {row_number} 行缺少序号、名称、规格或单位。")
            try:
                quantity, unit_price, total = map(float, (quantity, unit_price, total))
                if not all(map(math.isfinite, (quantity, unit_price, total))) or quantity <= 0:
                    raise ValueError
            except (TypeError, ValueError) as error:
                raise ValueError(f"报价表第 {row_number} 行的数量、单价或金额无效。请用 Excel 重新计算并保存。") from error
            if currency.compare_amounts(quantity * unit_price, total):
                raise ValueError(f"报价表第 {row_number} 行的折后总价与数量乘单价不一致。")

            unit = text(unit)
            if unit not in products:
                code = "AIQUOTE-IMPORT-" + sha256(unit.encode()).hexdigest()[:12].upper()
                product = self.env["product.product"].search([
                    ("default_code", "=", code), ("sale_ok", "=", True),
                    ("company_id", "in", [False, company.id]),
                ], limit=2)
                if len(product) != 1 or product.uom_id.name != unit:
                    raise ValueError(f"当前公司缺少用于导入「{unit}」的京能报价明细产品。")
                if product.taxes_id._filter_taxes_by_company():
                    raise ValueError(f"京能报价明细产品「{unit}」设有销售税，导入会改变报价原金额。")
                products[unit] = product.display_name
            description = f"{text(name)}\n规格：{text(specification)}"
            if text(remark):
                description += f"\n{text(remark)}"
            order = order_values if not amounts else [""] * len(order_columns)
            rows.append(order + [products[unit], description, str(quantity), str(unit_price)])
            amounts.append(total)
        else:
            raise ValueError("报价表缺少合计行。")

        if not amounts:
            raise ValueError("请至少填写一条报价明细。")
        try:
            subtotal = float(total)
        except (TypeError, ValueError) as error:
            raise ValueError("报价合计无效。请用 Excel 重新计算并保存。") from error
        if not math.isfinite(subtotal) or currency.compare_amounts(math.fsum(amounts), subtotal):
            raise ValueError("报价表的合计与折后明细金额不一致。")
        return len(rows), rows

    @api.model
    @api.readonly
    def get_views(self, views, options=None):
        """Keep the pivot routing consistent when a tab restores an older action."""
        action_id = (options or {}).get("action_id")
        if action_id and any(view_type == "pivot" for _, view_type in views):
            quotations = self.env.ref("sale.action_quotations_with_onboarding", raise_if_not_found=False)
            orders = self.env.ref("sale.action_orders", raise_if_not_found=False)
            progress = self.env.ref("jn_sale_ui.view_quotation_progress", raise_if_not_found=False)
            pivot = self.env.ref("sale.view_sale_order_pivot", raise_if_not_found=False)
            if progress and pivot:
                if orders and action_id == orders.id:
                    target, previous = progress.id, pivot.id
                elif quotations and action_id == quotations.id:
                    target, previous = pivot.id, progress.id
                else:
                    return super().get_views(views, options=options)
                views = [
                    (target, view_type) if view_type == "pivot" and view_id in (False, None, previous)
                    else (view_id, view_type)
                    for view_id, view_type in views
                ]
        return super().get_views(views, options=options)

    @api.model
    @api.readonly
    def retrieve_quotation_progress(self, domain, start, end, status=False, offset=0):
        """Return accessible orders with an event in the period or an open quotation."""
        start, end = fields.Datetime.to_datetime(start), fields.Datetime.to_datetime(end)
        if not start or not end or not 27 <= (end - start).days <= 32:
            raise UserError("请选择一个有效的月份。")
        event_fields = (
            "create_date", "quotation_prepared_at", "quotation_sent_at", "quotation_contract_at",
            "signed_on", "quotation_confirmed_at", "date_order", "commitment_date",
        )
        relevant = Domain.OR(
            Domain(field, ">=", start) & Domain(field, "<", end) for field in event_fields
        )
        source_start = fields.Datetime.context_timestamp(self, start).date()
        source_end = fields.Datetime.context_timestamp(self, end).date()
        source_in_month = Domain("quotation_source_date", ">=", source_start) & Domain(
            "quotation_source_date", "<", source_end
        )
        base = Domain(domain) & (
            (Domain("create_date", "<", end) & (Domain("state", "in", ["draft", "sent"]) | relevant))
            | source_in_month
        )
        counts = dict(self._read_group(base, ["quotation_status"], ["__count"]))
        query = base & Domain("quotation_status", "=", status) if status else base
        limit = 8
        rows = self.search_read(
            query,
            ["name", "partner_id", "quotation_status", "state", "is_unfulfilled", "quotation_source_date", *event_fields],
            offset=max(0, int(offset)), limit=limit, order="date_order desc, id desc",
        )
        return {"rows": rows, "counts": counts, "limit": limit}

    @api.model
    def retrieve_sale_dashboard(self, period_days):
        """Retrieve statistics for the Sales dashboard for a given period (number of days).

        :param int period_days: The number of days used to filter orders.
        :return: A dictionary containing all computed dashboard statistics.
        :rtype: dict
        """
        dashboard_data = {
            "sales_amount": {"total": 0, "gain": None},
            "orders": {"total": 0, "gain": None},
            "to_upsell": 0,
            "to_fulfill": 0,
            "to_confirm": 0,
            "to_invoice": 0,
            "currency_id": self.env.company.currency_id.id,
        }

        confirmed_domain = Domain("state", "=", "sale")

        current_totals = self._get_sale_period_totals(period_days, confirmed_domain)
        previous_totals = self._get_sale_period_totals(period_days, confirmed_domain, previous=True)

        self._fill_dashboard_gains(dashboard_data, current_totals, previous_totals)

        dashboard_data.update({
            "to_upsell": self.search_count(
                Domain("invoice_status", "=", "upselling") & confirmed_domain
            ),
            "to_fulfill": self.search_count(Domain("is_unfulfilled", "=", True) & confirmed_domain),
            "to_confirm": self.search_count(Domain("quotation_status", "=", "contract")),
            "to_invoice": self.search_count(
                Domain("invoice_status", "=", "to invoice") & confirmed_domain
            ),
        })

        return dashboard_data
