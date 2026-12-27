import logging
import secrets
from urllib.parse import quote, urlparse

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .upaya_api import (
    API_KEY_LENGTH, MAX_ADDRESS, MAX_COD, MAX_DESCRIPTION, MAX_NAME, MAX_NOTE, MAX_LANDMARK,
    PRODUCTION_URL, PUBLIC_TRACKING_URL, SERVICE_TYPES, STAGING_URL, UpayaApiError, UpayaClient, UpayaTimeout,
    normalize_phone, normalize_reference, sanitize_reference,
)

_logger = logging.getLogger(__name__)

LOCAL_HOSTS = ("127.0.0.1", "localhost")


def _fail(message):
    return {"success": False, "price": 0.0, "error_message": message, "warning_message": False}


class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    delivery_type = fields.Selection(
        selection_add=[("upaya", "Upaya")], ondelete={"upaya": "set default"})
    upaya_api_key = fields.Char(
        string="Upaya API Key", groups="base.group_system", copy=False,
        help="From the Upaya portal: Profile > API Key. Staging and production use different keys.")
    upaya_custom_base_url = fields.Char(
        string="Custom API URL", groups="base.group_system", copy=False,
        help="Leave empty. Only for pointing Odoo at a test double; must be https:// or a local address.")
    upaya_service_type = fields.Selection(SERVICE_TYPES, string="Upaya Service", default="3")
    upaya_default_category_id = fields.Many2one(
        "upaya.product.category", string="Default Product Category",
        help="Used when a delivery has no category of its own. Sync from Upaya first.")
    upaya_default_weight = fields.Float(
        string="Fallback Weight (kg)", default=1.0,
        help="Used when the products on the delivery have no weight set.")
    upaya_webhook_token = fields.Char(
        string="Webhook Token", groups="base.group_system", copy=False,
        default=lambda self: secrets.token_urlsafe(24))
    upaya_webhook_url = fields.Char(string="Webhook URL", compute="_compute_upaya_webhook_url",
                                    groups="base.group_system")
    upaya_last_sync = fields.Datetime(string="Last Reference Sync", readonly=True, copy=False)

    # ------------------------------------------------------------------ config
    @api.depends("upaya_webhook_token")
    def _compute_upaya_webhook_url(self):
        base = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "").rstrip("/")
        for carrier in self:
            token = carrier.sudo().upaya_webhook_token
            carrier.upaya_webhook_url = "%s/upaya/webhook/%s" % (base, token) if token else False

    @api.constrains("upaya_api_key")
    def _check_upaya_api_key(self):
        for carrier in self.sudo():
            key = carrier.upaya_api_key
            if key and len(key.strip()) != API_KEY_LENGTH:
                raise ValidationError(_("An Upaya API key has exactly %d characters.", API_KEY_LENGTH))

    @api.constrains("upaya_custom_base_url")
    def _check_upaya_custom_base_url(self):
        for carrier in self.sudo():
            url = (carrier.upaya_custom_base_url or "").strip()
            if not url:
                continue
            parsed = urlparse(url)
            local_http = parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS
            if not (parsed.scheme == "https" or local_http):
                raise ValidationError(_(
                    "The custom API URL must start with https:// (or http://127.0.0.1 / http://localhost for testing)."))

    def _upaya_check_currency(self, company):
        """Upaya prices, COD and declared values are in NPR and nothing is converted on their side."""
        company = company or self.env.company
        if company.currency_id.name != "NPR":
            raise UserError(_(
                "Upaya works in Nepalese rupees (NPR) but the currency of %(company)s is %(currency)s. "
                "Use a company whose currency is NPR.", company=company.name, currency=company.currency_id.name))

    def _upaya_base_url(self):
        self.ensure_one()
        custom = (self.sudo().upaya_custom_base_url or "").strip().rstrip("/")
        if custom:
            return custom
        return PRODUCTION_URL if self.prod_environment else STAGING_URL

    def _upaya_client(self):
        self.ensure_one()
        key = (self.sudo().upaya_api_key or "").strip()
        if len(key) != API_KEY_LENGTH:
            raise UserError(_("Enter the 32-character Upaya API key on the delivery method (Upaya tab)."))
        return UpayaClient(self._upaya_base_url(), key, debug=self.debug_logging)

    @staticmethod
    def _upaya_user_error(exc):
        return UserError(_("Upaya: %s", exc.message))

    # ----------------------------------------------------------------- buttons
    def action_upaya_test_connection(self):
        self.ensure_one()
        try:
            self._upaya_client().ping()
        except UpayaApiError as exc:
            raise self._upaya_user_error(exc) from None
        env_name = _("production") if self.prod_environment and not self.sudo().upaya_custom_base_url else _("staging / custom")
        return self._upaya_notify(_("Connected to Upaya (%s).", env_name), "success")

    def action_upaya_sync(self):
        self.ensure_one()
        stats = self._upaya_sync_reference_data()
        return self._upaya_notify(
            _("Synced %(locations)d locations, %(areas)d areas, %(categories)d categories.", **stats), "success")

    def action_upaya_register_webhook(self):
        self.ensure_one()
        url = self.sudo().upaya_webhook_url
        if not url or not url.startswith("https://"):
            raise UserError(_(
                "Upaya needs a public HTTPS webhook URL. Set 'web.base.url' to your public https:// address first."))
        try:
            self._upaya_client().set_webhook(url)
        except UpayaApiError as exc:
            raise self._upaya_user_error(exc) from None
        return self._upaya_notify(_("Webhook URL saved in Upaya."), "success")

    def action_upaya_regenerate_token(self):
        for carrier in self:
            carrier.sudo().upaya_webhook_token = secrets.token_urlsafe(24)
        return self._upaya_notify(
            _("New webhook URL generated. Register it in Upaya again, the old one no longer works."), "warning")

    def _upaya_notify(self, message, kind):
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": _("Upaya"), "message": message, "type": kind, "sticky": False}}

    # --------------------------------------------------------------- reference
    def _upaya_sync_reference_data(self):
        self.ensure_one()
        client = self._upaya_client()
        try:
            locations = client.locations()
            categories = client.product_categories()
        except UpayaApiError as exc:
            raise self._upaya_user_error(exc) from None
        stats = self.env["upaya.product.category"].sudo()._sync_from_upaya(locations, categories)
        self.sudo().upaya_last_sync = fields.Datetime.now()
        return stats

    @api.model
    def _cron_upaya_sync(self):
        carriers = self.search([("delivery_type", "=", "upaya"), ("active", "=", True)])
        for carrier in carriers:
            if not (carrier.sudo().upaya_api_key or "").strip():
                continue
            try:
                carrier._upaya_sync_reference_data()
            except (UserError, UpayaApiError) as exc:
                _logger.warning("Upaya reference sync failed for carrier %s: %s", carrier.id, exc)

    # -------------------------------------------------------------------- rate
    def upaya_rate_shipment(self, order):
        """Quote the delivery charge for a sale order (called by Odoo's delivery wizard)."""
        self.ensure_one()
        try:
            self._upaya_check_currency(order.company_id)
        except UserError as exc:
            return _fail(exc.args[0])
        area = order.partner_shipping_id.upaya_area_id
        if not area:
            return _fail(_("Choose the Upaya delivery area on the customer's address (Contacts > Upaya area)."))
        if not area.delivery_service:
            return _fail(_("Upaya does not deliver to %s. Choose another area.", area.search_title))
        weight = order._get_estimated_weight() or self.upaya_default_weight
        if weight <= 0:
            return _fail(_("The shipment weight must be greater than zero."))
        try:
            data = self._upaya_client().rate(
                initial_weight=weight, location_id=area.location_id.upaya_id,
                service_type_id=int(self.upaya_service_type or 3))
        except UserError as exc:
            return _fail(exc.args[0])
        except UpayaApiError as exc:
            return _fail(_("Upaya: %s", exc.message))
        charge = data.get("totalDeliveryCharge")
        if charge is None:
            return _fail(_("Upaya did not return a delivery charge."))
        return {"success": True, "price": float(charge), "error_message": False,
                "warning_message": _("Estimate from Upaya; the final charge uses the weight measured at their hub.")}

    # ---------------------------------------------------------------- shipping
    def upaya_send_shipping(self, pickings):
        self.ensure_one()
        client = self._upaya_client()
        return [self._upaya_send_one(picking, client) for picking in pickings]

    def _upaya_build_order(self, picking):
        """Validate the delivery and build the add-order payload. Raises UserError with a precise reason."""
        self.ensure_one()
        self._upaya_check_currency(picking.company_id)
        order = picking.sale_id
        if order and not picking._upaya_has_rate(order.currency_id):
            raise UserError(_(
                "The order is priced in %s but Odoo has no exchange rate for it, so the amount in rupees "
                "cannot be worked out. Add the rate under Accounting > Currencies, or price the order in NPR.",
                order.currency_id.name))
        partner = picking.partner_id
        if not partner:
            raise UserError(_("Delivery %s has no customer address.", picking.name))
        if not partner.upaya_area_id:
            raise UserError(_("Choose the Upaya delivery area on %s (Contacts > Upaya area).", partner.display_name))
        name = (partner.name or "").strip()
        if not name or len(name) > MAX_NAME:
            raise UserError(_("The receiver name must be 1 to %d characters.", MAX_NAME))
        phones = [partner.mobile if "mobile" in partner._fields else False, partner.phone]
        valid = [normalize_phone(p) for p in phones if p]
        valid = [p for p in valid if p]
        if not valid:
            raise UserError(_(
                "%s needs a 10-digit Nepal mobile number (like 98XXXXXXXX) for Upaya.", partner.display_name))
        contact = valid[0]
        alternate = next((p for p in valid[1:] if p != contact), False)
        address = ", ".join(p for p in [partner.street, partner.street2] if p)
        if not address:
            raise UserError(_("%s has no street address.", partner.display_name))
        if len(address) > MAX_ADDRESS:
            raise UserError(_(
                "The street address is %(n)d characters; Upaya accepts at most %(max)d. "
                "Shorten it and use the landmark field for the rest.", n=len(address), max=MAX_ADDRESS))
        category = picking.upaya_category_id or self.upaya_default_category_id
        if not category:
            raise UserError(_("Choose an Upaya product category (on the delivery or the delivery method). "
                              "Use 'Sync from Upaya' first if the list is empty."))
        area = partner.upaya_area_id
        if not area.delivery_service:
            raise UserError(_("Upaya does not deliver to %s. Choose another area on the customer's address.",
                              area.search_title))
        cod = picking.upaya_cod_amount or 0.0
        if cod < 0 or cod > MAX_COD:
            raise UserError(_("The cash-on-delivery amount must be between 0 and %s NPR.", f"{MAX_COD:,}"))
        if cod > 0 and not area.cod_service:
            raise UserError(_(
                "Upaya cannot collect cash on delivery in %s. Set the COD amount to 0 (customer pays in advance) "
                "or choose another area.", area.search_title))
        weight = picking.weight or self.upaya_default_weight
        if weight <= 0:
            raise UserError(_("The shipment weight must be greater than zero."))
        description = ", ".join(
            "%s x%g" % (m.product_id.display_name, m.quantity or m.product_uom_qty) for m in picking.move_ids)
        declared = sum(
            (m.quantity or m.product_uom_qty) * (
                picking._upaya_to_npr(m.sale_line_id.price_unit, picking.sale_id.currency_id)
                if m.sale_line_id.price_unit else m.product_id.lst_price)
            for m in picking.move_ids)
        payload = {
            "receiver_name": name,
            "receiver_contact": contact,
            "receiver_address": address,
            "area_id": partner.upaya_area_id.upaya_id,
            "service_type_id": int(self.upaya_service_type or 3),
            "product_category_id": category.upaya_id,
            "product_description": description[:MAX_DESCRIPTION],
            "product_price": max(1, round(declared)),
            "cod_amount": round(cod, 2),
            "weight": weight,
            "order_type": "delivery_order",
            "order_reference_id": sanitize_reference(picking.name),
        }
        if alternate:
            payload["receiver_alternate_number"] = alternate
        if partner.upaya_landmark:
            payload["receiver_landmark"] = partner.upaya_landmark[:MAX_LANDMARK]
        if picking.upaya_client_note:
            payload["client_note"] = picking.upaya_client_note[:MAX_NOTE]
        return payload

    def _upaya_find_existing(self, client, reference, contact):
        """Look for an order we may already have created (the create call has no duplicate check).

        Upaya's keyword search is a *substring* match (searching WH_OUT_00048 also finds WH_OUT_000481) and
        the order list does not echo our reference. So candidates are narrowed by the receiver's phone number
        and then confirmed one by one against the exact reference on the order itself.
        Returns the tracking code, None, or raises when it is ambiguous.
        """
        wanted = normalize_reference(reference)
        rows = client.list_orders(keyword=reference)
        candidates = [r for r in rows if normalize_phone(str(r.get("receiverContact", ""))) == contact
                      and r.get("currentStatus") != "cancelled"]
        matches = []
        for row in candidates[:10]:
            detail = client.track(row["trackingCode"])
            if normalize_reference(detail.get("refId")) == wanted:
                matches.append(row["trackingCode"])
        if len(matches) > 1:
            raise UserError(_(
                "Upaya already lists %(n)d orders for reference %(ref)s and this receiver. "
                "Check the Upaya portal before sending again.", n=len(matches), ref=reference))
        return matches[0] if matches else None

    def _upaya_send_one(self, picking, client):
        payload = self._upaya_build_order(picking)
        reference, contact = payload["order_reference_id"], payload["receiver_contact"]

        try:
            existing = self._upaya_find_existing(client, reference, contact)
        except UpayaApiError as exc:
            raise self._upaya_user_error(exc) from None
        if existing:
            code = existing
            picking.message_post(body=_(
                "Upaya already had an order for %(ref)s; linked to %(code)s instead of creating a duplicate.",
                ref=reference, code=code))
        else:
            code = self._upaya_create_order(client, payload, reference, contact)

        price = self._upaya_estimate_price(client, payload, picking)
        picking.write({
            "upaya_tracking_code": code,
            "upaya_reference": reference,
            "upaya_status": "unassigned-pickup",
            "upaya_progress": 10,
            "upaya_status_date": fields.Datetime.now(),
        })
        return {"exact_price": price, "tracking_number": code}

    def _upaya_create_order(self, client, payload, reference, contact):
        try:
            results = client.add_orders([payload])
        except UpayaTimeout:
            # The order may have been created even though we got no answer: look before giving up.
            try:
                code = self._upaya_find_existing(client, reference, contact)
            except UpayaApiError:
                code = None
            if code:
                return code
            raise UserError(_(
                "Upaya did not answer and no order for %s was found. Nothing was created that we can see; "
                "try again in a minute (Odoo will check for a duplicate first).", reference)) from None
        except UpayaApiError as exc:
            raise self._upaya_user_error(exc) from None
        mine = [r for r in results if normalize_reference(r.get("orderReferenceId")) == normalize_reference(reference)]
        row = mine[0] if mine else (results[0] if len(results) == 1 else None)
        if not row or not row.get("trackingCode"):
            raise UserError(_(
                "Upaya accepted the request but returned no tracking code for %s. "
                "Do not resend: search the Upaya portal for this reference first.", reference))
        return row["trackingCode"]

    def _upaya_estimate_price(self, client, payload, picking):
        area = picking.partner_id.upaya_area_id
        try:
            data = client.rate(payload["weight"], area.location_id.upaya_id, payload["service_type_id"])
            return float(data.get("totalDeliveryCharge") or 0.0)
        except UpayaApiError as exc:
            picking.message_post(body=_("Could not fetch the delivery charge from Upaya: %s", exc.message))
            return 0.0

    def upaya_get_tracking_link(self, picking):
        """Public tracking page. A 'Tracking Link' set on the delivery method overrides the default."""
        self.ensure_one()
        if not picking.upaya_tracking_code:
            return False
        template = self.tracking_url or PUBLIC_TRACKING_URL
        return template.replace("<shipmenttrackingnumber>", quote(picking.upaya_tracking_code, safe=""))

    def upaya_cancel_shipment(self, pickings):
        raise UserError(_(
            "Upaya's API cannot cancel orders yet. Raise a ticket in the Upaya portal with the tracking code "
            "(%s). The status will update here when they cancel it.",
            ", ".join(p.upaya_tracking_code or "-" for p in pickings)))
