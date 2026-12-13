import { element as el } from './dom.js';
import { createIconElement } from './ui.js';

export function icon(name) {
  const node = createIconElement(name);
  node.classList.add('ui-leading-icon');
  return node;
}

export function button(text, action, primary = false, glyph) {
  const node = el('button', { type: 'button', className: primary ? 'ui-button primary' : 'ui-button', text });
  if (glyph) node.prepend(icon(glyph));
  node.onclick = action;
  return node;
}

export function dangerButton(text, action) {
  const node = button(text, action);
  node.classList.add('danger');
  return node;
}

export const link = (text, href) => el('a', { className: 'ui-button', text, attrs: { href } });
export const label = (text, input) => el('label', { className: 'account-field' }, [text, input]);

export function field(
  name,
  { value = '', type = 'text', required = true, autocomplete = 'off', minLength, maxLength, glyph } = {},
) {
  const input = el('input', {
    attrs: {
      type,
      autocomplete,
      required: required ? '' : undefined,
      minlength: minLength,
      maxlength: maxLength,
    },
  });
  input.value = value ?? '';
  const control = glyph ? el('span', { className: 'account-input' }, [icon(glyph), input]) : input;
  return { input, node: label(name, control) };
}

export const passwordField = (name, current = false) => field(name, {
  type: 'password', autocomplete: current ? 'current-password' : 'new-password',
  minLength: current ? undefined : 12, maxLength: 256, glyph: 'key',
});

export function check(name, checked = false) {
  const input = el('input', { type: 'checkbox' });
  input.checked = !!checked;
  return { input, node: el('label', { className: 'account-check' }, [input, name]) };
}

export function formWithSubmit(
  text,
  submit,
  fields,
  { failure = (error) => error.message, busy = 'Saving…', reset = false } = {},
) {
  const error = el('p', { className: 'account-error', attrs: { role: 'alert' } });
  const form = el('form', { className: 'account-form' }, fields);
  const save = el('button', { type: 'submit', className: 'ui-button primary', text });
  const actions = el('div', { className: 'account-actions' });
  if (reset) {
    const cancel = el('button', { type: 'reset', className: 'ui-button', text: 'Cancel' });
    form.onreset = () => {
      error.textContent = '';
      form.querySelector('input').focus();
    };
    actions.append(cancel);
  }
  actions.append(save);
  form.append(error, actions);
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const previous = document.activeElement;
    save.disabled = true;
    form.inert = true;
    save.textContent = busy;
    error.textContent = '';
    try {
      await submit();
    } catch (e) {
      form.inert = false;
      error.textContent = failure(e);
      error.scrollIntoView({ block: 'nearest' });
    } finally {
      form.inert = false;
      save.disabled = false;
      save.textContent = text;
      if (error.textContent && document.activeElement === document.body && form.isConnected && form.contains(previous)) {
        previous.focus({ preventScroll: true });
      }
    }
  };
  return form;
}
