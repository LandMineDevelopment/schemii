import { element } from '#common/dom.js';
import { modelSelect } from '#model/select.js';
import { runningTotalIssue } from './time-analysis.js';

export function renderTimeAnalysis(tile, measure, onChange) {
  const host = element('details', { className: 'time-analysis-settings' });
  host.append(element('summary', { text: 'Date grouping options' }));
  const time = tile.timeAnalysis;
  const controls = element('div', { className: 'time-analysis-controls' });
  const timezone = element('input', { attrs: { 'aria-label': 'Time zone', placeholder: 'America/New_York', maxlength: 100, spellcheck: 'false' } });
  timezone.value = time.timezone; timezone.oninput = () => { time.timezone = timezone.value.trim(); };
  controls.append(element('label', { className: 'stack' }, ['Time zone', timezone]));
  function choice(label, key, values) {
    const select = modelSelect(label, values, time[key], value => { time[key] = value; onChange(); });
    controls.append(element('div', { className: 'stack' }, [label, select]));
  }
  if (time.granularity === 'week') choice('Week starts on', 'weekStart', [['monday', 'Monday'], ['sunday', 'Sunday']]);
  choice('Compare with', 'comparison', [['none', 'No comparison'], ['previous_period', 'Previous period'], ['prior_year', 'Prior year']]);
  const issue = runningTotalIssue(measure);
  const running = element('input', { attrs: { type: 'checkbox', 'aria-label': 'Running totals' } });
  running.checked = time.runningTotal;
  // Allow an old setting to be turned off even if the measure no longer qualifies.
  running.disabled = Boolean(issue) && !running.checked;
  running.onchange = () => {
    time.runningTotal = running.checked;
    running.disabled = Boolean(issue);
    onChange();
  };
  controls.append(element('label', { className: 'time-toggle' }, [running, 'Running totals']));
  host.append(controls);
  const hint = text => host.append(element('p', { className: 'hint', text }));
  if (issue) hint(issue);
  hint('Time zones apply to zoned timestamps. Other dates and times keep their calendar values. Rows without a date are excluded.');
  hint('Comparisons use the same filters and exact calendar periods. Missing periods stay absent. Missing comparisons and percentage changes from zero appear as NULL. Partial periods use available data without prorating.');
  if (!issue) hint('Running totals add each period’s measure, oldest first, separately for each combination of other dimensions.');
  hint('Calculations include all filtered periods, even those outside the preview.');
  return host;
}
