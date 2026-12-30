const count = (n, unit) => n + ' ' + unit + (n === 1 ? '' : 's');

// A batch has one execution and Stop control, even when several tiles are
// still waiting for their rows. Count the request, never the preview's origin.
export function dashboardWork(tiles) {
  const pending = tiles.filter(tile => tile.request);
  if (pending.length) {
    const reads = new Set(), waiting = new Set();
    for (const tile of pending) (tile.reading ? reads : waiting).add(tile.request);
    return [
      reads.size && count(reads.size, 'source read') + ' active',
      waiting.size && count(waiting.size, 'request') + ' waiting',
      count(pending.length, 'tile') + ' left',
    ].filter(Boolean).join(' · ');
  }
  const scope = count(tiles.length, 'tile');
  if (tiles.every(tile => tile.state === 'Not run')) return scope;
  if (tiles.some(tile => tile.checking)) return 'Checking access for ' + scope;
  const reuse = tiles.some(tile => tile.source && !tile.previous);
  return 'Refresh queries ' + scope + (reuse ? ' · Expand uses cached rows' : '');
}

export function bindReadControls(status, refresh, stop) {
  // Use the same toolbar space for Stop, with a visible label on phones too.
  delete stop.dataset.uiIcon;
  stop.dataset.uiIconLeading = 'stop';
  stop.textContent = 'Stop';
  stop.setAttribute('aria-describedby', status.id);
  refresh.setAttribute('aria-describedby', status.id);
  return {
    running(active) {
      refresh.hidden = active;
      stop.hidden = !active;
    },
    describe(tiles, editable) {
      const text = (editable ? 'Editing · ' : 'View only · ') + dashboardWork(tiles);
      if (status.textContent !== text) status.textContent = text;
    },
  };
}
