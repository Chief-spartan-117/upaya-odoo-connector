{
    "name": "Upaya Courier Connector",
    "summary": "Ship Odoo deliveries with Upaya (Nepal): rates, orders, COD, tracking and webhooks",
    "description": """
Connects Odoo delivery orders to the Upaya Client API (v1).

* Delivery method "Upaya": live rate quotes, order creation when a delivery is sent to the shipper
* Duplicate protection: Upaya's create-order call is not idempotent, so Odoo checks for an existing order first
* Cash on delivery amount per delivery, with Upaya's 0 - 500,000 NPR limit enforced
* Status updates by webhook (out-of-order, duplicate and unknown statuses are handled) plus a
  scheduled catch-up, because Upaya does not retry failed webhooks
* Location / area / product-category cache synced from Upaya
* Defaults to the staging server; production must be switched on explicitly
""",
    "version": "19.0.1.0.0",
    "category": "Inventory/Delivery",
    "author": "Guitar Shop Nepal",
    "license": "LGPL-3",
    "depends": ["stock_delivery", "sale_management"],
    "data": [
        "security/ir.model.access.csv",
        "data/cron.xml",
        "data/carrier.xml",
        "views/upaya_reference_views.xml",
        "views/delivery_carrier_views.xml",
        "views/stock_picking_views.xml",
        "views/res_partner_views.xml",
        "views/sale_order_views.xml",
        "views/menu.xml",
    ],
    "installable": True,
    "application": False,
}
