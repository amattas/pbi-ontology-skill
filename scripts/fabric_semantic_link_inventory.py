"""Export live Fabric semantic model metadata to the ontology converter schema.

Run this in a Fabric notebook or an authenticated environment with semantic-link
installed. The output can be passed to:

    python scripts\\semantic_model_to_ontology.py --inventory semantic_model_inventory.json ...
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def dataframe_records(df: Any) -> list[dict[str, Any]]:
    if df is None:
        return []
    if hasattr(df, "to_dict"):
        return df.to_dict(orient="records")
    return list(df)


def pick(record: dict[str, Any], *names: str, default: Any = None) -> Any:
    lower_map = {str(key).lower().replace(" ", "").replace("_", ""): key for key in record}
    for name in names:
        normalized = name.lower().replace(" ", "").replace("_", "")
        if normalized in lower_map:
            return record[lower_map[normalized]]
    return default


def call_fabric_list(fabric: Any, function_name: str, dataset: str, workspace: str | None) -> list[dict[str, Any]]:
    function = getattr(fabric, function_name, None)
    if function is None:
        return []
    attempts = [
        lambda: function(dataset=dataset, workspace=workspace),
        lambda: function(dataset, workspace=workspace),
        lambda: function(dataset),
    ]
    last_error: Exception | None = None
    for attempt in attempts:
        try:
            return dataframe_records(attempt())
        except TypeError as error:
            last_error = error
    raise RuntimeError(f"Could not call sempy.fabric.{function_name}: {last_error}")


def export_inventory(workspace: str | None, dataset: str) -> dict[str, Any]:
    import sempy.fabric as fabric

    table_rows = call_fabric_list(fabric, "list_tables", dataset, workspace)
    column_rows = call_fabric_list(fabric, "list_columns", dataset, workspace)
    relationship_rows = call_fabric_list(fabric, "list_relationships", dataset, workspace)
    measure_rows = call_fabric_list(fabric, "list_measures", dataset, workspace)

    tables: dict[str, dict[str, Any]] = {}
    for row in table_rows:
        table_name = pick(row, "Table Name", "Name", "Table")
        if not table_name:
            continue
        tables[str(table_name)] = {
            "name": str(table_name),
            "is_hidden": bool(pick(row, "Is Hidden", "Hidden", default=False)),
            "columns": [],
            "calculated_columns": [],
            "measures": [],
            "hierarchies": [],
            "partitions": [
                {
                    "name": str(table_name),
                    "kind": "entity",
                    "mode": pick(row, "Mode", "Storage Mode"),
                    "source_table_name": str(table_name),
                    "expression_source": None,
                    "source_type": "LakehouseTable",
                }
            ],
            "annotations": {},
            "source_path": "semantic-link",
        }

    for row in column_rows:
        table_name = pick(row, "Table Name", "Table")
        column_name = pick(row, "Column Name", "Name", "Column")
        if not table_name or not column_name:
            continue
        table = tables.setdefault(
            str(table_name),
            {
                "name": str(table_name),
                "is_hidden": False,
                "columns": [],
                "calculated_columns": [],
                "measures": [],
                "hierarchies": [],
                "partitions": [],
                "annotations": {},
                "source_path": "semantic-link",
            },
        )
        is_calculated = bool(pick(row, "Is Calculated", "Calculated", default=False))
        column = {
            "name": str(column_name),
            "data_type": pick(row, "Data Type", "Type"),
            "source_column": pick(row, "Source Column", default=column_name),
            "is_hidden": bool(pick(row, "Is Hidden", "Hidden", default=False)),
            "is_calculated": is_calculated,
            "expression": None,
            "format_string": pick(row, "Format String", "Format"),
            "summarize_by": pick(row, "Summarize By", "Summarization"),
            "annotations": {},
        }
        if is_calculated:
            table["calculated_columns"].append(column)
        else:
            table["columns"].append(column)

    for row in measure_rows:
        table_name = pick(row, "Table Name", "Table")
        measure_name = pick(row, "Measure Name", "Name", "Measure")
        if not table_name or not measure_name:
            continue
        table = tables.setdefault(
            str(table_name),
            {
                "name": str(table_name),
                "is_hidden": False,
                "columns": [],
                "calculated_columns": [],
                "measures": [],
                "hierarchies": [],
                "partitions": [],
                "annotations": {},
                "source_path": "semantic-link",
            },
        )
        table["measures"].append(
            {
                "name": str(measure_name),
                "expression": pick(row, "Expression"),
                "format_string": pick(row, "Format String", "Format"),
                "is_hidden": bool(pick(row, "Is Hidden", "Hidden", default=False)),
                "display_folder": pick(row, "Display Folder"),
                "annotations": {},
            }
        )

    relationships = []
    for row in relationship_rows:
        from_table = pick(row, "From Table", "FromTable")
        from_column = pick(row, "From Column", "FromColumn")
        to_table = pick(row, "To Table", "ToTable")
        to_column = pick(row, "To Column", "ToColumn")
        if not from_table or not from_column or not to_table or not to_column:
            continue
        relationships.append(
            {
                "name": pick(row, "Name", "Relationship Name", default=f"{from_table}_{from_column}_{to_table}_{to_column}"),
                "id": pick(row, "Name", "Relationship Name", default=f"{from_table}_{from_column}_{to_table}_{to_column}"),
                "from_table": str(from_table),
                "from_columns": [str(from_column)],
                "to_table": str(to_table),
                "to_columns": [str(to_column)],
                "is_active": bool(pick(row, "Is Active", "Active", default=True)),
                "cross_filtering_behavior": pick(row, "Cross Filtering Behavior", "CrossFilterDirection"),
                "from_cardinality": pick(row, "From Cardinality"),
                "to_cardinality": pick(row, "To Cardinality"),
                "source": "semantic-link",
            }
        )

    return {
        "version": "1.0",
        "source": {"type": "semantic-link", "workspace": workspace, "dataset": dataset},
        "model_name": dataset,
        "tables": sorted(tables.values(), key=lambda item: item["name"]),
        "relationships": relationships,
        "annotations": {},
        "warnings": [],
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export live Fabric semantic model metadata for ontology generation.")
    parser.add_argument("--workspace", help="Fabric workspace name or ID.")
    parser.add_argument("--dataset", required=True, help="Semantic model/dataset name or ID.")
    parser.add_argument("--output", required=True, help="Output semantic_model_inventory.json path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    inventory = export_inventory(args.workspace, args.dataset)
    Path(args.output).write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote semantic model inventory to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
