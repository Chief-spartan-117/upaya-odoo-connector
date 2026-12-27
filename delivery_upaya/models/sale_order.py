from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    upaya_cod = fields.Boolean(
        string="Cash on Delivery",
        help="The rider collects the order total from the receiver. The delivery order gets this amount "
             "as its COD amount (you can still edit it there).")
