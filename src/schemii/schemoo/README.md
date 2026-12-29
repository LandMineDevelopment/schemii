# Schemoo semantic models

In `/schemoo`, select **Open models** to open a saved model or create one.
Each model uses one saved connection and one schema. Multiple models can
share a source without copying credentials or requiring a design workspace.
`/schemoo?model=<id>` opens one private model.

## Model sources and permissions

With `schemoo:access`, you can use a personal PostgreSQL connection or a
managed profile. For a managed profile, the same [role](../../../docs/accounts-and-roles.md)
must grant `schemoo:access` and **App tools** on the profile. File profiles also require
**Analytics** on that grant. App tools give direct access to the whole file.
For dashboard-only viewers, leave App tools off. Grant Schemer viewing, the
dashboard and its matching connection in one role, including Analytics for
files. Drill-through and CSV export have separate dashboard permissions.

All three adapters support model previews, dashboard queries, drill-through
and CSV export. Schemoo and Schemer read the source without changing it,
even on a working copy.

| Source | Objects in the model picker | Calendar fields | Preview plan tools |
| --- | --- | --- | --- |
| PostgreSQL | Tables, views and materialized views in the selected schema | `date`, timestamps with or without a time zone | **Explain**, **Run & Analyze** |
| SQLite [snapshot](../../../docs/sqlite-snapshots.md) or [working copy](../../../docs/sqlite-writable.md) | Browsable tables in `main` | Declared date or timestamp columns with ISO values | **Explain** |
| [Read-only DuckDB file](../../../docs/duckdb.md) on an isolated instance | Ordinary tables in `main` | `DATE`, `TIMESTAMP`, `TIMESTAMP_S`, `TIMESTAMP_MS` | None |

Managed PostgreSQL discovery and previews use the profile's database identity.
Column privileges and row-level security apply. The DuckDB reader rejects
files containing user views or unsupported types such as `TIMESTAMPTZ`.

SQLite calendar grouping uses the column declaration. Dates in generic
`TEXT` columns stay text. Timestamps require seconds and accept up to six
fractional digits.

- Use `DATE` or `ISO_DATE` for values like `2026-01-01`.
- Use `DATETIME`, `TIMESTAMP`, `TIMESTAMP WITHOUT TIME ZONE` or `ISO_DATETIME`
  for local values like `2026-01-01T09:30:00`.
- Use `TIMESTAMPTZ`, `TIMESTAMP WITH TIME ZONE` or `ISO_DATETIME_UTC` for
  instants. Supply UTC values ending in `Z` or `+00:00`. Other offsets fail.

## Saved models and API

The server persists current definitions, independent canvas layout, and Explore
inputs in `schemoo.models` in the metadata database. Each has its own optimistic
revision. Saves reject stale revisions rather than overwrite another tab. There
is no retained model-version history or result-row storage. Browser prototype
drafts can be explicitly imported; import does not delete the old browser copy.

The copy icon beside a model in the model picker duplicates its saved definition
(including aliases, filters, and calculations), layout, working preview, and saved
previews atomically. Save pending edits first. Copies have independent model and
preview records, reuse the same owned connection, and contain no chats, credentials,
or query results. Existing model limits apply; stale source revisions require a
refresh instead of silently copying an unexpected version.

`catalog.py` resolves owner-authorized live sources. `models.py` defines bounded
contracts, `store.py` owns memory/PostgreSQL adapters and connection dependencies,
and `service.py` composes saved rules with Explore requests before compilation.
The application composes Schemoo's migration package into the existing metadata
migration history. Connection deletion/retargeting respects model dependencies.

API routes under `/api/v1/schemoo`:

- `GET /catalog?connection_id=...&namespace=...`: refresh schema and seed layout.
- `GET/POST /models`, `GET/PUT/DELETE /models/{id}`: owner-scoped model lifecycle.
- `POST /models/{id}/duplicate`: independent saved copy with a new name and checks
  against the source definition, layout, and Explore revisions.
