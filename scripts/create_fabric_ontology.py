"""Deploy a generated ontology spec to Microsoft Fabric."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from semantic_model_to_ontology import build_definition_parts, load_json, ontology_type_from_model_type


def get_spark_schema(spec: dict[str, Any], workspace_name: str | None, lakehouse_name: str | None) -> dict[str, dict[str, str]]:
    try:
        spark_obj = globals()["spark"]
    except KeyError as exc:
        raise RuntimeError("--schema-source spark requires running inside a Spark/Fabric notebook session") from exc

    schema_by_table: dict[str, dict[str, str]] = {}
    for entity in spec.get("entities", []):
        source_table = entity["source_table_name"]
        candidates = [source_table]
        if lakehouse_name:
            candidates.append(f"{lakehouse_name}.{source_table}")
        if workspace_name and lakehouse_name:
            candidates.append(f"{workspace_name}.{lakehouse_name}.{source_table}")

        last_error: Exception | None = None
        spark_table = None
        for candidate in candidates:
            try:
                spark_table = spark_obj.table(candidate)
                break
            except Exception as error:  # Spark table resolution errors are provider-specific.
                last_error = error
        if spark_table is None:
            raise RuntimeError(f"Could not resolve Spark table for {source_table!r}: {last_error}")

        schema_by_table[source_table] = {}
        for field in spark_table.schema.fields:
            ontology_type, _ = ontology_type_from_model_type(field.dataType.simpleString())
            schema_by_table[source_table][field.name] = ontology_type
    return schema_by_table


def poll_operation(client: Any, response: Any) -> dict[str, Any] | None:
    if response.status_code == 201:
        return response.json()
    if response.status_code != 202:
        response.raise_for_status()

    operation_url = (
        response.headers.get("Operation-Location")
        or response.headers.get("operation-location")
        or response.headers.get("Location")
        or response.headers.get("location")
    )
    operation_id = response.headers.get("x-ms-operation-id")
    retry_after = int(response.headers.get("Retry-After", "30"))

    while True:
        time.sleep(retry_after)
        if operation_url:
            poll = client.get(operation_url)
        elif operation_id:
            poll = client.get(f"v1/operations/{operation_id}")
        else:
            return None
        poll.raise_for_status()
        body = poll.json()
        status = str(body.get("status", "")).lower()
        print(f"  Operation status: {body.get('status')}")
        if status == "succeeded":
            if operation_id:
                result = client.get(f"v1/operations/{operation_id}/result")
                if result.status_code == 200:
                    return result.json()
            return body
        if status in {"failed", "cancelled", "canceled"}:
            raise RuntimeError(f"Ontology operation {status}: {json.dumps(body, indent=2)}")


def deploy_ontology(args: argparse.Namespace) -> None:
    import sempy.fabric as fabric

    spec = load_json(Path(args.spec))
    schema_by_table = None
    if args.schema_source == "spark":
        schema_by_table = get_spark_schema(spec, args.workspace_name, args.lakehouse_name)

    parts = build_definition_parts(
        spec,
        workspace_id=args.workspace_id,
        item_id=args.lakehouse_id,
        schema_by_table=schema_by_table,
        allow_unreviewed=args.allow_unreviewed,
        inline_base64=True,
    )
    ontology_name = args.ontology_name or spec["ontology_name"]
    client = fabric.FabricRestClient()

    existing_resp = client.get(f"v1/workspaces/{args.workspace_id}/ontologies")
    existing_resp.raise_for_status()
    existing = next(
        (item for item in existing_resp.json().get("value", []) if item.get("displayName") == ontology_name),
        None,
    )
    if existing and not args.replace:
        raise RuntimeError(
            f"Ontology {ontology_name!r} already exists with id {existing['id']}. "
            "Use --replace to delete and recreate it."
        )
    if existing and args.replace:
        print(f"Deleting existing ontology {ontology_name!r} ({existing['id']})...")
        delete_resp = client.delete(f"v1/workspaces/{args.workspace_id}/ontologies/{existing['id']}")
        delete_resp.raise_for_status()
        time.sleep(args.replace_wait_seconds)

    payload = {
        "displayName": ontology_name,
        "description": args.description or f"Ontology generated from semantic model {spec.get('model_name')}.",
        "definition": {"parts": parts},
    }
    print(f"Creating ontology {ontology_name!r} with {len(parts)} definition parts...")
    create_resp = client.post(f"v1/workspaces/{args.workspace_id}/ontologies", json=payload)
    result = poll_operation(client, create_resp)
    if result and result.get("id"):
        print(f"Ontology created: {result['id']}")
    else:
        print("Ontology creation submitted successfully.")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create a Fabric ontology from ontology_spec.json.")
    parser.add_argument("--spec", required=True, help="Path to ontology_spec.json.")
    parser.add_argument("--workspace-id", required=True, help="Fabric workspace GUID.")
    parser.add_argument("--lakehouse-id", required=True, help="Lakehouse item GUID used for data bindings.")
    parser.add_argument("--ontology-name", help="Override ontology display name.")
    parser.add_argument("--description", help="Ontology description.")
    parser.add_argument("--replace", action="store_true", help="Delete and recreate an existing ontology with the same name.")
    parser.add_argument("--replace-wait-seconds", type=int, default=30, help="Wait after deleting an existing ontology.")
    parser.add_argument("--allow-unreviewed", action="store_true", help="Allow deployment with unreviewed entity/relationship decisions.")
    parser.add_argument(
        "--schema-source",
        choices=("spec", "spark"),
        default="spec",
        help="Use spec data types or overlay Spark runtime table schemas before deployment.",
    )
    parser.add_argument("--workspace-name", help="Spark workspace name for --schema-source spark.")
    parser.add_argument("--lakehouse-name", help="Spark lakehouse name for --schema-source spark.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    deploy_ontology(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
