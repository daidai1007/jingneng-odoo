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
from .cabinet_rules import _cabinet_door_options, _normalize_cabinet_values, _cabinet_accessory_allocations, _CABINET_DOORS


class SaleOrder(models.Model):
    _inherit = "sale.order"

    quotation_workflow_step = fields.Selection(
        [("quotation", "报价单"), ("contract", "合同")],
        string="报价处理阶段",
        copy=False,
        readonly=True,
    )

    quotation_status = fields.Selection(
        [
            ("draft", "草稿"),
            ("quotation", "报价单"),
            ("sent", "已发送报价单"),
            ("contract", "合同"),
            ("sale", "销售订单"),
            ("cancel", "已取消"),
        ],
        string="状态",
        compute="_compute_quotation_status",
        store=True,
        index=True,
        group_expand=True,
    )

    quotation_first_sent_at = fields.Datetime(string="首次正式发送日期", copy=False, tracking=True, index=True)

    quotation_result = fields.Selection([
        ('pending', '待反馈'), ('won', '中标'), ('lost', '失标')],
        string="客户反馈结果", default='pending', required=True, copy=False, tracking=True)

    quotation_feedback_date = fields.Date(string="客户反馈日期", copy=False, tracking=True)

    quotation_lost_reason = fields.Selection([
        ('price', '价格原因'), ('delivery', '交期不符'), ('technical', '技术不符'),
        ('terminated', '客户终止项目'), ('competitor', '选择其他供应商'),
        ('other', '其他'), ('unrecorded', '未登记')], string="失标原因", copy=False, tracking=True)

    quotation_feedback_notes = fields.Text(string="反馈备注", copy=False, tracking=True)

    quotation_followup_date = fields.Date(string="下次跟进日期", copy=False, tracking=True)

    quotation_revision_of_id = fields.Many2one('sale.order', string="上一版报价", copy=False,
        check_company=True, ondelete='restrict', help="仅同一业务的重新报价关联上一版；普通复制不视为同一报价。")

    @api.constrains('quotation_revision_of_id', 'partner_id', 'company_id')
    def _check_quotation_revision(self):
        for order in self:
            seen = {order.id}
            parent = order.quotation_revision_of_id
            while parent:
                parent.check_access('read')
                if parent.id in seen:
                    raise ValidationError('上一版报价不能形成循环。')
                if parent.company_id != order.company_id or parent.partner_id != order.partner_id:
                    raise ValidationError('同一业务的报价版本必须属于同一公司和同一客户。')
                seen.add(parent.id)
                parent = parent.quotation_revision_of_id

    @api.constrains('quotation_result', 'quotation_feedback_date', 'quotation_first_sent_at')
    def _check_quotation_feedback(self):
        now = fields.Datetime.now()
        today = fields.Date.context_today(self)
        for order in self:
            if order.quotation_first_sent_at and order.quotation_first_sent_at > now:
                raise ValidationError('首次正式发送日期不能晚于当前时间。')
            if order.quotation_result in ('won', 'lost'):
                if not order.quotation_first_sent_at or not order.quotation_feedback_date:
                    raise ValidationError('登记中标或失标前，请填写真实的首次正式发送日期和客户反馈日期。')
                first_day = fields.Datetime.context_timestamp(order, order.quotation_first_sent_at).date()
                if not first_day <= order.quotation_feedback_date <= today:
                    raise ValidationError('客户反馈日期应在首次发送日期至今天之间。')

    def action_open_customer_feedback(self):
        self.ensure_one()
        if not self.quotation_first_sent_at:
            raise UserError('请先将报价单发送给客户，再登记客户反馈结果。')
        return {'name': '客户反馈', 'type': 'ir.actions.act_window', 'res_model': 'sale.order',
                'res_id': self.id, 'views': [(self.env.ref('jn_sale_ui.sale_order_customer_feedback_form').id, 'form')],
                'target': 'new'}

    quotation_source_date = fields.Date(string="原报价日期", copy=False, readonly=True)

    quotation_prepared_at = fields.Datetime(string="转为报价单时间", copy=False, readonly=True)

    quotation_sent_at = fields.Datetime(string="发送报价时间", copy=False, readonly=True)

    quotation_contract_at = fields.Datetime(string="进入合同时间", copy=False, readonly=True)

    quotation_confirmed_at = fields.Datetime(string="确认销售订单时间", copy=False, readonly=True)

    validity_date = fields.Date(
        string="Expiration",
        compute="_compute_validity_date",
        store=True,
        copy=False,
        precompute=True,
        exportable=False,
    )

    def _compute_validity_date(self):
        self.validity_date = False

    @api.model
    def fields_get(self, allfields=None, attributes=None):
        descriptions = super().fields_get(allfields, attributes)
        for field_name in ("validity_date", "is_expired", "amount_untaxed"):
            description = descriptions.get(field_name, {})
            for attribute in ("searchable", "sortable", "groupable", "exportable"):
                if attribute in description:
                    description[attribute] = False
        return descriptions

    def _compute_is_expired(self):
        self.is_expired = False

    def _search_is_expired(self, operator, value):
        if operator not in ("in", "not in"):
            return NotImplemented
        return Domain.TRUE if (False in value) == (operator == "in") else Domain.FALSE

    @api.model_create_multi
    def create(self, vals_list):
        prepared = [dict(values) for values in vals_list]
        for values in prepared:
            if values.get("state") == "sent":
                values.setdefault("quotation_sent_at", fields.Datetime.now())
                values.setdefault("quotation_first_sent_at", values["quotation_sent_at"])
            if values.get("quotation_result") in ("won", "lost"):
                values.setdefault("quotation_feedback_date", fields.Date.context_today(self))
        return super().create(prepared)

    def write(self, vals):
        vals = dict(vals)
        if "pricelist_id" in vals and any(so.state == "sale" for so in self):
            raise UserError(self.env._("You cannot change the pricelist of a confirmed order !"))
        if vals.get('quotation_result') in ('won', 'lost'):
            vals.setdefault('quotation_feedback_date', fields.Date.context_today(self))
            if vals['quotation_result'] == 'lost':
                vals.setdefault('quotation_lost_reason', 'unrecorded')
        elif vals.get('quotation_result') == 'pending':
            vals.update(quotation_feedback_date=False, quotation_lost_reason=False)
        if vals.get('quotation_result') == 'won':
            vals['quotation_lost_reason'] = False
        if vals.get("quotation_workflow_step") == "contract":
            vals["quotation_contract_at"] = vals.get("signed_on") or fields.Datetime.now()
        if vals.get('state') == 'sent':
            for order in self:
                sent_vals = dict(vals)
                if order.state != 'sent':
                    sent_vals.setdefault('quotation_sent_at', fields.Datetime.now())
                if not order.quotation_first_sent_at:
                    sent_vals.setdefault('quotation_first_sent_at', sent_vals.get('quotation_sent_at') or fields.Datetime.now())
                super(SaleOrder, order).write(sent_vals)
            return True
        return super().write(vals)

    @api.depends("state", "quotation_workflow_step")
    def _compute_quotation_status(self):
        for order in self:
            step = order.quotation_workflow_step
            if order.state in ("draft", "sent") and step == "contract":
                order.quotation_status = "contract"
            elif order.state == "draft" and step == "quotation":
                order.quotation_status = "quotation"
            else:
                order.quotation_status = order.state

    def action_mark_quotation(self):
        if any(order.quotation_status != "draft" for order in self):
            raise UserError("当前单据应处于草稿状态。")
        if any(line.selection_pricing_result and line.saved_result_state != "calculated" for line in self.order_line):
            raise UserError("当前规格或折扣已修改，请先重新计算报价。")
        return self.write({
            "quotation_workflow_step": "quotation",
            "quotation_prepared_at": fields.Datetime.now(),
        })

    def action_mark_quotation_contract(self):
        if any(order.quotation_status not in ("quotation", "sent") for order in self):
            raise UserError("请先把草稿转为报价单，再标记为合同。")
        return self.write({"quotation_workflow_step": "contract"})

    def action_unmark_quotation_contract(self):
        if any(order.quotation_status != "contract" for order in self):
            raise UserError("当前单据应处于合同状态。")
        return self.write({"quotation_workflow_step": "quotation", "quotation_contract_at": False})

    def action_draft(self):
        orders = self.filtered(lambda s: s.state in ["cancel", "sent"])
        return orders.write({
            "state": "draft",
            "quotation_workflow_step": False,
            "quotation_prepared_at": False,
            "quotation_sent_at": False,
            "quotation_contract_at": False,
            "quotation_confirmed_at": False,
            "signature": False,
            "signed_by": False,
            "signed_on": False,
        })

    def _confirmation_error_message(self):
        """Return whether order can be confirmed or not if not then return error message."""
        self.ensure_one()
        if self.state not in {"draft", "sent"}:
            return self.env._("Some orders are not in a state requiring confirmation.")
        if self.env.context.get("require_quotation_contract") and self.quotation_status != "contract":
            return "请在客户确认报价后，先将单据标记为合同。"

        return False

    def _prepare_confirmation_values(self):
        """Prepare the sales order confirmation values.

        Note: self can contain multiple records.

        :return: Sales Order confirmation values
        :rtype: dict
        """
        confirmed_at = fields.Datetime.now()
        return {"state": "sale", "date_order": confirmed_at, "quotation_confirmed_at": confirmed_at}