- `PATCH /models/{id}`: atomic, revision-checked node/edge/scope upserts and removals
  by stable ID, plus name/root and field exposure changes. Each definition write
  validates the bindings and updates the source dependencies on the server.
- `PUT /models/{id}/layout` and `/explore`: separately revisioned presentation/input state.
- `POST /models/{id}/validate`: diagnose unsaved author rules without execution.
- `POST /models/{id}/plan`: compile saved rules plus Explore selections.
- `POST /models/{id}/executions`: refresh live schema, revalidate, and reserve a managed read.
- `POST /models/{id}/parameter-values`: resolve saved parameter domain configuration and reserve a managed read.

Execution, cancellation, paging, result release and exports use the common
`/api/v1/common/query-executions/{id}` boundary and the existing Console runtime.
Machine-generated previews do not enter the user's saved SQL history. Rows remain
transient under the existing memory/session limits and receipt expiry policy.

The schema-only editing cache is bounded by `[schemoo] maximum_cached_catalogs`
and `catalog_refresh_seconds`. Preview execution always rechecks the live schema.
`[resources] maximum_models_per_user` bounds saved models; reaching it returns an
actionable error and records a privacy-safe metadata limit event.
`maximum_model_document_bytes` bounds each persisted definition, layout, or Explore
document (1 MiB by default). Model lists return summaries without loading all model
documents into memory.

## Named measures in the model API

Set `definition.measures` on model creation or replace the list on a revision-checked
model PUT. Omission keeps the current list. Send `[]` to clear it. Empty lists
are omitted from saved responses for older clients. Up to 100 measures share the
definition's byte limit. Keep each model-local ID stable when renaming a measure.
Its owner, source connection, database, namespace and revision come from the
saved model. Layout and Explore saves leave this revision alone.

For example, a measure on an order-line alias can refer to an order filter and
an order dimension through a many-to-one relationship.

```json
{
  "id": "sold",
  "label": "Units sold",
  "visibility": "visible",
  "input": {"table": "sale", "column": "quantity", "family": "integer"},
  "factKey": ["tenant", "line"],
  "aggregate": "sum",
  "dimensions": [{"table": "order", "column": "region"}],
  "requiredScopeIds": ["completed"],
  "timeField": {"table": "order", "column": "day"},
  "additivity": "additive",
  "units": "pieces",
  "displayFormat": "number"
}
```

`input.table` is the exact physical node ID. One fact is one complete, ordered,
nonnullable primary or unique key on that node. Its columns must be readable and
may stay hidden. Inputs, dimensions and date or timestamp fields must be exposed.
Every grouping path must preserve the fact grain. Required scope IDs refer to
matching filters with unconditional reach. Such a filter can be optional for
other queries. Scope predicates may use hidden columns. All definition writes
recheck these dependencies against the current authorized catalog.

Only sums and counts can declare additivity. Visibility (`visible` or `hidden`)
is a model setting and grants no access. The assistant cannot read or submit
measure definitions. Existing inline aggregate choices remain independent.

## Reading a saved measure

Use the existing Schemoo session and an owned model ID. Under
`/api/v1/schemoo/models/{id}`, `GET /measures` returns `modelId`, `modelRevision`,
`measures` and `scopes`. Add `?expected_revision=7` to require revision 7. Each
visible measure lists its fact alias and key count, grouping dimensions, units,
format and forced `requiredScopeIds`. Calculations include their operation,
operand IDs and shared dimensions. An empty list means there are no visible
definitions. A source that needs repair returns an error.

For the example above, send this JSON to `POST /executions` with the revision
returned by discovery. The same request works for a calculation ID.

```json
{"measure":{"id":"sold","modelRevision":7}}
```

The `201` response identifies the reserved read and the filters that applied.

```json
{
  "modelId":"model_0123456789abcdef0123456789abcdef",
  "measure":{"id":"sold","modelRevision":7},
  "effectiveScopes":[{"id":"completed","alternativeId":"only","requiredByMeasure":true}],
  "outputIndex":0,"rowLimit":100,"completeness":"single_aggregate",
  "executionUrl":"/api/v1/common/query-executions/cex_0123456789abcdef0123456789abcdef"
}
```

