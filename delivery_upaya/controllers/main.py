import json
import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)

MAX_BODY = 64 * 1024


class UpayaWebhook(http.Controller):
    """Receives Upaya order-status and comment events.

    Upaya sends no signature or headers, so the URL itself is the secret: a random token per delivery
    method. The handler never trusts the payload for money: it only records status and comments.
    """

    def _json(self, data, status=200):
        return request.make_json_response(data, status=status)

    @http.route("/upaya/webhook/<string:token>", type="http", auth="public", methods=["POST"],
                csrf=False, save_session=False)
    def upaya_webhook(self, token, **_kwargs):
        env = request.env
        carrier = env["delivery.carrier"].sudo().search(
            [("delivery_type", "=", "upaya"), ("upaya_webhook_token", "=", token)], limit=1)
        if not carrier:
            return self._json({"ok": False}, status=404)

        Log = env["upaya.webhook.log"]
        raw = request.httprequest.get_data(cache=False)[:MAX_BODY + 1]
        if len(raw) > MAX_BODY:
            return self._json({"ok": False, "error": "payload too large"}, status=413)
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("not an object")
        except ValueError:
            Log._log(carrier, "invalid", raw.decode("utf-8", "replace"))
            return self._json({"ok": False, "error": "invalid JSON"}, status=400)

        common = {"update_type": payload.get("update_type"),
                  "tracking_code": payload.get("tracking_code"), "status": payload.get("status")}
        # Test events must never touch real orders.
        if request.httprequest.headers.get("X-Upaya-Test", "").lower() == "true" or payload.get("test"):
            Log._log(carrier, "test", payload, **common)
            return self._json({"ok": True})

        try:
            with env.cr.savepoint():
                result, _picking = env["stock.picking"].sudo()._upaya_handle_webhook(carrier, payload)
        except Exception:  # noqa: BLE001 - logged, and surfaced to Upaya's delivery log as a 500
            _logger.exception("Upaya webhook failed")
            Log._log(carrier, "error", payload, **common)
            return self._json({"ok": False}, status=500)
        Log._log(carrier, result, payload, **common)
        return self._json({"ok": True})
