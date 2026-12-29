import { element } from '#common/dom.js';
import { confirmAction } from '#common/confirmation.js';
import { fieldLabel } from '#model/model-columns.js';
import { modelSelect } from '#model/select.js';
import { visibleMeasures } from './dashboard-state.js';

// The saved definition stays in the author context. The tile owns only the
// reference, even while the model has moved on and the author is repairing it.
export function measurePicker(tile, model, catalog, selected, render) {
  const available = visibleMeasures(model);
  if (!available.length && !tile.measure) return null;
  const labels = available.map(item => item.label);
  const choices = [['', 'Inline fields'], ...available.map(({ id, label }) => [
    id, labels.indexOf(label) === labels.lastIndexOf(label) && label !== 'Inline fields' ? label : `${label} · ${id}`,
  ])];
  const stale = tile.measure && !selected;
  const picker = modelSelect('Saved measure', choices, stale ? null : selected?.id || '', choose);
  const section = element('section', { className: 'field-section tile-measure' }, [
    element('h3', { text: `Saved measure · model v${model.revision}` }), picker,
  ]);
  const note = text => section.append(element('p', { className: 'hint', text }));
  if (stale) {
    picker.querySelector('input').placeholder = 'Choose a measure or inline fields';
    const match = available.find(item => item.id === tile.measure.id);
    note(`Saved with model v${tile.measure.modelRevision}. ` + (match
      ? `Review “${match.label}” and select it again to use this version.`
      : 'The previous measure is no longer available.'));
  } else if (selected) {
    const aggregate = selected.aggregate.replaceAll('_', ' ').toUpperCase();
    note(`${aggregate} · ${fieldLabel(model.definition, catalog, selected.input)}`);
    const required = model.definition.scopes.filter(scope => selected.requiredScopeIds?.includes(scope.id));
    if (required.length) note(`Required filters · ${required.map(scope => scope.label || scope.id).join(', ')}`);
    if (required.some(scope => scope.requirement === 'optional')) {
      note('This tile applies its required filters even when they are off elsewhere. Offer them in the dashboard filters so viewers can enter values.');
    }
  }
  return section;

  async function choose(id) {
    if (id) {
      const changes = [];
      if (tile.measures.length) changes.push('inline measures');
      if (tile.timeAnalysis) changes.push('calendar grouping and comparisons');
      if (changes.length) {
        const accepted = await confirmAction({
          title: 'Use this saved measure?', message: `This replaces the tile’s ${changes.join(' and ')}.`,
          details: 'Dimensions, filters and drill columns stay available for review.',
          confirmLabel: 'Use measure', busyLabel: 'Selecting…', destructive: false, onConfirm() {},
        });
        if (!section.isConnected) return;
        if (!accepted) return render();
      }
      tile.measure = { id, modelRevision: model.revision };
      tile.measures = [];
      delete tile.timeAnalysis;
    } else {
      // The API distinguishes a deliberate conversion from a client that
      // omitted a binding it did not understand.
      tile.measure = null;
    }
    render();
  }
}
