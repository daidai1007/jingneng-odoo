# LGPL-3.
{'name': '京能销售 · 柜体选型与计价',
 'version': '20.0.1.0.0',
 'license': 'LGPL-3',
 'depends': ['jn_sale_catalog', 'sale_stock', 'sale_margin', 'sale_edi_ubl'],
 'data': ['data/sale_ir_cron.xml', 'security/ir.access.csv'],
 'installable': True,
 'application': False,
 'author': 'Jingneng',
 'summary': '柜体选型、单并柜规则与原报价服务集成',
 'post_init_hook': 'post_init_hook',
 'pre_init_hook': 'pre_init_hook'}