Optionally supply `dimensions` in output order, such as
`[{"table":"order","column":"region"}]`, and a `limit` of 1–100 rows. The
measure follows the grouping columns. Scope requirement, reach and matching
follow Explore. Forced scopes apply even when optional on the model. Each
`selections` entry activates a scope, for example
`{"period":{"alternativeId":"since","values":{"start":"2026-01-01"}}}`.
Omit `alternativeId` for the first alternative and omit values to use saved defaults.
Discovery describes input types, multiplicity and which values are required.

Poll `GET {executionUrl}` until it succeeds, fails or stops. On success, read
`GET {executionUrl}/results/{results[0].id}` and follow each `nextCursor` once
with `?cursor=...`. A missing page or any `truncated: true` prevents a claim of
completeness. After the last page, `unknown_at_limit` means grouped results
reaching `rowLimit` may omit groups even when the provider reported no truncation.
Use `DELETE {executionUrl}` to stop and DELETE the result URL to release it.
For Stop before the receipt arrives, reserve the POST method and full execution
path at `/api/v1/common/query-controls`, send the returned ID in `Query-Control`
and DELETE that control to stop. A changed model revision invalidates the
selection and retained read. Rediscover and review the new revision before retrying.

`GET /measures/manifest?expected_revision=7` returns the same public definitions
without the live model ID. Version 1 requires rebinding and revalidation. Bind
the aliases and inputs to the destination, restore private filter rules and
defaults, and validate the source, permissions and grain before use. The
manifest cannot execute a query or grant access. These consumer operations are
excluded from assistant actions because named measures remain owner-only.

### Routing a read to the file owner

When the session advertises `X-Schemii-Placement: 1`, first POST a selector to
`/api/v1/common/placements` for each request. For example, send
`{"purpose":"model.manifest","resource":"model_0123456789abcdef0123456789abcdef","item":"7"}`.
Use the model ID as `resource` and the positive decimal `expected_revision` as
`item`. It's required for `model.manifest` and optional for `model.measures`.
For `model.executions`, omit `item` and keep the revision in the execution body.

On `204`, send the original request directly. Otherwise use the returned
`reservation` once to POST to `/api/v1/common/operations/{reservation}/dispatch`.
Leave the body empty for GETs. For execution, send the original JSON and any
`Query-Control` header on dispatch. For status and pages use `retained.common.view`
and `retained.common.page` with the execution ID as `resource`. Pages take the
result ID as `item` and the encoded query string (without `?`) in the dispatch
`Query-Page` header. Send DELETE requests directly.

## Editing the model

Select **Choose tables and fields** to inspect the source before creating a
model. Search for tables or views and open the field count to select individual
columns. Small schemas start fully selected. If the visible schema exceeds 100
tables, 200 connections or 1,000 exposed fields, start with an empty selection.
Reopening keeps your selection. Use **Add table** or the column
checkboxes to extend it.

- **Imported foreign keys** can be single-column or composite. Both tables
  must be selected in the same schema, and the adapter must resolve every
  column pair in the visible catalog. A composite key is one connection.
  For example, `(tenant, order_id)` referencing `(tenant, id)` matches both
  tenant and order. Select the connection to inspect all pairs in declaration
  order. Its `relationshipId` binds the entire mapping.
- **Logical relationships** let you join tables without a database constraint.
  Choose **Connect** on the canvas or **Add logical relationship** under
  **Model**. Pick one compatible column on each side for an equality join.
  A `kind: logical` edge stores the `source` and `target` node IDs and one
  `sourceColumn` / `targetColumn` pair. Omit `relationshipId`. Saving the
  model leaves database constraints unchanged.

