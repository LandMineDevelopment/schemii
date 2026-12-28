// The submitted document is fixed until the server accepts it or returns an
// error. Restore only controls this save locked, preserving disabled choices.
export function lockForSave(dialog, submit) {
  const controls = dialog.querySelectorAll(':is(input, textarea, select, button):enabled');
  const label = submit.textContent;
  dialog.setAttribute('aria-busy', 'true');
  submit.textContent = 'Saving…';
  for (const control of controls) control.disabled = true;
  return () => {
    for (const control of controls) control.disabled = false;
    submit.textContent = label;
    dialog.removeAttribute('aria-busy');
  };
}
