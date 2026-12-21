# -*- coding: utf-8 -*-
"""Standalone tests of the push logic against an in-memory fake of the Lasart API.

Run without Odoo:  python -I -m unittest discover -s melicor_lasart_bridge/tests -p "test_*.py"
(the module folder must be importable, see README).
"""
import importlib.util
import os
import unittest

try:
    from ..lasart_client import (
        LasartError, classify_pickings, fetch_free_qty, fetch_pickings, looks_like_codice_fiscale,
        push_order, tracking_url)
except ImportError:  # run as a plain script outside the Odoo package
    _path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lasart_client.py")
    _spec = importlib.util.spec_from_file_location("lasart_client", _path)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    LasartError, fetch_free_qty, push_order = _mod.LasartError, _mod.fetch_free_qty, _mod.push_order
    classify_pickings, fetch_pickings, tracking_url = (
        _mod.classify_pickings, _mod.fetch_pickings, _mod.tracking_url)
    looks_like_codice_fiscale = _mod.looks_like_codice_fiscale


def _match(row, domain):
    for cond in domain:
        field, op, value = cond
        have = row.get(field)
        if isinstance(have, list) and have:  # many2one as [id, name]
            have = have[0]
        if op == "=":
            ok = have == value
        elif op == "in":
            ok = have in value
        elif op == "=ilike":
            pattern = value.replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")
            ok = isinstance(have, str) and have.lower() == pattern.lower()
        else:
            raise AssertionError("unsupported operator %s" % op)
        if not ok:
            return False
    return True


class FakeLasart:
    """Implements just the calls used by push_order / fetch_free_qty."""

    uid = 7

    def __init__(self):
        self.data = {
            "crm.team": [{"id": 1, "name": "Website"}],
            "product.pricelist": [{"id": 2, "name": "B2C"}],
            "res.country": [{"id": 105, "code": "IT"}],
            "res.country.state": [{"id": 300, "country_id": 105, "code": "TO"}],
            "res.partner": [],
            "res.partner.category": [{"id": 50, "name": "B2C"}],
            "product.product": [
                {"id": 11, "default_code": "MEL-001", "free_qty": 5.0},
                {"id": 12, "default_code": "MEL-002", "free_qty": 0.0},
            ],
            "sale.order": [],
            "stock.picking": [],
        }
        self.next_id = 1000
        self.posted = []
        self.order_total = 100.0
        self.fail_confirm = False
        self.has_template_field = True
        self.fail_partner_write = False
        self.reject_cf = False

    def search_read(self, model, domain, fields, limit=None, order=None):
        rows = [dict(r) for r in self.data[model] if _match(r, domain)]
        return rows[:limit] if limit else rows

    def create(self, model, vals):
        self.next_id += 1
        row = {"id": self.next_id}
        for key, value in vals.items():
            if key == "order_line":
                row["lines"] = value
            else:
                row[key] = value
        if model == "res.partner":
            if self.reject_cf and vals.get("l10n_it_codice_fiscale"):
                raise LasartError("res.partner.create: The Codice Fiscale is wrong")
            row.setdefault("parent_id", False)
        if model == "sale.order":
            row.update({"name": "S%05d" % self.next_id, "state": "draft", "picking_ids": [],
                        "amount_total": self.order_total})
        self.data[model].append(row)
        return self.next_id

    def call(self, model, method, args=None, kwargs=None):
        if model == "sale.order" and method == "fields_get":
            return {"sale_order_template_id": {"string": "Quotation Template"}} if self.has_template_field else {}
        if model == "sale.order" and method == "action_confirm":
            if self.fail_confirm:
                raise LasartError("sale.order.action_confirm: boom")
            for order in self.data["sale.order"]:
                if order["id"] in args[0]:
                    order["state"] = "sale"
                    self.next_id += 1
                    self.data["stock.picking"].append({"id": self.next_id, "name": "WH/OUT/%05d" % self.next_id})
                    order["picking_ids"] = [self.next_id]
            return True
        if model == "res.partner" and method == "write":
            if self.fail_partner_write:
                raise LasartError("res.partner.write: denied")
            for row in self.data["res.partner"]:
                if row["id"] in args[0]:
                    for key, value in args[1].items():
                        if key == "category_id":
                            row["category_id"] = list(row.get("category_id") or []) + [c[1] for c in value]
                        else:
                            row[key] = value
            return True
        if model == "stock.picking" and method == "read":
            return [r for r in self.data["stock.picking"] if r["id"] in args[0]]
        if model == "sale.order" and method == "message_post":
            self.posted.append((args[0], kwargs["body"]))
            return 1
        raise AssertionError("unexpected call %s.%s" % (model, method))


