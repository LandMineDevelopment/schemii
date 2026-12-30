import { element } from '#common/dom.js';
import { createIconButton } from '#common/ui.js';
import { fieldKey } from '#model/measure-choices.js';
import { modelPickerFor, modelSelect } from '#model/select.js';
import { pivotTotalsHint } from './pivot.js';
import { pivotSettings } from './pivot-matrix.js';

// A grouped report has an ordered field list but no axis boundary. Preserve
// up to four fields, putting a third field on columns after the first two rows.
export function pivotForFields(settings, count) {
  if ((settings.rowLevels ?? 1) + (settings.columnLevels ?? 1) === count) return settings;
  const { rowTotals, columnTotals, grandTotal } = settings;
  return pivotSettings({ rowTotals, columnTotals, grandTotal,
    rowLevels: count >= 3 ? 2 : 1, columnLevels: count === 4 ? 2 : 1 });
}

export function pivotFields(tile, allowed, fields, render) {
  const available = fields.filter(field => allowed?.has(fieldKey(field)));
  const split = tile.pivot.rowLevels ?? 1;
  const rows = { fields: tile.dimensions.slice(0, split), subtotals: tile.pivot.rowSubtotals };
  const columns = { fields: tile.dimensions.slice(split), subtotals: tile.pivot.columnSubtotals };
  const ready = rows.fields.length && columns.fields.length;

  function update(focus, row = rows, column = columns) {
    tile.dimensions = [...row.fields, ...column.fields];
    tile.pivot = pivotSettings({ ...tile.pivot, rowLevels: row.fields.length || 1, columnLevels: column.fields.length || 1,
      rowSubtotals: row.fields.length === 2 && row.subtotals, columnSubtotals: column.fields.length === 2 && column.subtotals });
    render(focus);
  }

  function level(axis, index, label) {
    const selected = axis.fields[index], current = selected && fieldKey(selected);
    const used = new Set(tile.dimensions.filter(field => field !== selected).map(fieldKey));
    const choices = available.filter(item => !used.has(fieldKey(item)));
    if (index && !selected && (!ready || !choices.length)) return null;
    const picker = modelSelect(label, choices.map(field => [fieldKey(field), field.label]), current, key => {
      const { table, column } = choices.find(field => fieldKey(field) === key);
      if (index && !selected) axis.subtotals = true;
      axis.fields[index] = { table, column, aggregate: 'none' };
      update(label);
    });
    const input = picker.querySelector('input');
    if (!choices.length || axis === columns && !rows.fields.length) {
      input.placeholder = !allowed ? 'Choose a measure first' : !rows.fields.length && axis === columns
        ? 'Choose rows first' : 'No compatible fields';
      modelPickerFor(input).setDisabled(true);
    } else if (index) input.placeholder = 'Add a second level';
    const controls = element('div', { className: 'pivot-field' }, [picker]);
    const section = element('div', { className: 'stack', dataset: { pivotField: label } }, [
      label + (index && !selected ? ' (optional)' : ''), controls,
    ]);
    if (index && selected) {
      const name = axis === rows ? 'row' : 'column';
      const move = createIconButton({ icon: 'earlier', label: 'Move ' + name + ' detail first' });
      move.onclick = () => { axis.fields.reverse(); update(axis === rows ? 'Rows' : 'Columns'); };
      const remove = createIconButton({ icon: 'close', label: 'Remove ' + name + ' detail' });
      remove.onclick = () => { axis.fields.pop(); update(axis === rows ? 'Rows' : 'Columns'); };
      controls.append(move, remove);
    }
    if (selected && !choices.some(item => fieldKey(item) === current)) {
      const name = fields.find(item => fieldKey(item) === current)?.label || selected.column;
      const text = allowed ? 'Replace unavailable field · ' + name : 'Saved field · ' + name;
      section.append(element('span', { className: allowed ? 'error' : 'hint', text }));
    }
    return section;
  }
  const swap = element('button', { type: 'button', text: 'Swap axes', className: 'ui-button',
    dataset: { pivotField: 'swap' }, attrs: { 'aria-label': 'Swap rows and columns' } });
  swap.disabled = !allowed || !ready;
  swap.onclick = () => update('swap', columns, rows);
  const axes = element('div', { className: 'pivot-axes' }, [
    element('div', { className: 'stack' }, [level(rows, 0, 'Rows'), level(rows, 1, 'Row detail')]),
    element('div', { className: 'stack' }, [level(columns, 0, 'Columns'), level(columns, 1, 'Column detail')]),
    swap,
  ]);
  const totals = element('div', { className: 'pivot-totals', attrs: { role: 'group', 'aria-label': 'Pivot totals' } });
  function toggle(key, label, axis) {
    const input = element('input', { type: 'checkbox' });
    input.checked = tile.pivot[key];
    input.onchange = () => {
      tile.pivot[key] = input.checked;
      if (axis) axis.subtotals = input.checked;
    };
    totals.append(element('label', { className: 'time-toggle' }, [input, label]));
  }
  if (rows.fields.length === 2) toggle('rowSubtotals', 'Row subtotals', rows);
  if (columns.fields.length === 2) toggle('columnSubtotals', 'Column subtotals', columns);
  toggle('rowTotals', 'Row totals');
  toggle('columnTotals', 'Column totals');
  toggle('grandTotal', 'Grand total');
  return element('section', { className: 'field-section' }, [
    axes, totals, element('p', { className: 'hint',
      text: pivotTotalsHint + '. Use filters to stay within 100 rows, 32 columns and 1,000 cells before subtotals.' }),
  ]);
}
