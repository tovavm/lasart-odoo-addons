# -*- coding: utf-8 -*-
import logging
import threading
from datetime import timedelta

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.tools import html_escape

from ..lasart_client import (
    LasartError, classify_pickings, fetch_pickings, push_order, tracking_url)

_logger = logging.getLogger(__name__)


class LasartBridgeOrder(models.Model):
    """Queue: one record per shop order that must be sent to Lasart."""
    _name = "lasart.bridge.order"
    _description = "Shop order pushed to Lasart"
    _order = "id desc"
    _rec_name = "order_id"

    order_id = fields.Many2one("sale.order", required=True, ondelete="cascade", index=True)
    state = fields.Selection(
        [("pending", "Pending"), ("done", "Sent"), ("error", "Error"), ("skipped", "Nothing to ship")],
        default="pending", required=True, index=True)
    attempts = fields.Integer(readonly=True, default=0)
    last_attempt = fields.Datetime(readonly=True)
    last_error = fields.Text(readonly=True)
    warnings = fields.Text(readonly=True)
    remote_order_id = fields.Integer("Lasart order id", readonly=True)
    remote_order_name = fields.Char("Lasart order", readonly=True)
    remote_pickings = fields.Char("Lasart deliveries", readonly=True)
    shipment_ids = fields.One2many("lasart.bridge.shipment", "bridge_id", string="Shipments")
    shipping_closed = fields.Boolean(
        readonly=True, index=True,
        help="All Lasart deliveries of this order are finished, polling stopped.")
    shipping_note = fields.Char(readonly=True)

    _sql_constraints = [
        ("order_unique", "unique(order_id)", "This order is already queued for Lasart."),
    ]

    # ------------------------------------------------------------------
    # payload
    # ------------------------------------------------------------------
    @staticmethod
    def _partner_data(partner):
        return {
            "name": partner.name or "",
            "email": (partner.email or "").strip(),
            "phone": partner.phone or "",
            "mobile": partner.mobile or "" if "mobile" in partner._fields else "",
            "street": partner.street or "",
            "street2": partner.street2 or "",
            "city": partner.city or "",
            "zip": partner.zip or "",
            "country_code": partner.country_id.code or "",
            "state_code": partner.state_id.code or "",
            "vat": partner.vat or "",
            "is_company": bool(partner.is_company),
            "codice_fiscale": getattr(partner, "l10n_it_codice_fiscale", "") or "",
        }

    def _build_payload(self, cfg):
        """Return the payload for push_order(), or None if nothing must be shipped."""
        self.ensure_one()
        order = self.order_id
        lines, skipped, goods_total = [], [], 0.0
        for line in order.order_line:
            product = line.product_id
            if line.display_type or not product or line.product_uom_qty <= 0:
                continue
            if getattr(line, "is_delivery", False) or product.type == "service":
                skipped.append(product.display_name)
                continue
            code = (product.default_code or "").strip()
            if not code:
                raise LasartError(_("Product '%s' has no internal reference.") % product.display_name)
            # the shop's own price: net of discount and tax, per unit
            lines.append({
                "code": code, "qty": line.product_uom_qty,
                "price_unit": line.price_subtotal / line.product_uom_qty,
            })
            goods_total += line.price_total
        if not lines:
            return None
        partner = order.partner_id
        shipping, invoice = order.partner_shipping_id, order.partner_invoice_id
        customer = self._partner_data(partner)
        if not customer["codice_fiscale"] and invoice:  # the customer may have typed it on the invoice address
            customer["codice_fiscale"] = getattr(invoice, "l10n_it_codice_fiscale", "") or ""
        return {
            "ref": order.name,
            "team_name": cfg.team_name,
            "pricelist_name": cfg.pricelist_name,
            "partner_tag": (cfg.partner_tag_name or "").strip(),
            "customer": customer,
            "shipping": self._partner_data(shipping) if shipping and shipping != partner else None,
            "invoice": self._partner_data(invoice) if invoice and invoice != partner else None,
            "lines": lines,
            "skipped": skipped,
            "melicor_total": goods_total,
        }

    # ------------------------------------------------------------------
    # pushing
    # ------------------------------------------------------------------
    def _lock(self):
        """Take a row lock; False if another worker is processing this record."""
        self.env.cr.execute(
            "SELECT id FROM lasart_bridge_order WHERE id = %s FOR UPDATE SKIP LOCKED", (self.id,))
        return bool(self.env.cr.fetchone())

    def _push(self):
        """Try to send one queued order. Never raises; the result is stored."""
        self.ensure_one()
        if not self._lock():
            return False
        self.invalidate_recordset()
        if self.state in ("done", "skipped"):
            return True
        cfg = self.env["lasart.bridge.config"]._get()
        now = fields.Datetime.now()
        try:
            payload = self._build_payload(cfg)
            if payload is None:
                self.write({"state": "skipped", "last_attempt": now, "last_error": False})
                return True
            result = push_order(cfg._client(), payload)
        except LasartError as e:
            self._store_error(now, str(e))
            return False
        except Exception as e:  # unexpected: keep the queue alive, log everything
            _logger.exception("Lasart bridge: unexpected error for %s", self.order_id.name)
            self._store_error(now, "Unexpected error: %s" % e)
            return False
        self.write({
            "state": "done",
            "attempts": self.attempts + 1,
            "last_attempt": now,
            "last_error": False,
            "warnings": "\n".join(result["warnings"]) or False,
            "remote_order_id": result["remote_id"],
            "remote_order_name": result["name"],
            "remote_pickings": ", ".join(result["pickings"]) or False,
        })
        return True

    def _store_error(self, now, message):
        self.write({
            "state": "error",
            "attempts": self.attempts + 1,
            "last_attempt": now,
            "last_error": message[:2000],
        })

    def _cron_push_pending(self):
        cfg = self.env["lasart.bridge.config"]._get()
        if not cfg.enabled:
            return
        retry_before = fields.Datetime.now() - timedelta(minutes=5)
        records = self.search([
            ("state", "in", ("pending", "error")),
            "|", ("attempts", "=", False), ("attempts", "<", cfg.max_attempts),
            "|", ("last_attempt", "=", False), ("last_attempt", "<=", retry_before),
        ], limit=50, order="id")
        for record in records:
            record._push()
            if not getattr(threading.current_thread(), "testing", False):
                # commit per order: a remote order already created must stay recorded
                self.env.cr.commit()

    # ------------------------------------------------------------------
    # shipments reported back by Lasart
    # ------------------------------------------------------------------
    def _cron_poll_shipments(self):
        """Read validated deliveries of pushed orders from Lasart and email the customer."""
        cfg = self.env["lasart.bridge.config"]._get()
        if not cfg.enabled:
            return
        since = fields.Datetime.now() - timedelta(days=90)
        records = self.search([
            ("state", "=", "done"), ("remote_order_id", ">", 0),
            ("shipping_closed", "=", False), ("create_date", ">=", since),
        ], limit=100, order="id")
        if records:
            try:
                data = fetch_pickings(cfg._client(), records.mapped("remote_order_id"))
            except LasartError as e:
                _logger.warning("Lasart shipment poll failed: %s", e)
                data = None
            if data is not None:
                for record in records:
                    record._apply_pickings(data.get(record.remote_order_id, []), cfg)
                    if not getattr(threading.current_thread(), "testing", False):
                        self.env.cr.commit()
        failed = self.env["lasart.bridge.shipment"].search(
            [("state", "=", "error"), ("attempts", "<", 5)], limit=50)
        failed._send_mail()

    def _apply_pickings(self, pickings, cfg):
        self.ensure_one()
        known = set(self.shipment_ids.mapped("remote_picking_id"))
        ready, waiting, closed = classify_pickings(pickings, known)
        Shipment = self.env["lasart.bridge.shipment"]
        created = Shipment
        for picking in ready:
            created |= Shipment.create({
                "bridge_id": self.id,
                "remote_picking_id": picking["id"],
                "picking_name": picking["name"],
                "carrier_name": picking["carrier_name"],
                "tracking_ref": picking["tracking"],
                "tracking_url": tracking_url(cfg.tracking_urls, picking["carrier_name"], picking["tracking"]),
                "date_done": picking["date_done"] or False,
                "state": "pending" if cfg.send_customer_email else "skipped",
            })
        note = False
        if waiting:
            note = "Validated in Lasart but incomplete: " + ", ".join(
                "%s (%s)" % (p["name"], "no carrier" if not p["carrier_name"] else "no tracking")
                for p in waiting)
        elif closed and not (self.shipment_ids or created):
            note = "All deliveries were cancelled in Lasart."
        if closed and cfg.validate_shop_delivery and (self.shipment_ids or created):
            error = self._close_shop_delivery()
            if error:
                # keep polling: the next run tries again
                closed = False
                note = (_("Shop delivery was not validated: %s") % error)[:250]
        self.write({"shipping_closed": closed, "shipping_note": note})
        created.filtered(lambda s: s.state == "pending")._send_mail()

    def _close_shop_delivery(self):
        """Write courier and tracking on the shop's own delivery and validate it.

        No customer email is sent from here. Returns an error text, or False.
        """
        self.ensure_one()
        pickings = self.order_id.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel"))
        if not pickings:
            return False
        shipments = self.shipment_ids.sorted("id")
        # "BRT: 1234567890"; several parcels are joined with ", "
        tracking = ", ".join(
            ("%s: %s" % (s.carrier_name, s.tracking_ref)) if s.carrier_name else s.tracking_ref
            for s in shipments if s.tracking_ref)
        info =", ".join(
            ("%s %s" % (s.carrier_name or "", s.tracking_ref or "")).strip() for s in shipments)
        try:
            with self.env.cr.savepoint():
                for picking in pickings:
                    if tracking and "carrier_tracking_ref" in picking._fields:
                        picking.carrier_tracking_ref = tracking
                    picking.message_post(
                        body=html_escape(_("Shipped from the Lasart warehouse: %s.") % info),
                        subtype_xmlid="mail.mt_note")
                    self._validate_shop_picking(picking)
        except Exception as e:  # never break the polling of other orders
            _logger.exception("Lasart bridge: cannot validate %s", self.order_id.name)
            return str(e)[:200] or e.__class__.__name__
        return False

    @staticmethod
    def _validate_shop_picking(picking):
        if picking.state != "assigned":
            picking.action_assign()
        if picking.state != "assigned":
            raise UserError(_("Delivery %s is not ready (%s).") % (picking.name, picking.state))
        moves = picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if "picked" in moves._fields:
            moves.write({"picked": True})
        result = picking.with_context(
            skip_immediate=True, skip_backorder=True, skip_sms=True,
            mail_notrack=True, mail_auto_subscribe_no_notify=True).button_validate()
        if isinstance(result, dict):
            raise UserError(_("Delivery %s needs a manual confirmation.") % picking.name)

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def action_push_now(self):
        for record in self:
            record._push()
        return True

    def action_retry(self):
        self.filtered(lambda r: r.state == "error").write({"state": "pending", "attempts": 0})
        cron = self.env.ref("melicor_lasart_bridge.ir_cron_push_orders", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()
        return True
