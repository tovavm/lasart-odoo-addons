# -*- coding: utf-8 -*-
import logging

from odoo import fields, models

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    lasart_bridge_ids = fields.One2many(
        "lasart.bridge.order", "order_id", string="Lasart push", copy=False)

    def _action_confirm(self):
        res = super()._action_confirm()
        try:
            self._lasart_enqueue()
        except Exception:
            # never block the confirmation (= the customer's payment) because of the bridge
            _logger.exception("Lasart bridge: cannot queue orders %s", self.mapped("name"))
        return res

    def _lasart_enqueue(self):
        cfg = self.env["lasart.bridge.config"]._get()
        if not cfg.enabled:
            return
        todo = self.sudo().filtered(lambda o: o.website_id and not o.lasart_bridge_ids)
        if not todo:
            return
        with self.env.cr.savepoint():
            self.env["lasart.bridge.order"].sudo().create([{"order_id": o.id} for o in todo])
        cron = self.env.ref("melicor_lasart_bridge.ir_cron_push_orders", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()
