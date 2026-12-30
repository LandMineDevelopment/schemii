import { element } from '#common/dom.js';
import { confirmAction } from '#common/confirmation.js';
import { fieldLabel } from '#model/model-columns.js';
import { modelSelect } from '#model/select.js';
import { pivotMeasure, visibleMeasures } from './dashboard-state.js';
import { modelLink } from './metric-handoff.js';
import { runningTotalIssue, savedCalendarIssue } from './time-analysis.js';

// The saved definition stays in the author context. The tile owns only the
// reference, even while the model has moved on and the author is repairing it.
export function measurePicker(tile, model, catalog, selected, render, canOpenModel) {
  const pivot = tile.kind === 'pivot';
  const visible = visibleMeasures(model);
  const available = pivot ? visible.filter(pivotMeasure) : visible;
  if (!pivot && !available.length && !tile.measure) return null;
  const labels = available.map(item => item.label);
  const display = ({ id, label }) => labels.indexOf(label) === labels.lastIndexOf(label) && label !== 'Inline fields'
    ? label : `${label} · ${id}`;
  const choices = available.map(item => {
    const type = item.operation === 'ratio' ? 'Ratio' : 'Percent of total';
    return [item.id, item.operation ? `${display(item)} · ${type}` : display(item)];
  });
  if (!pivot) choices.unshift(['', 'Inline fields']);
  const stale = tile.measure && !selected;
  const picker = choices.length ? modelSelect('Saved measure', choices, stale ? null : selected?.id || '', choose) : null;
  const section = element('section', { className: 'field-section tile-measure' }, [
    element('h3', { text: `Saved measure · model v${model.revision}` }), picker,
  ]);
  const note = text => section.append(element('p', { className: 'hint', text }));
  if (pivot && !available.length) {
    note('No compatible measures. In Schemoo, allow at least two dimensions for a visible additive sum or count, or a non-additive average or distinct count.');
  } else if (stale) {
    picker.querySelector('input').placeholder = pivot ? 'Choose a saved measure' : 'Choose a measure or inline fields';
    const match = available.find(item => item.id === tile.measure.id);
    const hidden = [model.definition.measures, model.definition.calculations]
      .some(items => items?.some(item => item.id === tile.measure.id && item.visibility === 'hidden'));
    note(`Saved with model v${tile.measure.modelRevision}. ` + (match
      ? `Review “${display(match)}” and select it again to use this version.`
      : pivot ? 'The previous measure is unavailable for pivots. Choose another saved measure.'
      : hidden ? 'The previous measure is hidden. Choose another measure or switch to inline fields.'
      : 'The previous measure is no longer available.'));
  } else if (selected) {
    if (selected.operation) {
      const operand = id => display(available.find(item => item.id === id));
      const left = operand(selected.numeratorId), right = operand(selected.denominatorId);
      const grouped = tile.dimensions.length > 0;
      if (selected.denominatorGrain === 'total') {
        note(grouped ? `“${left}” for this group ÷ “${right}” across all filtered groups, including those outside the preview.`
          : `Without grouping, both sides use “${left}” across all filtered rows.`);
      } else {
        note(`${left} ÷ ${right} · ${grouped ? 'within each filtered group' : 'across all filtered rows'}`);
      }
    } else {
      const aggregate = selected.aggregate.replaceAll('_', ' ').toUpperCase();
      note(`${aggregate} · ${fieldLabel(model.definition, catalog, selected.input)}`);
      if (!pivot && selected.timeField && tile.kind !== 'kpi') {
        note(savedCalendarIssue(selected, selected.timeField)
          || `Calendar grouping uses ${fieldLabel(model.definition, catalog, selected.timeField)}.`);
      }
    }
    const required = model.definition.scopes.filter(scope => selected.requiredScopeIds?.includes(scope.id));
    if (required.length) note(`Required filters · ${required.map(scope => scope.label || scope.id).join(', ')}`);
    if (required.some(scope => scope.requirement === 'optional')) {
      note('This tile applies its required filters even when they are off elsewhere. Offer them in the dashboard filters so viewers can enter values.');
    }
  }
  if (canOpenModel && (tile.measure || pivot && !available.length)) section.append(element('p', { className: 'hint' }, [modelLink(model.id)]));
  return section;

  async function choose(id) {
    if (id) {
      const next = available.find(item => item.id === id);
      const removeGrouping = tile.timeAnalysis && savedCalendarIssue(next, tile.timeAnalysis);
      const removeTotal = tile.timeAnalysis?.runningTotal && runningTotalIssue(next);
      const changes = [];
      if (tile.measures.length) changes.push('inline measures');
      if (removeGrouping) changes.push('calendar grouping and its calculations');
      else if (removeTotal) changes.push('running total');
      if (changes.length) {
        const accepted = await confirmAction({
          title: 'Use this saved measure?', message: `This removes the tile’s ${changes.join(' and ')}.`,
          details: removeGrouping || removeTotal || 'Dimensions, filters and drill columns stay available for review.',
          confirmLabel: 'Use measure', busyLabel: 'Selecting…', destructive: false, onConfirm() {},
        });
        if (!section.isConnected) return;
        if (!accepted) return render();
      }
      tile.measure = { id, modelRevision: model.revision };
      tile.measures = [];
      if (removeGrouping) delete tile.timeAnalysis;
      else if (removeTotal) tile.timeAnalysis.runningTotal = false;
    } else {
      // The API distinguishes a deliberate conversion from a client that
      // omitted a binding it did not understand.
      tile.measure = null;
    }
    render();
  }
}
