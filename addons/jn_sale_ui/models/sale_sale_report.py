# Derived from Odoo; LGPL-3. See the repository LICENSE.
from odoo import api, fields, models
from odoo.fields import Domain
from odoo.models import TableSQL
from odoo.tools import SQL, clean_context
from odoo.addons.sale.models.sale_order import SALE_ORDER_STATE

class SaleReport(models.Model):
    _inherit = 'sale.report'

    @api.model
    def get_jingneng_report_data(self, filters=None):
        """Authorized canonical orders; every presentation aggregates this same cohort.

        Never infer a bid outcome from an order state. Revision links are explicit;
        cancelled/draft revisions do not replace an effective sent quotation.
        """
        from datetime import datetime, time
        from dateutil.relativedelta import relativedelta
        import pytz
        from odoo.exceptions import UserError

        filters = filters or {}
        analysis = filters.get('analysis', 'bids')
        if analysis not in ('bids', 'sales'):
            raise UserError('请选择有效的报表。')
        today = fields.Date.context_today(self)
        period = str(filters.get('period', '6'))
        if period == 'custom':
            try:
                start = fields.Date.to_date(filters.get('start'))
                end = fields.Date.to_date(filters.get('end'))
            except (ValueError, TypeError):
                raise UserError('请填写有效的起止日期。')
            if not start or not end or start > end:
                raise UserError('开始日期不能晚于结束日期。')
        else:
            if period not in ('1','3','6','12'):
                raise UserError('请选择有效的日期范围。')
            start = today.replace(day=1) - relativedelta(months=int(period)-1)
            end = today
        if (end-start).days > 3660:
            raise UserError('单次查询最多十年，请缩小日期范围。')
        tz = pytz.timezone(self.env.context.get('tz') or self.env.user.tz or 'UTC')
        def utc(day):
            return tz.localize(datetime.combine(day,time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        def day(value):
            return fields.Datetime.context_timestamp(self,value).date().isoformat() if value else False

        Order = self.env['sale.order']
        # No sudo: ordinary order ACLs and multi-company record rules apply.
        domain = [('company_id','in',self.env.companies.ids),('state','!=','cancel')]
        if analysis == 'bids':
            domain += [('quotation_first_sent_at','!=',False),('quotation_status','!=','draft')]
        else:
            scope = filters.get('scope', 'sale')
            if scope not in ('sale','contract','quote','valid'):
                raise UserError('请选择有效的统计状态。')
            date_field = 'date_order'
            if scope == 'sale':
                domain += [('state','=','sale')]
            elif scope == 'contract':
                domain += [('quotation_status','=','contract'),('quotation_contract_at','!=',False)]
                date_field = 'quotation_contract_at'
            elif scope == 'quote':
                domain += [('quotation_status','in',['quotation','sent'])]
                date_field = 'create_date'
            domain += [(date_field,'>=',utc(start)),(date_field,'<',utc(end+relativedelta(days=1)))]
        if Order.search_count(domain,limit=20001) > 20000:
            raise UserError('数据超过两万份，请缩小查询范围后重试。')
        orders = Order.search(domain,order='id')
        if analysis == 'bids':
            # Resolve parents in batches through the same ACLs; never expose hidden ancestors.
            known = {o.id:o for o in orders}
            frontier = orders
            while frontier:
                ids = set(frontier.mapped('quotation_revision_of_id').ids) - set(known)
                frontier = Order.search([('id','in',list(ids))]) if ids else Order.browse()
                known.update({o.id:o for o in frontier})
            groups = {}
            for order in orders:
                current = order
                depth = 0
                seen = set()
                first = order.quotation_first_sent_at
                while current.quotation_revision_of_id.id in known and current.id not in seen:
                    seen.add(current.id)
                    current = known[current.quotation_revision_of_id.id]
                    depth += 1
                    if current.quotation_first_sent_at:
                        first = min(first,current.quotation_first_sent_at)
                key = current.id
                candidate = (depth,order.quotation_first_sent_at,order.id)
                if key not in groups or candidate > groups[key][0]:
                    groups[key] = (candidate,order,first,depth+1)
            cohort = [(o,first,version) for _,o,first,version in groups.values() if start.isoformat() <= day(first) <= end.isoformat()]
        else:
            cohort = [(o,o[date_field],1) for o in orders]
        currency_records = self.env['res.currency'].browse(list({o.currency_id.id for o,_,_ in cohort} | {self.env.company.currency_id.id}))
        currencies = [{'id':c.id,'name':c.name,'symbol':c.symbol,'digits':c.decimal_places} for c in currency_records]
        currency_id = int(filters.get('currency') or self.env.company.currency_id.id)
        if currency_id not in currency_records.ids:
            currency_id = self.env.company.currency_id.id
        reasons = dict(Order._fields['quotation_lost_reason']._description_selection(self.env))
        rows = []
        for order,first,version in cohort:
            if order.currency_id.id != currency_id:
                continue
            lines = []
            for line in order.order_line.filtered(lambda l: not l.display_type and not l.is_downpayment):
                names = []
                category = line.product_id.categ_id
                while category:
                    names.append(category.name)
                    category = category.parent_id
                kind = '附件' if '附件' in names else ('机箱机柜' if '机箱机柜' in names else '未分类')
                lines.append({'product':line.product_id.id or 0, 'name':line.product_id.display_name or line.name,
                    'kind':kind,'unit_id':line.product_uom_id.id,'unit':line.product_uom_id.name or '未指定单位',
                    'qty':line.product_uom_qty,'amount':line.price_total})
            rows.append({'id':order.id,'name':order.name,'version':version,
                'customer_id':order.partner_id.id,'customer':order.partner_id.display_name,
                'person_id':order.user_id.id or 0,'person':order.user_id.name or '未分配',
                'date':day(first),'amount':order.amount_total,'result':order.quotation_result or 'pending',
                'feedback':str(order.quotation_feedback_date or ''),'reason':order.quotation_lost_reason or 'unrecorded',
                'notes':order.quotation_feedback_notes or '', 'followup':str(order.quotation_followup_date or ''),
                'lines':lines})
        missing_domain = [('company_id','in',self.env.companies.ids),('state','in',['draft','sent','sale']),
            ('quotation_first_sent_at','=',False)]
        return {'rows':rows,'start':str(start),'end':str(end),'today':str(today),'currency':currency_id,
            'currencies':currencies,'reasons':reasons,
            'missing_sent':Order.search_count(missing_domain) if analysis == 'bids' else 0,
            'unclassified':sum(any(l['kind']=='未分类' for l in r['lines']) for r in rows)}
