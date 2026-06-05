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

1. Identify the model input from the user prompt, tagged files, current workspace, or nearby `.SemanticModel`, `.pbip`, `.bim`, `.json`, `.pbix`, or `database.json` (Tabular Editor folder) files.
2. Choose the correct ingestion path:
   - `.SemanticModel` / PBIP / TMDL folder: run the converter with `--tmdl-dir`.
   - Tabular Editor "Save to Folder" (directory containing `database.json` + `tables/`): run with `--te-folder`.
   - TOM/TMSL/model.bim JSON: run with `--model-json`.
   - PBIX: try `--pbix`; if `pbi-tools` is unavailable, tell the user to save as PBIP and continue only if a PBIP path is available.
   - Live Fabric/XMLA: use `fabric_semantic_link_inventory.py` if semantic-link context is available; otherwise generate clear instructions for exporting TOM/TMSL JSON.
3. Create an output directory automatically, usually near the model or under the session workspace if the source should not be modified.
4. Run the helper scripts yourself. Do **not** make the user run them manually unless they ask for commands.
5. Read `ontology_review.md`, `ontology_spec.json`, and `overrides.template.json`.
6. Apply obvious safe overrides yourself when the model is unambiguous; otherwise present the specific relationship/entity review items that require business judgment.
7. **Apply naming conventions** (see Naming Conventions section below) to entities and relationships before finalizing.
8. **Generate `ontology_mapping.xlsx`** in the output directory with three tabs (Entities, Attributes, Relationships) — see Output Files section.
9. Regenerate with reviewed overrides when possible.
10. Only deploy to Fabric if the user supplied workspace and lakehouse IDs or explicitly asks for deployment. Deployment must default to non-destructive behavior; use `--replace` only when explicitly requested.

Default output files:

- `semantic_model_inventory.json` captures tables, columns, measures, calculated objects, partitions, and relationships.
- `ontology_spec.json` is the normalized ontology draft.
- `ontology_mapping.xlsx` is the human-readable reference with three tabs: Entities (with descriptions), Attributes (with display names and business definitions from data dictionary), Relationships (with join columns). This is the primary artifact for stakeholder review.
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
| Tabular Editor "Save to Folder" | Primary | Parse with `--te-folder ...` (directory containing `database.json` and `tables/`) |
| PBIX | Supported via extraction | Use `--pbix ...`; requires `pbi-tools` or save the PBIX as PBIP in Power BI Desktop |
| XMLA / live Fabric model | Supported via inventory export | Run `scripts\fabric_semantic_link_inventory.py` in Fabric or an authenticated semantic-link environment, then pass `--inventory ...` |

## Data Dictionary Enrichment

If a `data_dictionary.yaml` file exists near the model source (in a `docs/` subfolder, same directory, or parent), the skill will **automatically** merge business definitions into ontology attributes. No extra flags required.

To explicitly specify a dictionary path:
```powershell
python scripts\semantic_model_to_ontology.py --te-folder ... --output-dir ... --data-dictionary path\to\data_dictionary.yaml
```

Expected YAML format:
```yaml
metrics:
- name: "Column Name"
  alternate_names: ["Alias1", "Alias2"]
  business_definition: "Clear business definition of this column."
  owning_team: "Team Name"
  last_validated: "2025-01-15"
```

The enrichment adds a `description` field (and optional `alternate_names`) to each matching attribute in the ontology spec. This improves discoverability and helps downstream consumers understand entity properties.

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

## Naming Conventions

Ontology names must satisfy `[a-zA-Z][a-zA-Z0-9_]*` (no spaces or special chars). However, names should be chosen for **agent readability** — an AI data agent will use these names to navigate the graph and answer business questions.

### Entity Naming Rules

1. **Use concise business nouns**, not technical source table names.
   - ✅ `Store`, `OrderLine`, `Inventory`, `Budget`
   - ❌ `StoreMaster`, `ConsumerOrderLine`, `InventoryOnHand`, `FinancialBudget`

2. **Drop suffixes like "Master", "Dim", "Fact", "Table"** — these are data warehouse conventions that add no semantic value to an agent.

3. **Use PascalCase** for multi-word entities: `ProductDetail`, `StoreTraffic`, `ReservedInventory`.

4. **Abbreviations are acceptable only if universally understood** in the business domain. Avoid internal jargon that an agent wouldn't know (e.g., "GA" for General Availability → use `ProductAvailability`).

### Relationship Naming Rules

1. **Relationships should read as natural verb phrases** from source to target:
   - ✅ `sold_at_store` (OrderLine → Store)
   - ✅ `inventory_of_product` (Inventory → Product)
   - ❌ `is_for_product`, `ga_for_product`, `po_for_store`

2. **Avoid cryptic abbreviations** in relationship names:
   - ❌ `ga_on_date`, `po_for_season`
   - ✅ `availability_on_date`, `purchase_order_in_season`

