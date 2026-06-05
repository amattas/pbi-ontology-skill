"""Generate Fabric ontology assets from Power BI semantic model metadata.

The converter is deliberately conservative:
* TMDL join direction is treated as technical metadata, not business ontology
  direction. Relationships are review-gated until an overrides file confirms
  the intended business edge.
* TMDL data types are treated as hints. The deployment script can overlay
  runtime Lakehouse/Spark schema types before submitting the Fabric payload.
* Partition expressions are never copied to user-facing outputs.
"""

from __future__ import annotations

import argparse
import base64
import copy
import datetime as _dt
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]


ONTOLOGY_VALUE_TYPES = {
    "String",
    "Boolean",
    "DateTime",
    "BigInt",
    "Double",
}

MODEL_TYPE_TO_ONTOLOGY = {
    "string": "String",
    "variant": "String",
    "boolean": "Boolean",
    "bool": "Boolean",
    "date": "DateTime",
    "datetime": "DateTime",
    "datetimezone": "DateTime",
    "timestamp": "DateTime",
    "time": "DateTime",
    "int": "BigInt",
    "integer": "BigInt",
    "int16": "BigInt",
    "int32": "BigInt",
    "int64": "BigInt",
    "short": "BigInt",
    "byte": "BigInt",
    "long": "BigInt",
    "bigint": "BigInt",
    "whole": "BigInt",
    "decimal": "Double",
    "double": "Double",
    "single": "Double",
    "float": "Double",
    "real": "Double",
    "currency": "Double",
    "decimalnumber": "Double",
    "fixeddecimalnumber": "Double",
}

DISPLAY_COLUMN_CANDIDATES = (
    "name",
    "display_name",
    "title",
    "label",
    "number",
    "code",
    "description",
)

TECHNICAL_TABLE_PATTERNS = (
    re.compile(r"^_"),
    re.compile(r"^localdatetime", re.IGNORECASE),
    re.compile(r"^calculation", re.IGNORECASE),
)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_json(path: Path) -> Any:
    return json.loads(read_text(path))


def snake_case(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).replace("-", "_").lower()


def unquote_identifier(value: str | None) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if len(text) >= 2 and text[0] == "[" and text[-1] == "]":
        return text[1:-1].replace("]]", "]")
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('\\"', '"')
    return text


def parse_tmdl_scalar(value: str | None) -> Any:
    if value is None:
        return None
    text = value.strip()
    if text == "":
        return ""
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"none", "null"}:
        return None
    if text.startswith("[") and text.endswith("]"):
        return [unquote_identifier(part.strip()) for part in split_unquoted(text[1:-1], ",") if part.strip()]
    return unquote_identifier(text)


def split_unquoted(text: str, separator: str) -> list[str]:
    parts: list[str] = []
    start = 0
    in_single = False
    in_double = False
    bracket_depth = 0
    i = 0
    while i < len(text):
        char = text[i]
        if char == "'" and not in_double:
            if i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "[" and not in_single and not in_double:
            bracket_depth += 1
        elif char == "]" and not in_single and not in_double and bracket_depth:
            bracket_depth -= 1
        elif char == separator and not in_single and not in_double and bracket_depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(text[start:].strip())
    return parts


def split_table_column(ref: str) -> tuple[str | None, str]:
    text = ref.strip()
    in_single = False
    in_double = False
    bracket_depth = 0
    dot_index = -1
    i = 0
    while i < len(text):
        char = text[i]
        if char == "'" and not in_double:
            if i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "[" and not in_single and not in_double:
            bracket_depth += 1
        elif char == "]" and not in_single and not in_double and bracket_depth:
            bracket_depth -= 1
        elif char == "." and not in_single and not in_double and bracket_depth == 0:
            dot_index = i
        i += 1
    if dot_index == -1:
        return None, unquote_identifier(text)
    return unquote_identifier(text[:dot_index]), unquote_identifier(text[dot_index + 1 :])


def parse_column_refs(value: Any) -> list[dict[str, str | None]]:
    if value is None:
        return []
    if isinstance(value, list):
        raw_refs = [str(item) for item in value]
    else:
        text = str(value).strip()
        if text.startswith("[") and text.endswith("]"):
            raw_refs = split_unquoted(text[1:-1], ",")
        else:
            raw_refs = [text]
    refs = []
    for raw_ref in raw_refs:
        table, column = split_table_column(raw_ref)
        refs.append({"table": table, "column": column})
    return refs


def parse_named_header(stripped: str, keyword: str) -> tuple[str, str | None]:
    if not stripped.startswith(keyword + " "):
        raise ValueError(f"Expected {keyword!r} header: {stripped}")
    remainder = stripped[len(keyword) + 1 :].strip()
    parts = split_unquoted(remainder, "=")
    if len(parts) > 1:
        return unquote_identifier(parts[0]), "=".join(parts[1:]).strip()
    return unquote_identifier(remainder), None


def pascal_case(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z]+", " ", value).strip()
    if not cleaned:
        return "Entity"
    return "".join(part[:1].upper() + part[1:] for part in cleaned.split())


def singularize(value: str) -> str:
    lower = value.lower()
    if lower.endswith("ies") and len(value) > 3:
        return value[:-3] + "y"
    if lower.endswith("ses") or lower.endswith("xes") or lower.endswith("ches") or lower.endswith("shes"):
        return value[:-2]
    if lower.endswith("s") and not lower.endswith("ss") and len(value) > 1:
        return value[:-1]
    return value


def table_to_entity_name(table_name: str) -> str:
    return pascal_case(singularize(table_name))


def deterministic_id(*parts: str) -> str:
    seed = "|".join(parts)
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    # Keep IDs positive, compact, and stable. Fabric accepts string IDs.
    value = int(digest[:15], 16) % 900_000_000_000_000 + 100_000_000_000_000
    return str(value)


def ontology_type_from_model_type(data_type: str | None) -> tuple[str, str | None]:
    if not data_type:
        return "String", "Missing model type; defaulted to String"
    normalized = re.sub(r"\(.+\)$", "", data_type.strip().lower())
    if normalized in MODEL_TYPE_TO_ONTOLOGY:
        return MODEL_TYPE_TO_ONTOLOGY[normalized], None
    return "String", f"Unsupported model type {data_type!r}; defaulted to String"


def make_inventory(source_type: str, source_path: str | None = None) -> dict[str, Any]:
    return {
        "version": "1.0",
        "source": {"type": source_type, "path": source_path},
        "model_name": None,
        "tables": [],
        "relationships": [],
        "annotations": {},
        "warnings": [],
    }


