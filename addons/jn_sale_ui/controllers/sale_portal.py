# Derived from Odoo; LGPL-3. See the repository LICENSE.
import binascii
from odoo import SUPERUSER_ID, fields, http
from odoo.exceptions import AccessError, MissingError, ValidationError
from odoo.fields import Command
from odoo.http import request
from odoo.http.stream import content_disposition
from odoo.addons.payment import utils as payment_utils
from odoo.addons.payment.controllers import portal as payment_portal
from odoo.addons.portal.controllers.portal import pager as portal_pager
from odoo.addons.sale.controllers.portal import CustomerPortal as UpstreamCustomerPortal

class CustomerPortal(UpstreamCustomerPortal):

    @http.route("/sale/customer-quotation/<int:order_id>/xlsx", type="http", auth="user", methods=["GET"])
    def customer_quotation_xlsx(self, order_id, **kwargs):
        if not request.env.user.has_group("base.group_user"):
            raise AccessError("此下载入口仅供内部用户使用。")
        order = request.env["sale.order"].browse(order_id).exists()
        if not order:
            return request.not_found()
        order.check_access("read")
        content = order._customer_quotation_xlsx()
        return request.make_response(content, headers=[
            ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ("Content-Disposition", content_disposition(order.name + "-报价单.xlsx")),
            ("Content-Length", str(len(content))), ("Cache-Control", "no-store"),
        ])

    @http.route(["/my/orders/<int:order_id>/accept"], type="jsonrpc", auth="public", website=True)
    def portal_quote_accept(self, order_id, access_token=None, name=None, signature=None):
        # get from query string if not on json param
        access_token = access_token or request.httprequest.args.get("access_token")
        try:
            order_sudo = self._document_check_access(
                "sale.order", order_id, access_token=access_token
            )
        except (AccessError, MissingError):
            return {"error": self.env._("Invalid order.")}

        if not order_sudo._has_to_be_signed():
            return {
                "error": self.env._("The order is not in a state requiring customer signature.")
            }
        if not signature:
            return {"error": self.env._("Signature is missing.")}

        try:
            order_sudo.write({
                "signed_by": name,
                "signed_on": fields.Datetime.now(),
                "signature": signature,
                "quotation_workflow_step": "contract",
            })
            # flush now to make signature data available to PDF render request
            self.env.cr.flush()
        except (TypeError, binascii.Error):
            return {"error": self.env._("Invalid signature data.")}

        pdf = (
            self
            .env["ir.actions.report"]
            .sudo()
            .with_context(sale_include_signature=True)
            ._render_qweb_pdf("sale.action_report_saleorder", [order_sudo.id])[0]
        )

        order_sudo.message_post(
            attachments=[("%s.pdf" % order_sudo.name, pdf)],
            author_id=(
                order_sudo.partner_id.id
                if self.env.user._is_public()
                else self.env.user.partner_id.id
            ),
            body=self.env._("Order signed by %s", name),
            message_type="auto_comment",
            subtype_xmlid="mail.mt_comment",
        )

        query_string = "&message=sign_ok"
        if order_sudo._has_to_be_paid():
            query_string += "&allow_payment=yes"
        return {
            "force_refresh": True,
            "redirect_url": order_sudo.get_portal_url(query_string=query_string),
        }
