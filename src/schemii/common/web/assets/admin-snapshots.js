import { element as el, formatTimestamp } from './dom.js';
import { button, dangerButton } from './accounts-controls.js';
import { paragraph, record, section, searchList } from './admin-components.js';
import { directAccess, snapshotHelp, wrappingChoice } from './admin-access.js';
import {
  denied, registerSnapshot, removeSnapshot, sameDataset, snapshotGrants, snapshotLabel, testSnapshot,
} from './admin-data.js';

const directory = 'databases/snapshots';

function picker({ snapshots, saveSnapshot, signal }) {
  const profiles = [...snapshots.profiles.values()];
  const datasets = snapshots.approved.filter(dataset => !profiles.some(profile => sameDataset(dataset, profile)));
  if (!datasets.length) {
    if (snapshots.approved.length) return paragraph('All approved generations are registered.');
    if (snapshots.warnings.length) return paragraph('Registration requires a verified dataset and profile list.');
    return paragraph('No approved datasets yet. Ask the operator to provision a snapshot, then refresh.');
  }
  const select = el('select', { attrs: { 'aria-label': 'Approved dataset' } });
  select.append(el('option', { text: 'Choose a dataset', attrs: { value: '' } }));
  datasets.forEach((dataset, i) => {
    select.append(el('option', { text: snapshotLabel(dataset), attrs: { value: String(i) } }));
  });
  const choice = wrappingChoice('Approved dataset', select);
  choice.sync();
  const detail = el('small', { attrs: { role: 'status' } });
  const register = button('Register snapshot', () => {
    const dataset = datasets[select.value];
    if (!dataset) return;
    return saveSnapshot({
      title: 'Register SQLite snapshot?', message: snapshotLabel(dataset),
      details: 'This saves a read-only profile. No one receives access until you grant it.',
      confirmLabel: 'Register', busyLabel: 'Registering…',
    }, async () => {
      const profile = await registerSnapshot(dataset, signal);
      return {
        route: `${directory}/${profile.id}`,
        message: ({ snapshots }) => {
          const saved = snapshots.profiles.get(profile.id);
          if (!saved || !sameDataset(dataset, saved)) throw new Error('Couldn’t verify registration. Check the saved profiles.');
          return 'Snapshot registered. Test the connection before sharing access.';
        },
      };
    });
  }, true, 'add');
  register.disabled = true;
  select.onchange = () => {
    const dataset = datasets[select.value];
    register.disabled = !dataset;
    detail.textContent = dataset && Number.isFinite(Date.parse(dataset.refreshedAt))
      ? `Read-only · Refreshed ${formatTimestamp(dataset.refreshedAt)}` : '';
  };
  return el('div', { className: 'admin-snapshot-picker' }, [choice.node, register, detail]);
}

function accessPanel({ users, roles, go }, profile) {
  const rows = [];
  const select = el('select', { attrs: { 'aria-label': 'Role or user' } });
  select.append(el('option', { text: 'Choose a role or user', attrs: { value: '' } }));
  for (const [kind, subjects] of [['roles', roles], ['users', users]]) {
    const role = kind === 'roles';
    for (const subject of subjects) {
      const access = role ? subject : directAccess(subject);
      const label = role ? `Role · ${subject.name}` : `User · ${subject.display_name} (${subject.username})`;
      const route = `${kind}/${encodeURIComponent(subject.id)}/${profile.id}`;
      if (snapshotGrants(access).some(grant => grant.connection_id === profile.id)) {
        const scope = role ? `All members (${subject.user_ids.length})` : subject.disabled ? 'Disabled user' : 'Direct user access';
        rows.push(record(label, scope, 'Clear this snapshot in the editor and save to revoke.',
          button(role ? 'Edit role' : 'Edit user', () => go(route))));
      } else if (profile.available && !subject.disabled) {
        select.append(el('option', { text: label, attrs: { value: route } }));
      }
    }
  }
  const panel = section('Access to this generation', snapshotHelp,
    rows.length ? rows : [paragraph('No role or user has a saved grant for this profile.')]);
  const grants = el('div', { className: 'account-list' });
  if (profile.available) {
    const create = button('Create role', () => go(`roles/new/${profile.id}`));
    if (select.length > 1) {
      const choice = wrappingChoice('Grant access through', select);
      choice.sync();
      const review = button('Review access', () => go(select.value), true);
      review.disabled = true;
      select.onchange = () => { review.disabled = !select.value; };
      grants.append(choice.node, el('div', { className: 'account-actions' }, [review, create]));
    } else grants.append(create);
    panel.append(grants);
  }
  return { panel, grants, inUse: rows.length > 0 };
}

