# -*- coding: utf-8 -*-
"""XML-RPC client and order-push logic for the Lasart main warehouse.

This file deliberately has no Odoo imports, so the logic can be tested
standalone (see tests/test_lasart_client.py).

The remote side (pro.lasart.it) needs no custom module: everything is done
through the standard external API with a dedicated API user.
"""
import ssl
import xmlrpc.client
from urllib.parse import quote

__all__ = ["LasartError", "LasartClient", "push_order", "fetch_free_qty",
           "fetch_pickings", "classify_pickings", "tracking_url"]


class LasartError(Exception):
    """Communication problem with Lasart, or data that cannot be pushed."""


class _TimeoutTransport(xmlrpc.client.Transport):
    def __init__(self, timeout=30):
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


class _TimeoutSafeTransport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout=30, context=None):
        super().__init__(context=context)
        self._timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


def _fault_text(fault):
    text = (fault.faultString or "").strip()
    lines = [line for line in text.splitlines() if line.strip()]
    return (lines[-1] if lines else str(fault.faultCode))[:500]


class LasartClient:
    """Thin wrapper around /xmlrpc/2/common and /xmlrpc/2/object."""

    def __init__(self, url, db, login, api_key, timeout=30):
        self.url = (url or "").rstrip("/")
        self.db = db
        self.login = login
        self.api_key = api_key
        self.timeout = timeout
        self._uid = None
        self._proxies = {}

    def _proxy(self, service):
        if service not in self._proxies:
            if self.url.lower().startswith("https"):
                transport = _TimeoutSafeTransport(self.timeout, ssl.create_default_context())
            else:
                transport = _TimeoutTransport(self.timeout)
            self._proxies[service] = xmlrpc.client.ServerProxy(
                "%s/xmlrpc/2/%s" % (self.url, service), transport=transport, allow_none=True)
        return self._proxies[service]

    @property
    def uid(self):
        if self._uid is None:
            try:
                uid = self._proxy("common").authenticate(self.db, self.login, self.api_key, {})
            except xmlrpc.client.Fault as e:
                raise LasartError("Authentication error: %s" % _fault_text(e))
            except (xmlrpc.client.ProtocolError, OSError) as e:
                raise LasartError("Cannot reach %s: %s" % (self.url, e))
            if not uid:
                raise LasartError("Authentication failed for %s (database %s): "
                                  "check login and API key" % (self.login, self.db))
            self._uid = uid
        return self._uid

    def call(self, model, method, args=None, kwargs=None):
        uid = self.uid
        try:
            return self._proxy("object").execute_kw(
                self.db, uid, self.api_key, model, method, args or [], kwargs or {})
        except xmlrpc.client.Fault as e:
            raise LasartError("%s.%s: %s" % (model, method, _fault_text(e)))
        except (xmlrpc.client.ProtocolError, OSError) as e:
            raise LasartError("Cannot reach %s: %s" % (self.url, e))

    def search_read(self, model, domain, fields, limit=None, order=None):
        kwargs = {"fields": fields}
        if limit:
            kwargs["limit"] = limit
        if order:
            kwargs["order"] = order
        return self.call(model, "search_read", [domain], kwargs)

    def create(self, model, vals):
        return self.call(model, "create", [vals])


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _esc_like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean(vals):
    """Drop empty values so that we never overwrite or send blanks."""
    return {k: v for k, v in vals.items() if v not in (False, None, "")}


class _Lookup:
    """Per-push cache for country / state lookups."""

    def __init__(self, client):
        self.client = client
        self._country = {}
        self._state = {}

    def country(self, code):
        if not code:
            return False
        if code not in self._country:
            rows = self.client.search_read("res.country", [("code", "=", code)], ["id"], limit=1)
            self._country[code] = rows[0]["id"] if rows else False
        return self._country[code]

    def state(self, country_id, code):
        if not (country_id and code):
            return False
        key = (country_id, code)
        if key not in self._state:
            rows = self.client.search_read(
                "res.country.state", [("country_id", "=", country_id), ("code", "=", code)],
                ["id"], limit=1)
            self._state[key] = rows[0]["id"] if rows else False
        return self._state[key]


def _address_vals(lookup, data):
    country_id = lookup.country(data.get("country_code"))
    return _clean({
        "street": data.get("street"),
        "street2": data.get("street2"),
        "city": data.get("city"),
        "zip": data.get("zip"),
        "country_id": country_id,
        "state_id": lookup.state(country_id, data.get("state_code")),
    })


