import { element } from '#common/dom.js';

const kinds = new Map([['target', 'Target'], ['baseline', 'Baseline']]);
const directions = new Map([['higher', 'Higher is better'], ['lower', 'Lower is better']]);

export function comparisonError(reference) {
  const { kind, value, favorable } = reference || {};
  if (!kinds.has(kind)) return 'Choose a target or baseline.';
  if (typeof value !== 'string' || value.length > 128 || !/^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$/.test(value)) {
    return 'Enter a decimal value of up to 128 characters, such as 1250.50 or -0.25.';
  }
  if (!directions.has(favorable)) return 'Choose whether higher or lower values are better.';
  return '';
}

function choice(label, options, selected, change, required = false) {
  const control = element('select');
  control.required = required;
  for (const [value, text] of options) control.append(element('option', { text, attrs: { value } }));
  control.value = selected;
  control.onchange = () => change(control.value);
  return element('label', { className: 'stack' }, [label, control]);
}

export function comparisonEditor(tile, validate) {
  const section = element('section', { className: 'field-section kpi-settings' });
  const fields = element('div', { className: 'kpi-reference-fields' });
  const kind = choice('Compare with', [['', 'No comparison'], ...kinds], tile.comparison?.kind || '', key => {
    tile.comparison = key ? { value: '', favorable: '', ...tile.comparison, kind: key } : null;
    render();
    validate();
    if (key) section.scrollIntoView({ block: 'nearest' });
  });
  const help = element('p', { className: 'hint', attrs: { id: 'kpi-units' },
    text: 'Use the measure’s raw units. Enter 0.25 for a ratio of 25%. A zero reference shows only the difference.' });
  function render() {
    const reference = tile.comparison;
    help.hidden = !reference;
    fields.replaceChildren();
    if (!reference) return;
    const input = element('input', { type: 'text', attrs: {
      inputmode: 'decimal', autocomplete: 'off', spellcheck: 'false', required: '', 'aria-describedby': help.id,
    } });
    input.value = reference.value;
    input.oninput = () => { reference.value = input.value.trim(); };
    fields.append(element('label', { className: 'stack' }, [kinds.get(reference.kind) + ' value', input]),
      choice('Favorable direction', [['', 'Choose direction'], ...directions], reference.favorable, value => {
        reference.favorable = value;
        validate();
      }, true));
  }
  section.append(element('h3', { text: 'KPI comparison' }),
    element('div', { className: 'kpi-controls' }, [kind, fields]), help);
  render();
  return section;
}

// Use the wire decimal, including exponents emitted by database adapters.
// Bound expansion before allocating powers of ten. Never guess a rounded integer.
function decimal(value) {
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value))) return null;
    value = String(value);
  }
  if (typeof value !== 'string' || value.length > 1024) return null;
  const match = /^([+-]?)(\d*)(?:\.(\d+))?(?:e([+-]?\d{1,4}))?$/i.exec(value);
  if (!match || (!match[2] && !match[3])) return null;
  const [, sign, whole, fraction = '', exponent = '0'] = match;
  const scale = fraction.length - Number(exponent);
  if (Math.abs(scale) > 1024) return null;
  return { units: BigInt(sign + whole + fraction), scale };
}

const magnitude = value => value < 0n ? -value : value;
const integer = new Intl.NumberFormat();
const separator = integer.formatToParts(1.5).find(part => part.type === 'decimal').value;
function display(units, scale, signed = false) {
  if (scale < 0) {
    units *= 10n ** BigInt(-scale);
    scale = 0;
  }
  const sign = units < 0n ? '-' : signed && units > 0n ? '+' : '';
  const digits = String(magnitude(units)).padStart(scale + 1, '0');
  const whole = scale ? digits.slice(0, -scale) : digits;
  const fraction = scale ? digits.slice(-scale).replace(/0+$/, '') : '';
  return sign + integer.format(BigInt(whole)) + (fraction ? separator + fraction : '');
}

// Percent is a presentation of a ratio. Keep the original scale for the
// relative calculation and apply the factor of 100 only to displayed amounts.
function amount(units, scale, presentation, difference = false) {
  if (presentation?.displayFormat !== 'percent') return display(units, scale, difference);
  const points = units * 100n;
  const text = display(points, scale, difference);
  if (!difference) return text + '%';
  return text + (magnitude(points) === 10n ** BigInt(scale) ? ' percentage point' : ' percentage points');
}

export function savedKpiValue(value, presentation) {
  if (value === null) return 'NULL';
  // An automatic MIN/MAX can be text, including codes such as 00123 or 1e4.
  if (presentation.displayFormat === 'auto' && typeof value === 'string') return value;
  const part = decimal(value);
  return part ? amount(part.units, part.scale, presentation) : 'Unavailable';
}

function percentage(delta, base) {
  if (base === 0n) return null;
  const denominator = magnitude(base);
  // Round only the final display, half away from zero, to hundredths of a percent.
  const rounded = (magnitude(delta) * 10000n + denominator / 2n) / denominator;
  if (delta && !rounded) return '<' + display(1n, 2) + '% ' + (delta > 0n ? 'higher' : 'lower');
  return display(delta < 0n ? -rounded : rounded, 2, true) + '%';
}

export function compareKpi(value, reference, presentation) {
  if (comparisonError(reference)) return null;
  const actual = decimal(value), base = decimal(reference.value);
  if (!actual) return null;
  const scale = Math.max(actual.scale, base.scale, 0);
  const align = part => part.units * 10n ** BigInt(scale - part.scale);
  const current = align(actual), target = align(base), delta = current - target;
  const favorable = reference.favorable === 'higher' ? delta > 0n : delta < 0n;
  return {
    actual: amount(current, scale, presentation), reference: amount(target, scale, presentation),
    difference: amount(delta, scale, presentation, true), percent: percentage(delta, target),
    outcome: !delta ? 'equal' : favorable ? 'favorable' : 'unfavorable',
  };
}

export function comparisonSummary(mark, reference, result, presentation) {
  const name = kinds.get(reference.kind);
  const summary = element('div', { className: 'kpi-summary' }, [mark]);
  const details = element('div', { className: 'kpi-comparison' });
  summary.append(details);
  if (comparisonError(reference)) {
    details.append('Invalid comparison. Ask the dashboard owner to review this KPI.');
    return summary;
  }
  const unit = presentation?.displayFormat !== 'percent' && presentation?.units?.trim();
  const labeled = text => element('b', { text: unit ? text + ' ' + unit : text });
  const referenceText = result?.reference ?? (presentation ? savedKpiValue(reference.value, presentation) : reference.value);
  const referenceRow = element('div', { className: 'kpi-reference' }, [
    name + ' ', labeled(referenceText),
  ]);
  details.append(referenceRow);
  const status = element('div', { className: 'kpi-outcome' });
  if (result) {
    const { outcome, difference, percent } = result;
    const change = element('div', { className: 'kpi-difference' }, ['Difference ', labeled(difference)]);
    details.append(change);
    if (presentation) {
      details.append(element('div', { className: 'kpi-relative' }, [
        'Relative change ', percent === null ? 'unavailable for a zero ' + reference.kind : element('b', { text: percent }),
      ]));
    } else change.append(percent === null ? ' · No percentage at zero' : ' (' + percent + ')');
    const text = outcome === 'equal' ? 'At ' + reference.kind : outcome === 'favorable' ? 'Favorable' : 'Unfavorable';
    status.append(element('b', { text, dataset: { outcome } }), ' · ');
  } else status.append('Variance unavailable · ');
  status.append(directions.get(reference.favorable));
  details.append(status);
  return summary;
}