Self-references and multiple foreign keys between the same two tables start
disabled. Use **Create alias** to give a table distinct roles, then select a
connection and choose its **From object** and **To object** before enabling it.
The canvas marks cycles in red. Break each cycle before running a preview.
Cross-schema joins and custom SQL predicates are unsupported. The planner
checks catalog keys and column comparisons to determine whether a join can
multiply rows.

**Staffing example** replaces only the current unsaved editor draft with an explicit acyclic
example: distinct organization and certification roles, a required organization
tree scope, and a conditional time scope. Under **Explore**, browse for a parent
organization and choose an as-of date, a period, or unrestricted history. As-of
defaults to today's UTC date, resolved once per compilation. Time ranges use
inclusive boundaries and explicitly allow null end dates. This example is not
an automatic cycle-resolution algorithm or a validated production HR model.

In **Filters**, define scopes with named OR alternatives containing AND
conditions, typed parameters and defaults. In **Explore**, supply parameter
values and report filters.

- Required scopes always participate, even when their fields are unselected.
  Conditional scopes activate only for participating sources,
  including intermediate paths and report-filter dependencies.
- Matching rows is independent: require matching returned records or prefilter
  sources while keeping unmatched parents. Existing required scopes require
  matches and existing conditional scopes keep unmatched parents by default.
- Report filters either restrict returned rows or test for matching/nonmatching
  related records using EXISTS/NOT EXISTS. Conditions in one existence group
  must hold on the same related record; separate groups are independent.

Conditions can compare two physical columns on the same source/alias and row:
`{"table":"orders","column":"delivered_at","operator":"gt","compareColumn":"promised_at"}`.
Use `eq`, `ne`, `gt`, `gte`, `lt`, or `lte`; the existing column-type compatibility
rules reject comparisons requiring casts. A column operand cannot also supply a
literal value, parameter, domain lookup, or Today. Both columns must be exposed
for report filters. Model scopes and calculated-field conditions may use physical
source columns independently of report exposure. Standard SQL NULL semantics
apply; **Include NULL rows** continues to include NULLs in the left column only.
Optional scopes and named alternatives provide reusable comparison slicers.
Cross-source comparisons and filtering calculated outputs remain unsupported.

Schemoo owns this operand contract, its validation/compiler, and the reusable
filter editor and summaries. Schemer consumes those model controls for dashboard
slicers and tile filters. Schemii continues to own physical schema design; common
resources supply the existing selectors, UI primitives, and query execution.
Column comparisons reuse the authored-relationship type compatibility checks;
they do not add a second expression engine or a separate Schemer filter editor.

Select columns on the canvas, choose aggregates in Explore, inspect generated
SQL, and run a preview. Unneeded paths are omitted; no path guessing is used.

The catalog and query plan are server-derived from the live warehouse. The client
cannot replace saved model rules on an execution request or submit raw SQL.
The grid, viewport, DOM/HTTP utilities, icons and selectors live under `common`.
Rows are never put in browser storage or the metadata database.

Saved definitions include a bounded, schema-only `sourceContract` containing
the columns needed by model objects, keys, calculations, filter scopes and
parameter lookups. Aliases share physical evidence. Foreign keys retain their
ordered column pairs. An inferred parameter lookup stays bound to its original
source and label until the input is rebound, even if a new foreign key appears.
Older catalog baselines are readable and migrate on the next definition save.
Removed references stay repairable. Key, type and nullability changes require
review. Accepting a changed foreign key disables the affected connections.

### Query behavior and limits

- Unused objects can remain disconnected. The planner uses left joins by
  default and inner joins for paths that require a match. Recursive hierarchy
  queries, latest-revision selection and model publishing are unsupported.
  The organization example uses an existing hierarchy closure table.
- Model filters do not grant or restrict source access. Value browsing reads
  the chosen physical source independently of unpublished draft scopes.