3. **Use snake_case** for all relationship names.

4. **Pattern for fact-to-dimension relationships:**
   - Time joins: `{fact}_on_date` or `sold_on_date`, `recorded_on_date`
   - Store joins: `{fact}_at_store` or `sold_at_store`, `inventory_at_store`
   - Product joins: `{fact}_of_product` or `has_product`, `inventory_of_product`
   - Season joins: `{fact}_in_season` or `in_season`

5. **When multiple relationships exist from the same entity to the same target**, disambiguate with the business context:
   - `sold_at_store` vs `fulfilled_at_store` (both OrderLine → Store)
   - `sold_on_date` vs `fulfilled_on_date` (both OrderLine → Calendar)

### Attribute Display Names and Descriptions

1. **Property `name` MUST match the physical source column name.** The Graph engine binds properties to columns by name. Using a different name (e.g., `Brand` instead of `brand_desc`) causes Graph population to silently fail.
2. **Set `display_name`** as a separate metadata field with the human-readable name (underscores, no spaces). Use for documentation, xlsx mapping, and agent instructions. The Fabric API currently ignores `displayName` on properties.
3. **Set `description`** from the data dictionary's `business_definition` field when available. This is critical for agent comprehension — without it, an agent won't know what cryptic column names like `fiscal_yr` or `cust_seg` mean.
4. **If a data dictionary exists** near the model source, auto-merge descriptions into the ontology spec.
5. **Do NOT use abbreviations or cryptic column names as display names.** Translate them:
   - ❌ `inv_type_cd`, `avail_qty`, `cust_offense_desc`, `sub_concept_desc`
   - ✅ `Inventory_Type`, `Available_Quantity`, `Customer_Offense`, `Sub_Concept`

## Ontology Mapping Excel Generation

After finalizing the ontology spec, generate `ontology_mapping.xlsx` with three tabs:

### Tab 1: Entities
| Column | Content |
|--------|---------|
| Entity Name | PascalCase entity name |
| Source Table | Physical lakehouse table name |
| Description | 1-2 sentence business description |
| Key Column | The entity's declared key |
| Attributes | Count of attributes |
| Relationships | Count of relationships (as source or target) |

### Tab 2: Attributes
| Column | Content |
|--------|---------|
| Entity | Parent entity name |
| Source Column | Physical column name in lakehouse |
| Display Name | Human-readable name (from data dictionary or title-cased) |
| Description | Business definition (from data dictionary) |
| Value Type | String, BigInt, Double, Boolean, DateTime |
| Is Key | "Yes" if this is the entity key |

### Tab 3: Relationships
| Column | Content |
|--------|---------|
| Relationship Name | snake_case verb phrase |
| Source Entity | Entity with FK column |
| Target Entity | Dimension entity being joined to |
| Source Key Column | FK column on source |
| Target Key Column | Target entity's key column |

Format: Blue headers, auto-filters, frozen header row, auto-sized columns.

## Graph Population Constraints (Critical — Learned from Production Failures)

The Fabric ontology API will **accept** an invalid spec without error, but the Knowledge Graph will **silently fail** (status: "Canceled") if any of these rules are violated. There is no error message — debugging requires binary-search isolation of the offending component.

### Entity Key Rules

1. **Entity keys must be physically `String` or `BigInt` type in the lakehouse.**
   - `DateTime` columns as keys → Graph cancels silently.
   - `Decimal`/`Double` columns as keys → Graph cancels silently.
   - **Workaround:** Add a derived string column (e.g., `calendar_date_key = date_format(calendar_date, "yyyy-MM-dd")`) and use that as the entity key.

2. **Every entity must have exactly one key column** declared both as a `key_columns` entry and as an attribute with `is_key: true`.

3. **The key column must exist as a physical column in the Delta table** — it cannot be a calculated/virtual column.

### Relationship Rules

4. **`target_key_columns` MUST reference the target entity's declared key column.**
   - TMDL `from_columns` is the FK on the fact table, NOT the target's key.
   - Example: If `Product` entity has key `product_id`, and `OrderLine` has FK column `product_id` joining to it, then:
     - `source_key_columns: ["product_id"]` (the FK on OrderLine)
     - `target_key_columns: ["product_id"]` (the key on Product)
   - ❌ Using a non-key column as `target_key_columns` → Graph cancels silently.

5. **All columns referenced in relationships must be declared as entity attributes.**
   - If `source_key_columns: ["store_id"]` but `store_id` is not in the source entity's attribute list → Graph cancels silently.

6. **Source and target column names should ideally match.**
   - Different column names across the join (e.g., `fulfillment_store_id → store_id`) are risky and may cause intermittent failures.
   - **Workaround:** Add a column to the source table matching the target's key name (e.g., add `store_id` as a copy of `fulfillment_store_id`).

