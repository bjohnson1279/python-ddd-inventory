from __future__ import annotations

from typing import Any, Optional


class AutonomousInventoryAgent:
    """Autonomous agentic inventory rebalancing and purchase order engine."""

    def __init__(self, mode: str = "HUMAN_IN_THE_LOOP") -> None:
        self.mode = mode

    def evaluate_stockout_risks(
        self,
        items: Optional[list[dict[str, Any]]] = None,
        mode: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Predictive stockout risk, lead-time variance, and automated replenishment actions."""
        if not items:
            return []

        active_mode = (mode or self.mode or "HUMAN_IN_THE_LOOP").upper()
        actions: list[dict[str, Any]] = []
        for item in items:
            stock = int(item.get("stock", item.get("currentStock", 0)))
            min_stock = int(item.get("minStock", item.get("reorderPoint", 10)))
            if stock < min_stock:
                actions.append(
                    {
                        "sku": str(item.get("sku", "UNKNOWN")),
                        "action": "AUTO_REORDER",
                        "quantity": max(1, (min_stock * 2) - stock),
                        "mode": active_mode,
                        "status": "EXECUTED" if active_mode == "FULLY_AUTONOMOUS" else "PENDING_APPROVAL",
                    }
                )
        return actions