- Direct `COUNT`, `SUM`, and `AVG` measures warn when explicitly selected joins
  may repeat their source records. An aggregate omits a `keep_unmatched` branch
  that only prefilters its own unselected rows. If another scope needs that
  alias and the join could multiply the measure, planning stops and identifies
  the path. A summary selected alongside detail can still repeat once per detail.
  `MIN`, `MAX`, and `COUNT DISTINCT` are invariant to repeated input values.
  Grouped summaries reject multiplying lookups and incompatible grains using
  catalog-proven uniqueness, but these safeguards do not validate business
  metric definitions.
- Schemoo previews return up to 100 rows. Use a Schemer tile for a full
  CSV export. Neither product materializes the results in the source.
- Source changes preserve saved models and surface missing references for repair.
  Incomplete models may be saved but cannot execute invalid queries. Renames are
  not guessed. Changes outside the saved dependencies leave a scoped model intact.

For a catalog change, open an owned model in a [manual QA lane](../../../testing/README.md),
refresh its source and preview a known result. Use only `./start.sh` to refresh the app.

## Model modules for Schemer

Schemer imports the following six Schemoo modules through `#model/`. The
browser resolves this prefix to `/schemoo-assets/` and Node resolves it to
[the same files](web/) through the repository’s package imports map.

| Module | Use in reports |
| --- | --- |
| [model-columns.js](web/model-columns.js) | Resolve fields, labels, calendar and numeric types, and aggregate choices. |
| [model-state.js](web/model-state.js) | Read the fields exposed by a model. |
| [filter-controls.js](web/filter-controls.js) | Render report filters and parameter inputs. |
| [editor-validation.js](web/editor-validation.js) | Show and clear validation feedback. |
| [select.js](web/select.js) | Create model pickers and dispose of them when the host changes. |
| [repetition.js](web/repetition.js) | Explain when joins can repeat values. |

Keep model editing, preview sessions and graph ownership in Schemoo.
Import shared interface controls directly from `#common/ui.js`.

## Model assistant

The chat toolbar button opens the model assistant. It uses the same sidecar,
provider accounts, credential expiry, and model discovery as Schemii; there is no
second AI process or copy of provider credentials. Save author changes before
asking the assistant to edit: its tools operate on server-saved models. An open
unsaved draft is preserved if an assistant action changes the saved model.

`ai_tools.py` is the product adapter. Its typed `schemoo_actions` batch tool covers
all model/catalog routes, layout and Explore updates, validation, compilation,
preview execution, parameter/domain browsing, and common query status, paging,
cancellation and release. It dispatches through existing API handlers, retaining
ownership checks, optimistic revisions and query limits. Model filters, aliases,
calculated sources and exposed fields use the existing model definition contract;
there is no separate AI representation or unrestricted SQL tool.

Each action independently supports **Disabled**, **Ask**, or **Automatic**.
Inspection/planning is automatic by default; mutations, query execution and row
access require approval. A batch needs one review, not one dialog per action.
Actions run sequentially, not as an atomic transaction across endpoints; a failure
stops subsequent actions. Changing permissions invalidates pending approval and
stops the current assistant turn. Both products use the common turn-scoped query
cancellation boundary to interrupt active PostgreSQL reads, result fetches and
SQL writes. Only a connection actively used by that owner/chat/turn is signalled;
cancelled snapshots are released and require an explicit rerun. Later statements
and undispatched commits are fenced. An already-committed change cannot be undone,
and a non-query action already dispatched may finish, but later actions and
disclosure of its results are stopped. PostgreSQL permissions
remain authoritative regardless of the assistant setting.

Schemoo's `conversations.py` owns its model-specific tool continuation, approvals,
streaming, cancellation and bounded transient context. `conversation_store.py`
owns its owner/product-scoped metadata persistence and retention. The provider
runtime, credentials, model discovery and tool-schema normalization remain in
`common/ai`; product-specific lifecycle code is not a second provider runtime.
New messages and approvals check current runtime/model availability before work
is admitted; an unavailable provider leaves a pending review untouched. The UI uses the shared
model-assistant component, controls/icons and Schemii's extracted safe Markdown
renderer. `/api/v1/schemoo/ai` exposes settings and chat lifecycle routes; account
setup continues through the common AI provider routes.