def payload(**over):
    base = {
        "ref": "S00042",
        "team_name": "Website",
        "pricelist_name": "B2C",
        "customer": {"name": "Anna Rossi", "email": "Anna_Rossi@example.com", "phone": "+393331112233",
                     "street": "Via Roma 1", "city": "Torino", "zip": "10100", "country_code": "IT",
                     "state_code": "TO", "is_company": False},
        "shipping": None,
        "invoice": None,
        "lines": [{"code": "MEL-001", "qty": 2.0}],
        "skipped": [],
        "melicor_total": 100.0,
    }
    base.update(over)
    return base


class TestPushOrder(unittest.TestCase):
    def setUp(self):
        self.api = FakeLasart()

    def test_creates_and_confirms(self):
        res = push_order(self.api, payload())
        order = self.api.data["sale.order"][0]
        self.assertEqual(len(self.api.data["sale.order"]), 1)
        self.assertEqual(order["origin"], "S00042")
        self.assertEqual(order["client_order_ref"], "S00042")
        self.assertEqual(order["user_id"], 7)
        self.assertEqual(order["team_id"], 1)
        self.assertEqual(order["pricelist_id"], 2)
        self.assertEqual(order["lines"], [(0, 0, {"product_id": 11, "product_uom_qty": 2.0})])
        self.assertEqual(res["state"], "sale")
        self.assertEqual(len(res["pickings"]), 1)
        self.assertEqual(res["warnings"], [])
        self.assertEqual(self.api.posted, [])

    def test_shop_price_is_written_into_the_line(self):
        push_order(self.api, payload(lines=[{"code": "MEL-001", "qty": 2.0, "price_unit": 4.098361}]))
        line = self.api.data["sale.order"][0]["lines"][0][2]
        self.assertEqual(line["price_unit"], 4.098361)
        self.assertEqual(line["discount"], 0.0)
        self.assertEqual(line["product_uom_qty"], 2.0)

    def test_new_customer_gets_salesperson_team_and_tag(self):
        push_order(self.api, payload(partner_tag="B2C"))
        partner = self.api.data["res.partner"][0]
        self.assertEqual(partner["user_id"], 7)
        self.assertEqual(partner["team_id"], 1)
        self.assertEqual(partner["category_id"], [50])

    def test_existing_customer_keeps_own_salesperson_and_team_but_gets_the_tag(self):
        self.api.data["res.partner"].append({
            "id": 900, "email": "anna_rossi@example.com", "parent_id": False,
            "user_id": [3, "Marco"], "team_id": [9, "B2B"], "category_id": [60]})
        push_order(self.api, payload(partner_tag="B2C"))
        partner = self.api.data["res.partner"][0]
        self.assertEqual(partner["user_id"], [3, "Marco"])
        self.assertEqual(partner["team_id"], [9, "B2B"])
        self.assertEqual(partner["category_id"], [60, 50])

    def test_existing_customer_without_owner_gets_filled(self):
        self.api.data["res.partner"].append({
            "id": 900, "email": "anna_rossi@example.com", "parent_id": False})
        push_order(self.api, payload(partner_tag="B2C"))
        partner = self.api.data["res.partner"][0]
        self.assertEqual((partner["user_id"], partner["team_id"]), (7, 1))

    def test_missing_tag_is_created_and_empty_tag_is_skipped(self):
        push_order(self.api, payload(partner_tag="Shop"))
        self.assertEqual([t["name"] for t in self.api.data["res.partner.category"]], ["B2C", "Shop"])
        api2 = FakeLasart()
        push_order(api2, payload(partner_tag=""))
        self.assertNotIn("category_id", api2.data["res.partner"][0])

    def test_failing_customer_update_only_warns(self):
        self.api.fail_partner_write = True
        res = push_order(self.api, payload(partner_tag="B2C"))
        self.assertEqual(res["state"], "sale")
        self.assertTrue(any("salesperson" in w for w in res["warnings"]))

    def test_codice_fiscale_goes_into_a_new_customer_normalised(self):
        cust = dict(payload()["customer"], codice_fiscale=" rssmra85m01h501z ")
        push_order(self.api, payload(customer=cust))
        self.assertEqual(self.api.data["res.partner"][0]["l10n_it_codice_fiscale"], "RSSMRA85M01H501Z")

    def test_no_codice_fiscale_means_nothing_is_written(self):
        push_order(self.api, payload())
        self.assertNotIn("l10n_it_codice_fiscale", self.api.data["res.partner"][0])

    def test_existing_customer_gets_codice_fiscale_only_when_empty(self):
        self.api.data["res.partner"].append({
            "id": 900, "email": "anna_rossi@example.com", "parent_id": False})
        self.api.data["res.partner"].append({
            "id": 901, "email": "other@example.com", "parent_id": False,
            "l10n_it_codice_fiscale": "OLD"})
        cust = dict(payload()["customer"], codice_fiscale="RSSMRA85M01H501Z")
        push_order(self.api, payload(customer=cust))
        self.assertEqual(self.api.data["res.partner"][0]["l10n_it_codice_fiscale"], "RSSMRA85M01H501Z")
        cust2 = dict(cust, email="other@example.com")
        push_order(self.api, payload(ref="S00043", customer=cust2))
        self.assertEqual(self.api.data["res.partner"][1]["l10n_it_codice_fiscale"], "OLD")

    def test_rejected_codice_fiscale_does_not_block_the_order(self):
        self.api.reject_cf = True
        cust = dict(payload()["customer"], codice_fiscale="BAD")
        res = push_order(self.api, payload(customer=cust))
        self.assertEqual(res["state"], "sale")
        self.assertTrue(any("Codice Fiscale BAD" in w for w in res["warnings"]))
        self.assertNotIn("l10n_it_codice_fiscale", self.api.data["res.partner"][0])

    def test_order_created_without_quotation_template(self):
        push_order(self.api, payload())
        order = self.api.data["sale.order"][0]
        self.assertIn("sale_order_template_id", order)
        self.assertFalse(order["sale_order_template_id"])

    def test_works_when_sale_management_is_absent(self):
        self.api.has_template_field = False
        push_order(self.api, payload())
        self.assertNotIn("sale_order_template_id", self.api.data["sale.order"][0])

    def test_idempotent(self):
        push_order(self.api, payload())
        res = push_order(self.api, payload())
        self.assertEqual(len(self.api.data["sale.order"]), 1)
        self.assertEqual(len(self.api.data["stock.picking"]), 1)
        self.assertEqual(res["state"], "sale")

    def test_finishes_unconfirmed_order_after_failure(self):
        self.api.fail_confirm = True
        with self.assertRaises(LasartError):
            push_order(self.api, payload())
        self.assertEqual(self.api.data["sale.order"][0]["state"], "draft")
        self.api.fail_confirm = False
        res = push_order(self.api, payload())
        self.assertEqual(len(self.api.data["sale.order"]), 1)
        self.assertEqual(res["state"], "sale")

    def test_customer_found_by_email_case_insensitive_and_underscore_is_not_wildcard(self):
        self.api.data["res.partner"] = [
            {"id": 1, "email": "annaXrossi@example.com", "parent_id": False, "name": "Other"},
            {"id": 2, "email": "ANNA_ROSSI@example.com", "parent_id": False, "name": "Anna"},
        ]
        push_order(self.api, payload())
        self.assertEqual(self.api.data["sale.order"][0]["partner_id"], 2)
        self.assertEqual(len(self.api.data["res.partner"]), 2)

    def test_new_customer_created_with_address(self):
        push_order(self.api, payload())
        partner = self.api.data["res.partner"][0]
        self.assertEqual(partner["country_id"], 105)
        self.assertEqual(partner["state_id"], 300)
        self.assertEqual(partner["company_type"], "person")
        self.assertEqual(self.api.data["sale.order"][0]["partner_id"], partner["id"])

    def test_delivery_address_created_once_as_child(self):
        ship = {"name": "Hotel", "street": "Via Po 5", "city": "Torino", "zip": "10123",
                "country_code": "IT", "state_code": "", "email": "", "is_company": False}
        push_order(self.api, payload(shipping=ship))
        children = [p for p in self.api.data["res.partner"] if p.get("parent_id")]
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0]["type"], "delivery")
        order = self.api.data["sale.order"][0]
        self.assertEqual(order["partner_shipping_id"], children[0]["id"])
        # second order, same address: the child is reused
        push_order(self.api, payload(ref="S00043", shipping=ship))
        children = [p for p in self.api.data["res.partner"] if p.get("parent_id")]
        self.assertEqual(len(children), 1)

    def test_unknown_product_stops_before_creating_anything(self):
        with self.assertRaises(LasartError) as ctx:
            push_order(self.api, payload(lines=[{"code": "MEL-001", "qty": 1}, {"code": "NOPE", "qty": 1}]))
        self.assertIn("NOPE", str(ctx.exception))
        self.assertEqual(self.api.data["sale.order"], [])
        self.assertEqual(self.api.data["res.partner"], [])

    def test_ambiguous_product(self):
        self.api.data["product.product"].append({"id": 99, "default_code": "MEL-001", "free_qty": 1.0})
        with self.assertRaises(LasartError):
            push_order(self.api, payload())

    def test_missing_team_or_pricelist(self):
        with self.assertRaises(LasartError):
            push_order(self.api, payload(pricelist_name="Nope"))
        with self.assertRaises(LasartError):
            push_order(self.api, payload(team_name="Nope"))

    def test_total_mismatch_posts_note_and_warns(self):
        self.api.order_total = 120.0
        res = push_order(self.api, payload(skipped=["Shipping"]))
        self.assertEqual(len(self.api.posted), 1)
        self.assertIn("100.00", self.api.posted[0][1])
        self.assertIn("120.00", self.api.posted[0][1])
        self.assertIn("Shipping", self.api.posted[0][1])
        self.assertTrue(res["warnings"])

    def test_cancelled_remote_order_is_not_recreated(self):
        push_order(self.api, payload())
        self.api.data["sale.order"][0]["state"] = "cancel"
        with self.assertRaises(LasartError):
            push_order(self.api, payload())
        self.assertEqual(len(self.api.data["sale.order"]), 1)


