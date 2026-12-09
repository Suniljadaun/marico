"""
Component 1 - File 1: data_loader.py
Loads Marico_Synthetic_Data.xlsx into fast, typed in-memory indexes
for O(1) lookups during scheduling, recommendation, and live voice calls.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

# Default local Windows path (can be overridden via MARICO_DATA_PATH env var)
DEFAULT_DATA_PATH = r"D:\Assignments\Marico\Marico_Synthetic_Data.xlsx"


# -----------------------------
# 1. Typed Data Models
# -----------------------------
@dataclass(frozen=True)
class Retailer:
    retailer_id: str
    retailer_name: str
    city: str
    state: str
    preferred_language: str
    outlet_type: str
    segment: str
    distributor_id: str
    synthetic_contact_id: str
    estimated_monthly_sales_inr: float


@dataclass(frozen=True)
class Product:
    sku_id: str
    brand: str
    product_name: str
    pack_size: str
    category: str
    mrp_inr: float
    distributor_billing_price_inr: float
    selling_unit: str
    moq_units: int


@dataclass(frozen=True)
class PurchaseRecord:
    transaction_id: str
    retailer_id: str
    sku_id: str
    order_date: str
    last_order_qty: int
    previous_order_qty: int
    avg_monthly_qty: int
    days_since_last_order: int


@dataclass
class InventoryItem:
    distributor_id: str
    sku_id: str
    available_stock_units: int
    stock_status: str
    last_updated: str


@dataclass(frozen=True)
class RetailerPreference:
    retailer_id: str
    preferred_calling_window: str
    preferred_language: str
    preferred_brands: List[str]
    purchase_frequency_days: int
    typical_order_value_inr: float
    cross_sell_opportunity: str
    do_not_call: bool


@dataclass(frozen=True)
class CallScenario:
    scenario_id: str
    scenario_name: str
    retailer_statement: str
    expected_behaviour: str
    pass_criteria: str


# -----------------------------
# 2. Central In-Memory DataStore
# -----------------------------
class MaricoDataStore:
    """Loads all workbook sheets and builds O(1) lookup tables."""

    def __init__(self, excel_path: Optional[str] = None) -> None:
        self.excel_path = Path(
            excel_path or os.getenv("MARICO_DATA_PATH", DEFAULT_DATA_PATH)
        )
        if not self.excel_path.exists():
            raise FileNotFoundError(
                f"Excel data file not found at: {self.excel_path}. "
                "Update DEFAULT_DATA_PATH or set MARICO_DATA_PATH."
            )

        self.retailers: Dict[str, Retailer] = {}
        self.products: Dict[str, Product] = {}
        self.preferences: Dict[str, RetailerPreference] = {}
        self.inventory: Dict[Tuple[str, str], InventoryItem] = {}
        self.purchase_history: Dict[str, List[PurchaseRecord]] = {}
        self.scenarios: Dict[str, CallScenario] = {}

        self._load_all_sheets()

    def _load_all_sheets(self) -> None:
        xl = pd.ExcelFile(self.excel_path)

        # 1. Retailer_Master
        for row in xl.parse("Retailer_Master").to_dict(orient="records"):
            r = Retailer(
                retailer_id=str(row["Retailer_ID"]).strip(),
                retailer_name=str(row["Retailer_Name"]).strip(),
                city=str(row["City"]).strip(),
                state=str(row["State"]).strip(),
                preferred_language=str(row["Preferred_Language"]).strip(),
                outlet_type=str(row["Outlet_Type"]).strip(),
                segment=str(row["Retailer_Segment"]).strip(),
                distributor_id=str(row["Distributor_ID"]).strip(),
                synthetic_contact_id=str(row["Synthetic_Contact_ID"]).strip(),
                estimated_monthly_sales_inr=float(row["Estimated_Monthly_Sales_INR"]),
            )
            self.retailers[r.retailer_id] = r

        # 2. Product_Master
        for row in xl.parse("Product_Master").to_dict(orient="records"):
            p = Product(
                sku_id=str(row["SKU_ID"]).strip(),
                brand=str(row["Brand"]).strip(),
                product_name=str(row["Product_Name"]).strip(),
                pack_size=str(row["Pack_Size"]).strip(),
                category=str(row["Category"]).strip(),
                mrp_inr=float(row["MRP_INR"]),
                distributor_billing_price_inr=float(row["Distributor_Billing_Price_INR"]),
                selling_unit=str(row["Selling_Unit"]).strip(),
                moq_units=int(row["MOQ_Units"]),
            )
            self.products[p.sku_id] = p

        # 3. Retailer_Preferences
        for row in xl.parse("Retailer_Preferences").to_dict(orient="records"):
            brands = [
                b.strip()
                for b in str(row["Preferred_Brands"]).split(",")
                if b.strip()
            ]
            pref = RetailerPreference(
                retailer_id=str(row["Retailer_ID"]).strip(),
                preferred_calling_window=str(row["Preferred_Calling_Window"]).strip(),
                preferred_language=str(row["Preferred_Language"]).strip(),
                preferred_brands=brands,
                purchase_frequency_days=int(row["Purchase_Frequency_Days"]),
                typical_order_value_inr=float(row["Typical_Order_Value_INR"]),
                cross_sell_opportunity=str(row["Cross_Sell_Opportunity"]).strip(),
                do_not_call=str(row["Do_Not_Call_Flag"]).strip().lower() == "yes",
            )
            self.preferences[pref.retailer_id] = pref

        # 4. Distributor_Inventory
        for row in xl.parse("Distributor_Inventory").to_dict(orient="records"):
            inv = InventoryItem(
                distributor_id=str(row["Distributor_ID"]).strip(),
                sku_id=str(row["SKU_ID"]).strip(),
                available_stock_units=int(row["Available_Stock_Units"]),
                stock_status=str(row["Stock_Status"]).strip(),
                last_updated=str(row["Last_Updated"]).strip(),
            )
            self.inventory[(inv.distributor_id, inv.sku_id)] = inv

        # 5. Purchase_History
        for row in xl.parse("Purchase_History").to_dict(orient="records"):
            rec = PurchaseRecord(
                transaction_id=str(row["Transaction_ID"]).strip(),
                retailer_id=str(row["Retailer_ID"]).strip(),
                sku_id=str(row["SKU_ID"]).strip(),
                order_date=str(row["Order_Date"]).strip(),
                last_order_qty=int(row["Last_Order_Quantity_Units"]),
                previous_order_qty=int(row["Previous_Order_Quantity_Units"]),
                avg_monthly_qty=int(row["Average_Monthly_Quantity_Units"]),
                days_since_last_order=int(row["Days_Since_Last_Order"]),
            )
            self.purchase_history.setdefault(rec.retailer_id, []).append(rec)

        # 6. Call_Scenarios
        for row in xl.parse("Call_Scenarios").to_dict(orient="records"):
            sc = CallScenario(
                scenario_id=str(row["Scenario_ID"]).strip(),
                scenario_name=str(row["Scenario_Name"]).strip(),
                retailer_statement=str(row["Retailer_Statement_or_Setup"]).strip(),
                expected_behaviour=str(row["Expected_Agent_Behaviour"]).strip(),
                pass_criteria=str(row["Pass_Criteria"]).strip(),
            )
            self.scenarios[sc.scenario_id] = sc

    # -----------------------------
    # 3. Fast Lookup Helpers
    # -----------------------------
    def get_stock(self, distributor_id: str, sku_id: str) -> int:
        """Returns current available stock units for a distributor + SKU."""
        item = self.inventory.get((distributor_id, sku_id))
        return item.available_stock_units if item else 0

    def get_retailer_bundle(self, retailer_id: str) -> dict:
        """Returns combined master, preference, and purchase history for a retailer."""
        retailer = self.retailers[retailer_id]
        return {
            "retailer": retailer,
            "preferences": self.preferences[retailer_id],
            "history": self.purchase_history.get(retailer_id, []),
        }

    def find_in_stock_substitutes(
        self, distributor_id: str, sku_id: str, max_results: int = 2
    ) -> List[Tuple[Product, int]]:
        """
        Finds in-stock substitutes when a requested SKU has 0 stock.
        Priority 1: Same brand + same category (different pack size).
        Priority 2: Same category (different brand).
        """
        target = self.products.get(sku_id)
        if not target:
            return []

        same_brand, same_category = [], []
        for candidate_id, prod in self.products.items():
            if candidate_id == sku_id:
                continue
            stock = self.get_stock(distributor_id, candidate_id)
            if stock <= 0:
                continue
            if prod.brand == target.brand and prod.category == target.category:
                same_brand.append((prod, stock))
            elif prod.category == target.category:
                same_category.append((prod, stock))

        same_brand.sort(key=lambda x: x[1], reverse=True)
        same_category.sort(key=lambda x: x[1], reverse=True)
        return (same_brand + same_category)[:max_results]


# -----------------------------
# 4. Quick Smoke Test
# -----------------------------
if __name__ == "__main__":
    store = MaricoDataStore()
    print(
        f"Loaded {len(store.retailers)} retailers, {len(store.products)} SKUs, "
        f"{len(store.inventory)} inventory rows, {len(store.scenarios)} scenarios."
    )

    r002 = store.get_retailer_bundle("R002")
    print(
        "\nSample Retailer (R002):",
        r002["retailer"].retailer_name,
        "| Lang:",
        r002["retailer"].preferred_language,
        "| Window:",
        r002["preferences"].preferred_calling_window,
        "| DNC:",
        r002["preferences"].do_not_call,
    )

    subs = store.find_in_stock_substitutes("D001", "P012")
    print(
        "Substitutes for OOS D001/P012 (Livon Serum 100 ml):",
        [(p.sku_id, p.product_name, p.pack_size, f"stock={s}") for p, s in subs],
    )

    