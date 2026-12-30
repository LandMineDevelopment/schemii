import { element } from '#common/dom.js';

const scope = (component, grouped) => !grouped ? 'All filtered rows'
  : component.grain === 'total' ? 'All filtered groups' : 'Selected group';

// A role describes a path from the outer calculation to a base measure.
// The same label may occur on both sides, even at two different grains.
export function chooseComponent(host, components, mark, choose) {
  const grouped = mark.dimensions.length > 0;
  const hints = ['See the raw records behind one part of the calculation.'];
  if (components.some(item => item.role.includes(' / '))) hints.push('Roles start at the outer calculation.');
  if (grouped && components.some(item => item.grain === 'total')) hints.push('Totals include groups outside the preview.');
  const picker = element('section', { className: 'component-picker', attrs: { 'aria-label': 'Choose a component' } }, [
    element('h2', { text: 'Choose a component' }),
    element('p', { className: 'hint', text: hints.join(' ') }),
  ]);
  let previous;
  for (const component of components) {
    const { componentIndex, label, role } = component;
    const button = element('button', { type: 'button', className: 'ui-button' }, [
      element('strong', { text: label }), element('span', { text: scope(component, grouped) }),
      element('small', { text: role }),
    ]);
    button.onclick = () => choose({ ...mark, componentIndex });
    if (mark.componentIndex === componentIndex) previous = button;
    picker.append(button);
  }
  host.replaceChildren(picker);
  (previous || picker.querySelector('button')).focus();
}

export function componentSummary(component, grouped) {
  const text = [component.label, component.role, scope(component, grouped)].join(' · ');
  return element('div', { className: 'component-summary', text: grouped && component.grain === 'total'
    ? text + ', including groups outside the preview' : text });
}
