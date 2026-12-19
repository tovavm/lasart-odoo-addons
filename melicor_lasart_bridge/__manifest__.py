# -*- coding: utf-8 -*-
{
    "name": "Melicor - Lasart warehouse bridge",
    "summary": "Push confirmed web-shop orders to the main Lasart warehouse and mirror its free stock",
    "description": """
Installed on the Melicor shop (melicor.it). When a website order is confirmed
(payment received), a confirmed sale order is created in the main Odoo
(pro.lasart.it) through the external API, so that the delivery and the stock
write-off happen in the main warehouse. Free stock of the main warehouse is
mirrored back into the shop products.
""",
    "version": "17.0.1.0.1",
    "category": "Sales",
    "author": "Lasart S.r.l.",
    "license": "LGPL-3",
    "depends": ["sale", "website_sale"],
    "data": [
        "security/ir.model.access.csv",
        "data/config_data.xml",
        "data/ir_cron.xml",
        "data/mail_template.xml",
        "views/bridge_views.xml",
    ],
    "installable": True,
    "application": False,
}
