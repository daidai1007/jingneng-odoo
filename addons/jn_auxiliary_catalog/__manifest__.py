{
    "name": "京能 · 机柜成本清单",
    "version": "20.0.1.4.0",
    "author": "Jingneng",
    "license": "LGPL-3",
    "depends": ["sale_management"],
    "data": ["security/ir.access.csv", "views/auxiliary_catalog_views.xml"],
    "assets": {
        "web.assets_backend": [
            "jn_auxiliary_catalog/static/src/plate_weight/plate_weight.js",
            "jn_auxiliary_catalog/static/src/plate_weight/plate_weight.xml",
        ],
    },
    "installable": True,
}
