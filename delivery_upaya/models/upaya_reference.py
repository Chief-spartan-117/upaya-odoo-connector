from odoo import api, fields, models


class UpayaLocation(models.Model):
    _name = "upaya.location"
    _description = "Upaya Location"
    _order = "name"

    name = fields.Char(required=True, index=True)
    upaya_id = fields.Integer(string="Upaya ID", required=True, index=True, readonly=True)
    hub_name = fields.Char(string="Hub", readonly=True)
    area_ids = fields.One2many("upaya.area", "location_id", string="Areas")
    area_count = fields.Integer(compute="_compute_area_count")
    active = fields.Boolean(default=True)

    _upaya_id_uniq = models.Constraint("unique(upaya_id)", "This Upaya location already exists.")

    @api.depends("area_ids")
    def _compute_area_count(self):
        data = self.env["upaya.area"]._read_group(
            [("location_id", "in", self.ids)], ["location_id"], ["__count"])
        counts = {loc.id: count for loc, count in data}
        for rec in self:
            rec.area_count = counts.get(rec.id, 0)


class UpayaArea(models.Model):
    _name = "upaya.area"
    _description = "Upaya Delivery Area"
    _order = "search_title"
    _rec_name = "search_title"
    _rec_names_search = ["name", "search_title"]

    name = fields.Char(required=True)
    search_title = fields.Char(index=True)
    upaya_id = fields.Integer(string="Upaya ID", required=True, index=True, readonly=True)
    location_id = fields.Many2one("upaya.location", required=True, ondelete="cascade", index=True)
    delivery_service = fields.Boolean(
        string="Deliverable", default=True, readonly=True,
        help="Upaya delivers to this area. Many remote areas are not served.")
    cod_service = fields.Boolean(
        string="COD Available", default=True, readonly=True,
        help="Upaya can collect cash on delivery in this area.")
    active = fields.Boolean(default=True)

    _upaya_id_uniq = models.Constraint("unique(upaya_id)", "This Upaya area already exists.")


class UpayaProductCategory(models.Model):
    _name = "upaya.product.category"
    _description = "Upaya Product Category"
    _order = "name"

    name = fields.Char(required=True)
    upaya_id = fields.Integer(string="Upaya ID", required=True, index=True, readonly=True)
    active = fields.Boolean(default=True)

    _upaya_id_uniq = models.Constraint("unique(upaya_id)", "This Upaya category already exists.")

    # --- sync ---------------------------------------------------------------
    @api.model
    def _sync_from_upaya(self, locations, categories):
        """Upsert the cached reference data. Entries Upaya no longer lists are archived, not deleted."""
        Location, Area = self.env["upaya.location"], self.env["upaya.area"]
        stats = {"locations": 0, "areas": 0, "categories": 0}

        # locations
        existing = {r.upaya_id: r for r in Location.with_context(active_test=False).search([])}
        seen = set()
        to_create = []
        for loc in locations:
            uid = int(loc["id"])
            seen.add(uid)
            vals = {"name": loc.get("name") or str(uid), "hub_name": loc.get("hubName") or loc.get("hub") or False,
                    "active": True}
            rec = existing.get(uid)
            if rec:
                diff = {k: v for k, v in vals.items() if rec[k] != v}
                if diff:
                    rec.write(diff)
            else:
                to_create.append(dict(vals, upaya_id=uid))
        if to_create:
            for rec in Location.create(to_create):
                existing[rec.upaya_id] = rec
        Location.browse([r.id for uid, r in existing.items() if uid not in seen and r.active]).write({"active": False})
        stats["locations"] = len(seen)

        # areas
        existing_areas = {r.upaya_id: r for r in Area.with_context(active_test=False).search([])}
        seen_areas = set()
        to_create = []
        for loc in locations:
            location = existing[int(loc["id"])]
            for area in loc.get("areas") or []:
                uid = int(area["id"])
                seen_areas.add(uid)
                vals = {"name": area.get("name") or str(uid),
                        "search_title": area.get("searchTitle") or area.get("name") or str(uid),
                        "location_id": location.id,
                        "delivery_service": bool(area.get("deliveryService", True)),
                        "cod_service": bool(area.get("codService", True)),
                        "active": bool(area.get("isActive", True))}
                rec = existing_areas.get(uid)
                if rec:
                    diff = {k: v for k, v in vals.items()
                            if (rec[k].id if k == "location_id" else rec[k]) != v}
                    if diff:
                        rec.write(diff)
                else:
                    to_create.append(dict(vals, upaya_id=uid))
        if to_create:
            Area.create(to_create)
        Area.browse([r.id for uid, r in existing_areas.items() if uid not in seen_areas and r.active]).write({"active": False})
        stats["areas"] = len(seen_areas)

        # categories
        existing_cats = {r.upaya_id: r for r in self.with_context(active_test=False).search([])}
        for uid, name in categories.items():
            rec = existing_cats.get(uid)
            if rec:
                if rec.name != name or not rec.active:
                    rec.write({"name": name, "active": True})
            else:
                self.create({"upaya_id": uid, "name": name})
        self.browse([r.id for uid, r in existing_cats.items() if uid not in categories and r.active]).write({"active": False})
        stats["categories"] = len(categories)
        return stats