def looks_like_codice_fiscale(value):
    """True for a 16-character Codice Fiscale (letters and digits), spaces and case ignored."""
    code = (value or "").replace(" ", "").strip().upper()
    return len(code) == 16 and code.isalnum() and code.isascii()


def _codice_fiscale(data):
    return (data.get("codice_fiscale") or "").replace(" ", "").strip().upper()


def _create_partner(client, lookup, data, parent_id=None, ptype=None, warnings=None):
    vals = _address_vals(lookup, data)
    vals.update(_clean({
        "name": data.get("name") or data.get("email") or "Melicor customer",
        "email": data.get("email"),
        "phone": data.get("phone"),
        "mobile": data.get("mobile"),
        "vat": data.get("vat") if data.get("is_company") else False,
    }))
    if parent_id:
        vals["parent_id"] = parent_id
        vals["type"] = ptype or "other"
    else:
        vals["company_type"] = "company" if data.get("is_company") else "person"
        if _codice_fiscale(data):
            vals["l10n_it_codice_fiscale"] = _codice_fiscale(data)
    try:
        return client.create("res.partner", vals)
    except LasartError:
        # Lasart validates VAT and Codice Fiscale; a bad value must not block the order.
        # Drop one value at a time, then all of them, and warn about what was not saved.
        optional = [k for k in ("l10n_it_codice_fiscale", "vat") if k in vals]
        if not optional:
            raise
        combos = [[k] for k in optional] + ([optional] if len(optional) > 1 else [])
        last = None
        for dropped in combos:
            trial = {k: v for k, v in vals.items() if k not in dropped}
            try:
                partner_id = client.create("res.partner", trial)
            except LasartError as e:
                last = e
                continue
            if warnings is not None:
                for key in dropped:
                    warnings.append("%s %s was rejected by Lasart and was not saved." % (
                        "Codice Fiscale" if key == "l10n_it_codice_fiscale" else "VAT number", vals[key]))
            return partner_id
        raise last


def _get_customer(client, lookup, data, warnings):
    email = (data.get("email") or "").strip()
    if email:
        rows = client.search_read(
            "res.partner",
            [("email", "=ilike", _esc_like(email)), ("parent_id", "=", False)],
            ["id", "email"], order="id")
        rows = [r for r in rows if (r.get("email") or "").strip().lower() == email.lower()]
        if rows:
            if len(rows) > 1:
                warnings.append("Several Lasart contacts have the email %s, the oldest was used." % email)
            _fill_codice_fiscale(client, rows[0]["id"], data, warnings)
            return rows[0]["id"]
    else:
        warnings.append("The customer has no email, a new Lasart contact was created.")
    return _create_partner(client, lookup, data, warnings=warnings)


def _tag_customer(client, partner_id, team_id, tag_name, warnings):
    """Mark the customer as a shop customer for analytics: Salesperson (the API user),
    Sales Team and a tag. Existing Lasart customers keep their own salesperson and team
    when they have one (only the empty fields are filled); the tag is always added."""
    try:
        vals = {}
        row = (client.search_read("res.partner", [("id", "=", partner_id)],
                                  ["user_id", "team_id", "category_id"], limit=1) or [{}])[0]
        if not row.get("user_id"):
            vals["user_id"] = client.uid
        if team_id and not row.get("team_id"):
            vals["team_id"] = team_id
        if tag_name:
            tags = client.search_read("res.partner.category", [("name", "=", tag_name)], ["id"], limit=1)
            tag_id = tags[0]["id"] if tags else client.create("res.partner.category", {"name": tag_name})
            if tag_id not in (row.get("category_id") or []):
                vals["category_id"] = [(4, tag_id)]
        if vals:
            client.call("res.partner", "write", [[partner_id], vals])
    except LasartError as e:
        warnings.append("Could not set salesperson, team or tag on the customer: %s" % e)


def _fill_codice_fiscale(client, partner_id, data, warnings):
    """An existing Lasart customer gets the Codice Fiscale only when it has none."""
    cf = _codice_fiscale(data)
    if not cf:
        return
    try:
        row = (client.search_read("res.partner", [("id", "=", partner_id)],
                                  ["l10n_it_codice_fiscale"], limit=1) or [{}])[0]
        if not row.get("l10n_it_codice_fiscale"):
            client.call("res.partner", "write", [[partner_id], {"l10n_it_codice_fiscale": cf}])
    except LasartError as e:
        warnings.append("Codice Fiscale %s was not saved on the customer: %s" % (cf, e))


