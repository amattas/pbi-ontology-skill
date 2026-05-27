---
name: pbi-ontology
description: "Use this Copilot CLI skill when the user wants Copilot to convert a Power BI/Fabric semantic model into a Microsoft Fabric ontology or ontology generation script. Trigger when the user mentions Power BI semantic models, PBIP, TMDL, TOM/TMSL JSON, PBIX, XMLA endpoints, Fabric ontology generation, semantic model relationships, measures, calculated columns, or creating ontology deployment assets from BI models. Copilot should perform the conversion workflow; do not merely tell the user to run Python scripts unless they explicitly ask for manual commands."
---

# Power BI Semantic Model to Fabric Ontology

This is a **Copilot CLI skill**, not a standalone Python app. The Python files under `scripts\` are internal helper tools that Copilot should run while executing the skill.

Use this skill to turn a Power BI semantic model into reviewable Microsoft Fabric ontology assets and a deployment script. The workflow is intentionally review-gated: Copilot can infer a strong first draft, but relationship direction, business names, hidden/disconnected tables, and physical bindings must be reviewed before deployment.

## How Users Invoke This Skill

Users can invoke this skill directly or naturally:

```text
/pbi-ontology convert C:\Path\Sales.SemanticModel to a Fabric ontology
```

```text
Use the pbi-ontology skill to convert this PBIP semantic model into ontology assets: C:\Path\Sales.SemanticModel
```

```text
Use the pbi-ontology skill against this live Fabric semantic model and create a reviewed ontology generation script.
```

## Copilot Operating Procedure

When this skill is invoked, Copilot must own the workflow end-to-end:

1. Identify the model input from the user prompt, tagged files, current workspace, or nearby `.SemanticModel`, `.pbip`, `.bim`, `.json`, or `.pbix` files.
2. Choose the correct ingestion path:
   - `.SemanticModel` / PBIP / TMDL folder: run the converter with `--tmdl-dir`.
   - TOM/TMSL/model.bim JSON: run with `--model-json`.
   - PBIX: try `--pbix`; if `pbi-tools` is unavailable, tell the user to save as PBIP and continue only if a PBIP path is available.
   - Live Fabric/XMLA: use `fabric_semantic_link_inventory.py` if semantic-link context is available; otherwise generate clear instructions for exporting TOM/TMSL JSON.
3. Create an output directory automatically, usually near the model or under the session workspace if the source should not be modified.
4. Run the helper scripts yourself. Do **not** make the user run them manually unless they ask for commands.
5. Read `ontology_review.md`, `ontology_spec.json`, and `overrides.template.json`.
6. Apply obvious safe overrides yourself when the model is unambiguous; otherwise present the specific relationship/entity review items that require business judgment.
7. Regenerate with reviewed overrides when possible.
8. Only deploy to Fabric if the user supplied workspace and lakehouse IDs or explicitly asks for deployment. Deployment must default to non-destructive behavior; use `--replace` only when explicitly requested.

Default output files:

- `semantic_model_inventory.json` captures tables, columns, measures, calculated objects, partitions, and relationships.
- `ontology_spec.json` is the normalized ontology draft.
- `overrides.template.json` contains every entity and relationship decision that should be reviewed.
- `ontology_review.md` explains exclusions, warnings, measures, relationship direction candidates, inactive relationships, and ambiguous mappings.
- `ontology_parts.expanded.json` shows the Fabric ontology definition parts before base64 encoding.

## Internal Helper Commands

These commands are for Copilot to run as part of the skill workflow. They are not the primary user experience.

## Supported Inputs

| Input | Status | Workflow |
|---|---:|---|
| PBIP / `.SemanticModel` folder with TMDL | Primary | Parse directly with `scripts\semantic_model_to_ontology.py --tmdl-dir ...` |
| TMSL / TOM / `model.bim` JSON | Primary | Parse with `--model-json ...` |
| PBIX | Supported via extraction | Use `--pbix ...`; requires `pbi-tools` or save the PBIX as PBIP in Power BI Desktop |
| XMLA / live Fabric model | Supported via inventory export | Run `scripts\fabric_semantic_link_inventory.py` in Fabric or an authenticated semantic-link environment, then pass `--inventory ...` |

## Manual Fallback Workflow

If the user explicitly asks how to run the tools manually, provide this workflow:

1. **Extract or parse the model.**
   ```powershell
   python scripts\semantic_model_to_ontology.py `
     --tmdl-dir C:\Path\Sales.SemanticModel `
     --output-dir C:\Path\ontology-out `
     --ontology-name SalesOntology
   ```

