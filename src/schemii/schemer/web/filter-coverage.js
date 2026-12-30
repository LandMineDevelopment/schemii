import { element } from '#common/dom.js';
import { selectedAlternative } from './dashboard-refresh.js';

// Only correlate the plan with this report's public prompts. A rule can be
// required on a single tile even when its dashboard switch is off.
function promptEffect(prompt, scope, selection) {
  if (!['required', 'optional'].includes(prompt.requirement)
    || typeof prompt.applied !== 'boolean'
    || !Array.isArray(prompt.appliedInputIds) || !Array.isArray(prompt.unusedInputIds)) return null;
  const alternative = selectedAlternative(scope, selection);
  const names = new Map(alternative?.inputs.map(input => [input.id, input.label || 'Input']));
  const used = prompt.appliedInputIds, unused = prompt.unusedInputIds;
  if ([...used, ...unused].some(id => !names.has(id)) || !prompt.applied && used.length) return null;
  const requirement = prompt.requirement === 'optional' ? 'optional'
    : scope.requirement === 'optional' ? 'required here' : 'required';
  const describe = ids => ids.map(id => names.get(id)).join(', ');
  const parts = [(scope.label || 'Filter') + ' (' + requirement + ')'];
  if (used.length) parts.push('Applied ' + describe(used));
  else parts.push(prompt.applied ? 'Applied' : 'Not applied');
  if (unused.length) parts.push('Unused: ' + describe(unused));
  return parts.join(' · ');
}

export function tileCoverage(cache, scopes, selections) {
  if (!cache) return { status: 'Not run' };
  if (cache.failure || cache.error) return { status: 'Filter details unavailable. Refresh to check again.' };
  if (cache.loading) return { status: 'Checking filters…' };
  const coverage = cache.plan?.filterCoverage;
  const unknown = { status: 'Filter details unavailable' };
  if (!cache.complete && !cache.limitReached || typeof coverage?.policyApplied !== 'boolean'
    || !Array.isArray(coverage.prompts)) return unknown;
  const effects = [], seen = new Set(), forced = [];
  for (const prompt of coverage.prompts) {
    const scope = scopes.find(item => item.id === prompt?.scopeId);
    if (!scope || seen.has(scope.id)) return unknown;
    const effect = promptEffect(prompt, scope, selections[scope.id]);
    if (!effect) return unknown;
    seen.add(scope.id);
    effects.push(effect);
    if (scope.requirement === 'optional' && !selections[scope.id]?.active
      && prompt.requirement === 'required' && prompt.applied) forced.push(scope.label || 'Optional filter');
  }
  if (scopes.some(scope => !seen.has(scope.id)
    && (scope.requirement !== 'optional' || selections[scope.id]?.active))) return unknown;
  if (!effects.length && !coverage.policyApplied) effects.push('No dashboard or fixed filters applied');
  return { effects, forced, policy: coverage.policyApplied, empty: cache.complete && !cache.limitReached && !cache.rows.length };
}

export function renderCoverage(list, summary, dashboard, scopes, caches, dirty) {
  const { tiles, selections } = dashboard;
  if (dirty || !tiles.length) {
    list.replaceChildren(element('p', { className: 'hint', text: !tiles.length
      ? 'No tiles to check yet.' : 'Apply your changes to check each tile.' }));
    summary.textContent = '';
    return;
  }
  let policy = 0, unknown = 0;
  const forced = new Set();
  const rows = tiles.map(tile => {
    const info = tileCoverage(caches.get(tile.id), scopes, selections);
    if (info.status) unknown++;
    if (info.policy) policy++;
    for (const name of info.forced || []) forced.add(name);
    const title = element('dt', { text: tile.title });
    if (info.policy) title.append(element('span', { className: 'hint', text: 'Required or fixed filters applied' }));
    const lines = (info.effects || []).map(text => element('span', { text }));
    if (info.status || info.empty) lines.push(element('span', { className: 'hint', text: info.status || 'No matching rows' }));
    const time = tile.timeAnalysis;
    if (time?.timezone) lines.push(element('span', { className: 'hint',
      text: 'Grouped by ' + time.granularity + ' · ' + time.timezone + ' for zoned timestamps' }));
    return element('div', {}, [title, element('dd', {}, lines)]);
  });
  list.replaceChildren(element('dl', {}, rows));
  const count = n => n + (n === 1 ? ' tile' : ' tiles');
  const details = [];
  if (policy) details.push('Required or fixed filters on ' + count(policy));
  if (forced.size) details.push(forced.size === 1 ? [...forced][0] + ' applies even when off'
    : forced.size + ' optional filters apply even when off');
  if (unknown) details.push('Filters unverified on ' + count(unknown));
  const text = details.join(' · ');
  if (summary.textContent !== text) summary.textContent = text;
}
