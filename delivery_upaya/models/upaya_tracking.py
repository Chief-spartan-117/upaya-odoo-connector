from odoo import api, fields, models

from .upaya_api import status_label


class UpayaTrackingEvent(models.Model):
    _name = "upaya.tracking.event"
    _description = "Upaya Tracking Event"
    _order = "event_at desc, sequence, id"

    picking_id = fields.Many2one("stock.picking", required=True, ondelete="cascade", index=True)
    sequence = fields.Integer(help="Position in Upaya's list (0 = newest).")
    event_at = fields.Datetime(string="When")
    status = fields.Char()
    status_label = fields.Char(string="Status", compute="_compute_status_label")
    activity_type = fields.Char(string="Activity")
    activity_by = fields.Char(string="By")
    hub_name = fields.Char(string="Hub")
    remarks = fields.Char()

    @api.depends("status")
    def _compute_status_label(self):
        for event in self:
            event.status_label = status_label(event.status)


class UpayaProof(models.Model):
    _name = "upaya.proof"
    _description = "Upaya Proof of Pickup / Delivery"
    _order = "kind, media, id"

    picking_id = fields.Many2one("stock.picking", required=True, ondelete="cascade", index=True)
    kind = fields.Selection(
        [("pickup", "Pickup"), ("delivery", "Delivery"), ("return", "Return")], required=True)
    media = fields.Selection([("photo", "Photo"), ("signature", "Signature")], required=True)
    url = fields.Char(string="Link", required=True)