Chat retention, message/activity counts, document/context size, concurrency and
transient memory use the existing `[ai]` configuration. Schemoo applies
`maximum_chats_per_workspace` as a stricter total chat cap per owner across models,
so deleting models cannot leave an unbounded chat collection. Maintenance prunes
expired chats. Restarted in-flight turns are marked interrupted, never replayed.
Configured limit rejections in HTTP requests and background tool loops use the
common privacy-safe metadata limit journal, including sidecar capacity limits.
Entries contain limit names, numeric budgets and error codes, not prompts, SQL,
rows or provider diagnostics; the journal's existing retention/count caps apply.
Only messages, pending action definitions and small replayable receipts are
durable. Query rows, native tool transcripts and answers derived from rows remain
bounded memory only. After eviction, the conversation shows an explicit notice;
the assistant must rerun reads and warn that data may have changed. No result rows
are written to the metadata database.

Both products use `common/ai/context.py` to compact completed native tool groups
into bounded factual receipts when the working context fills up. Original user
requests, current authority, and pending tool approvals are not summarized. Old
model copies, arguments, provider signatures, and row samples are discarded;
receipts retain action outcomes and reference IDs, explicitly forbid repeating
completed mutations, and require reinspection of omitted evidence. Compaction is
in-memory only. The tool loop reserves one final response with tools disabled so
reaching the step budget still produces an explanation of completed and remaining
work. This ordinary workflow does not require a separate agent process.

When adding a Schemoo route, extend its assistant adapter or document why it is
excluded. Check the affected action in an owned model.

## Saved previews

The Preview inspector can save named query setups and switch between them and a
working preview. Records contain only `ExploreState`: starting object, ordered
outputs and measures, parameter selections, report filters, and preview limit.
They never contain result rows or copies of the catalog/model. Saving a preview
does not change model, layout, or working-explore revisions.

Owner-scoped CRUD lives at `/api/v1/schemoo/models/{model_id}/previews` (GET/POST)
and `.../{preview_id}` (PUT/DELETE). Updates and deletes require the preview's
own revision; trimmed, case-insensitive names are unique within a model. The
combined serialized preview records for a model share the existing
`maximum_model_document_bytes` ceiling. Deleting a model cascades to its previews.
The model picker and header use the same confirmation dialog and guarded deletion.
AI actions mirror these routes with independent permissions and compact receipts.

When opened, saved queries reconcile through the same source-catalog path as the
working model. Removed or no-longer-exposed outputs are pruned without adding new
columns or changing output order. Invalid predicates and starting objects remain
visible for repair, rather than silently broadening a query. The saved record is
updated only when explicitly saved. Switching away from edited named previews
asks before discarding query edits and preserves model/layout changes.

## Model filter navigation

Model rule authoring lives in the **Filters** inspector, opened by the shared
funnel toolbar icon or Filters tab. **Model** owns starting-table/relationship
configuration. Use **Explore** for parameter values and query-specific filters.
Table and summary inspectors link to potentially applicable rules (including
required model-wide rules) and can start a filter with their source preselected.
Selecting a rule highlights its bound model occurrences without moving the
viewport. The toolbar warning dot reflects structural authoring issues, not a
missing preview parameter value. Server validation remains authoritative.

## Calculated sources

Select a canvas table and choose **Add calculated source**. These are virtual
objects stored in the model definition, not physical tables or copied results.
The dialog prefills the selected table as the model connection. Fields have stable internal IDs and
author-facing labels; exposure and preview selections remain independent.

- **Row calculations** combine two numeric source columns using add, subtract,
  multiply or divide. They compile inline into SELECT, without another join.
  Division returns NULL for a zero divisor; nullable inputs retain SQL semantics.
