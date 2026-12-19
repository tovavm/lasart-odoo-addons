# -*- coding: utf-8 -*-
import logging

from odoo import _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class LasartBridgeShipment(models.Model):
    """A delivery validated in Lasart (carrier and tracking known) and its customer email."""
    _name = "lasart.bridge.shipment"
    _description = "Shipment reported by Lasart"
    _order = "id desc"

    bridge_id = fields.Many2one("lasart.bridge.order", required=True, ondelete="cascade", index=True)
    order_id = fields.Many2one(related="bridge_id.order_id", store=True, index=True)
    remote_picking_id = fields.Integer("Lasart delivery id", required=True, index=True)
    picking_name = fields.Char("Lasart delivery")
    carrier_name = fields.Char("Courier")
    tracking_ref = fields.Char("Tracking")
    tracking_url = fields.Char("Tracking link")
    date_done = fields.Datetime("Validated in Lasart")
    state = fields.Selection(
        [("pending", "Email pending"), ("sent", "Email sent"), ("error", "Email error"),
         ("skipped", "Email not sent (disabled)")],
        default="pending", required=True, index=True)
    attempts = fields.Integer(readonly=True, default=0)
    sent_to = fields.Char(readonly=True)
    sent_at = fields.Datetime(readonly=True)
    error = fields.Text(readonly=True)

    _sql_constraints = [
        ("picking_unique", "unique(remote_picking_id)", "This Lasart delivery is already recorded."),
    ]

    def _send_mail(self):
        """Email the customer; never raises, the outcome is stored on the record."""
        cfg = self.env["lasart.bridge.config"]._get()
        template = self.env.ref("melicor_lasart_bridge.mail_template_order_shipped", raise_if_not_found=False)
        for rec in self:
            if rec.state == "sent":
                continue
            order = rec.order_id.sudo()
            try:
                if not template:
                    raise UserError(_("The email template is missing."))
                recipient = cfg.mail_test_recipient or order.partner_id.email
                if not recipient:
                    raise UserError(_("The customer has no email address."))
                values = {}
                if cfg.mail_test_recipient:
                    values = {"email_to": cfg.mail_test_recipient, "recipient_ids": []}
                with self.env.cr.savepoint():
                    template.with_context(
                        lasart_carrier=rec.carrier_name,
                        lasart_tracking=rec.tracking_ref,
                        lasart_url=rec.tracking_url or "",
                        lasart_picking=rec.picking_name,
                    ).send_mail(
                        order.id, force_send=True, raise_exception=True,
                        email_values=values, email_layout_xmlid="mail.mail_notification_light")
            except Exception as e:
                _logger.warning("Lasart bridge: email for %s failed: %s", order.name, e)
                rec.write({"state": "error", "attempts": rec.attempts + 1, "error": str(e)[:1000]})
                continue
            rec.write({
                "state": "sent", "attempts": rec.attempts + 1, "error": False,
                "sent_to": recipient, "sent_at": fields.Datetime.now(),
            })

    def action_send_mail(self):
        self._send_mail()
        return True
