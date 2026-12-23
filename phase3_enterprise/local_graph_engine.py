"""Zero-billing local NetworkX supply-chain Blast Radius graph engine."""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import networkx as nx
from pydantic import BaseModel

KST = ZoneInfo("Asia/Seoul")
DEFAULT_CSV_DIR = Path(__file__).resolve().parent.parent / "generated" / "csv"

REQUIRED_CSV_FILES = (
    "raw_suppliers.csv",
    "raw_products.csv",
    "raw_customers.csv",
    "raw_orders.csv",
    "raw_order_items.csv",
    "raw_returns_claims.csv",
)


class BlastRadiusReport(BaseModel):
    """Structured result of bidirectional variable-length Blast Radius traversal."""

    kst_month: str
    return_reason: str
    claim_severity: str
    defective_sku_ids: list[str]
    defective_return_count: int
    defective_return_ids: list[str]
    defective_oem_supplier_ids: list[str]
    root_holding_supplier_ids: list[str]
    upward_paths: list[list[str]]
    shared_component_ids: list[str]
    sibling_supplier_ids: list[str]
    affected_sibling_sku_ids: list[str]
    shared_component_affected_sku_ids: list[str]
    open_vip_order_count: int
    open_vip_order_ids: list[str]
    affected_vip_customer_count: int
    affected_vip_customer_ids: list[str]
    owner_md_contacts: dict[str, list[str]]


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise FileNotFoundError(f"Required Phase 1 CSV not found: {path}")
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _dedupe_orders(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    latest: dict[str, dict[str, str]] = {}
    for row in rows:
        oid = row["order_id"]
        prev = latest.get(oid)
        if prev is None or (row["updated_at"], row["order_event_id"]) > (
            prev["updated_at"],
            prev["order_event_id"],
        ):
            latest[oid] = row
    return list(latest.values())


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() == "true"


def _requested_kst_month(requested_at: str) -> str:
    dt = datetime.fromisoformat(requested_at.replace("Z", "+00:00"))
    return dt.astimezone(KST).strftime("%Y-%m")


class LocalSupplyGraphEngine:
    """In-memory NetworkX property graph mirroring GuogleStoreSupplyGraph."""

    def __init__(self, graph: nx.MultiDiGraph) -> None:
        self.graph = graph

    @classmethod
    def from_csv_dir(cls, csv_dir: Path | None = None) -> LocalSupplyGraphEngine:
        """Load Phase 1 deterministic CSVs into a typed MultiDiGraph."""
        target_dir = csv_dir if csv_dir is not None else DEFAULT_CSV_DIR
        for filename in REQUIRED_CSV_FILES:
            if not (target_dir / filename).is_file():
                raise FileNotFoundError(f"Missing required CSV: {target_dir / filename}")

        graph = nx.MultiDiGraph()

        suppliers = _read_csv_rows(target_dir / "raw_suppliers.csv")
        for row in suppliers:
            sid = row["supplier_id"]
            graph.add_node(
                f"SUP:{sid}",
                label="Supplier",
                supplier_id=sid,
                parent_supplier_id=row["parent_supplier_id"],
                supplier_name=row["supplier_name"],
                owner_md=row["owner_md"],
                tier=row["tier"],
            )
        for row in suppliers:
            if row["parent_supplier_id"]:
                graph.add_edge(
                    f"SUP:{row['supplier_id']}",
                    f"SUP:{row['parent_supplier_id']}",
                    label="SUBSIDIARY_OF",
                )

        for row in _read_csv_rows(target_dir / "raw_products.csv"):
            sku_node = f"SKU:{row['sku_id']}"
            raw_comp = (row.get("shared_component_id") or "").strip()
            comp_ids = [
                c.strip() for c in raw_comp.split(",") if c.strip() and c.strip() != "COMP-NONE"
            ]
            graph.add_node(
                sku_node,
                label="Product",
                sku_id=row["sku_id"],
                supplier_id=row["supplier_id"],
                product_name=row["product_name"],
                category_l1=row["category_l1"],
                category_l2=row["category_l2"],
                list_price_krw=int(row["list_price_krw"]),
                cost_krw=int(row["cost_krw"]),
                shared_component_id=comp_ids[0] if comp_ids else "",
            )
            graph.add_edge(sku_node, f"SUP:{row['supplier_id']}", label="SUPPLIED_BY")
            for comp_id in comp_ids:
                comp_node = f"COMP:{comp_id}"
                if not graph.has_node(comp_node):
                    graph.add_node(
                        comp_node,
                        label="SharedComponent",
                        component_id=comp_id,
                    )
                graph.add_edge(sku_node, comp_node, label="USES_COMPONENT")

        for row in _read_csv_rows(target_dir / "raw_customers.csv"):
            graph.add_node(
                f"CUST:{row['customer_id']}",
                label="Customer",
                customer_id=row["customer_id"],
                membership_tier=row["membership_tier"],
                region=row["region"],
                is_internal_test=_parse_bool(row["is_internal_test"]),
                joined_at=row["joined_at"],
            )

        deduped_orders = _dedupe_orders(_read_csv_rows(target_dir / "raw_orders.csv"))
        for row in deduped_orders:
            ord_node = f"ORD:{row['order_id']}"
            graph.add_node(
                ord_node,
                label="OrderNode",
                order_id=row["order_id"],
                customer_id=row["customer_id"],
                channel_id=row["channel_id"],
                payment_method=row["payment_method"],
                order_status=row["order_status"],
                gross_order_amount_krw=int(row["gross_order_amount_krw"]),
                ordered_at=row["ordered_at"],
                updated_at=row["updated_at"],
            )
            graph.add_edge(ord_node, f"CUST:{row['customer_id']}", label="PLACED_BY")

        for row in _read_csv_rows(target_dir / "raw_order_items.csv"):
            item_node = f"ITEM:{row['order_item_id']}"
            graph.add_node(
                item_node,
                label="OrderItem",
                order_item_id=row["order_item_id"],
                order_id=row["order_id"],
                sku_id=row["sku_id"],
                quantity=int(row["quantity"]),
                item_gross_krw=int(row["item_gross_krw"]),
                item_status=row["item_status"],
            )
            graph.add_edge(item_node, f"SKU:{row['sku_id']}", label="ITEM_FOR_SKU")
            graph.add_edge(item_node, f"ORD:{row['order_id']}", label="ITEM_IN_ORDER")

        for row in _read_csv_rows(target_dir / "raw_returns_claims.csv"):
            ret_node = f"RET:{row['return_id']}"
            graph.add_node(
                ret_node,
                label="ReturnClaim",
                return_id=row["return_id"],
                order_item_id=row["order_item_id"],
                order_id=row["order_id"],
                customer_id=row["customer_id"],
                sku_id=row["sku_id"],
                return_reason=row["return_reason"],
                refund_status=row["refund_status"],
                refund_amount_krw=int(row["refund_amount_krw"]),
                requested_at=row["requested_at"],
                completed_date=row["completed_date"],
                claim_severity=row["claim_severity"],
            )
            graph.add_edge(ret_node, f"SKU:{row['sku_id']}", label="RETURN_OF_SKU")

        return cls(graph)

    def _neighbors_by_edge_label(self, node: str, edge_label: str, *, reverse: bool = False) -> list[str]:
        edges = self.graph.in_edges(node, data=True) if reverse else self.graph.out_edges(node, data=True)
        result: list[str] = []
        for u, v, data in edges:
            if data.get("label") == edge_label:
                result.append(u if reverse else v)
        return result

    def _trace_to_root(self, supplier_node: str, max_hops: int) -> list[str]:
        path = [supplier_node]
        curr = supplier_node
        for _ in range(max_hops):
            parents = self._neighbors_by_edge_label(curr, "SUBSIDIARY_OF")
            if not parents:
                break
            curr = parents[0]
            path.append(curr)
        return path

    def _collect_descendants(self, root_node: str, max_hops: int) -> set[str]:
        visited: set[str] = {root_node}
        frontier: list[tuple[str, int]] = [(root_node, 0)]
        while frontier:
            curr, depth = frontier.pop(0)
            if depth >= max_hops:
                continue
            for child in self._neighbors_by_edge_label(curr, "SUBSIDIARY_OF", reverse=True):
                if child not in visited:
                    visited.add(child)
                    frontier.append((child, depth + 1))
        return visited

    def run_blast_radius(
        self,
        *,
        sku_id: str | None = None,
        return_reason: str = "defective",
        claim_severity: str = "high",
        kst_month: str = "2026-08",
        max_up_hops: int = 3,
        max_down_hops: int = 3,
    ) -> BlastRadiusReport:
        """Execute bidirectional variable-length Blast Radius traversal."""
        if max_up_hops < 1 or max_down_hops < 1:
            raise ValueError("max_up_hops and max_down_hops must be >= 1")

        matching_returns: list[tuple[str, dict[str, Any]]] = []
        for node, attrs in self.graph.nodes(data=True):
            if attrs.get("label") != "ReturnClaim":
                continue
            if attrs["return_reason"] != return_reason or attrs["claim_severity"] != claim_severity:
                continue
            if sku_id is not None and attrs["sku_id"] != sku_id:
                continue
            if _requested_kst_month(attrs["requested_at"]) != kst_month:
                continue
            matching_returns.append((node, attrs))

        # True GQL-isomorphic inner join: enumerate valid (def_sku, def_sup, holding,
        # shared_comp, sibling_sup, aff_sku, open_vip_orders) paths directly.
        defective_sku_nodes: set[str] = set()
        defective_sup_nodes: set[str] = set()
        root_holding_nodes: set[str] = set()
        shared_comp_nodes: set[str] = set()
        sibling_sup_nodes: set[str] = set()
        affected_sku_nodes: set[str] = set()
        open_vip_order_ids: set[str] = set()
        affected_vip_customer_ids: set[str] = set()
        upward_path_map: dict[str, list[str]] = {}
        open_vip_cache: dict[str, tuple[set[str], set[str]]] = {}

        def _get_open_vip_for_sku(sku_node: str) -> tuple[set[str], set[str]]:
            cached = open_vip_cache.get(sku_node)
            if cached is not None:
                return cached
            sku_orders: set[str] = set()
            sku_customers: set[str] = set()
            for item_node in self._neighbors_by_edge_label(sku_node, "ITEM_FOR_SKU", reverse=True):
                if self.graph.nodes[item_node]["item_status"] != "paid":
                    continue
                for order_node in self._neighbors_by_edge_label(item_node, "ITEM_IN_ORDER"):
                    order_attrs = self.graph.nodes[order_node]
                    if order_attrs["order_status"] != "paid":
                        continue
                    if _requested_kst_month(order_attrs["ordered_at"]) != kst_month:
                        continue
                    for cust_node in self._neighbors_by_edge_label(order_node, "PLACED_BY"):
                        cust_attrs = self.graph.nodes[cust_node]
                        if cust_attrs["is_internal_test"] or cust_attrs["membership_tier"] != "vip":
                            continue
                        sku_orders.add(order_attrs["order_id"])
                        sku_customers.add(cust_attrs["customer_id"])
            res = (sku_orders, sku_customers)
            open_vip_cache[sku_node] = res
            return res

        candidate_defective_skus: set[str] = set()
        for ret_node, _ in matching_returns:
            candidate_defective_skus.update(self._neighbors_by_edge_label(ret_node, "RETURN_OF_SKU"))

        for def_sku in sorted(candidate_defective_skus):
            def_comps = self._neighbors_by_edge_label(def_sku, "USES_COMPONENT")
            if not def_comps:
                continue
            for def_sup in self._neighbors_by_edge_label(def_sku, "SUPPLIED_BY"):
                path_nodes = self._trace_to_root(def_sup, max_up_hops)
                if len(path_nodes) < 2:
                    continue
                root_node = path_nodes[-1]
                # Strictly enforce `holding.parent_supplier_id IS NULL`.
                if self.graph.nodes[root_node].get("parent_supplier_id"):
                    continue
                sibling_sups = self._collect_descendants(root_node, max_down_hops) - {root_node, def_sup}
                for comp_node in def_comps:
                    for aff_sku in self._neighbors_by_edge_label(comp_node, "USES_COMPONENT", reverse=True):
                        if aff_sku == def_sku:
                            continue
                        aff_sups = [
                            s
                            for s in self._neighbors_by_edge_label(aff_sku, "SUPPLIED_BY")
                            if s in sibling_sups
                        ]
                        if not aff_sups:
                            continue
                        sku_orders, sku_customers = _get_open_vip_for_sku(aff_sku)
                        if not sku_orders:
                            continue
                        defective_sku_nodes.add(def_sku)
                        defective_sup_nodes.add(def_sup)
                        root_holding_nodes.add(root_node)
                        upward_path_map[def_sup] = [
                            self.graph.nodes[n]["supplier_id"] for n in path_nodes
                        ]
                        shared_comp_nodes.add(comp_node)
                        sibling_sup_nodes.update(aff_sups)
                        affected_sku_nodes.add(aff_sku)
                        open_vip_order_ids.update(sku_orders)
                        affected_vip_customer_ids.update(sku_customers)

        matching_returns = [
            (ret_node, attrs)
            for ret_node, attrs in matching_returns
            if f"SKU:{attrs['sku_id']}" in defective_sku_nodes
        ]
        upward_paths = [upward_path_map[s] for s in sorted(upward_path_map)]
        comp_affected_sku_nodes = set(affected_sku_nodes)

        md_contacts: dict[str, set[str]] = defaultdict(set)
        all_path_sup_nodes = {
            f"SUP:{sid}" for path in upward_paths for sid in path if f"SUP:{sid}" in self.graph.nodes
        }
        for sup_node in defective_sup_nodes | root_holding_nodes | sibling_sup_nodes | all_path_sup_nodes:
            sup_attrs = self.graph.nodes[sup_node]
            md_contacts[sup_attrs["owner_md"]].add(sup_attrs["supplier_id"])

        return BlastRadiusReport(
            kst_month=kst_month,
            return_reason=return_reason,
            claim_severity=claim_severity,
            defective_sku_ids=sorted(self.graph.nodes[n]["sku_id"] for n in defective_sku_nodes),
            defective_return_count=len(matching_returns),
            defective_return_ids=sorted(attrs["return_id"] for _, attrs in matching_returns),
            defective_oem_supplier_ids=sorted(
                self.graph.nodes[n]["supplier_id"] for n in defective_sup_nodes
            ),
            root_holding_supplier_ids=sorted(
                self.graph.nodes[n]["supplier_id"] for n in root_holding_nodes
            ),
            upward_paths=upward_paths,
            shared_component_ids=sorted(
                self.graph.nodes[n]["component_id"] for n in shared_comp_nodes
            ),
            sibling_supplier_ids=sorted(
                self.graph.nodes[n]["supplier_id"] for n in sibling_sup_nodes
            ),
            affected_sibling_sku_ids=sorted(
                self.graph.nodes[n]["sku_id"] for n in affected_sku_nodes
            ),
            shared_component_affected_sku_ids=sorted(
                self.graph.nodes[n]["sku_id"] for n in comp_affected_sku_nodes
            ),
            open_vip_order_count=len(open_vip_order_ids),
            open_vip_order_ids=sorted(open_vip_order_ids),
            affected_vip_customer_count=len(affected_vip_customer_ids),
            affected_vip_customer_ids=sorted(affected_vip_customer_ids),
            owner_md_contacts={md: sorted(sids) for md, sids in sorted(md_contacts.items())},
        )
