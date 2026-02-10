from odoo import models

class StockPicking(models.Model):
    _inherit = "stock.picking"

    def button_validate(self):
        res = super().button_validate()

        Service = self.env["fleet.vehicle.log.services"].sudo()
        for picking in self:
            service = Service.search([("picking_id", "=", picking.id)], limit=1)
            if service and getattr(service, "state", False) == "waiting_inventory":
                service.write({"state": "done"})
                service.message_post(body="Inventory validated picking. Service marked Done.")

        return res
