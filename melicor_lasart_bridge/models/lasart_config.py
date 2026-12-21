# -*- coding: utf-8 -*-
import os

from odoo import api, fields, models, _

from ..lasart_client import LasartClient, LasartError


class LasartBridgeConfig(models.Model):
    _name = "lasart.bridge.config"
    _description = "Lasart bridge settings"

    name = fields.Char(default="Lasart bridge", required=True)
    enabled = fields.Boolean(
        help="When off, nothing is sent and no stock is synchronised.")
    url = fields.Char("Lasart URL", default="https://pro.lasart.it", required=True)
    db = fields.Char("Lasart database", default="lasart", required=True)
    login = fields.Char("API user login", default="order@lasart.it", required=True)
    api_key = fields.Char(
        "API key", groups="base.group_system",
        help="API key of the Lasart API user. It can also be supplied through the "
             "LASART_BRIDGE_API_KEY environment variable of the Odoo service, "
             "which then takes precedence.")
    team_name = fields.Char("Sales team in Lasart", default="Website", required=True)
    pricelist_name = fields.Char("Pricelist in Lasart", default="B2C EUR pricelist", required=True)
    partner_tag_name = fields.Char(
        "Customer tag in Lasart", default="B2C",
        help="Tag added to the customer card in Lasart (created if missing). The customer also "
             "gets the API user as Salesperson and the sales team above when these are empty. "
             "Leave empty to skip the tag.")
    max_attempts = fields.Integer(
        "Max automatic attempts", default=12,
        help="After this many failed attempts an order waits for a manual retry.")
    validate_shop_delivery = fields.Boolean(
        "Validate the shop delivery when Lasart ships", default=True,
        help="When all Lasart deliveries of an order are validated with courier and tracking, "
             "the courier and tracking are written into the delivery of this shop and it is "
             "validated (no email to the customer is sent by this step).")
    send_customer_email = fields.Boolean(
        "Send shipping email to customers",
        help="When off, shipments are recorded but no email is sent (they can be sent "
             "by hand from the shipment form).")
    mail_test_recipient = fields.Char(
        "Test recipient",
        help="Dry run: when set, every shipping email goes only to this address "
             "instead of the customer.")
    tracking_urls = fields.Text(
        "Tracking links",
        default="UPS=https://www.ups.com/track?loc=it_IT&tracknum={tracking}\nDPD=\nBRT=",
        help="One line per courier: NAME=URL, use {tracking} for the tracking number. "
             "NAME is compared with the start of the Lasart delivery method name "
             "(UPS matches UPS Express). Lines without a URL are ignored, the email "
             "then shows the tracking number without a link.")
    last_stock_sync = fields.Datetime(readonly=True)
    last_stock_sync_info = fields.Char(readonly=True)

    @api.model
    def _get(self):
        cfg = self.sudo().search([], limit=1)
        if not cfg:
            cfg = self.sudo().create({})
        return cfg

    def _client(self):
        self.ensure_one()
        key = os.environ.get("LASART_BRIDGE_API_KEY") or self.sudo().api_key
        if not key:
            raise LasartError(_("The Lasart API key is not set."))
        return LasartClient(self.url, self.db, self.login, key)

    def action_test_connection(self):
        self.ensure_one()
        try:
            client = self._client()
            uid = client.uid
            user = client.call("res.users", "read", [[uid]], {"fields": ["name"]})[0]["name"]
            team = client.search_read("crm.team", [("name", "=", self.team_name)], ["id"], limit=1)
            plist = client.search_read("product.pricelist", [("name", "=", self.pricelist_name)], ["id"], limit=1)
        except LasartError as e:
            return self._notify(_("Connection failed"), str(e), "danger")
        ok = bool(team and plist)
        message = _("Connected as %(user)s. Sales team '%(team)s': %(t)s. Pricelist '%(pl)s': %(p)s.") % {
            "user": user, "team": self.team_name, "t": _("found") if team else _("NOT FOUND"),
            "pl": self.pricelist_name, "p": _("found") if plist else _("NOT FOUND"),
        }
        return self._notify(_("Connection OK") if ok else _("Connected, check settings"),
                            message, "success" if ok else "warning")

    def _notify(self, title, message, kind):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": title, "message": message, "type": kind, "sticky": kind != "success"},
        }