def parse_tmdl_table_file(path: Path) -> dict[str, Any]:
    table: dict[str, Any] = {
        "name": None,
        "is_hidden": False,
        "columns": [],
        "calculated_columns": [],
        "measures": [],
        "hierarchies": [],
        "partitions": [],
        "annotations": {},
        "source_path": str(path),
    }
    current_kind = "table"
    current: dict[str, Any] = table
    in_fence = False
    fence_lines: list[str] = []
    fence_target: dict[str, Any] | None = None

    for raw_line in read_text(path).splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("//"):
            continue

        if in_fence:
            if stripped.startswith("```"):
                if fence_target is not None:
                    fence_target["expression"] = "\n".join(fence_lines).strip()
                in_fence = False
                fence_lines = []
                fence_target = None
            else:
                fence_lines.append(raw_line)
            continue

        if stripped.startswith("table "):
            name, _ = parse_named_header(stripped, "table")
            table["name"] = name
            current_kind = "table"
            current = table
            continue

        if stripped.startswith("column "):
            name, expression = parse_named_header(stripped, "column")
            column = {
                "name": name,
                "data_type": None,
                "source_column": None,
                "is_hidden": False,
                "is_calculated": expression is not None,
                "expression": None,
                "annotations": {},
            }
            if expression:
                if expression.startswith("```"):
                    in_fence = True
                    fence_target = column
                else:
                    column["expression"] = expression
            if column["is_calculated"]:
                table["calculated_columns"].append(column)
            else:
                table["columns"].append(column)
            current_kind = "column"
            current = column
            continue

        if stripped.startswith("measure "):
            name, expression = parse_named_header(stripped, "measure")
            measure = {
                "name": name,
                "expression": None,
                "format_string": None,
                "is_hidden": False,
                "display_folder": None,
                "annotations": {},
            }
            if expression:
                if expression.startswith("```"):
                    in_fence = True
                    fence_target = measure
                else:
                    measure["expression"] = expression
            table["measures"].append(measure)
            current_kind = "measure"
            current = measure
            continue

        if stripped.startswith("hierarchy "):
            name, _ = parse_named_header(stripped, "hierarchy")
            hierarchy = {"name": name, "levels": [], "is_hidden": False}
            table["hierarchies"].append(hierarchy)
            current_kind = "hierarchy"
            current = hierarchy
            continue

        if stripped.startswith("partition "):
            name, kind = parse_named_header(stripped, "partition")
            partition = {
                "name": name,
                "kind": kind,
                "mode": None,
                "source_table_name": None,
                "expression_source": None,
                "source_type": "LakehouseTable" if kind == "entity" else None,
            }
            table["partitions"].append(partition)
            current_kind = "partition"
            current = partition
            continue

        if stripped == "isHidden":
            current["is_hidden"] = True
            continue

        if stripped == "source":
            continue

        if stripped.startswith("annotation "):
            match = re.match(r"annotation\s+([^=]+?)\s*=\s*(.*)$", stripped)
            if match:
                current.setdefault("annotations", {})[match.group(1).strip()] = parse_tmdl_scalar(match.group(2))
            continue

        if ":" not in stripped:
            continue

        key, value = stripped.split(":", 1)
        prop_name = snake_case(key.strip())
        parsed_value = parse_tmdl_scalar(value)

        if current_kind == "partition":
            if prop_name == "entity_name":
                current["source_table_name"] = str(parsed_value)
            elif prop_name == "expression_source":
                current["expression_source"] = str(parsed_value)
            else:
                current[prop_name] = parsed_value
        elif prop_name == "data_type":
            current["data_type"] = str(parsed_value)
        elif prop_name == "source_column":
            current["source_column"] = str(parsed_value)
        else:
            current[prop_name] = parsed_value

    if not table["name"]:
        raise ValueError(f"Could not find table header in {path}")
    return table


def parse_tmdl_relationships(path: Path) -> list[dict[str, Any]]:
    relationships: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in read_text(path).splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if stripped.startswith("relationship "):
            if current:
                relationships.append(finalize_tmdl_relationship(current))
            rel_id = stripped.split(maxsplit=1)[1].strip()
            current = {
                "name": rel_id,
                "id": rel_id,
                "is_active": True,
                "from_table": None,
                "from_columns": [],
                "to_table": None,
                "to_columns": [],
                "source": "relationships.tmdl",
            }
            continue
        if current is None or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        prop = snake_case(key.strip())
        parsed_value = parse_tmdl_scalar(value)
        if prop in {"from_column", "from_columns"}:
            refs = parse_column_refs(parsed_value)
            current["from_table"] = refs[0]["table"] if refs and refs[0]["table"] else current["from_table"]
            current["from_columns"] = [str(ref["column"]) for ref in refs]
        elif prop in {"to_column", "to_columns"}:
            refs = parse_column_refs(parsed_value)
            current["to_table"] = refs[0]["table"] if refs and refs[0]["table"] else current["to_table"]
            current["to_columns"] = [str(ref["column"]) for ref in refs]
        elif prop == "is_active":
            current["is_active"] = bool(parsed_value)
        else:
            current[prop] = parsed_value

    if current:
        relationships.append(finalize_tmdl_relationship(current))
    return relationships


def finalize_tmdl_relationship(rel: dict[str, Any]) -> dict[str, Any]:
    if not rel.get("from_table") or not rel.get("to_table"):
        raise ValueError(f"Relationship {rel.get('id')} is missing from/to table")
    if not rel.get("from_columns") or not rel.get("to_columns"):
        raise ValueError(f"Relationship {rel.get('id')} is missing from/to columns")
    return rel


def find_tmdl_definition_dir(path: Path) -> Path:
    if (path / "definition" / "tables").exists():
        return path / "definition"
    if (path / "tables").exists():
        return path
    if path.name.endswith(".SemanticModel") and (path / "definition").exists():
        return path / "definition"
    raise FileNotFoundError(f"Could not find a TMDL definition\\tables folder under {path}")


def parse_tmdl_model(path: Path) -> dict[str, Any]:
    definition_dir = find_tmdl_definition_dir(path)
    inventory = make_inventory("tmdl", str(path))
    semantic_model_dir = definition_dir.parent if definition_dir.name == "definition" else path
    inventory["model_name"] = semantic_model_dir.name.removesuffix(".SemanticModel")

    tables_dir = definition_dir / "tables"
    table_paths = sorted(tables_dir.glob("*.tmdl"))
    if not table_paths:
        raise FileNotFoundError(f"No table TMDL files found in {tables_dir}")
    inventory["tables"] = [parse_tmdl_table_file(table_path) for table_path in table_paths]

    relationships_path = definition_dir / "relationships.tmdl"
    if relationships_path.exists():
        inventory["relationships"] = parse_tmdl_relationships(relationships_path)

    return inventory


def find_model_object(data: Any) -> dict[str, Any]:
    if isinstance(data, dict) and isinstance(data.get("model"), dict):
        return data["model"]
    if isinstance(data, dict):
        for wrapper_key in ("createOrReplace", "create", "alter"):
            wrapper = data.get(wrapper_key)
            if isinstance(wrapper, dict):
                try:
                    return find_model_object(wrapper)
                except ValueError:
                    pass
        if isinstance(data.get("database"), dict):
            return find_model_object(data["database"])
    raise ValueError("Could not locate a TMSL/TOM model object in JSON")


def parse_model_json(path: Path) -> dict[str, Any]:
    data = load_json(path)
    model = find_model_object(data)
    inventory = make_inventory("model-json", str(path))
    inventory["model_name"] = model.get("name") or path.stem
    inventory["tables"] = []

    for table in model.get("tables", []):
        parsed_table = {
            "name": table.get("name"),
            "is_hidden": bool(table.get("isHidden", False)),
            "columns": [],
            "calculated_columns": [],
            "measures": [],
            "hierarchies": [],
            "partitions": [],
            "annotations": {},
            "source_path": str(path),
        }
        for column in table.get("columns", []):
            parsed_column = {
                "name": column.get("name"),
                "data_type": column.get("dataType"),
                "source_column": column.get("sourceColumn") or column.get("name"),
                "is_hidden": bool(column.get("isHidden", False)),
                "is_calculated": column.get("type") == "calculated" or bool(column.get("expression")),
                "expression": column.get("expression") if column.get("type") == "calculated" else None,
                "format_string": column.get("formatString"),
                "summarize_by": column.get("summarizeBy"),
                "annotations": {},
            }
            if parsed_column["is_calculated"]:
                parsed_table["calculated_columns"].append(parsed_column)
            else:
                parsed_table["columns"].append(parsed_column)
        for measure in table.get("measures", []):
            parsed_table["measures"].append(
                {
                    "name": measure.get("name"),
                    "expression": measure.get("expression"),
                    "format_string": measure.get("formatString"),
                    "is_hidden": bool(measure.get("isHidden", False)),
                    "display_folder": measure.get("displayFolder"),
                    "annotations": {},
                }
            )
        for hierarchy in table.get("hierarchies", []):
            parsed_table["hierarchies"].append(
                {
                    "name": hierarchy.get("name"),
                    "is_hidden": bool(hierarchy.get("isHidden", False)),
                    "levels": [level.get("name") for level in hierarchy.get("levels", [])],
                }
            )
        for partition in table.get("partitions", []):
            source = partition.get("source") or {}
            source_table_name = (
                source.get("entityName")
                or source.get("table")
                or partition.get("name")
                or table.get("name")
            )
            if source.get("query") and not source.get("entityName") and not source.get("table"):
                inventory["warnings"].append(
                    f"{table.get('name')}: partition uses a query source; raw query text was redacted and "
                    f"source table defaulted to {source_table_name!r}."
                )
            parsed_table["partitions"].append(
                {
                    "name": partition.get("name"),
                    "kind": source.get("type"),
                    "mode": partition.get("mode"),
                    "source_table_name": source_table_name,
                    "expression_source": None,
                    "source_type": "LakehouseTable",
                }
            )
        inventory["tables"].append(parsed_table)

    for rel in model.get("relationships", []):
        from_columns = rel.get("fromColumns") or ([rel.get("fromColumn")] if rel.get("fromColumn") else [])
        to_columns = rel.get("toColumns") or ([rel.get("toColumn")] if rel.get("toColumn") else [])
        inventory["relationships"].append(
            {
                "name": rel.get("name") or deterministic_id("relationship", str(rel)),
                "id": rel.get("name") or deterministic_id("relationship", str(rel)),
                "from_table": rel.get("fromTable"),
                "from_columns": from_columns,
                "to_table": rel.get("toTable"),
                "to_columns": to_columns,
                "is_active": bool(rel.get("isActive", True)),
                "cross_filtering_behavior": rel.get("crossFilteringBehavior"),
                "from_cardinality": rel.get("fromCardinality"),
                "to_cardinality": rel.get("toCardinality"),
                "source": "model-json",
            }
        )

    return inventory


