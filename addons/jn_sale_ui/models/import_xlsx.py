# Derived from Odoo; LGPL-3. See the repository LICENSE.
import base64
import codecs
import collections
import csv
import datetime
import difflib
import io
import itertools
import logging
import os
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
import chardet
from markupsafe import Markup, escape
from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import (
    DEFAULT_SERVER_DATE_FORMAT,
    DEFAULT_SERVER_DATETIME_FORMAT,
    config,
    html_sanitize,
)
from odoo.tools.image import ImageProcess
from odoo.tools.mimetypes import guess_mimetype
from odoo.tools.translate import _

class Base_ImportImport(models.TransientModel):
    _inherit = 'base_import.import'

    def _read_xlsx(self, options):
        reader = getattr(self.env[self.res_model], "_read_custom_import_xlsx", None)
        if reader:
            import openpyxl
            with self.file.open() as source:
                book = openpyxl.load_workbook(source, data_only=True, rich_text=True)
            try:
                options["sheets"] = book.sheetnames
                custom = reader(book, options)
                if custom is not None:
                    return custom
            finally:
                book.close()
        return super()._read_xlsx(options)
