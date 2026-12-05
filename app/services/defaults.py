"""
Well-known codes that application logic looks for.

These are *seeded* into the configurable tables (workflow_statuses,
part_types, test_definitions, condition_grades, expense_categories) on
first run / via `/config reset-defaults`, but every one of them can be
renamed, deactivated, or added-to from Discord afterwards. Code only
depends on the `code` field (stable) never on `label` (display only).
"""
from __future__ import annotations

from app.services import phone_catalogue

PHONE_STATUSES = [
    ("PURCHASED", "Purchased", False),
    ("AWAITING_TEST", "Awaiting Test", False),
    ("TESTED", "Tested", False),
    ("REPAIR_REQUIRED", "Repair Required", False),
    ("AWAITING_PARTS", "Awaiting Parts", False),
    ("FOR_PARTS", "Marked For Parts", False),
    ("READY_FOR_LISTING", "Ready For Listing", False),
    ("LISTED", "Listed", False),
    ("SOLD", "Sold", False),
    ("SHIPPED", "Shipped", False),
    ("COMPLETE", "Complete", True),
    ("SCRAPPED", "Scrapped", True),
    ("HARVESTED", "Harvested", True),
]

PART_STATUSES = [
    ("AVAILABLE", "Available", False),
    ("RESERVED", "Reserved", False),
    ("INSTALLED", "Installed", False),
    ("FAULTY", "Faulty", False),
    ("RETURNED", "Returned to supplier", True),
    ("SCRAPPED", "Scrapped", True),
    ("SOLD", "Sold", True),
    ("LOST", "Lost", True),
]

REPAIR_STATUSES = [
    ("PLANNED", "Planned", False),
    ("PARTS_RESERVED", "Parts Reserved", False),
    ("IN_PROGRESS", "In Progress", False),
    ("COMPLETE", "Complete", True),
    ("CANCELLED", "Cancelled", True),
]

ORDER_STATUSES = [
    ("DRAFT", "Draft", False),
    ("ORDERED", "Ordered", False),
    ("SHIPPED", "Shipped", False),
    ("RECEIVED", "Received", True),
    ("CANCELLED", "Cancelled", True),
]

LISTING_STATUSES = [
    ("DRAFT", "Draft", False),
    ("ACTIVE", "Active", False),
    ("ENDED", "Ended", True),
    ("SOLD", "Sold", True),
    ("CANCELLED", "Cancelled", True),
]

DEFAULT_TEST_DEFINITIONS = [
    "touchscreen", "display", "face_id_touch_id", "front_camera", "rear_cameras",
    "microphone", "speakers", "charging", "wireless_charging", "wifi", "bluetooth",
    "mobile_signal", "buttons", "vibration", "proximity_sensor", "ambient_light_sensor",
    "true_tone", "battery_health", "sim_esim", "water_damage_indicator",
]
DEFAULT_TEST_LABELS = {
    "touchscreen": "Touchscreen",
    "display": "Display",
    "face_id_touch_id": "Face ID / Touch ID",
    "front_camera": "Front Camera",
    "rear_cameras": "Rear Camera(s)",
    "microphone": "Microphone",
    "speakers": "Speakers",
    "charging": "Charging",
    "wireless_charging": "Wireless Charging",
    "wifi": "WiFi",
    "bluetooth": "Bluetooth",
    "mobile_signal": "Mobile Signal",
    "buttons": "Buttons",
    "vibration": "Vibration",
    "proximity_sensor": "Proximity Sensor",
    "ambient_light_sensor": "Ambient Light Sensor",
    "true_tone": "True Tone",
    "battery_health": "Battery Health",
    "sim_esim": "SIM / eSIM",
    "water_damage_indicator": "Water Damage Indicator",
}

