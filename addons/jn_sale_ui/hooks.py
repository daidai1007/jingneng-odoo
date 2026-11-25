from pathlib import Path
import json

from odoo.addons.jn_sale_catalog.hooks import alias_legacy_xmlids


def pre_init_hook(env):
    mapping = json.loads((Path(__file__).parent / "data/legacy-xmlids.json").read_text(encoding="utf-8"))
    alias_legacy_xmlids(env, mapping)