2. **Review generated assets.**
   Open `ontology_review.md`, `ontology_spec.json`, and `overrides.template.json`.

3. **Create an overrides file.**
   Copy `overrides.template.json` to `overrides.json`, then mark reviewed decisions. At minimum, review every relationship:
   - Set a business relationship `name`.
   - Confirm `source_entity` and `target_entity`.
   - Confirm `context_table`, `source_key_columns`, and `target_key_columns`.
   - Set `"reviewed": true`.

4. **Regenerate with overrides.**
   ```powershell
   python scripts\semantic_model_to_ontology.py `
     --tmdl-dir C:\Path\Sales.SemanticModel `
     --output-dir C:\Path\ontology-out `
     --ontology-name SalesOntology `
     --overrides C:\Path\ontology-out\overrides.json
   ```

5. **Deploy only after review.**
   ```powershell
   python scripts\create_fabric_ontology.py `
     --spec C:\Path\ontology-out\ontology_spec.json `
     --workspace-id <WORKSPACE_GUID> `
     --lakehouse-id <LAKEHOUSE_GUID>
   ```

   Deployment refuses unreviewed relationship directions by default. Use `--allow-unreviewed` only for disposable exploration. Existing ontologies are not replaced unless `--replace` is explicitly supplied.

## XMLA / Live Model Workflow

For live semantic models, export metadata first:

```powershell
python scripts\fabric_semantic_link_inventory.py `
  --workspace "Finance Workspace" `
  --dataset "Sales Model" `
  --output C:\Path\sales_inventory.json

python scripts\semantic_model_to_ontology.py `
  --inventory C:\Path\sales_inventory.json `
  --output-dir C:\Path\ontology-out `
  --ontology-name SalesOntology
```

If semantic-link is unavailable, export TOM/TMSL JSON from XMLA tooling and use `--model-json`.

## Design Rules

- **Do not trust TMDL data types as the final schema.** Direct Lake models can store many physical dates/numbers as TMDL strings. The deployment script can overlay Spark/Fabric runtime schemas with `--schema-source spark`.
- **Do not silently choose ontology relationship direction.** TMDL relationship direction is join metadata, not business semantics. Generate candidates, require review, and preserve role-playing relationships separately.
- **Do not skip inactive relationships automatically.** Inactive Power BI relationships often represent role-playing dimensions and can be valid ontology edges.
- **Do not emit semantic model measures into ontology payloads unless Fabric ontology metric support is explicitly confirmed.** Capture measures in the inventory and review report for business context.
- **Do not copy M expressions into reports.** Partition expressions can contain server names or credentials; only resolved physical table hints should appear in generated review assets.
- **Prefer deterministic IDs.** Entity, property, and relationship IDs are stable hashes of business names, so regenerated assets are diffable.
- **Fail fast on binding mismatches.** The deployment script validates key columns, source columns, relationship context columns, and review state before calling Fabric APIs.

## Output Quality Checklist

Before deploying, confirm:

- Every included entity has a key column and display column.
- Hidden, calculated, or disconnected tables were either intentionally excluded or explicitly included with overrides.
- Each relationship reads naturally as a business sentence.
- Role-playing dimensions have distinct relationship names, such as `RouteOriginTerminal` and `RouteDestinationTerminal`.
- Inactive relationships were reviewed rather than dropped.
- The deployment target lakehouse item ID matches the physical tables in the model bindings.