# Which part type normally fixes a failed test. Tests that are absent here
# (water_damage_indicator) have no single fixing part: a failure is still
# flagged on the phone but needs manual inspection. Admins can change any of
# these with `/config tests`.
DEFAULT_TEST_PART_TYPES = {
    "touchscreen": "Screen",
    "display": "Screen",
    "true_tone": "Screen",
    "face_id_touch_id": "Face ID Module",
    "front_camera": "Front Camera",
    "rear_cameras": "Rear Camera",
    "microphone": "Charging Port / Flex",
    "speakers": "Speaker",
    "charging": "Charging Port / Flex",
    "wireless_charging": "Back Glass",
    "wifi": "Logic Board",
    "bluetooth": "Logic Board",
    "mobile_signal": "Logic Board",
    "buttons": "Housing",
    "vibration": "Vibration Motor",
    "proximity_sensor": "Earpiece",
    "ambient_light_sensor": "Earpiece",
    "battery_health": "Battery",
    "sim_esim": "SIM Tray",
}

DEFAULT_PART_TYPES = [
    "Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass",
    "Charging Port / Flex", "Speaker", "Earpiece", "Vibration Motor", "SIM Tray",
    "Logic Board", "Face ID Module", "Home Button",
]

# Every model is its own catalog entry: base, mini, Plus, Pro and Pro Max have
# different batteries, screens, cameras and housings, so a part is always tagged
# to exact models. Admins can add newer models with `/config phone-models`.
# The complete line-up (with storage / colourways per model) lives in phone_catalogue.py.
DEFAULT_PHONE_MODELS = [m.name for m in phone_catalogue.CATALOGUE]

DEFAULT_CONDITION_GRADES = [
    ("A*", "Like new - no marks", 1),
    ("A", "Excellent - very light wear", 2),
    ("B", "Good - visible light wear", 3),
    ("C", "Fair - heavy wear / damage, sellable as is", 4),
    ("D", "Poor - must be replaced before sale", 5),
    ("SCRAP", "Not usable", 99),
]

DEFAULT_EXPENSE_CATEGORIES = [
    "Postage In", "Postage Out", "Packaging", "Tools", "Software/Subscriptions",
    "Travel", "Listing Fees", "Misc",
]

