from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "semantic_model_to_ontology.py"
SPEC = importlib.util.spec_from_file_location("semantic_model_to_ontology", SCRIPT)
assert SPEC and SPEC.loader
converter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(converter)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")


class SemanticModelToOntologyTests(unittest.TestCase):
    def build_fixture(self, root: Path) -> Path:
        sm = root / "Sales.SemanticModel"
        tables = sm / "definition" / "tables"
        write(
            tables / "orders.tmdl",
            """
            table orders
            	column order_id
            		dataType: int64
            		sourceColumn: order_id
            	column customer_id
            		dataType: int64
            		sourceColumn: customer_id
            	column ship_customer_id
            		dataType: int64
            		sourceColumn: ship_customer_id
            	column amount
            		dataType: double
            		sourceColumn: amount
            	column 'Margin %' =
            		dataType: double
            	measure 'Total Sales' = SUM(orders[amount])
            	partition orders = entity
            		mode: directLake
            		source
            			entityName: orders
            			expressionSource: 'DirectLake - Sales'
            """,
        )
        write(
            tables / "customers.tmdl",
            """
            table customers
            	column customer_id
            		dataType: int64
            		sourceColumn: customer_id
            	column name
            		dataType: string
            		sourceColumn: name
            	partition customers = entity
            		mode: directLake
            		source
            			entityName: customers
            			expressionSource: 'DirectLake - Sales'
            """,
        )
        write(
            tables / "dates.tmdl",
            """
            table dates
            	isHidden
            	column date_id
            		dataType: int64
            		sourceColumn: date_id
            	column date
            		dataType: dateTime
            		sourceColumn: date
            	partition dates = entity
            		mode: directLake
            		source
            			entityName: dates
            			expressionSource: 'DirectLake - Sales'
            """,
        )
        write(
            sm / "definition" / "relationships.tmdl",
            """
            relationship active_customer
            	fromColumn: orders.customer_id
            	toColumn: customers.customer_id

            relationship inactive_ship_customer
            	isActive: false
            	fromColumn: orders.ship_customer_id
            	toColumn: customers.customer_id
            """,
        )
        return sm

    def test_tmdl_parser_preserves_role_playing_and_inactive_relationships(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            sm = self.build_fixture(Path(temp))
            inventory = converter.parse_tmdl_model(sm)
            spec = converter.build_ontology_spec(inventory, ontology_name="SalesOntology")

            self.assertEqual({entity["entity_name"] for entity in spec["entities"]}, {"Order", "Customer"})
            self.assertEqual(len(spec["relationships"]), 2)
            inactive = [rel for rel in spec["relationships"] if not rel["is_active"]]
            self.assertEqual(len(inactive), 1)
            self.assertTrue(all(rel["requires_review"] for rel in spec["relationships"]))
            self.assertIn("OrderShipCustomer", {rel["name"] for rel in spec["relationships"]})
            self.assertEqual(spec["calculated_columns"][0]["name"], "Margin %")
            self.assertEqual(spec["measures"][0]["name"], "Total Sales")

    def test_relationship_override_flips_direction_and_clears_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            sm = self.build_fixture(Path(temp))
            inventory = converter.parse_tmdl_model(sm)
            overrides = {
                "entities": {
                    "orders": {
                        "include": True,
                        "reviewed": True,
                        "entity_name": "Order",
                        "key_columns": ["order_id"],
                        "display_column": "order_id",
                        "source_table_name": "orders",
                    },
                    "customers": {
                        "include": True,
                        "reviewed": True,
                        "entity_name": "Customer",
                        "key_columns": ["customer_id"],
                        "display_column": "name",
                        "source_table_name": "customers",
                    },
                },
                "relationships": {
                    "orders.customer_id->customers.customer_id": {
                        "include": True,
                        "reviewed": True,
                        "name": "CustomerPlacesOrder",
                        "source_entity": "Customer",
                        "target_entity": "Order",
                        "context_table": "orders",
                        "source_key_columns": ["customer_id"],
                        "target_key_columns": ["order_id"],
                    },
                    "orders.ship_customer_id->customers.customer_id": {
                        "include": False,
                    },
                },
            }
            spec = converter.build_ontology_spec(inventory, ontology_name="SalesOntology", overrides=overrides)
            self.assertEqual(len(spec["relationships"]), 1)
            rel = spec["relationships"][0]
            self.assertEqual(rel["name"], "CustomerPlacesOrder")
            self.assertEqual(rel["source_entity"], "Customer")
            self.assertEqual(rel["target_entity"], "Order")
            self.assertFalse(rel["requires_review"])

            parts = converter.build_definition_parts(
                spec,
                workspace_id="workspace",
                item_id="lakehouse",
                allow_unreviewed=False,
                inline_base64=False,
            )
            paths = {part["path"] for part in parts}
            self.assertTrue(any(path.startswith("RelationshipTypes/") for path in paths))

    def test_cli_outputs_do_not_contain_partition_expression_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            sm = self.build_fixture(Path(temp))
            secret_table = sm / "definition" / "tables" / "secret_import.tmdl"
            write(
                secret_table,
                '''
                table secret_import
                	column secret_import_id
                		dataType: int64
                		sourceColumn: secret_import_id
                	column name
                		dataType: string
                		sourceColumn: name
                	partition secret_import = m
                		mode: import
                		source =
                			```
                			let
                			  Source = Sql.Database("server", "db", [Password="super-secret"])
                			in
                			  Source
                			```
                ''',
            )
            out = Path(temp) / "out"
            rc = converter.main(["--tmdl-dir", str(sm), "--output-dir", str(out), "--ontology-name", "SalesOntology"])
            self.assertEqual(rc, 0)
            combined = "\n".join(path.read_text(encoding="utf-8") for path in out.glob("*.*"))
            self.assertNotIn("super-secret", combined)


if __name__ == "__main__":
    unittest.main()
