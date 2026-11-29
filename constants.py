"""
Centralized constants for shipment statuses.
Single source of truth for status values used across the application.
"""

# ALL statuses can now be changed (no restrictions on source status)
CHANGEABLE_STATUSES = [
    "طلب الشحن",
    "طلب شحن",
    "تم الاستلام بالمخزن",
    "قيد التوصيل",
    "تم التسليم",
    "مرتجع",
    "تسليم جزئي",
    "ملغى",
    "تم الارجاع للراسل",
    "ارتجاع للراسل"
]

# Statuses that orders can be changed TO (target statuses)
TARGET_STATUSES = [
    "تم التسليم",
    "مرتجع",
    "تسليم جزئي",
    "قيد التوصيل",
    "ارتجاع للراسل"
]

# All possible statuses in the system
ALL_STATUSES = list(set(CHANGEABLE_STATUSES + TARGET_STATUSES))

# Statuses excluded from revenue/total_value calculations
EXCLUDED_REVENUE_STATUSES = [
    "مرتجع",
    "ارتجاع للراسل",
    "تم الارجاع للراسل",
    "ملغى",
]

# Status display colors (for frontend reference)
STATUS_COLORS = {
    "تم التسليم": "success",
    "تم الاستلام بالمخزن": "info",
    "طلب الشحن": "pending",
    "طلب شحن": "pending",
    "مرتجع": "error",
    "ملغى": "error",
    "قيد التوصيل": "info",
    "تسليم جزئي": "warning",
    "تم الارجاع للراسل": "warning",
    "ارتجاع للراسل": "warning"
}