function profileDetails(context, profile) {
  const { body, go, leaveAdministration, saveSnapshot, signal } = context;
  const { panel, grants, inUse } = accessPanel(context, profile);
  const availability = profile.available ? 'Available · Test this generation before sharing.'
    : `${profile.status} · New grants are unavailable. You can revoke saved grants and remove the unused profile.`;
  const result = el('p', { text: availability, attrs: { role: 'status' } });
  const test = button('Test connection', async () => {
    test.disabled = true;
    result.textContent = 'Testing this generation…';
    try {
      await testSnapshot(profile, signal);
      result.textContent = 'Connected. SQLite confirmed read-only access to this generation.';
      grants.hidden = false;
    } catch (error) {
      if (signal.aborted) return;
      if (denied(error)) return leaveAdministration(error.status);
      result.textContent = `Test failed. ${error.message} Refresh to check the current generation.`;
      grants.hidden = true;
    } finally {
      test.disabled = false;
    }
  });
  body.append(section('Snapshot status', '', [
    result, profile.available ? test : button('View approved datasets', () => go(directory)),
  ]), panel);
  const remove = dangerButton('Remove profile', () => saveSnapshot({
    title: 'Remove SQLite profile?', message: snapshotLabel(profile),
    details: 'This removes the saved registration only. The operator’s dataset remains intact.',
    confirmLabel: 'Remove profile', busyLabel: 'Removing…',
  }, async () => {
    await removeSnapshot(profile, signal);
    return {
      route: directory,
      message: ({ snapshots }) => {
        if (!snapshots.savedLoaded || snapshots.profiles.has(profile.id)) {
          throw new Error('Couldn’t verify removal. Refresh the saved profiles.');
        }
        return 'Snapshot profile removed.';
      },
    };
  }));
  remove.disabled = inUse;
  body.append(section('Remove profile', inUse ? 'Revoke all direct and role grants first.'
    : 'The operator’s dataset is retained. Saved dependencies may prevent removal.', [remove]));
}

export function snapshotPage(context, id) {
  const { body, page, go, snapshots, reload } = context;
  const profile = snapshots.profiles.get(id);
  page(id ? profile?.name || 'Snapshot unavailable' : 'SQLite snapshots',
    profile ? `SQLite · read-only · ${snapshotLabel(profile)}` : 'Share a specific read-only generation. New generations need separate profiles and grants.',
    button('Refresh', reload, false, 'refresh'));
  body.prepend(button(id ? 'SQLite snapshots' : 'Databases', () => go(id ? directory : 'databases'), false, 'earlier'));
  for (const warning of snapshots.warnings) body.append(el('p', {
    className: 'admin-warning admin-snapshot-warning', text: warning, attrs: { role: 'status' },
  }));
  if (id) {
    if (!profile) return body.append(paragraph('Return to SQLite snapshots to review current registrations.'));
    return profileDetails(context, profile);
  }
  body.append(section('Register a dataset', 'Only operator-approved snapshots can be registered.', [picker(context)]));
  if (!snapshots.savedLoaded) return;
  const rows = [...snapshots.profiles.values()].map(item => {
    const manage = button('Manage access', () => go(`${directory}/${item.id}`));
    manage.setAttribute('aria-label', `Manage access to ${snapshotLabel(item)}`);
    return record(snapshotLabel(item), `SQLite · read-only · ${item.status}`, '', manage);
  });
  body.append(section('Registered snapshots', '', [
    searchList('snapshots', rows, 'No saved SQLite profiles. Register a dataset above to get started.'),
  ]));
}