DEFAULT_BUSINESS_SETTINGS = [
    ("business_name", "My Phone Business", "string", "Shown on listings/reports"),
    ("currency", "GBP", "string", "ISO currency code"),
    ("currency_symbol", "£", "string", "Symbol used in Discord output"),
    ("default_postage_cost", "2.98", "number", "Default outbound shipping cost"),
    ("default_packaging_cost", "1.00", "number", "Default packaging cost per sale"),
    ("ebay_fee_pct_assumption", "12.8", "number", "Estimated eBay final value fee %, used before actual fee is known"),
    ("ebay_fixed_fee_assumption", "0.30", "number", "Estimated fixed per-order eBay fee"),
    ("min_profit_gbp", "20.00", "number", "Global minimum acceptable net profit"),
    ("min_roi_pct", "15.00", "number", "Global minimum acceptable ROI %"),
    ("target_margin_pct", "25.00", "number", "Global target margin %"),
    ("listing_whats_included", "", "string", "Shown in every eBay listing under 'What's included' (e.g. 'Phone only, no charger'). Blank = section left out"),
    ("listing_extra_text", "", "string", "Extra paragraph added to every eBay listing (e.g. your warranty). Blank = left out"),
    ("default_shipping_in_cost", "3.50", "number", "Postage assumed on eBay buys when the listing doesn't show it"),
    ("deal_auction_alert_hours", "6", "number", "Auctions only appear in deal alerts when they end within this many hours"),
    ("best_offer_enabled", "true", "string", "Allow buyers to make offers on eBay listings (true/false)"),
    ("best_offer_auto_accept_pct", "", "number", "Auto-accept offers at or above this % of the asking price (e.g. 95). Blank = never auto-accept"),
    ("ebay_fulfillment_policy_id", "", "string", "eBay postage policy used for listings (set by /config ebay-setup)"),
    ("ebay_payment_policy_id", "", "string", "eBay payment policy used for listings (set by /config ebay-setup)"),
    ("ebay_return_policy_id", "", "string", "eBay returns policy used for listings (set by /config ebay-setup)"),
    ("ebay_merchant_location_key", "", "string", "eBay stock location listings are published from (set by /config ebay-setup)"),
    ("default_repair_cost_assumption", "60.00", "number",
     "Fallback repair cost estimate used for faulty-phone buy price recommendations when a model has no repair history yet"),
    # ---- buy page (see docs/BUY_PAGE.md). Every one of these has the same default in code, so an
    # ---- existing database that was seeded before they existed behaves identically.
    ("asking_price_haircut_pct", "0", "number",
     "Knock this % off resale estimates that come from eBay ASKING prices (not sold). Asking prices run 10-20% above what phones really sell for, so 10 is a sensible value"),
    ("deal_suspicious_pct", "50", "number",
     "Flag a working-phone listing priced below this % of its resale value: usually a scam, a lock or hidden damage"),
    ("deal_pending_ttl_hours", "48", "number", "Buy-page cards nobody acted on are marked expired after this many hours"),
    ("vinted_buyer_fee_pct", "5", "number", "Vinted buyer protection fee: % of the item price (used when Vinted doesn't state the fee)"),
    ("vinted_buyer_fee_fixed", "0.70", "number", "Vinted buyer protection fee: fixed amount added on top of the %"),
    ("repair_labour_gbp", "0", "number", "Labour you charge yourself per repair, added to the repair estimate on buy-page cards"),
    ("repair_contingency_pct", "10", "number", "Extra % added to estimated part costs (hidden second faults, bad parts)"),
    ("repair_part_cost_defaults", "", "string",
     "Fallback part prices for buy-page repair estimates, e.g. screen=55, battery=20, back glass=30. Your own purchase history is used first; blank = built-in defaults"),
    # ---- browser extension profit estimate (docs/BROWSER_EXTENSION.md). Same defaults in code.
    ("sell_value_margin_pct", "10", "number",
     "Browser extension: knock this % off the market sell value (sold prices for that exact model, storage and Used condition) so estimates aren't optimistic"),
    ("face_id_devaluation_pct", "30", "number",
     "Browser extension: a phone whose Face ID doesn't work (can't be repaired) sells for this % less"),
    ("ebay_private_seller", "false", "string",
     "Browser extension: true if you sell on eBay as a PRIVATE seller (UK private sellers pay no selling fee). false = business seller"),
    ("ebay_phone_fee_pct", "6.9", "number",
     "Browser extension: eBay UK final value fee % for Mobile & Smart Phones (business sellers), on the sale up to the threshold below"),
    ("ebay_phone_fee_threshold", "1000", "number", "Browser extension: the part of a phone sale above this (GBP) is charged the lower % below"),
    ("ebay_phone_fee_pct_above", "3", "number", "Browser extension: eBay final value fee % on the part of the sale above the threshold"),
    ("ebay_regulatory_fee_pct", "0.35", "number", "Browser extension: eBay UK regulatory operating fee % charged to business sellers on the total sale"),
    ("ebay_per_order_fee_small", "0.30", "number", "Browser extension: eBay per-order fee (GBP) on orders of GBP 10 or less"),
    ("ebay_per_order_fee", "0.40", "number", "Browser extension: eBay per-order fee (GBP) on orders over GBP 10"),
    ("ebay_promoted_pct", "0", "number", "Browser extension: Promoted Listings ad rate % you pay on sales (0 if you don't use it)"),
    # ---- harvesting phones for parts (docs/HARVEST.md). Same defaults in code (services/harvest.py).
    ("harvest_part_types", "Logic Board, Screen, Battery, Rear Camera, Front Camera, Charging Port / Flex, Speaker, Earpiece, Vibration Motor, SIM Tray, Housing, Back Glass", "string",
     "Parts every phone is counted as having when its cost is split for parts (a Face ID Module or Home Button is added by model). Names must be part types"),
    ("harvest_min_needed_pct", "50", "number",
     "Recommend buying / harvesting a phone for parts only when MORE than this % of its working parts are needed by phones you already own"),
    ("harvest_leftover_value_pct", "0", "number",
     "What the parts you DON'T need are worth, as a % of their replacement price, when judging a buy-for-parts (0 = nothing, the cautious choice)"),
    ("harvest_board_fault_haircut_pct", "25", "number",
     "A water-damaged / dead-board phone's parts are valued this % lower in the buy-for-parts check (they may be corroded)"),
    ("harvest_sell_after_days", "30", "number",
     "A harvested or still-in-phone part nobody needs is flagged to sell after this many days (0 = never flag)"),
]

