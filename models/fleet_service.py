from odoo import api, fields, models, _
from odoo.exceptions import UserError
from datetime import timedelta


class FleetServicePartLine(models.Model):
    _name = "fleet.service.part.line"
    _description = "Fleet Service Part Line"

    service_id = fields.Many2one("fleet.vehicle.log.services", required=True, ondelete="cascade")

    product_id = fields.Many2one(
        "product.product",
        required=True,
        domain=[("type", "in", ["product", "consu"])],
    )
    product_uom_id = fields.Many2one(related="product_id.uom_id", store=True, readonly=True)
    qty = fields.Float(default=1.0, required=True)

    lot_id = fields.Many2one(
        "stock.lot",
        string="Lot/Serial",
        domain="[('product_id','=',product_id)]",
        help="Required for tracked products."
    )
    note = fields.Char()


class FleetVehicleLogServices(models.Model):
    _inherit = "fleet.vehicle.log.services"

    part_line_ids = fields.One2many("fleet.service.part.line", "service_id", string="Parts Used")
    picking_id = fields.Many2one("stock.picking", string="Consumption Picking", readonly=True, copy=False)

    # workflow add-ons
    state = fields.Selection(
        selection_add=[
            ("to_approve", "To Approve"),
            ("approved", "Approved"),
            ("waiting_inventory", "Waiting Inventory"),
        ],
        ondelete={
            "to_approve": "set default",
            "approved": "set default",
            "waiting_inventory": "set default",
        },
    )

    # who approves the service request
    approver_user_id = fields.Many2one("res.users", string="Approver")

    # inventory flow
    warehouse_id = fields.Many2one("stock.warehouse", string="Warehouse")
    inventory_user_id = fields.Many2one("res.users", string="Inventory Responsible")

    # -------------------------
    # INSPECTION GATE (last 7d)
    # -------------------------
    def _has_recent_inspection(self):
        """Vehicle must have an inspection within the last 7 days."""
        self.ensure_one()
        if not self.vehicle_id:
            return False

        Inspection = self.env["fleet.vehicle.inspection"]
        since = fields.Date.today() - timedelta(days=7)

        cnt = Inspection.search_count([
            ("vehicle_id", "=", self.vehicle_id.id),
            ("date", ">=", since),
        ])
        return cnt > 0

    def _check_inspection_gate(self):
        for service in self:
            if not service._has_recent_inspection():
                raise UserError(_(
                    "This service cannot be completed because the vehicle has no inspection in the last 7 days.\n\n"
                    "Please create a Vehicle Inspection first (Fleet → Inspections)."
                ))

    # -------------------------
    # STOCK / PICKING HELPERS
    # -------------------------
    def _get_internal_picking_type(self):
        PickingType = self.env["stock.picking.type"]
        # internal picking type for this company
        return PickingType.search([
            ("code", "=", "internal"),
            ("company_id", "in", [self.env.company.id, False]),
        ], limit=1)

    def _get_source_location(self, picking_type):
        """Source should be per selected warehouse."""
        self.ensure_one()

        # Use warehouse stock location
        if self.warehouse_id and self.warehouse_id.lot_stock_id:
            return self.warehouse_id.lot_stock_id

        # fallback to picking type default
        if picking_type and picking_type.default_location_src_id:
            return picking_type.default_location_src_id

        # fallback to any company warehouse
        Warehouse = self.env["stock.warehouse"]
        wh = Warehouse.search([("company_id", "=", self.env.company.id)], limit=1)
        if wh and wh.lot_stock_id:
            return wh.lot_stock_id

        # last resort: any internal location
        Location = self.env["stock.location"]
        return Location.search([
            ("usage", "=", "internal"),
            ("company_id", "in", [self.env.company.id, False]),
        ], limit=1)

    def _get_dest_location(self):
        loc = self.env.ref("fleet_service_stock.location_fleet_consumption", raise_if_not_found=False)
        if loc:
            return loc
        return self.env["stock.location"].search([("name", "=", "Fleet Consumption")], limit=1)

    def _ensure_can_prepare_picking(self):
        self.ensure_one()
        if not self.part_line_ids:
            raise UserError(_("No parts lines found. Add products under Parts Used first."))
        for line in self.part_line_ids:
            if line.qty <= 0:
                raise UserError(_("Quantity must be > 0 for product %s") % (line.product_id.display_name,))

    # -------------------------
    # CREATE PICKING (NO VALIDATE)
    # -------------------------
    def action_create_consumption_picking(self):
        """Create picking + moves + assign, but DO NOT validate. Idempotent."""
        StockMove = self.env["stock.move"]
        StockMoveLine = self.env["stock.move.line"]

        for service in self:
            if service.picking_id:
                continue

            service._ensure_can_prepare_picking()

            picking_type = service._get_internal_picking_type()
            src = service._get_source_location(picking_type)
            dest = service._get_dest_location()

            if not src or not dest:
                raise UserError(_("Could not determine source/destination locations."))

            picking = self.env["stock.picking"].create({
                "picking_type_id": picking_type.id if picking_type else False,
                "location_id": src.id,
                "location_dest_id": dest.id,
                "origin": "Fleet Service %s" % service.display_name,
            })

            created_moves = self.env["stock.move"]

            for line in service.part_line_ids:
                product = line.product_id
                qty = line.qty

                move_vals = {
                    "picking_id": picking.id,
                    "product_id": product.id,
                    "product_uom_qty": qty,
                    "product_uom": product.uom_id.id,
                    "location_id": src.id,
                    "location_dest_id": dest.id,
                }
                if "description_picking" in StockMove._fields:
                    move_vals["description_picking"] = product.display_name

                move = StockMove.create(move_vals)
                created_moves |= move

            picking.action_confirm()
            picking.action_assign()

            # prepare move lines qty_done (inventory user can adjust if needed)
            for move in created_moves:
                line = service.part_line_ids.filtered(lambda l: l.product_id.id == move.product_id.id)[:1]
                if not line:
                    continue

                tracking = move.product_id.tracking  # none/lot/serial
                if tracking in ("lot", "serial"):
                    if not line.lot_id:
                        raise UserError(_("Product %s requires a Lot/Serial.") % move.product_id.display_name)

                    ml = move.move_line_ids[:1]
                    if not ml:
                        StockMoveLine.create({
                            "move_id": move.id,
                            "picking_id": picking.id,
                            "product_id": move.product_id.id,
                            "product_uom_id": move.product_uom.id,
                            "location_id": src.id,
                            "location_dest_id": dest.id,
                            "lot_id": line.lot_id.id,
                            "qty_done": line.qty,
                        })
                    else:
                        ml.write({"lot_id": line.lot_id.id, "qty_done": line.qty})
                else:
                    if move.move_line_ids:
                        move.move_line_ids.write({"qty_done": line.qty})
                    else:
                        StockMoveLine.create({
                            "move_id": move.id,
                            "picking_id": picking.id,
                            "product_id": move.product_id.id,
                            "product_uom_id": move.product_uom.id,
                            "location_id": src.id,
                            "location_dest_id": dest.id,
                            "qty_done": line.qty,
                        })

            service.write({"picking_id": picking.id})
            service.message_post(body=_("Consumption picking created (%s). Awaiting inventory validation.") % picking.name)

        return True

    # -------------------------
    # APPROVAL FLOW
    # -------------------------
    def action_submit_for_approval(self):
        for service in self:
            if not service.approver_user_id:
                raise UserError(_("Select an Approver first."))

            service.write({"state": "to_approve"})

            summary = _("Service needs approval: %s") % service.display_name
            note = _("Please approve this service for vehicle %s.") % (service.vehicle_id.display_name)

            service.activity_schedule(
                "mail.mail_activity_data_todo",
                user_id=service.approver_user_id.id,
                summary=summary,
                note=note,
            )

            service.message_post(
                body=note,
                subject=summary,
                message_type="notification",
                subtype_xmlid="mail.mt_comment",
                partner_ids=[service.approver_user_id.partner_id.id],
            )

        return True

    def action_approve(self):
        for service in self:
            if service.state != "to_approve":
                continue
            service.write({"state": "approved"})
            service.message_post(body=_("Service approved."))
        return True

    # -------------------------
    # INVENTORY VALIDATION REQUEST
    # -------------------------
    def action_request_inventory_validation(self):
        for service in self:
            if service.state != "approved":
                raise UserError(_("Service must be Approved first."))

            if not service.warehouse_id:
                raise UserError(_("Select a Warehouse first."))
            if not service.inventory_user_id:
                raise UserError(_("Select an Inventory Responsible user first."))
            if not service.part_line_ids:
                raise UserError(_("Add Parts Used first."))

            # create picking if not exists (NO validate)
            if not service.picking_id:
                service.action_create_consumption_picking()

            service.write({"state": "waiting_inventory"})

            summary = _("Validate picking %s for service %s") % (service.picking_id.name, service.display_name)
            note = _(
                "Please validate the consumption picking:\n"
                "- Picking: %s\n"
                "- Vehicle: %s\n"
                "- Service: %s"
            ) % (service.picking_id.name, service.vehicle_id.display_name, service.display_name)

            service.activity_schedule(
                "mail.mail_activity_data_todo",
                user_id=service.inventory_user_id.id,
                summary=summary,
                note=note,
            )

            service.message_post(
                body=note,
                subject=summary,
                message_type="notification",
                subtype_xmlid="mail.mt_comment",
                partner_ids=[service.inventory_user_id.partner_id.id],
            )

        return True

    # -------------------------
    # BLOCK DONE UNTIL INSPECTION OK
    # -------------------------
    def write(self, vals):
        # if someone tries to set done, enforce inspection gate
        if vals.get("state") == "done":
            for service in self:
                service._check_inspection_gate()

        return super().write(vals)