- **Grouped summaries** separate the records being summarized (`source`), the
  columns defining each group (`groupBy`), and the report connection
  (`connection.target`, with explicit source/target column mappings). For example,
  group certification records by `personnel_id` and connect to Personnel's `id`.
  The target mapping must identify a complete primary/nonnullable unique key.
  Source-only metrics need no inner joins. Needed many-to-one lookups can precede
  grouping; a multiplying lookup is rejected. Missing groups yield zero counts
  and NULL for other metrics. Existing definitions without `connection` retain
  their original owner-rooted semantics when reopened or edited in place.
  Choose count, distinct count, sum, average, minimum or maximum as the input
  type allows. PostgreSQL also offers **Text list** with deterministic value
  ordering and optional distinct values.
- Unused derived sources and unused summary outputs are omitted from SQL.
  Required and conditional model filters apply inside summaries. Independent
  contributing branches or incompatible grains are rejected instead of silently
  multiplying values. Use a separate summary for each independent branch.
- Each output can have its own AND conditions, including null checks, fixed
  domain values, IN/NOT IN and dynamic Today (UTC) date comparisons. Aggregates
  compile them as `FILTER (WHERE ...)`; row arithmetic uses `CASE WHEN` and
  returns NULL for a nonmatch. Conditions do not restrict sibling outputs or
  remove connected report rows. A non-expired certification count can use
  `expiration_date >= Today` with explicit NULL acceptance. Add
  `effective_date <= Today` for currently valid certifications. Today is resolved
  once by the server per compilation, not persisted as a frozen date. Output
  conditions reference the grouping source or sources on that output's existing path;
  they cannot silently add a multiplying join. Use model filters for parameters
  that should affect all fields, rather than per-field fixed conditions.
- Nested calculations and filters/domain lookups on calculated fields remain
  unsupported. See [query behavior and limits](#query-behavior-and-limits)
  for how joins affect aggregates.

Create a separate demonstration against an existing `organization.public`
connection with `python dev/schemoo/derived-demo.py CONNECTION_ID`. It leaves
warehouse tables and existing models untouched. Its numeric calculation is an
illustrative minimum-pay × level expression, not a defined business metric.

### Independent filter reach, requirement, and row matching

A scope's `kind` controls evaluation reach: `required` always includes its source
paths; `conditional` evaluates only when its bound sources participate. The
separate `requirement` facet is `required` by default or `optional`. Optional
scopes have no query effect until Schemer exposes one and a selection explicitly sets `active: true`.
Schemer dashboard creators choose which optional scopes viewers may activate.
The separate
`rowBehavior` setting chooses `keep_unmatched` (prefilter sources before LEFT
JOIN, retaining unmatched parents) or `require_matching` (restrict returned rows
and exclude unmatched parents). A filter on the starting source always removes
nonmatching starting rows. In summary queries, a prefilter on an unselected
descendant does not turn a matching ancestor into returned detail. For example,
requiring an order line while prefiltering tags still returns one summary per
order. Matching model scopes on the same line alias must hold for one line.
Separate report existence groups may match different lines.
Selecting line IDs explicitly repeats the summary for each line. If
scopes must share an unselected alias that can repeat a summary, the planner
identifies the path and stops.

Existing models with absent/null `rowBehavior` retain their prior behavior:
required scopes require matches; conditional scopes keep unmatched parents.
The filter editor exposes all three choices and preserves row matching when reach
or requirement changes. Saved models and AI model edits use the same contract.

For closure hierarchies, a direct fact organization → hierarchy child connection
allows a required ancestor filter to compile as EXISTS without an intermediary
dimension join. Filter-only paths preserve fact grain. Selecting hierarchy fields
can return multiple ancestor rows and inflate totals. Keep the necessary date
predicates and separate role aliases when changing paths.

PostgreSQL `daterange` columns support the filter comparison **Contains date**
(`range_contains_date`). Bind a Date parameter with default `today` to generate
`active_range @> DATE 'YYYY-MM-DD'` using the date resolved on each run. Fixed
dates are also supported. The server validates the `daterange` source and date
value. Existing scope requirement, unmatched-row behavior, and AI model-edit
permissions apply. Adding a range filter does not create columns or indexes.
