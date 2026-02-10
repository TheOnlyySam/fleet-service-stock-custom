{
    "name": "Fleet Service Stock Consumption",
    "version": "19.0.1.0.0",
    "category": "Fleet",
    "depends": ["fleet", "stock", "mail", "fleet_vehicle_inspection"],
    "data": [
        "security/ir.model.access.csv",
        "data/fleet_consumption_location.xml",
        "views/fleet_service_views.xml",
    ],
    "installable": True,
    "application": False,
}
