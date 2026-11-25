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

    def _get_product_catalog_domain(self):
        products = Domain(self.env["sale.order.line"]._domain_product_id())
        attachments = self.env.ref("jn_sale_catalog.jingneng_product_category_attachment", raise_if_not_found=False)
        if attachments:
            products |= (Domain("active", "=", True) & Domain("sale_ok", "=", True)
                         & Domain("categ_id", "child_of", attachments.id))
        return super()._get_product_catalog_domain() & products
