import { element } from '#common/dom.js';
import { fieldKey } from '#model/measure-choices.js';
import { modelPickerFor, modelSelect } from '#model/select.js';
import { pivotTotalsHint } from './pivot.js';

export function pivotFields(tile, allowed, fields, render) {
  const available = fields.filter(field => allowed?.has(fieldKey(field)));
  const axes = element('div', { className: 'pivot-axes' });
  function axis(label, index) {
    const selected = tile.dimensions[index], other = tile.dimensions[1 - index];
    const choices = available.filter(item => !other || fieldKey(item) !== fieldKey(other));
    const current = selected && fieldKey(selected);
    const picker = modelSelect(label, choices.map(field => [fieldKey(field), field.label]), current, key => {
      const { table, column } = choices.find(field => fieldKey(field) === key);
      tile.dimensions[index] = { table, column, aggregate: 'none' };
      render(index);
    });
    const input = picker.querySelector('input');
    if (!choices.length || index === 1 && !other) {
      input.placeholder = !allowed ? 'Choose a measure first' : !other ? 'Choose rows first' : 'No compatible fields';
      modelPickerFor(input).setDisabled(true);
    }
    const section = element('div', { className: 'stack', dataset: { pivotField: index } }, [label, picker]);
    if (selected && !choices.some(item => fieldKey(item) === current)) {
      const name = fields.find(item => fieldKey(item) === current)?.label || selected.column;
      const text = allowed ? 'Replace unavailable field · ' + name : 'Saved field · ' + name;
      section.append(element('span', { className: allowed ? 'error' : 'hint', text }));
    }
    return section;
  }
  const swap = element('button', { type: 'button', text: 'Swap axes', className: 'ui-button',
    dataset: { pivotField: 'swap' }, attrs: { 'aria-label': 'Swap rows and columns' } });
  swap.disabled = !allowed || tile.dimensions.length !== 2;
  swap.onclick = () => { tile.dimensions.reverse(); render('swap'); };
  axes.append(axis('Rows', 0), axis('Columns', 1), swap);
  const totals = element('div', { className: 'pivot-totals', attrs: { role: 'group', 'aria-label': 'Pivot totals' } });
  for (const [key, label] of [['rowTotals', 'Row totals'], ['columnTotals', 'Column totals'], ['grandTotal', 'Grand total']]) {
    const input = element('input', { type: 'checkbox' });
    input.checked = tile.pivot[key];
    input.onchange = () => { tile.pivot[key] = input.checked; };
    totals.append(element('label', { className: 'time-toggle' }, [input, label]));
  }
  return element('section', { className: 'field-section' }, [
    axes, totals, element('p', { className: 'hint',
      text: pivotTotalsHint + '. Use filters to stay within 100 rows, 32 columns and 1,000 cells.' }),
  ]);
}
