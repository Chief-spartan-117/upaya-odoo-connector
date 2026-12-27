# delivery_upaya - Upaya courier connector for Odoo 19

Sends Odoo delivery orders to Upaya (Nepal) through the Upaya Client API v1.

## Set up (staging first)
1. Install the module (needs `stock_delivery` and `sale_management`).
2. Inventory > Configuration > Delivery Methods > **Upaya Courier** > *Upaya* tab.
3. Paste the **staging** API key (32 characters, Upaya portal > Profile > API Key). Leave *Production* off.
4. **Test connection**, then **Sync from Upaya** (loads locations, areas, product categories).
5. Pick a *Default Product Category* (the category that fits musical instruments).
6. On every customer: set **Upaya Area** (and a landmark). Phones must be 10-digit Nepal mobiles.
7. On a sale order tick **Cash on Delivery** if the rider collects the money.
8. Validate the delivery: the order is created in Upaya and the tracking code is saved.

## Webhooks (status updates)
* The webhook URL is on the carrier form. Upaya must be able to reach it, so `web.base.url` has to be a
  public `https://` address. Use *Register webhook in Upaya* (it replaces any URL already saved there).
* Upaya does not sign webhooks or retry them. The URL token is the secret: keep it private and use
  *New webhook URL* if it leaks. A scheduled job re-checks open orders after 48 quiet hours.
* If Odoo hosts several databases, set `dbfilter` so the public webhook URL resolves to the right one.

## Going to production
Create/duplicate the carrier as a separate delivery method, enter the **production** key, tick *Production*.
Production creates real orders and pickups. Do a test order with staging first.

## Rules built in
* The create-order call is never repeated automatically, and Odoo looks for an existing order first.
* COD must be 0 to 500,000 NPR; street address max 100 characters (an error, not a silent cut).
* Webhook statuses are applied only if they move the order forward; duplicates, out-of-order events and
  anything after a final status are ignored. Unknown new statuses are shown, not rejected.
* Upaya's API cannot cancel orders: *Cancel* in Odoo explains to raise a ticket instead.
* Amounts from Upaya are NPR. Use NPR as the company currency (no conversion is done).
