def migrate(cr, version):
    """The shipment email template was first loaded with noupdate=1 and Odoo remembers that
    flag in the database, so a changed file was skipped. Clear it so the update rewrites it."""
    cr.execute(
        "UPDATE ir_model_data SET noupdate = false "
        "WHERE module = 'melicor_lasart_bridge' AND name = 'mail_template_order_shipped'")
