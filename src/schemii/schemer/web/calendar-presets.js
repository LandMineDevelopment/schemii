import { element } from '#common/dom.js';
import { modelSelect } from '#model/select.js';
import { calendarWindow } from './calendar-window.js';

// The zone anchors the next shortcut only. Keep it local to this dashboard,
// including when switching alternatives recreates the shared prompt controls.
export function calendarPresets(scope, range, zones, fill) {
  const label = scope.label || 'Date filter';
  const bounds = range.endExclusive ? 'End date excluded' : 'Both dates included';
  const details = element('details', { className: 'calendar-presets' }, [
    element('summary', { text: 'Date shortcuts · ' + bounds }),
  ]);
  // Build the searchable zone list only for a shortcut the user opens.
  details.ontoggle = () => {
    if (!details.open || !details.isConnected) return;
    details.ontoggle = null;
    const local = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const choices = [['local', 'Local · ' + local.replaceAll('_', ' ')], ['UTC', 'UTC']];
    for (const name of Intl.supportedValuesOf?.('timeZone') || []) {
      if (name !== local && name !== 'UTC') choices.push([name, name.replaceAll('_', ' ')]);
    }
    const picker = modelSelect('Shortcut time zone for ' + label, choices, zones.get(scope.id) || 'local',
      zone => zones.set(scope.id, zone));
    const buttons = element('div', { className: 'calendar-shortcuts' });
    for (const days of [1, 7, 30]) {
      const text = days === 1 ? 'Today' : 'Last ' + days + ' days';
      const button = element('button', { type: 'button', className: 'ui-button', text,
        attrs: { 'aria-label': text + ' for ' + label } });
      button.onclick = () => {
        const zone = zones.get(scope.id) || 'local';
        fill(...calendarWindow(days, zone === 'local' ? local : zone, range.endExclusive));
      };
      buttons.append(button);
    }
    details.append(element('div', { className: 'mf-label' }, ['Shortcut time zone', picker]), buttons,
      element('p', { className: 'hint', text: 'Includes today in this zone. Dates stay fixed after Apply.' }));
  };
  return details;
}
