# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models

from ..lasart_client import LasartError, fetch_free_qty

_logger = logging.getLogger(__name__)


class ProductProduct(models.Model):
    _inherit = "product.product"

    lasart_free_qty = fields.Float(
        "Lasart free stock", digits="Product Unit of Measure", readonly=True, copy=False,
        help="Free quantity in the main warehouse (pro.lasart.it), matched by internal reference.")
    lasart_synced_at = fields.Datetime("Lasart stock synced at", readonly=True, copy=False)

    @api.model
    def _cron_sync_lasart_stock(self):
        cfg = self.env["lasart.bridge.config"]._get()
        if not cfg.enabled:
            return
        products = self.sudo().search([
            ("default_code", "!=", False), ("type", "in", ("product", "consu"))])
        codes = [p.default_code.strip() for p in products]
        try:
            quantities = fetch_free_qty(cfg._client(), codes)
        except LasartError as e:
            _logger.warning("Lasart stock sync failed: %s", e)
            cfg.write({"last_stock_sync_info": ("ERROR: %s" % e)[:250]})
            return
        now = fields.Datetime.now()
        changed = missing = 0
        for product in products:
            qty = quantities.get(product.default_code.strip())
            if qty is None:
                missing += 1
                continue
            if abs(product.lasart_free_qty - qty) > 1e-6 or not product.lasart_synced_at:
                product.write({"lasart_free_qty": qty, "lasart_synced_at": now})
                changed += 1
        cfg.write({
            "last_stock_sync": now,
            "last_stock_sync_info": "OK: %d products, %d changed, %d not found in Lasart"
                                    % (len(products), changed, missing),
        })
