from odoo.exceptions import ValidationError

from .models.selection_series import DRAWING_PRODUCT_SERIES


def alias_legacy_xmlids(env, pairs):
    """Keep legacy references valid while assigning addon-owned aliases.

    No business records are copied, renumbered or deleted. A conflicting alias
    stops the migration so it can be reviewed on a database copy.
    """
    metadata = env["ir.model.data"].sudo()
    for old, new in pairs.items():
        source = metadata.search([("module", "=", old.split(".", 1)[0]), ("name", "=", old.split(".", 1)[1])], limit=1)
        if not source:
            continue
        module, name = new.split(".", 1)
        target = metadata.search([("module", "=", module), ("name", "=", name)], limit=1)
        if target:
            if (target.model, target.res_id) != (source.model, source.res_id):
                raise ValidationError("旧配置与新模块标识冲突，请先在数据库副本核对：" + new)
        else:
            metadata.create({"module": module, "name": name, "model": source.model,
                             "res_id": source.res_id, "noupdate": source.noupdate})


def pre_init_hook(env):
    alias_legacy_xmlids(env, {
        "sale.jingneng_product_category_cabinet": "jn_sale_catalog.jingneng_product_category_cabinet",
        "sale.jingneng_product_category_attachment": "jn_sale_catalog.jingneng_product_category_attachment",
    })


def ensure_selection_series(env):
    products = env["product.template"].sudo().with_context(active_test=False)
    category = env.ref("jn_sale_catalog.jingneng_product_category_cabinet")
    metadata = env["ir.model.data"].sudo()
    for code, label in DRAWING_PRODUCT_SERIES:
        name = "series_" + code.lower().replace(" ", "_")
        if env.ref("jn_sale_catalog." + name, raise_if_not_found=False):
            continue
        found = products.search([("categ_id", "=", category.id), ("jingneng_catalog_series", "=", code),
                                 ("company_id", "in", [False, env.company.id])], limit=2)
        if len(found) > 1:
            raise ValidationError("同一系列存在多个产品，请先核对迁移映射：" + code)
        product = found or products.create({"name": label, "default_code": "JN-CAB-" + code.replace(" ", "-"),
                                            "jingneng_catalog_series": code, "type": "consu", "categ_id": category.id,
                                            "list_price": 0})
        metadata.create({"module": "jn_sale_catalog", "name": name, "model": "product.template",
                         "res_id": product.id, "noupdate": True})


def post_init_hook(env):
    ensure_selection_series(env)
