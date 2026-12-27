from odoo import fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    upaya_area_id = fields.Many2one(
        "upaya.area", string="Upaya Area", index=True,
        help="Delivery area in Upaya's list. Required to quote and ship with Upaya.")
    upaya_landmark = fields.Char(
        string="Landmark",
        help="Nearby landmark for the rider, e.g. 'Opposite Everest Bank'. Improves first-attempt delivery.")
