# -*- coding: utf-8 -*-
import logging

from odoo import fields, models

from ..lasart_client import looks_like_codice_fiscale

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    lasart_bridge_ids = fields.One2many(
        "lasart.bridge.order", "order_id", string="Lasart push", copy=False)

    def _action_confirm(self):
        res = super()._action_confirm()
        try:
            self._lasart_move_codice_fiscale()
        except Exception:
            _logger.exception("Lasart bridge: cannot move Codice Fiscale of %s", self.mapped("name"))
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

    def _lasart_move_codice_fiscale(self):
        """The checkout "Extra info" step stores what the customer types as Codice Fiscale in the
        order's Customer Reference (client_order_ref, printed as "Riferimento"). Move it to the
        customer card (l10n_it_codice_fiscale) so that it is in the right place and the bridge can
        send it to Lasart. Never overwrites a code that is already on the card."""
        if "l10n_it_codice_fiscale" not in self.env["res.partner"]._fields:
            return
        cfg = self.env["lasart.bridge.config"]._get()
        if not cfg.enabled:
            return
        for order in self.sudo().filtered(lambda o: o.website_id and o.client_order_ref):
            code = order.client_order_ref.replace(" ", "").strip().upper()
            if not looks_like_codice_fiscale(code):
                continue
            partner = order.partner_id
            current = (partner.l10n_it_codice_fiscale or "").replace(" ", "").upper()
            if current and current != code:
                continue  # the card has another code: leave both as they are
            try:
                with self.env.cr.savepoint():
                    if not current:
                        partner.write({"l10n_it_codice_fiscale": code})
                    order.client_order_ref = False
            except Exception as e:  # e.g. the code fails Odoo's own check: keep it in the reference
                _logger.warning("Lasart bridge: Codice Fiscale of %s not moved: %s", order.name, e)