def parse_tabular_editor_folder(path: Path) -> dict[str, Any]:
    """Parse a Tabular Editor 2.x 'Save to Folder' model directory.

    Expected structure:
        path/
            database.json           (model metadata, compatibilityLevel)
            tables/
                <TableName>/
                    <TableName>.json  (table def with relationships in annotations)
                    columns/
                        <Col>.json
                    measures/
                        <Measure>.json
                    partitions/
                        <Partition>.json
                    hierarchies/
                        <Hierarchy>.json
    """
    db_path = path / "database.json"
    if not db_path.exists():
        raise FileNotFoundError(f"No database.json found in {path}. Not a Tabular Editor folder.")

    db = load_json(db_path)
    model_name = db.get("name") or path.name
    inventory = make_inventory("tabular-editor-folder", str(path))
    inventory["model_name"] = model_name

    tables_dir = path / "tables"
    if not tables_dir.is_dir():
        raise FileNotFoundError(f"No tables/ directory found in {path}")

    for table_dir in sorted(tables_dir.iterdir()):
        if not table_dir.is_dir():
            continue

        table_json_path = table_dir / f"{table_dir.name}.json"
        if not table_json_path.exists():
            continue

        table_def = load_json(table_json_path)
        parsed_table: dict[str, Any] = {
            "name": table_def.get("name", table_dir.name),
            "is_hidden": bool(table_def.get("isHidden", False)),
            "columns": [],
            "calculated_columns": [],
            "measures": [],
            "hierarchies": [],
            "partitions": [],
            "annotations": {},
            "source_path": str(table_json_path),
        }

        # Parse columns
        columns_dir = table_dir / "columns"
        if columns_dir.is_dir():
            for col_file in sorted(columns_dir.glob("*.json")):
                col_def = load_json(col_file)
                parsed_column = {
                    "name": col_def.get("name"),
                    "data_type": col_def.get("dataType", "string"),
                    "source_column": col_def.get("sourceColumn") or col_def.get("name"),
                    "is_hidden": bool(col_def.get("isHidden", False)),
                    "is_calculated": col_def.get("type") in ("calculated", "calculatedTableColumn") or bool(col_def.get("expression")),
                    "expression": col_def.get("expression") if col_def.get("type") in ("calculated", "calculatedTableColumn") else None,
                    "format_string": col_def.get("formatString"),
                    "summarize_by": col_def.get("summarizeBy"),
                    "annotations": {},
                }
                if parsed_column["is_calculated"]:
                    parsed_table["calculated_columns"].append(parsed_column)
                else:
                    parsed_table["columns"].append(parsed_column)

        # Parse measures
        measures_dir = table_dir / "measures"
        if measures_dir.is_dir():
            for meas_file in sorted(measures_dir.glob("*.json")):
                meas_def = load_json(meas_file)
                expression = meas_def.get("expression")
                if isinstance(expression, list):
                    expression = "\n".join(expression)
                parsed_table["measures"].append({
                    "name": meas_def.get("name"),
                    "expression": expression,
                    "format_string": meas_def.get("formatString"),
                    "is_hidden": bool(meas_def.get("isHidden", False)),
                    "display_folder": meas_def.get("displayFolder"),
                    "annotations": {},
                })

        # Parse partitions
        partitions_dir = table_dir / "partitions"
        if partitions_dir.is_dir():
            for part_file in sorted(partitions_dir.glob("*.json")):
                part_def = load_json(part_file)
                source = part_def.get("source") or {}
                source_table_name = (
                    source.get("entityName")
                    or source.get("table")
                    or part_def.get("name")
                    or table_dir.name
                )
                # M expression partitions: redact query, use table name as source
                source_type = source.get("type")
                if source_type == "m" and not source.get("entityName") and not source.get("table"):
                    source_table_name = table_dir.name
                    inventory["warnings"].append(
                        f"{table_dir.name}: partition uses an M expression source; "
                        f"source table defaulted to '{source_table_name}'."
                    )
                parsed_table["partitions"].append({
                    "name": part_def.get("name"),
                    "kind": source_type or "entity",
                    "mode": part_def.get("mode"),
                    "source_table_name": source_table_name,
                    "expression_source": None,
                    "source_type": "LakehouseTable",
                })

        # Parse hierarchies
        hierarchies_dir = table_dir / "hierarchies"
        if hierarchies_dir.is_dir():
            for hier_file in sorted(hierarchies_dir.glob("*.json")):
                hier_def = load_json(hier_file)
                levels = [level.get("name") for level in hier_def.get("levels", [])]
                parsed_table["hierarchies"].append({
                    "name": hier_def.get("name"),
                    "is_hidden": bool(hier_def.get("isHidden", False)),
                    "levels": levels,
                })

        # Extract relationships from TabularEditor_Relationships annotation
        for ann in table_def.get("annotations", []):
            if ann.get("name") == "TabularEditor_Relationships":
                raw_value = ann.get("value", "[]")
                if isinstance(raw_value, list):
                    json_str = "".join(raw_value)
                else:
                    json_str = raw_value
                try:
                    rels_data = json.loads(json_str)
                except (json.JSONDecodeError, TypeError):
                    rels_data = []
                for rel in rels_data:
                    from_col = rel.get("fromColumn", "")
                    to_col = rel.get("toColumn", "")
                    from_table = rel.get("fromTable", table_dir.name)
                    to_table = rel.get("toTable", "")
                    inventory["relationships"].append({
                        "name": deterministic_id("relationship", from_table, from_col, to_table, to_col),
                        "id": deterministic_id("relationship", from_table, from_col, to_table, to_col),
                        "from_table": from_table,
                        "from_columns": [from_col],
                        "to_table": to_table,
                        "to_columns": [to_col],
                        "is_active": rel.get("isActive", True),
                        "cross_filtering_behavior": rel.get("crossFilteringBehavior"),
                        "from_cardinality": rel.get("fromCardinality"),
                        "to_cardinality": rel.get("toCardinality"),
                        "source": "tabular-editor-annotation",
                    })

        inventory["tables"].append(parsed_table)

    return inventory


def extract_pbix_to_tmdl(pbix_path: Path, output_dir: Path, pbi_tools_path: str | None = None) -> Path:
    tool = pbi_tools_path or shutil.which("pbi-tools") or shutil.which("pbi-tools.exe")
    if not tool:
        raise RuntimeError(
            "PBIX extraction requires pbi-tools. Install pbi-tools or save the PBIX as PBIP "
            "from Power BI Desktop and re-run with --tmdl-dir pointing at the .SemanticModel folder."
        )
    extract_dir = output_dir / "_pbix_extract"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    command = [
        tool,
        "extract",
        str(pbix_path),
        "-extractFolder",
        str(extract_dir),
        "-modelSerialization",
        "Tmdl",
    ]
    subprocess.run(command, check=True)
    semantic_models = sorted(extract_dir.rglob("*.SemanticModel"))
    if not semantic_models:
        raise FileNotFoundError(f"pbi-tools extraction completed, but no .SemanticModel folder was found in {extract_dir}")
    return semantic_models[0]


