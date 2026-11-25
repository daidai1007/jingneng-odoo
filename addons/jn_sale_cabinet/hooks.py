from odoo.addons.jn_sale_catalog.hooks import alias_legacy_xmlids


def pre_init_hook(env):
    alias_legacy_xmlids(env, {
        "sale.ir_cron_drawing_recognition": "jn_sale_cabinet.ir_cron_drawing_recognition",
        "sale.ir_cron_drawing_orientation": "jn_sale_cabinet.ir_cron_drawing_orientation",
        **{"sale." + name: "jn_sale_cabinet." + name for name in (
            "sale_order_drawing_read", "sale_order_drawing_write", "sale_order_drawing_candidate_read")},
    })


def post_init_hook(env):
    parameters = env["ir.config_parameter"].sudo()
    if not parameters.search_count([("key", "=", "sale.automatic_stock_procurement")]):
        parameters.set_bool("sale.automatic_stock_procurement", False)