7. **Do NOT join to non-key columns on the target entity.**
   - Example: `Store` entity has key `store_id`. Joining via `store_uuid` or `location_cd` → Graph cancels silently, even if those columns exist on the Store entity.

### Lakehouse Requirements

8. **Schema-enabled lakehouses are NOT supported for Graph population.** The lakehouse must NOT have schemas enabled (tables must be in default schema).

9. **Graph failures are often transient.** The same valid spec can fail then succeed on retry (race conditions/throttling in the Graph engine). Always retry once before debugging the spec.

### Corrected Relationship Key Column Logic

The TMDL relationship metadata maps as follows to ontology relationships:

```
TMDL Relationship:
  from_table: OrderLine              (fact/many-side)
  from_columns: [product_id]         (FK column on fact)
  to_table: Product                  (dimension/one-side)
  to_columns: [product_id]           (PK column on dimension)

Correct Ontology Relationship:
  source_entity: OrderLine
  target_entity: Product
  source_key_columns: [product_id]   ← the FK on the source entity
  target_key_columns: [product_id]   ← MUST be target entity's key
```

**Common mistake:** Using the source entity's key as `source_key_columns` and the TMDL FK column as `target_key_columns`. This is backwards — the target key must always be the target entity's declared key.

## Lakehouse Table Preparation (Pre-Deployment Step)

When the semantic model's physical lakehouse columns don't satisfy the Graph constraints above, Copilot should generate a **Fix-Ontology-Columns notebook** as part of the output. This notebook runs PySpark to add derived columns before deployment.

### When to Generate the Fix Notebook

Generate this notebook if ANY of these conditions are detected:

1. **Entity key is DateTime type** → Add a string-formatted key column
2. **Entity key is Decimal/Double type** → Add a string-cast key column  
3. **Relationship FK column name differs from target key name** → Add a renamed copy column
4. **FK column does not exist on the source table** → Add a copy/derived column

### Fix Notebook Template

The generated notebook should follow this pattern:

```python
# Cell 1: Configuration
lakehouse_name = "myLakehouse"
base = f"abfss://{lakehouse_name}@onelake.dfs.fabric.microsoft.com/{lakehouse_name}.Lakehouse/Tables"

# Cell 2+: One cell per fix, clearly documented
from pyspark.sql import functions as F

# Fix: calendar entity key (DateTime → String)
df = spark.read.format("delta").load(f"{base}/calendar")
df = df.withColumn("calendar_date_key", F.date_format("calendar_date", "yyyy-MM-dd"))
df.write.format("delta").mode("overwrite").option("overwriteSchema", "true").save(f"{base}/calendar")

# Fix: Add matching FK column for cross-entity join
df = spark.read.format("delta").load(f"{base}/order_line")
df = df.withColumn("store_id", F.col("fulfillment_store_id"))  # Match Store entity key name
df.write.format("delta").mode("overwrite").option("overwriteSchema", "true").save(f"{base}/order_line")
```

### Output File

Save as `Fix-Ontology-Columns.ipynb` in the output directory alongside the ontology spec. Include a markdown cell header explaining:
- Why each fix is needed (Graph constraint reference)
- Which entity/relationship it enables
- That this must run BEFORE deploying the ontology

## Output Quality Checklist

Before deploying, confirm:

- Every included entity has a key column and display column.
- **Every entity key is physically String or BigInt in the lakehouse** (not DateTime, Decimal, or Double).
- Hidden, calculated, or disconnected tables were either intentionally excluded or explicitly included with overrides.
- Each relationship reads naturally as a business sentence.
- **Every relationship's `target_key_columns` matches the target entity's declared key.**
- **Every column referenced in a relationship is declared as an attribute in its entity.**
- **Source and target key column names match** (or a fix notebook adds the matching column).
- Role-playing dimensions have distinct relationship names, such as `RouteOriginTerminal` and `RouteDestinationTerminal`.
- Inactive relationships were reviewed rather than dropped.
- The deployment target lakehouse item ID matches the physical tables in the model bindings.
- **The lakehouse does NOT have schemas enabled** (required for Graph population).

## Debugging Graph Population Failures

If the Graph shows "Canceled" after deployment with no error:

1. **Retry once** — transient failures are common (race conditions in Graph engine).
2. **Remove all relationships, keep entities** → deploy. If Graph populates, the issue is in relationships.
3. **Binary search relationships** — add half, deploy, check. Narrow to the offending relationship.
4. **For each failing relationship, verify:**
   - Both columns exist as attributes in their respective entities
   - `target_key_columns` matches the target entity's `key_columns`
   - Column names match between source and target
   - Physical column types are String/BigInt (not DateTime/Decimal)
5. **If entities alone fail**, check entity key column physical types in the lakehouse.