def load_inventory_from_args(args: argparse.Namespace) -> dict[str, Any]:
    supplied = [bool(args.tmdl_dir), bool(args.pbix), bool(args.model_json), bool(args.inventory), bool(args.te_folder)]
    if sum(supplied) != 1:
        raise ValueError("Specify exactly one input: --tmdl-dir, --pbix, --model-json, --te-folder, or --inventory")

    if args.inventory:
        return load_json(Path(args.inventory))
    if args.model_json:
        return parse_model_json(Path(args.model_json))
    if args.tmdl_dir:
        return parse_tmdl_model(Path(args.tmdl_dir))
    if args.te_folder:
        return parse_tabular_editor_folder(Path(args.te_folder))
    output_dir = Path(args.output_dir)
    tmdl_dir = extract_pbix_to_tmdl(Path(args.pbix), output_dir, args.pbi_tools)
    inventory = parse_tmdl_model(tmdl_dir)
    inventory["source"] = {"type": "pbix", "path": str(args.pbix), "extracted_tmdl_dir": str(tmdl_dir)}
    return inventory


def table_relationship_participation(inventory: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel in inventory.get("relationships", []):
        for table_name in (rel.get("from_table"), rel.get("to_table")):
            if table_name:
                counts[table_name] = counts.get(table_name, 0) + 1
    return counts


def physical_binding_for_table(table: dict[str, Any]) -> dict[str, Any] | None:
    for partition in table.get("partitions", []):
        kind = str(partition.get("kind") or "").lower()
        mode = str(partition.get("mode") or "").lower()
        if kind == "calculated" or mode == "calculated":
            continue
        source_table_name = partition.get("source_table_name") or table.get("name")
        if source_table_name:
            return {
                "source_type": partition.get("source_type") or "LakehouseTable",
                "source_table_name": source_table_name,
                "partition_name": partition.get("name"),
                "mode": partition.get("mode"),
                "expression_source": partition.get("expression_source"),
            }
    if table.get("columns"):
        return {
            "source_type": "LakehouseTable",
            "source_table_name": table.get("name"),
            "partition_name": None,
            "mode": None,
            "expression_source": None,
        }
    return None


def is_technical_table(table: dict[str, Any]) -> bool:
    name = str(table.get("name") or "")
    if any(pattern.search(name) for pattern in TECHNICAL_TABLE_PATTERNS):
        return True
    column_names = {str(col.get("name") or "").lower() for col in table.get("columns", [])}
    return name.lower() in {"date", "dates", "calendar"} and {"date", "year", "month"}.issubset(column_names)


def candidate_key_columns(table: dict[str, Any], relationships: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    table_name = str(table["name"])
    column_names = [str(col["name"]) for col in table.get("columns", []) if col.get("name")]
    lower_to_actual = {name.lower(): name for name in column_names}
    singular = singularize(table_name).lower()
    warnings: list[str] = []

    for candidate in (
        f"{singular}_id",
        f"{table_name.lower()}_id",
        "id",
        f"{singular}id",
        f"{table_name.lower()}id",
    ):
        if candidate in lower_to_actual:
            return [lower_to_actual[candidate]], warnings

    incoming_key_sets = {
        tuple(rel.get("to_columns", []))
        for rel in relationships
        if rel.get("to_table") == table_name and rel.get("to_columns")
    }
    if len(incoming_key_sets) == 1:
        return list(next(iter(incoming_key_sets))), warnings

    id_columns = [name for name in column_names if name.lower().endswith("_id")]
    if len(id_columns) == 1:
        return [id_columns[0]], warnings
    # Prefer visible (non-hidden) columns for the first-column fallback
    visible_columns = [str(col["name"]) for col in table.get("columns", []) if col.get("name") and not col.get("is_hidden")]
    fallback_list = visible_columns or column_names
    if fallback_list:
        warnings.append(f"{table_name}: no obvious key column; defaulted to first column {fallback_list[0]!r}")
        return [fallback_list[0]], warnings
    warnings.append(f"{table_name}: no physical columns available for key inference")
    return [], warnings


def candidate_display_column(table: dict[str, Any], key_columns: list[str]) -> str | None:
    physical_columns = [col for col in table.get("columns", []) if not col.get("is_hidden")]
    lower_to_actual = {str(col.get("name")).lower(): str(col.get("name")) for col in physical_columns if col.get("name")}
    for base in DISPLAY_COLUMN_CANDIDATES:
        if base in lower_to_actual:
            return lower_to_actual[base]
        for column_lower, actual in lower_to_actual.items():
            if column_lower.endswith("_" + base):
                return actual
    for col in physical_columns:
        name = str(col.get("name"))
        if name not in key_columns and str(col.get("data_type") or "").lower() == "string":
            return name
    return key_columns[0] if key_columns else None


def relationship_stable_key(rel: dict[str, Any]) -> str:
    from_cols = ",".join(rel.get("from_columns", []))
    to_cols = ",".join(rel.get("to_columns", []))
    return f"{rel.get('from_table')}.{from_cols}->{rel.get('to_table')}.{to_cols}"


def role_from_relationship_columns(rel: dict[str, Any]) -> str:
    from_columns = [str(col) for col in rel.get("from_columns", [])]
    to_columns = [str(col) for col in rel.get("to_columns", [])]
    if len(from_columns) != 1 or len(to_columns) != 1:
        return ""
    from_col = from_columns[0].lower()
    to_col = to_columns[0].lower()
    target_table = str(rel.get("to_table") or "").lower()
    target_singular = singularize(target_table)
    role = from_col
    for suffix in (to_col, f"{target_singular}_id", f"{target_table}_id", "id"):
        if suffix and role.endswith(suffix):
            role = role[: -len(suffix)]
            break
    role = role.strip("_")
    return pascal_case(role) if role else ""


def relationship_name_seed(rel: dict[str, Any], source_entity: str, target_entity: str) -> str:
    role = role_from_relationship_columns(rel)
    if role and role.lower() not in target_entity.lower():
        return f"{source_entity}{role}{target_entity}"
    return f"{source_entity}{target_entity}"


def build_entity_attributes(table: dict[str, Any], warnings: list[str]) -> list[dict[str, Any]]:
    attributes = []
    for col in table.get("columns", []):
        if col.get("is_hidden"):
            continue
        name = str(col.get("name"))
        source_column = str(col.get("source_column") or name)
        value_type, warning = ontology_type_from_model_type(col.get("data_type"))
        if warning:
            warnings.append(f"{table.get('name')}.{name}: {warning}")
        attributes.append(
            {
                "name": name,
                "source_column": source_column,
                "data_type": col.get("data_type"),
                "value_type": value_type,
                "id": deterministic_id("property", str(table.get("name")), name),
                "format_string": col.get("format_string"),
                "summarize_by": col.get("summarize_by"),
            }
        )
    return attributes


def load_overrides(path: str | None) -> dict[str, Any]:
    if not path:
        return {"entities": {}, "relationships": {}}
    overrides = load_json(Path(path))
    overrides.setdefault("entities", {})
    overrides.setdefault("relationships", {})
    return overrides


def load_data_dictionary(path: Path | None) -> dict[str, dict[str, Any]]:
    """Load a data_dictionary.yaml and return a lookup by metric/column name."""
    if not path or not path.exists():
        return {}
    if yaml is None:
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not data or not isinstance(data.get("metrics"), list):
        return {}
    lookup: dict[str, dict[str, Any]] = {}
    for entry in data["metrics"]:
        name = entry.get("name", "").strip()
        if name:
            lookup[name] = {
                "business_definition": (entry.get("business_definition") or "").strip(),
                "alternate_names": entry.get("alternate_names") or [],
                "owning_team": (entry.get("owning_team") or "").strip(),
                "last_validated": (entry.get("last_validated") or "").strip(),
            }
    return lookup


def find_data_dictionary(source_path: str | None) -> Path | None:
    """Auto-detect data_dictionary.yaml near the model source."""
    if not source_path:
        return None
    source = Path(source_path)
    # Look in docs/ subfolder, same folder, or parent
    candidates = [
        source / "docs" / "data_dictionary.yaml",
        source / "data_dictionary.yaml",
        source.parent / "docs" / "data_dictionary.yaml",
        source.parent / "data_dictionary.yaml",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def enrich_spec_with_dictionary(spec: dict[str, Any], dictionary: dict[str, dict[str, Any]]) -> int:
    """Add business definitions from data dictionary to spec attributes. Returns count of enriched attrs."""
    if not dictionary:
        return 0
    enriched = 0
    for entity in spec.get("entities", []):
        for attr in entity.get("attributes", []):
            name = attr.get("name", "")
            entry = dictionary.get(name)
            if entry and entry["business_definition"]:
                attr["description"] = entry["business_definition"]
                if entry["alternate_names"]:
                    attr["alternate_names"] = entry["alternate_names"]
                enriched += 1
    return enriched


def build_ontology_spec(
    inventory: dict[str, Any],
    ontology_name: str | None,
    overrides: dict[str, Any] | None = None,
    include_hidden: bool = False,
    include_technical: bool = False,
) -> dict[str, Any]:
    overrides = overrides or {"entities": {}, "relationships": {}}
    entity_overrides = overrides.get("entities", {})
    relationship_overrides = overrides.get("relationships", {})
    participation = table_relationship_participation(inventory)
    relationships = inventory.get("relationships", [])

    spec: dict[str, Any] = {
        "version": "1.0",
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "source": inventory.get("source", {}),
        "model_name": inventory.get("model_name"),
        "ontology_name": ontology_name or f"{pascal_case(str(inventory.get('model_name') or 'Model'))}Ontology",
        "namespace": "usertypes",
        "entities": [],
        "relationships": [],
        "measures": [],
        "calculated_columns": [],
        "hierarchies": [],
        "excluded_tables": [],
        "warnings": list(inventory.get("warnings", [])),
        "review_required": False,
    }

    table_to_entity: dict[str, dict[str, Any]] = {}
    for table in inventory.get("tables", []):
        table_name = str(table.get("name"))
        table_override = entity_overrides.get(table_name, {})
        include = table_override.get("include")
        exclusion_reasons: list[str] = []
        binding = physical_binding_for_table(table)

        if table.get("is_hidden") and not include_hidden:
            exclusion_reasons.append("hidden table")
        if is_technical_table(table) and not include_technical:
            exclusion_reasons.append("technical/date utility table")
        if not binding:
            exclusion_reasons.append("no physical data binding")
        if not table.get("columns"):
            exclusion_reasons.append("no physical columns")

        if include is True:
            exclusion_reasons = []
        elif include is False:
            exclusion_reasons.append("excluded by overrides")

        if exclusion_reasons:
            spec["excluded_tables"].append(
                {
                    "table_name": table_name,
                    "reasons": sorted(set(exclusion_reasons)),
                    "relationship_count": participation.get(table_name, 0),
                    "measure_count": len(table.get("measures", [])),
                }
            )
            continue

        key_columns, key_warnings = candidate_key_columns(table, relationships)
        spec["warnings"].extend(key_warnings)
        key_columns = table_override.get("key_columns") or key_columns
        display_column = table_override.get("display_column") or candidate_display_column(table, key_columns)
        entity_name = table_override.get("entity_name") or table_to_entity_name(table_name)
        source_table_name = table_override.get("source_table_name") or binding["source_table_name"]
        attributes = build_entity_attributes(table, spec["warnings"])

        # Ensure key and display columns are bindable attributes even if hidden
        existing_attr_names = {attr["name"] for attr in attributes}
        must_include = set(key_columns)
        if display_column:
            must_include.add(display_column)
        for col in table.get("columns", []):
            col_name = str(col.get("name", ""))
            if col_name in must_include and col_name not in existing_attr_names:
                value_type, warning = ontology_type_from_model_type(col.get("data_type"))
                if warning:
                    spec["warnings"].append(f"{table_name}.{col_name}: {warning}")
                attributes.append({
                    "name": col_name,
                    "source_column": str(col.get("source_column") or col_name),
                    "data_type": col.get("data_type"),
                    "value_type": value_type,
                    "id": deterministic_id("property", table_name, col_name),
                    "format_string": col.get("format_string"),
                    "summarize_by": col.get("summarize_by"),
                })

        entity = {
            "id": table_override.get("id") or deterministic_id("entity", entity_name),
            "table_name": table_name,
            "entity_name": entity_name,
            "key_columns": key_columns,
            "display_column": display_column,
            "source_table_name": source_table_name,
            "binding": {
                "source_type": binding.get("source_type") or "LakehouseTable",
                "mode": binding.get("mode"),
                "partition_name": binding.get("partition_name"),
                "expression_source": binding.get("expression_source"),
            },
            "relationship_count": participation.get(table_name, 0),
            "requires_review": not bool(table_override.get("reviewed")),
            "review_reason": "Confirm entity name, key, display column, and physical binding.",
            "attributes": attributes,
        }
        if entity["relationship_count"] == 0:
            entity["requires_review"] = True
            entity["review_reason"] += " Table has no relationships in the semantic model."
        if not key_columns:
            entity["requires_review"] = True
            entity["review_reason"] += " No key column was inferred."
        table_to_entity[table_name] = entity
        spec["entities"].append(entity)

        for measure in table.get("measures", []):
            spec["measures"].append(
                {
                    "table_name": table_name,
                    "entity_name": entity_name,
                    "name": measure.get("name"),
                    "format_string": measure.get("format_string"),
                    "display_folder": measure.get("display_folder"),
                    "is_hidden": measure.get("is_hidden", False),
                    "note": "Captured for business context; not emitted into Fabric ontology payload.",
                }
            )
        for calc in table.get("calculated_columns", []):
            spec["calculated_columns"].append(
                {
                    "table_name": table_name,
                    "entity_name": entity_name,
                    "name": calc.get("name"),
                    "data_type": calc.get("data_type"),
                    "note": "Captured for review; not bound as a physical ontology property unless overridden to a source column.",
                }
            )
        for hierarchy in table.get("hierarchies", []):
            spec["hierarchies"].append(
                {
                    "table_name": table_name,
                    "entity_name": entity_name,
                    "name": hierarchy.get("name"),
                    "levels": hierarchy.get("levels", []),
                    "note": "Captured for business context; not emitted into Fabric ontology payload.",
                }
            )

    for rel in relationships:
        rel_key = relationship_stable_key(rel)
        rel_override = relationship_overrides.get(rel_key, {})
        if rel_override.get("include") is False:
            continue
        from_entity = table_to_entity.get(str(rel.get("from_table")))
        to_entity = table_to_entity.get(str(rel.get("to_table")))
        if not from_entity or not to_entity:
            spec["warnings"].append(
                f"Relationship {rel_key} skipped because one or both endpoint tables are excluded."
            )
            continue

        # Ontology relationship key column rules:
        # - source_key_columns = FK column(s) on the source (from/many-side) entity
        # - target_key_columns = the target entity's declared key (MUST match entity key)
        # TMDL: from_table=many-side (has FK), to_table=one-side (has PK)
        forward_source_key_columns = list(rel.get("from_columns", []))
        forward_target_key_columns = list(to_entity["key_columns"])
        inverse_source_key_columns = list(rel.get("to_columns", []) or to_entity["key_columns"])
        inverse_target_key_columns = list(from_entity["key_columns"])
        context_table = str(rel.get("from_table"))

        default_name = relationship_name_seed(rel, from_entity["entity_name"], to_entity["entity_name"])
        inverse_name = relationship_name_seed(rel, to_entity["entity_name"], from_entity["entity_name"])
        relationship = {
            "id": rel_override.get("id") or deterministic_id("relationship", rel_key),
            "key": rel_key,
            "name": rel_override.get("name") or default_name,
            "source_entity": rel_override.get("source_entity") or from_entity["entity_name"],
            "target_entity": rel_override.get("target_entity") or to_entity["entity_name"],
            "context_table": rel_override.get("context_table") or context_table,
            "source_key_columns": rel_override.get("source_key_columns") or forward_source_key_columns,
            "target_key_columns": rel_override.get("target_key_columns") or forward_target_key_columns,
            "tmdl_from_entity": from_entity["entity_name"],
            "tmdl_to_entity": to_entity["entity_name"],
            "tmdl_from_columns": list(rel.get("from_columns", [])),
            "tmdl_to_columns": list(rel.get("to_columns", [])),
            "is_active": bool(rel.get("is_active", True)),
            "cross_filtering_behavior": rel.get("cross_filtering_behavior"),
            "from_cardinality": rel.get("from_cardinality"),
            "to_cardinality": rel.get("to_cardinality"),
            "requires_review": not bool(rel_override.get("reviewed")),
            "review_reason": "TMDL relationship direction is technical join metadata; confirm business ontology direction.",
            "candidate_directions": [
                {
                    "name": default_name,
                    "source_entity": from_entity["entity_name"],
                    "target_entity": to_entity["entity_name"],
                    "context_table": context_table,
                    "source_key_columns": forward_source_key_columns,
                    "target_key_columns": forward_target_key_columns,
                    "description": "TMDL forward/context table direction.",
                },
                {
                    "name": inverse_name,
                    "source_entity": to_entity["entity_name"],
                    "target_entity": from_entity["entity_name"],
                    "context_table": context_table,
                    "source_key_columns": inverse_source_key_columns,
                    "target_key_columns": inverse_target_key_columns,
                    "description": "Inverse business direction candidate.",
                },
            ],
        }
        if not relationship["is_active"]:
            relationship["review_reason"] += " Relationship is inactive in the semantic model but is preserved for review."
        spec["relationships"].append(relationship)

    spec["review_required"] = any(item.get("requires_review") for item in spec["entities"] + spec["relationships"])
    return spec


def entity_by_name(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entity["entity_name"]: entity for entity in spec.get("entities", [])}


def validate_spec_for_deploy(spec: dict[str, Any], allow_unreviewed: bool = False) -> list[str]:
    errors: list[str] = []
    entities = entity_by_name(spec)
    for entity in spec.get("entities", []):
        attr_by_name = {attr["name"]: attr for attr in entity.get("attributes", [])}
        for key_col in entity.get("key_columns", []):
            if key_col not in attr_by_name:
                errors.append(f"Entity {entity['entity_name']} key column {key_col!r} is not a bindable attribute")
            else:
                # Graph constraint: physical key column must be String or BigInt
                key_type = attr_by_name[key_col].get("value_type", "")
                if key_type in ("DateTime", "Double"):
                    errors.append(
                        f"Entity {entity['entity_name']} key column {key_col!r} has type {key_type}. "
                        f"Graph requires physical String or Integer keys. "
                        f"Add a derived string column to the lakehouse and use it as the key instead."
                    )
        display = entity.get("display_column")
        if display and display not in attr_by_name:
            errors.append(f"Entity {entity['entity_name']} display column {display!r} is not a bindable attribute")
        if entity.get("requires_review") and not allow_unreviewed:
            errors.append(f"Entity {entity['entity_name']} still requires review: {entity.get('review_reason')}")

    for rel in spec.get("relationships", []):
        if rel.get("source_entity") not in entities:
            errors.append(f"Relationship {rel['name']} source entity {rel.get('source_entity')!r} is not included")
        if rel.get("target_entity") not in entities:
            errors.append(f"Relationship {rel['name']} target entity {rel.get('target_entity')!r} is not included")
        if rel.get("requires_review") and not allow_unreviewed:
            errors.append(f"Relationship {rel['name']} still requires review: {rel.get('review_reason')}")

        # Graph constraint: target_key_columns must match target entity's declared key
        target_entity = entities.get(rel.get("target_entity"))
        if target_entity:
            target_keys = set(target_entity.get("key_columns", []))
            rel_target_keys = set(rel.get("target_key_columns", []))
            if rel_target_keys and target_keys and rel_target_keys != target_keys:
                errors.append(
                    f"Relationship {rel['name']} target_key_columns {list(rel_target_keys)} "
                    f"does not match target entity {rel['target_entity']} key {list(target_keys)}. "
                    f"Graph will silently cancel."
                )

        # Graph constraint: all relationship columns must be declared as entity attributes
        for side in ("source", "target"):
            entity = entities.get(rel.get(f"{side}_entity"))
            if not entity:
                continue
            attr_names = {attr["name"] for attr in entity.get("attributes", [])}
            for col in rel.get(f"{side}_key_columns", []):
                if col not in attr_names:
                    errors.append(
                        f"Relationship {rel['name']} {side}_key_columns references '{col}' "
                        f"which is not declared as an attribute of {entity['entity_name']}. "
                        f"Graph will silently cancel."
                    )

        for side in ("source", "target"):
            entity = entities.get(rel.get(f"{side}_entity"))
            if not entity:
                continue
            key_len = len(entity.get("key_columns", []))
            context_len = len(rel.get(f"{side}_key_columns", []))
            if key_len != context_len:
                errors.append(
                    f"Relationship {rel['name']} {side} key binding count mismatch: "
                    f"{context_len} context columns for {key_len} key properties"
                )
    return errors


def to_base64(obj: Any) -> str:
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("utf-8")


def schema_overlay_attributes(
    entity: dict[str, Any],
    schema_by_table: dict[str, dict[str, str]] | None,
    errors: list[str],
) -> list[dict[str, Any]]:
    attributes = copy.deepcopy(entity.get("attributes", []))
    if not schema_by_table:
        return attributes
    table_schema = schema_by_table.get(entity["source_table_name"])
    if table_schema is None:
        errors.append(f"Source table {entity['source_table_name']!r} was not found in runtime schema")
        return attributes
    for attr in attributes:
        source_column = attr["source_column"]
        if source_column not in table_schema:
            errors.append(
                f"Source column {entity['source_table_name']}.{source_column} for "
                f"{entity['entity_name']}.{attr['name']} was not found in runtime schema"
            )
            continue
        attr["value_type"] = table_schema[source_column]
    return attributes


def normalize_spec(spec: dict[str, Any]) -> None:
    """Normalize an ontology spec in place, fixing common field-name variants.

    Addresses:
    - Entities using ``entity_id`` instead of ``id``
    - Entities missing a ``binding`` dict
    - Attributes missing ``id`` or ``value_type``
    - Relationships using ``relationship_id`` instead of ``id``
    - Relationships missing ``key`` or ``context_table``
    - Duplicate relationship IDs
    """
    entity_lookup = {e["entity_name"]: e for e in spec.get("entities", [])}

    for entity in spec.get("entities", []):
        # Fix entity-level id
        if "id" not in entity:
            if "entity_id" in entity:
                entity["id"] = str(entity.pop("entity_id"))
            else:
                entity["id"] = deterministic_id("entity", entity["entity_name"])
        else:
            entity["id"] = str(entity["id"])

        # Ensure binding exists
        if "binding" not in entity:
            entity["binding"] = {"source_type": "LakehouseTable", "mode": "import"}

        # Fix attributes
        for attr in entity.get("attributes", []):
            if "id" not in attr:
                attr["id"] = deterministic_id(entity["entity_name"], attr["name"])
            else:
                attr["id"] = str(attr["id"])
            if "value_type" not in attr or attr["value_type"] not in ONTOLOGY_VALUE_TYPES:
                ontology_type, _ = ontology_type_from_model_type(attr.get("data_type"))
                attr["value_type"] = ontology_type

    # Fix relationships
    for rel in spec.get("relationships", []):
        if "id" not in rel:
            if "relationship_id" in rel:
                rel["id"] = str(rel.pop("relationship_id"))
            else:
                rel["id"] = deterministic_id("rel", rel.get("name", ""))
        else:
            rel["id"] = str(rel["id"])
        if "key" not in rel:
            rel["key"] = "|".join([
                rel.get("source_entity", ""),
                rel.get("target_entity", ""),
                rel.get("name", ""),
            ])
        if "context_table" not in rel:
            src = entity_lookup.get(rel.get("source_entity"))
            if src:
                rel["context_table"] = src["source_table_name"]

    # De-duplicate relationship IDs
    seen_ids: set[str] = set()
    for rel in spec.get("relationships", []):
        if rel["id"] in seen_ids:
            rel["id"] = deterministic_id("rel", rel["key"])
        seen_ids.add(rel["id"])

    # De-duplicate relationship names (API requires globally unique names)
    from collections import Counter
    rel_names = [re.sub(r"\s+", "_", r.get("name", "").strip().lower()) for r in spec.get("relationships", [])]
    duplicate_names = {n for n, count in Counter(rel_names).items() if count > 1}
    if duplicate_names:
        for rel in spec.get("relationships", []):
            canonical = re.sub(r"\s+", "_", rel.get("name", "").strip().lower())
            if canonical in duplicate_names:
                # Prefix with snake_case source entity to make unique
                src = rel.get("source_entity", "")
                snake_src = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", src).lower()
                rel["name"] = f"{snake_src}_{rel['name']}"


def build_definition_parts(
    spec: dict[str, Any],
    workspace_id: str,
    item_id: str,
    schema_by_table: dict[str, dict[str, str]] | None = None,
    allow_unreviewed: bool = False,
    inline_base64: bool = True,
    source_schema: str | None = None,
) -> list[dict[str, Any]]:
    normalize_spec(spec)
    errors = validate_spec_for_deploy(spec, allow_unreviewed=allow_unreviewed)
    if errors:
        raise ValueError("Ontology spec is not deployable:\n" + "\n".join(f"- {error}" for error in errors))

    namespace = spec.get("namespace") or "usertypes"
    parts: list[dict[str, Any]] = [
        {"path": "definition.json", "payload": {}, "payloadType": "InlineJson"},
    ]
    entity_ids: dict[str, str] = {}
    key_property_ids: dict[str, list[str]] = {}
    property_ids: dict[tuple[str, str], str] = {}

    preflight_errors: list[str] = []
    for entity in spec.get("entities", []):
        entity_name = entity["entity_name"]
        entity_id = entity["id"]
        entity_ids[entity_name] = entity_id
        attributes = schema_overlay_attributes(entity, schema_by_table, preflight_errors)
        attr_by_name = {attr["name"]: attr for attr in attributes}

        properties = []
        key_col_set = set(entity.get("key_columns", []))
        for attr in attributes:
            prop_id = attr["id"]
            prop_name = attr.get("source_column") or attr["name"]
            if prop_name and prop_name[0].isdigit():
                prop_name = "col_" + prop_name
            # entityIdParts must reference String properties
            value_type = attr["value_type"]
            if attr["name"] in key_col_set and value_type != "String":
                value_type = "String"
            property_ids[(entity_name, attr["name"])] = prop_id
            prop_def: dict[str, Any] = {
                "id": prop_id,
                "name": prop_name,
                "redefines": None,
                "baseTypeNamespaceType": None,
                "valueType": value_type,
            }
            properties.append(prop_def)

        key_ids = [attr_by_name[key_col]["id"] for key_col in entity["key_columns"]]
        key_property_ids[entity_name] = key_ids
        display_column = entity.get("display_column") or entity["key_columns"][0]
        entity_def: dict[str, Any] = {
            "id": entity_id,
            "namespace": namespace,
            "baseEntityTypeId": None,
            "name": entity_name,
            "entityIdParts": key_ids,
            "displayNamePropertyId": attr_by_name.get(display_column, {}).get("id"),
            "namespaceType": "Custom",
            "visibility": "Visible",
            "properties": properties,
            "timeseriesProperties": [],
            "untypedProperties": [],
        }
        parts.append(
            {
                "path": f"EntityTypes/{entity_id}/definition.json",
                "payload": entity_def,
                "payloadType": "InlineJson",
            }
        )

        binding_id = str(uuid.uuid4())
        data_binding = {
            "id": binding_id,
            "dataBindingConfiguration": {
                "dataBindingType": "NonTimeSeries",
                "propertyBindings": [
                    {
                        "sourceColumnName": attr["source_column"],
                        "targetPropertyId": attr["id"],
                    }
                    for attr in attributes
                ],
                "sourceTableProperties": {
                    "sourceType": entity.get("binding", {}).get("source_type") or "LakehouseTable",
                    "workspaceId": workspace_id,
                    "itemId": item_id,
                    "sourceTableName": entity["source_table_name"],
                    "sourceSchema": source_schema,
                },
            },
        }
        parts.append(
            {
                "path": f"EntityTypes/{entity_id}/DataBindings/{binding_id}.json",
                "payload": data_binding,
                "payloadType": "InlineJson",
            }
        )

    if preflight_errors:
        raise ValueError("Runtime schema preflight failed:\n" + "\n".join(f"- {error}" for error in preflight_errors))

    for rel in spec.get("relationships", []):
        if schema_by_table:
            context_schema = schema_by_table.get(rel["context_table"])
            if context_schema is None:
                preflight_errors.append(
                    f"Relationship {rel['name']} context table {rel['context_table']!r} was not found in runtime schema"
                )
            else:
                for context_column in list(rel.get("source_key_columns", [])) + list(rel.get("target_key_columns", [])):
                    if context_column not in context_schema:
                        preflight_errors.append(
                            f"Relationship {rel['name']} context column "
                            f"{rel['context_table']}.{context_column} was not found in runtime schema"
                        )

        rel_id = rel["id"]
        source_entity = rel["source_entity"]
        target_entity = rel["target_entity"]
        rel_name = re.sub(r"\s+", "_", rel["name"].strip().lower())
        # Ensure valid identifier
        rel_name = re.sub(r"[^a-zA-Z0-9_]", "_", rel_name)
        if rel_name and not rel_name[0].isalpha():
            rel_name = "rel_" + rel_name
        rel_def: dict[str, Any] = {
            "namespace": namespace,
            "id": rel_id,
            "name": rel_name,
            "namespaceType": "Custom",
            "source": {"entityTypeId": entity_ids[source_entity]},
            "target": {"entityTypeId": entity_ids[target_entity]},
        }
        parts.append(
            {
                "path": f"RelationshipTypes/{rel_id}/definition.json",
                "payload": rel_def,
                "payloadType": "InlineJson",
            }
        )

        contextualization_id = str(uuid.uuid4())
        source_bindings = [
            {"sourceColumnName": col, "targetPropertyId": key_property_ids[source_entity][idx]}
            for idx, col in enumerate(rel["source_key_columns"])
        ]
        target_bindings = [
            {"sourceColumnName": col, "targetPropertyId": key_property_ids[target_entity][idx]}
            for idx, col in enumerate(rel["target_key_columns"])
        ]
        contextualization = {
            "id": contextualization_id,
            "dataBindingTable": {
                "workspaceId": workspace_id,
                "itemId": item_id,
                "sourceTableName": rel["context_table"],
                "sourceSchema": source_schema,
                "sourceType": "LakehouseTable",
            },
            "sourceKeyRefBindings": source_bindings,
            "targetKeyRefBindings": target_bindings,
        }
        parts.append(
            {
                "path": f"RelationshipTypes/{rel_id}/Contextualizations/{contextualization_id}.json",
                "payload": contextualization,
                "payloadType": "InlineJson",
            }
        )

    if not inline_base64:
        return parts

    encoded_parts = []
    for part in parts:
        encoded_parts.append(
            {
                "path": part["path"],
                "payload": to_base64(part["payload"]),
                "payloadType": "InlineBase64",
            }
        )
    return encoded_parts


def build_overrides_template(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "entities": {
            entity["table_name"]: {
                "include": True,
                "reviewed": False,
                "entity_name": entity["entity_name"],
                "key_columns": entity["key_columns"],
                "display_column": entity["display_column"],
                "source_table_name": entity["source_table_name"],
            }
            for entity in spec.get("entities", [])
        },
        "relationships": {
            rel["key"]: {
                "include": True,
                "reviewed": False,
                "name": rel["name"],
                "source_entity": rel["source_entity"],
                "target_entity": rel["target_entity"],
                "context_table": rel["context_table"],
                "source_key_columns": rel["source_key_columns"],
                "target_key_columns": rel["target_key_columns"],
                "is_active_in_model": rel["is_active"],
                "candidate_directions": rel["candidate_directions"],
            }
            for rel in spec.get("relationships", [])
        },
    }


def render_review_report(spec: dict[str, Any]) -> str:
    lines = [
        f"# Ontology Review: {spec['ontology_name']}",
        "",
        f"- Source type: `{spec.get('source', {}).get('type')}`",
        f"- Model: `{spec.get('model_name')}`",
        f"- Entities included: {len(spec.get('entities', []))}",
        f"- Relationships included: {len(spec.get('relationships', []))}",
        f"- Review required: {'yes' if spec.get('review_required') else 'no'}",
        "",
        "## Entities",
        "",
        "| Entity | Table | Key | Display | Source table | Review |",
        "|---|---|---|---|---|---|",
    ]
    for entity in spec.get("entities", []):
        lines.append(
            "| {entity_name} | {table_name} | {key} | {display} | {source} | {review} |".format(
                entity_name=entity["entity_name"],
                table_name=entity["table_name"],
                key=", ".join(entity.get("key_columns", [])),
                display=entity.get("display_column") or "",
                source=entity.get("source_table_name") or "",
                review="yes" if entity.get("requires_review") else "no",
            )
        )

    lines.extend(["", "## Relationships", "", "| Name | Source -> Target | Context table | Context keys | Active | Review |", "|---|---|---|---|---:|---|"])
    for rel in spec.get("relationships", []):
        lines.append(
            "| {name} | {source} -> {target} | {ctx} | {src_keys} -> {tgt_keys} | {active} | {review} |".format(
                name=rel["name"],
                source=rel["source_entity"],
                target=rel["target_entity"],
                ctx=rel["context_table"],
                src_keys=", ".join(rel.get("source_key_columns", [])),
                tgt_keys=", ".join(rel.get("target_key_columns", [])),
                active="yes" if rel.get("is_active") else "no",
                review="yes" if rel.get("requires_review") else "no",
            )
        )
        if rel.get("requires_review"):
            lines.append(f"  - Review `{rel['key']}`: {rel.get('review_reason')}")
            for candidate in rel.get("candidate_directions", []):
                lines.append(
                    f"  - Candidate `{candidate['name']}`: {candidate['source_entity']} -> "
                    f"{candidate['target_entity']} using {candidate['source_key_columns']} -> {candidate['target_key_columns']}"
                )

    if spec.get("excluded_tables"):
        lines.extend(["", "## Excluded Tables", "", "| Table | Reasons | Relationship count | Measure count |", "|---|---|---:|---:|"])
        for item in spec["excluded_tables"]:
            lines.append(
                f"| {item['table_name']} | {', '.join(item['reasons'])} | "
                f"{item['relationship_count']} | {item['measure_count']} |"
            )

    if spec.get("measures"):
        lines.extend(["", "## Measures Captured for Context", "", "| Measure | Table | Entity | Note |", "|---|---|---|---|"])
        for measure in spec["measures"]:
            lines.append(
                f"| {measure.get('name')} | {measure.get('table_name')} | {measure.get('entity_name')} | {measure.get('note')} |"
            )

    if spec.get("calculated_columns"):
        lines.extend(["", "## Calculated Columns Captured for Context", "", "| Column | Table | Entity | Note |", "|---|---|---|---|"])
        for calc in spec["calculated_columns"]:
            lines.append(
                f"| {calc.get('name')} | {calc.get('table_name')} | {calc.get('entity_name')} | {calc.get('note')} |"
            )

    if spec.get("warnings"):
        lines.extend(["", "## Warnings", ""])
        for warning in spec["warnings"]:
            lines.append(f"- {warning}")

    lines.extend(
        [
            "",
            "## Deployment",
            "",
            "After copying `overrides.template.json` to `overrides.json` and marking reviewed decisions, regenerate the spec, then deploy:",
            "",
            "```powershell",
            "python scripts\\create_fabric_ontology.py `",
            "  --spec ontology_spec.json `",
            "  --workspace-id <WORKSPACE_GUID> `",
            "  --lakehouse-id <LAKEHOUSE_GUID>",
            "```",
        ]
    )
    return "\n".join(lines) + "\n"


def write_outputs(output_dir: Path, inventory: dict[str, Any], spec: dict[str, Any]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "semantic_model_inventory.json", inventory)
    write_json(output_dir / "ontology_spec.json", spec)
    write_json(output_dir / "overrides.template.json", build_overrides_template(spec))
    expanded_parts = build_definition_parts(
        spec,
        workspace_id="${WORKSPACE_ID}",
        item_id="${LAKEHOUSE_ID}",
        allow_unreviewed=True,
        inline_base64=False,
    )
    write_json(output_dir / "ontology_parts.expanded.json", expanded_parts)
    (output_dir / "ontology_review.md").write_text(render_review_report(spec), encoding="utf-8")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate Fabric ontology review assets from a Power BI semantic model.",
    )
    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--tmdl-dir", help="Path to a PBIP .SemanticModel folder or its definition folder.")
    input_group.add_argument("--pbix", help="Path to a PBIX file. Requires pbi-tools for extraction.")
    input_group.add_argument("--model-json", help="Path to TOM/TMSL/model.bim JSON.")
    input_group.add_argument("--te-folder", help="Path to a Tabular Editor 'Save to Folder' model directory (contains database.json).")
    input_group.add_argument("--inventory", help="Path to a pre-exported semantic_model_inventory.json.")
    parser.add_argument("--output-dir", required=True, help="Directory for generated ontology assets.")
    parser.add_argument("--ontology-name", help="Fabric ontology display name.")
    parser.add_argument("--overrides", help="Reviewed overrides JSON generated from overrides.template.json.")
    parser.add_argument("--pbi-tools", help="Explicit path to pbi-tools executable for PBIX extraction.")
    parser.add_argument("--include-hidden", action="store_true", help="Include hidden tables unless overrides exclude them.")
    parser.add_argument("--include-technical", action="store_true", help="Include date/technical utility tables.")
    parser.add_argument("--data-dictionary", help="Path to data_dictionary.yaml with business definitions. Auto-detected if present near model source.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    output_dir = Path(args.output_dir)
    if args.pbix:
        output_dir.mkdir(parents=True, exist_ok=True)
    inventory = load_inventory_from_args(args)
    overrides = load_overrides(args.overrides)
    spec = build_ontology_spec(
        inventory,
        ontology_name=args.ontology_name,
        overrides=overrides,
        include_hidden=args.include_hidden,
        include_technical=args.include_technical,
    )

    # Enrich with data dictionary if available
    dict_path = Path(args.data_dictionary) if args.data_dictionary else find_data_dictionary(
        inventory.get("source", {}).get("path")
    )
    dictionary = load_data_dictionary(dict_path)
    if dictionary:
        enriched_count = enrich_spec_with_dictionary(spec, dictionary)
        spec["data_dictionary_source"] = str(dict_path)
        print(f"Data dictionary: enriched {enriched_count} attributes with business definitions from {dict_path.name}")

    write_outputs(output_dir, inventory, spec)
    print(f"Wrote ontology assets to {output_dir}")
    if spec.get("review_required"):
        print("Review required: edit overrides.template.json, regenerate with --overrides, then deploy.")
    else:
        print("Spec is review-complete and ready for deployment.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