def _get_child(client, lookup, parent_id, data, ptype, warnings):
    addr = _address_vals(lookup, data)
    domain = [("parent_id", "=", parent_id), ("type", "=", ptype)]
    for key in ("street", "zip", "city"):
        domain.append((key, "=", addr.get(key) or False))
    rows = client.search_read("res.partner", domain, ["id", "name"], order="id")
    name = (data.get("name") or "").strip().lower()
    for row in rows:
        if (row.get("name") or "").strip().lower() == name:
            return row["id"]
    return _create_partner(client, lookup, data, parent_id=parent_id, ptype=ptype, warnings=warnings)


def _single_id(client, model, domain, label):
    rows = client.search_read(model, domain, ["id"], limit=1)
    if not rows:
        raise LasartError("%s was not found in Lasart (%s)." % (label, domain[0][2]))
    return rows[0]["id"]


def _resolve_products(client, codes):
    rows = client.search_read("product.product", [("default_code", "in", sorted(set(codes)))],
                              ["id", "default_code"])
    by_code = {}
    for row in rows:
        by_code.setdefault(row["default_code"], []).append(row["id"])
    missing = [c for c in codes if c not in by_code]
    if missing:
        raise LasartError("Products not found in Lasart by internal reference: %s"
                          % ", ".join(sorted(set(missing))))
    ambiguous = [c for c, ids in by_code.items() if len(ids) > 1]
    if ambiguous:
        raise LasartError("Several Lasart products share the internal reference: %s"
                          % ", ".join(sorted(ambiguous)))
    return {code: ids[0] for code, ids in by_code.items()}


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------

def _line_vals(products, line):
    """Order line for Lasart. When the shop sends its price, it is written as is (net of
    tax, discount already applied), so Lasart's pricelist does not overwrite it."""
    vals = {"product_id": products[line["code"]], "product_uom_qty": line["qty"]}
    if line.get("price_unit") is not None:
        vals["price_unit"] = round(line["price_unit"], 6)
        vals["discount"] = 0.0
    return vals


def push_order(client, payload):
    """Create (or finish) the matching confirmed sale order in Lasart.

    Idempotent: the Lasart order is found by its Source Document (origin), which is the Melicor order number;
    Melicor numbering differs from Lasart numbering, so the numbers never clash.
    Returns {"remote_id", "name", "state", "pickings", "total", "warnings"}.
    """
    ref = payload["ref"]
    origin = ref
    warnings = []

    existing = client.search_read("sale.order", [("origin", "=", origin)], ["id", "name", "state"], limit=1)
    if existing:
        order_id, state = existing[0]["id"], existing[0]["state"]
        if state == "cancel":
            raise LasartError("Lasart order %s for %s is cancelled; handle it manually."
                              % (existing[0]["name"], ref))
    else:
        order_id, state = None, "draft"

    created = order_id is None
    if created:
        lines = payload.get("lines") or []
        if not lines:
            raise LasartError("The order has no lines to ship.")
        team_id = _single_id(client, "crm.team", [("name", "=", payload["team_name"])],
                             "Sales team")
        pricelist_id = _single_id(client, "product.pricelist", [("name", "=", payload["pricelist_name"])],
                                  "Pricelist")
        products = _resolve_products(client, [line["code"] for line in lines])

        lookup = _Lookup(client)
        customer_id = _get_customer(client, lookup, payload["customer"], warnings)
        _tag_customer(client, customer_id, team_id, payload.get("partner_tag"), warnings)
        shipping_id = invoice_id = customer_id
        if payload.get("shipping"):
            shipping_id = _get_child(client, lookup, customer_id, payload["shipping"], "delivery", warnings)
        if payload.get("invoice"):
            invoice_id = _get_child(client, lookup, customer_id, payload["invoice"], "invoice", warnings)

        order_vals = {
            "partner_id": customer_id,
            "partner_invoice_id": invoice_id,
            "partner_shipping_id": shipping_id,
            "team_id": team_id,
            "pricelist_id": pricelist_id,
            "user_id": client.uid,
            "origin": origin,
            "client_order_ref": ref,
            "order_line": [(0, 0, _line_vals(products, line)) for line in lines],
        }
        # Lasart's quotation template mails the customer on confirmation (the
        # "Confirmation Mail" of sale_management). Orders coming from the shop must
        # not trigger it: the shop already wrote to the customer, Lasart stays silent.
        known = client.call("sale.order", "fields_get", [["sale_order_template_id"]],
                            {"attributes": ["string"]})
        if "sale_order_template_id" in known:
            order_vals["sale_order_template_id"] = False
        order_id = client.create("sale.order", order_vals)
        state = "draft"

    if state in ("draft", "sent"):
        client.call("sale.order", "action_confirm", [[order_id]])

    order = client.search_read("sale.order", [("id", "=", order_id)],
                               ["name", "state", "amount_total", "picking_ids"], limit=1)[0]
    pickings = []
    if order["picking_ids"]:
        pickings = [p["name"] for p in client.call(
            "stock.picking", "read", [order["picking_ids"]], {"fields": ["name"]})]
    if order["state"] != "sale":
        warnings.append("The Lasart order %s is in state %s, not confirmed." % (order["name"], order["state"]))
    elif not pickings:
        warnings.append("The Lasart order %s was confirmed but has no delivery." % order["name"])

    notes = []
    melicor_total = payload.get("melicor_total")
    if melicor_total is not None and abs(order["amount_total"] - melicor_total) > 0.01:
        notes.append("Total differs: shop %.2f (goods only), Lasart %.2f (check the prices and taxes)."
                     % (melicor_total, order["amount_total"]))
    if payload.get("skipped"):
        notes.append("Lines not transferred (services/delivery): %s." % ", ".join(payload["skipped"]))
    if created:
        if notes:
            try:
                client.call("sale.order", "message_post", [[order_id]], {
                    "body": "Melicor order %s. %s" % (ref, " ".join(notes)),
                    "message_type": "comment",
                    "subtype_xmlid": "mail.mt_note",
                })
            except LasartError as e:
                warnings.append("Could not post the note: %s" % e)
    warnings.extend(notes)

    return {
        "remote_id": order_id,
        "name": order["name"],
        "state": order["state"],
        "pickings": pickings,
        "total": order["amount_total"],
        "warnings": warnings,
    }


