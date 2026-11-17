"""Owner-approved report group rules with explicit period and store scope."""

from datetime import date


SPORTBERRY_RULE = "sportberry-all-skus-v1"
SPORTBERRY_FROM = date(2026, 11, 14)


def group_mapping(store_id, sku, on, known_skus):
    """Resolve observed catalog membership, including archived SKUs."""
    if store_id == "sportberry" and sku in known_skus and on >= SPORTBERRY_FROM:
        return {
            "report_group": "SportBerry",
            "report_group_status": "confirmed",
            "report_group_rule": SPORTBERRY_RULE,
        }
    return {
        "report_group": None,
        "report_group_status": "unconfirmed",
        "report_group_rule": None,
    }
