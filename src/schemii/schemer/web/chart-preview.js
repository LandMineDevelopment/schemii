/** Bound chart DOM work independently from the downloaded result cache. */
export function chartPreview(tile, result, markLimit = 2000) {
  if (['detail', 'aggregate', 'kpi'].includes(tile.kind)) return result;
  const perGroup = tile.kind === 'donut' ? 1 : Math.max(1, tile.measures.length);
  const maxGroups = Math.max(1, Math.floor(markLimit / perGroup));
  return result.rows.length > maxGroups ? { ...result, rows: result.rows.slice(0, maxGroups), visualTruncated: true, cachedRows: result.rows.length, markLimit } : result;
}

// The query orders the entire projection before streaming. Regrouping bars or
// changing the displayed measure only affects how that prefix is drawn.
export function chartNotice(kind, result, canExport) {
  const { visualTruncated, limitReached, reason, error, loading, hasMore } = result;
  if (!visualTruncated && !limitReached && !error && !loading && !hasMore) return '';
  const shown = result.rows.length.toLocaleString();
  const parts = [visualTruncated
    ? `Chart shows the first ${shown} of ${result.cachedRows.toLocaleString()} cached groups (${result.markLimit.toLocaleString()}-mark limit).`
    : `Showing the first ${shown} ${result.rows.length === 1 ? 'group' : 'groups'}.`];
  if (limitReached) {
    const source = reason === 'browser_budget' ? 'Browser cache' : reason === 'database_limit' ? 'Database' : 'Server preview';
    parts.push(`${source} limit reached. Results are incomplete.`);
  } else if (error) parts.push('Preview interrupted.');
  else if (loading || hasMore) parts.push('Loading more groups…');
  parts.push('The query sorts by each column from left to right, ascending with nulls last.');
  if (kind === 'donut') parts.push('Percentages use only the displayed groups.');
  if (canExport) parts.push('“Download full results” runs a fresh query.');
  return parts.join(' ');
}
