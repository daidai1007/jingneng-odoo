# LGPL-3.
{'name': '京能销售 · 产品与附件数据',
 'version': '20.0.1.0.1',
 'license': 'LGPL-3',
 'depends': ['sale_management'],
 'data': ['data/sale_product_views.xml', 'data/accessory_catalog_sync.xml'],
 'installable': True,
 'application': False,
 'author': 'Jingneng',
 'summary': '产品系列与附件目录，不包含真实计价密钥',
 'pre_init_hook': 'pre_init_hook',
 'post_init_hook': 'post_init_hook'}