class TestFetchFreeQty(unittest.TestCase):
    def test_chunks_and_missing(self):
        api = FakeLasart()
        result = fetch_free_qty(api, ["MEL-001", "MEL-002", "NOPE", "", None], chunk=1)
        self.assertEqual(result, {"MEL-001": 5.0, "MEL-002": 0.0})


def delivery(pid, sale, state="done", carrier=None, tracking="", date="2026-12-19 10:00:00"):
    return {"id": pid, "name": "WH/OUT/%05d" % pid, "state": state, "sale_id": [sale, "S%d" % sale],
            "carrier_id": [5, carrier] if carrier else False,
            "carrier_tracking_ref": tracking or False, "date_done": date or False,
            "picking_type_code": "outgoing"}


class TestShipments(unittest.TestCase):
    def test_fetch_pickings_groups_by_order_and_normalises(self):
        api = FakeLasart()
        api.data["stock.picking"] = [
            delivery(1, 10, carrier="DPD", tracking=" 123 "),
            delivery(2, 11, state="assigned"),
            dict(delivery(3, 10), picking_type_code="incoming"),
        ]
        result = fetch_pickings(api, [10, 11, 12, 0])
        self.assertEqual(sorted(result), [10, 11])
        self.assertEqual(result[10], [{"id": 1, "name": "WH/OUT/00001", "state": "done",
                                       "carrier_name": "DPD", "tracking": "123",
                                       "date_done": "2026-12-19 10:00:00"}])
        self.assertEqual(result[11][0]["carrier_name"], "")

    def _classify(self, rows, known=()):
        api = FakeLasart()
        api.data["stock.picking"] = rows
        return classify_pickings(fetch_pickings(api, [10]).get(10, []), known)

    def test_ready_when_done_with_carrier_and_tracking(self):
        ready, waiting, closed = self._classify([delivery(1, 10, carrier="BRT", tracking="777")])
        self.assertEqual([p["id"] for p in ready], [1])
        self.assertEqual((waiting, closed), ([], True))

    def test_missing_carrier_waits_like_WH_OUT_00090(self):
        ready, waiting, closed = self._classify([delivery(1, 10, tracking="08448868712651")])
        self.assertEqual((ready, closed), ([], False))
        self.assertEqual(waiting[0]["carrier_name"], "")

    def test_missing_tracking_waits(self):
        ready, waiting, closed = self._classify([delivery(1, 10, carrier="DPD")])
        self.assertEqual((ready, closed), ([], False))
        self.assertEqual(len(waiting), 1)

    def test_backorder_keeps_polling_and_known_are_skipped(self):
        rows = [delivery(1, 10, carrier="DPD", tracking="1"), delivery(2, 10, state="assigned")]
        ready, waiting, closed = self._classify(rows, known={1})
        self.assertEqual((ready, waiting, closed), ([], [], False))

    def test_all_cancelled_is_closed_without_shipments(self):
        ready, waiting, closed = self._classify([delivery(1, 10, state="cancel")])
        self.assertEqual((ready, waiting, closed), ([], [], True))

    def test_no_deliveries_yet_is_not_closed(self):
        self.assertEqual(classify_pickings([], ()), ([], [], False))

    def test_looks_like_codice_fiscale(self):
        self.assertTrue(looks_like_codice_fiscale("MZHLSA95R59z138I"))
        self.assertTrue(looks_like_codice_fiscale(" mzh lsa95r59z138i "))
        self.assertFalse(looks_like_codice_fiscale("PO-12345"))
        self.assertFalse(looks_like_codice_fiscale("IT06222280015"))
        self.assertFalse(looks_like_codice_fiscale(""))
        self.assertFalse(looks_like_codice_fiscale(None))

    def test_tracking_url(self):
        mapping = "UPS=https://ups.example/track?n={tracking}\nDPD=\nBRT=https://brt.example/?p={tracking}"
        self.assertEqual(tracking_url(mapping, "UPS Express", "1Z 9/9"),
                         "https://ups.example/track?n=1Z%209%2F9")
        self.assertEqual(tracking_url(mapping, "brt", "55"), "https://brt.example/?p=55")
        self.assertEqual(tracking_url(mapping, "DPD", "55"), "")
        self.assertEqual(tracking_url(mapping, "GLS", "55"), "")
        self.assertEqual(tracking_url("", "DPD", "55"), "")


if __name__ == "__main__":
    unittest.main()
