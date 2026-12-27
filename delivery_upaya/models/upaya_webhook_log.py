from datetime import timedelta

from odoo import api, fields, models

LOG_RETENTION_DAYS = 90
PAYLOAD_LIMIT = 4000


class UpayaWebhookLog(models.Model):
    _name = "upaya.webhook.log"
    _description = "Upaya Webhook Log"
    _order = "id desc"

    carrier_id = fields.Many2one("delivery.carrier", ondelete="cascade", index=True)
    update_type = fields.Char()
    tracking_code = fields.Char(index=True)
    status = fields.Char()
    result = fields.Selection(
        [
            ("applied", "Applied"),
            ("duplicate", "Duplicate"),
            ("out_of_order", "Out of order (ignored)"),
            ("already_final", "Already final (ignored)"),
            ("unknown_status", "Unknown status (shown)"),
            ("unknown_order", "Unknown order"),
            ("comment", "Comment posted"),
            ("test", "Test event (ignored)"),
            ("invalid", "Invalid payload"),
            ("error", "Error"),
        ],
        required=True,
    )
    payload = fields.Text()

    @api.model
    def _log(self, carrier, result, payload, **vals):
        text = payload if isinstance(payload, str) else repr(payload)
        return self.sudo().create(dict(
            carrier_id=carrier.id if carrier else False, result=result, payload=text[:PAYLOAD_LIMIT], **vals))

    @api.model
    def _cron_cleanup(self):
        cutoff = fields.Datetime.now() - timedelta(days=LOG_RETENTION_DAYS)
        self.search([("create_date", "<", cutoff)]).unlink()