def fetch_pickings(client, remote_order_ids, chunk=100):
    """Return {lasart_order_id: [delivery, ...]} for outgoing deliveries.

    Each delivery is a dict: id, name, state, carrier_name, tracking, date_done.
    carrier_name is the name of the Lasart delivery method (DPD, BRT, UPS Express...).
    """
    ids = sorted({i for i in remote_order_ids if i})
    result = {}
    for i in range(0, len(ids), chunk):
        rows = client.search_read(
            "stock.picking",
            [("sale_id", "in", ids[i:i + chunk]), ("picking_type_code", "=", "outgoing")],
            ["name", "state", "sale_id", "carrier_id", "carrier_tracking_ref", "date_done"],
            order="id")
        for row in rows:
            sale = row["sale_id"][0] if row.get("sale_id") else None
            result.setdefault(sale, []).append({
                "id": row["id"],
                "name": row["name"],
                "state": row["state"],
                "carrier_name": (row["carrier_id"][1] if row.get("carrier_id") else "") or "",
                "tracking": (row.get("carrier_tracking_ref") or "").strip(),
                "date_done": row.get("date_done") or "",
            })
    return result


def classify_pickings(pickings, known_ids=()):
    """Split an order's deliveries into (ready, waiting, closed).

    ready   - validated, carrier and tracking filled, not reported yet
    waiting - validated, but carrier or tracking is still missing
    closed  - nothing more to expect (all deliveries done or cancelled)
    """
    ready, waiting = [], []
    active = False
    for picking in pickings:
        if picking["state"] == "cancel":
            continue
        if picking["state"] != "done":
            active = True
            continue
        if picking["id"] in known_ids:
            continue
        if picking["carrier_name"] and picking["tracking"]:
            ready.append(picking)
        else:
            waiting.append(picking)
    closed = bool(pickings) and not active and not waiting
    return ready, waiting, closed


def tracking_url(mapping, carrier_name, tracking):
    """Build a tracking link. mapping: lines 'CARRIER=https://...{tracking}'.

    A carrier matches when its name starts with the key (case-insensitive),
    so 'UPS' matches 'UPS Express'. Lines without a URL are ignored.
    """
    carrier = (carrier_name or "").strip().lower()
    for line in (mapping or "").splitlines():
        key, sep, url = line.partition("=")
        key, url = key.strip().lower(), url.strip()
        if sep and key and url and carrier.startswith(key):
            return url.replace("{tracking}", quote(tracking or "", safe=""))
    return ""


def fetch_free_qty(client, codes, chunk=200):
    """Return {default_code: free_qty} for the products found in Lasart."""
    codes = sorted({c for c in codes if c})
    result = {}
    for i in range(0, len(codes), chunk):
        rows = client.search_read("product.product",
                                  [("default_code", "in", codes[i:i + chunk])],
                                  ["default_code", "free_qty"])
        for row in rows:
            result.setdefault(row["default_code"], row["free_qty"])
    return result
