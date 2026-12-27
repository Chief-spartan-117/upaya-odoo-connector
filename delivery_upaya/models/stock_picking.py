import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .upaya_api import (
    FINAL_STATUSES, UpayaApiError, evaluate_status, parse_amount, parse_history_time, safe_proof_url,
    status_label, status_slug,
)

_logger = logging.getLogger(__name__)

STALE_AFTER_HOURS = 48
RECONCILE_BATCH = 50  # stay far below Upaya's 100 requests / minute


class StockPicking(models.Model):
    _inherit = "stock.picking"

    upaya_tracking_code = fields.Char(string="Upaya Tracking Code", copy=False, readonly=True, index=True)
    upaya_reference = fields.Char(string="Upaya Reference", copy=False, readonly=True)
    upaya_status = fields.Char(string="Upaya Status", copy=False, readonly=True)
    upaya_status_label = fields.Char(compute="_compute_upaya_status_label")
    upaya_progress = fields.Integer(copy=False, readonly=True)
    upaya_status_date = fields.Datetime(string="Last Upaya Update", copy=False, readonly=True)
    upaya_is_final = fields.Boolean(compute="_compute_upaya_is_final", store=True)
    upaya_currency_id = fields.Many2one(related="company_id.currency_id")
    upaya_cod_amount = fields.Monetary(
        string="COD Amount", currency_field="upaya_currency_id", compute="_compute_upaya_cod_amount",
        store=True, readonly=False,
        help="Cash the rider collects from the receiver. 0 if already paid. Upaya accepts 0 to 500,000 NPR.")
    upaya_category_id = fields.Many2one("upaya.product.category", string="Upaya Category", copy=False)
    upaya_client_note = fields.Char(string="Note for Rider", help="Shown to the rider (max 250 characters).")
    upaya_service_charge = fields.Float(string="Upaya Service Charge", readonly=True, copy=False)
    upaya_charge_status = fields.Char(string="Charge Status", readonly=True, copy=False)
    upaya_cod_settlement = fields.Char(string="COD Settlement", readonly=True, copy=False)
    upaya_delivered_at = fields.Datetime(string="Delivered At", readonly=True, copy=False)
    upaya_detail_synced = fields.Boolean(
        copy=False, readonly=True, help="The final timeline and proof were fetched once the order reached a final status.")
    upaya_event_ids = fields.One2many("upaya.tracking.event", "picking_id", string="Upaya Timeline", readonly=True)
    upaya_proof_ids = fields.One2many("upaya.proof", "picking_id", string="Upaya Proof", readonly=True)

    # ----------------------------------------------------------------- computes
    @api.depends("upaya_status")
    def _compute_upaya_status_label(self):
        for pick in self:
            pick.upaya_status_label = status_label(pick.upaya_status)

    @api.depends("upaya_status")
    def _compute_upaya_is_final(self):
        for pick in self:
            pick.upaya_is_final = pick.upaya_status in FINAL_STATUSES

    def _upaya_to_npr(self, amount, currency):
        """Convert an amount from `currency` (e.g. a USD pricelist) to the company currency (NPR)."""
        self.ensure_one()
        company = self.company_id or self.env.company
        if not currency or currency == company.currency_id:
            return amount
        date = (self.sale_id.date_order or fields.Datetime.now()).date()
        return currency._convert(amount, company.currency_id, company, date)

    def _upaya_has_rate(self, currency):
        """Odoo converts at 1:1 when a currency has no rate at all, which would be silently wrong money."""
        self.ensure_one()
        company = self.company_id or self.env.company
        if currency == company.currency_id:
            return True
        return bool(currency.rate_ids.filtered(lambda r: not r.company_id or r.company_id == company))

    @api.depends("sale_id.upaya_cod", "sale_id.amount_total", "sale_id.currency_id")
    def _compute_upaya_cod_amount(self):
        for pick in self:
            if pick.upaya_tracking_code:
                continue  # never rewrite the amount of an order already sent to Upaya
            order = pick.sale_id
            if order and order.upaya_cod and pick._upaya_has_rate(order.currency_id):
                # The rider collects rupees: an order priced in another currency is converted first.
                # Without an exchange rate the amount stays 0 and sending is refused (see _upaya_build_order).
                pick.upaya_cod_amount = round(pick._upaya_to_npr(order.amount_total, order.currency_id), 2)
            else:
                pick.upaya_cod_amount = 0.0

    # ------------------------------------------------------------------- status
    def _upaya_apply_status(self, new_status, source="webhook"):
        """Apply a status from Upaya. Returns the result code (see upaya.webhook.log.result)."""
        self.ensure_one()
        apply_it, reason, progress = evaluate_status(self.upaya_status, self.upaya_progress, new_status)
        if not apply_it:
            return reason
        old = self.upaya_status
        self.write({"upaya_status": new_status, "upaya_progress": progress,
                    "upaya_status_date": fields.Datetime.now()})
        self.message_post(author_id=self.env.ref("base.partner_root").id, body=_(
            "Upaya status: %(old)s → %(new)s (%(source)s)",
            old=status_label(old) or _("none"), new=status_label(new_status), source=source))
        if new_status in FINAL_STATUSES and source == "webhook":
            # Fetch the full timeline and proof shortly, in the background, not inside Upaya's webhook call.
            cron = self.env.ref("delivery_upaya.ir_cron_upaya_reconcile", raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger()
        return reason  # "applied" or "unknown_status"

    def action_upaya_refresh(self):
        """Pull the current state, timeline and proof from Upaya (also catches up on missed webhooks)."""
        for pick in self:
            if not pick.upaya_tracking_code:
                raise UserError(_("%s has not been sent to Upaya yet.", pick.name))
        counts = [pick._upaya_pull() for pick in self]
        if len(self) == 1:
            events, proofs = counts[0]
            return {"type": "ir.actions.client", "tag": "display_notification", "params": {
                "title": _("Upaya"), "type": "success", "sticky": False,
                "message": _("Updated: %(events)d timeline entries, %(proofs)d proof links.",
                             events=events, proofs=proofs)}}
        return True

    def _upaya_pull(self):
        """Fetch /track-order and store status, charges, timeline and proof. Returns (events, proofs)."""
        self.ensure_one()
        client = self.carrier_id._upaya_client()
        try:
            data = client.track(self.upaya_tracking_code)
        except UpayaApiError as exc:
            raise UserError(_("Upaya: %s", exc.message)) from None
        slug = status_slug(data.get("status"))
        self._upaya_apply_status(slug, source="track-order")
        vals = {"upaya_status_date": fields.Datetime.now()}
        charge = parse_amount(data.get("serviceCharge"))
        if charge is not None:
            vals["upaya_service_charge"] = charge
        if data.get("serviceChargeStatus"):
            vals["upaya_charge_status"] = data["serviceChargeStatus"]
        if data.get("codSettlementStatus"):
            vals["upaya_cod_settlement"] = data["codSettlementStatus"]
        events, proofs = self._upaya_store_detail(data, vals)
        vals["upaya_detail_synced"] = slug in FINAL_STATUSES
        self.write(vals)
        return events, proofs

    def _upaya_store_detail(self, data, vals):
        """Replace the stored timeline / proof when Upaya's differs. `vals` collects the delivered date."""
        self.ensure_one()
        # Upaya lists the newest entry first; `sequence` keeps that order for entries with the same time.
        events = [{
            "sequence": index,
            "event_at": parse_history_time(item.get("createdAt")),
            "status": status_slug(item.get("status")),
            "activity_type": (item.get("activityType") or "")[:100],
            "activity_by": (item.get("activityBy") or "")[:200],
            "hub_name": (item.get("hubName") or "")[:100],
            "remarks": (item.get("actionRemarks") or "")[:1000],
        } for index, item in enumerate(data.get("trackingHistory") or [])]
        keys = ("sequence", "event_at", "status", "activity_type", "activity_by", "hub_name", "remarks")
        norm = lambda v: v or False   # the ORM reads empty text as False  # noqa: E731
        stored = [tuple(norm(e[k]) for k in keys) for e in self.upaya_event_ids.sorted("sequence")]
        if stored != [tuple(norm(e[k]) for k in keys) for e in events]:
            self.upaya_event_ids.sudo().unlink()
            self.env["upaya.tracking.event"].sudo().create([dict(e, picking_id=self.id) for e in events])
        delivered = [e["event_at"] for e in events if e["status"] == "delivered" and e["event_at"]]
        vals["upaya_delivered_at"] = max(delivered) if delivered else False

        proofs = []
        for section, kind in (("proofOfPickup", "pickup"), ("proofOfDelivery", "delivery"), ("proofOfReturn", "return")):
            block = (data.get("proof") or {}).get(section) or {}
            signature = safe_proof_url(block.get("signature"))
            if signature:
                proofs.append({"kind": kind, "media": "signature", "url": signature})
            for image in block.get("images") or []:
                url = safe_proof_url(image)
                if url:
                    proofs.append({"kind": kind, "media": "photo", "url": url})
        stored_proofs = sorted((p.kind, p.media, p.url) for p in self.upaya_proof_ids)
        if stored_proofs != sorted((p["kind"], p["media"], p["url"]) for p in proofs):
            self.upaya_proof_ids.sudo().unlink()
            self.env["upaya.proof"].sudo().create([dict(p, picking_id=self.id) for p in proofs])
        return len(events), len(proofs)

    @api.model
    def _cron_upaya_reconcile(self):
        """Webhooks are never retried: re-check quiet open orders, and fetch the timeline of finished ones."""
        cutoff = fields.Datetime.now() - timedelta(hours=STALE_AFTER_HOURS)
        pickings = self.search([
            "&", ("carrier_id.delivery_type", "=", "upaya"), "&", ("upaya_tracking_code", "!=", False),
            "|",
            "&", ("upaya_is_final", "=", False),
            "|", ("upaya_status_date", "=", False), ("upaya_status_date", "<", cutoff),
            "&", ("upaya_is_final", "=", True), ("upaya_detail_synced", "=", False),
        ], order="upaya_status_date asc", limit=RECONCILE_BATCH)
        for pick in pickings:
            try:
                with self.env.cr.savepoint():
                    pick._upaya_pull()
            except (UserError, UpayaApiError) as exc:
                _logger.warning("Upaya reconcile failed for %s: %s", pick.name, exc)

    # ------------------------------------------------------------------ webhook
    @api.model
    def _upaya_handle_webhook(self, carrier, payload):
        """Process one webhook payload for `carrier`. Returns (result_code, picking)."""
        update_type = payload.get("update_type")
        code = (payload.get("tracking_code") or "").strip()
        picking = self.env["stock.picking"]
        if code:
            picking = self.search([("upaya_tracking_code", "=", code), ("carrier_id", "=", carrier.id)], limit=1)
        if not picking:
            return "unknown_order", picking
        if update_type == "order_status":
            status = (payload.get("status") or "").strip().lower()
            result = picking._upaya_apply_status(status, source="webhook")
            return ("invalid" if result == "empty" else result), picking
        if update_type == "comment":
            comment = (payload.get("comment") or "").strip()
            if not comment:
                return "invalid", picking
            by = (payload.get("commented_by") or "Upaya").strip()
            picking.message_post(
                author_id=self.env.ref("base.partner_root").id,
                body=_("Upaya comment from %(by)s: %(text)s", by=by, text=comment[:2000]))
            return "comment", picking
        return "invalid", picking
