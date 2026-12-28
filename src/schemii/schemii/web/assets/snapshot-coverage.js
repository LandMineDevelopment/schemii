// Native inspectors return stable identifiers. Describe the missing coverage
// and where to inspect it without exposing an internal code as an instruction.
export const coverageWarnings = new Map([
  ["virtual_table_uninspected", "The virtual table was not inspected."],
  ["possible_shadow_table", "This may be a shadow table managed by SQLite."],
  ["view_columns_unavailable", "The view's columns could not be inspected."],
  ["table_flags_unavailable", "SQLite table options are missing."],
  ["unresolved_foreign_key", "A foreign key could not be resolved."],
  ["internal_table", "SQLite manages this internal table."],
  ["table_constraints_in_sql", "Some table constraints appear only in the CREATE TABLE statement. Select the table in Explorer and expand Native SQL · read only."],
  ["generated_expression_in_sql", "For generated column expressions, open the table’s Native SQL."],
  ["partial_predicate_in_sql", "For the partial index condition, open the index’s Native SQL."],
  ["index_expression_in_sql", "For indexed expressions, open the index’s Native SQL."],
  ["trigger_dependencies_in_sql", "Check the trigger’s Native SQL for references to other objects."],
  ["view_dependencies_in_sql", "Check the view’s Native SQL for references to other objects."],
]);
