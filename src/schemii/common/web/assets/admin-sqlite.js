import { element as el, formatTimestamp } from './dom.js';
import { button, dangerButton } from './accounts-controls.js';
import { paragraph, record, section, searchList } from './admin-components.js';
import { accessPanel, wrappingChoice } from './admin-access.js';
import {
  canTest, denied, registerSQLite, removeSQLite, sameDataset, sqliteLabel, testProfile,
} from './admin-data.js';

function picker({ saveSQLite, signal }, kind, inventory) {
  const working = kind === 'working-copies';
  const profiles = [...inventory.profiles.values()];
  const registrations = dataset => profiles.filter(profile => sameDataset(dataset, profile)).length;
  // Multiple profiles may share a working copy. All of them see the same edits.
  const datasets = working ? inventory.approved : inventory.approved.filter(dataset => !registrations(dataset));
  if (!datasets.length) {
    if (inventory.approved.length) return paragraph('All approved generations are registered.');
    if (inventory.warnings.length) return paragraph('Registration requires a verified dataset and profile list.');
    if (working) return paragraph('Ask the operator to provision a working copy, then refresh.');
    return paragraph('No approved datasets yet. Ask the operator to provision a snapshot, then refresh.');
  }
  const caption = working ? 'Approved working copy' : 'Approved dataset';
  const select = el('select', { attrs: { 'aria-label': caption } });
  select.append(el('option', { text: working ? 'Choose a working copy' : 'Choose a dataset', attrs: { value: '' } }));
  datasets.forEach((dataset, i) => {
    select.append(el('option', { text: sqliteLabel(dataset), attrs: { value: String(i) } }));
  });
  const choice = wrappingChoice(caption, select);
  choice.sync();
  const detail = el('small', { attrs: { role: 'status' } });
  const register = button(working ? 'Register working copy' : 'Register snapshot', () => {
    const dataset = datasets[select.value];
    if (!dataset) return;
    return saveSQLite({
      title: working ? 'Register SQLite working copy?' : 'Register SQLite snapshot?', message: sqliteLabel(dataset),
      details: working ? 'Each profile has separate permissions. All profiles for this copy share the same data and edits.'
        : 'This saves a read-only profile. No one receives access until you grant it.',
      confirmLabel: 'Register', busyLabel: 'Registering…', destructive: false,
    }, async () => {
      const profile = await registerSQLite(kind, dataset, signal);
      return {
        route: `databases/${kind}/${profile.id}`,
        message: ({ inventory }) => {
          const saved = inventory.profiles.get(profile.id);
          if (!saved || !sameDataset(dataset, saved)) throw new Error('Couldn’t verify registration. Check the saved profiles.');
          return `${working ? 'Working copy' : 'Snapshot'} registered. Test the connection before sharing access.`;
        },
      };
    });
  }, true, 'add');
  register.disabled = true;
  select.onchange = () => {
    const dataset = datasets[select.value];
    register.disabled = !dataset;
    if (working) {
      const count = dataset && registrations(dataset);
      detail.textContent = count ? `Existing profiles for this copy · ${count}` : '';
    } else {
      detail.textContent = dataset && Number.isFinite(Date.parse(dataset.refreshedAt))
        ? `Read-only · Refreshed ${formatTimestamp(dataset.refreshedAt)}` : '';
    }
  };
  return el('div', { className: 'admin-sqlite-picker' }, [choice.node, register, detail]);
}

function profileDetails(context, kind, profile) {
  const working = kind === 'working-copies';
  const directory = `databases/${kind}`;
  const { body, go, leaveAdministration, saveSQLite, signal } = context;
  const current = context.sources?.get(profile.id);
  const source = profile.available && current?.profile.revision === profile.revision &&
    current.database === (profile.writableId || profile.snapshotId) && sameDataset(profile, current.profile)
    ? current : null;
  const { panel, grants, inUse } = accessPanel(context, profile, source);
  const availability = !profile.available ? `${profile.status} · New grants are unavailable. You can revoke saved grants and remove the unused profile.`
    : !source?.available ? 'Unavailable · Refresh to check this profile.'
    : canTest(source) ? 'Available · Test the connection before sharing.' : 'Available';
  const result = el('p', { text: availability, attrs: { role: 'status' } });
  const test = button('Test connection', async () => {
    test.disabled = true;
    result.textContent = 'Testing connection…';
    try {
      await testProfile(source, signal);
      result.textContent = working ? 'Connected to the approved working copy.'
        : 'Connected. SQLite confirmed read-only access to this generation.';
      grants.hidden = false;
    } catch (error) {
      if (signal.aborted) return;
      if (denied(error)) return leaveAdministration(error.status);
      result.textContent = `Test failed. ${error.message} Refresh to check availability.`;
      grants.hidden = true;
    } finally {
      test.disabled = false;
    }
  });
  body.append(section(working ? 'Working copy status' : 'Snapshot status', '', [
    result, canTest(source) ? test : !profile.available ? button('View approved datasets', () => go(directory)) : null,
  ]), panel);
  const remove = dangerButton('Remove profile', () => saveSQLite({
    title: 'Remove SQLite profile?', message: sqliteLabel(profile),
    details: 'Only this registration will be removed. The dataset and any other profiles will remain intact.',
    confirmLabel: 'Remove profile', busyLabel: 'Removing…',
  }, async () => {
    await removeSQLite(kind, profile, signal);
    return {
      route: directory,
      message: ({ inventory }) => {
        if (!inventory.savedLoaded || inventory.profiles.has(profile.id)) {
          throw new Error('Couldn’t verify removal. Refresh the saved profiles.');
        }
        return working ? 'Working copy profile removed.' : 'Snapshot profile removed.';
      },
    };
  }));
  remove.disabled = inUse;
  body.append(section('Remove profile', inUse ? 'Revoke all direct and role grants first.'
    : 'The operator’s dataset is retained. Saved dependencies may prevent removal.', [remove]));
}

export function sqlitePage(context, kind, inventory, id) {
  const { body, page, go, reload } = context;
  const working = kind === 'working-copies';
  const directory = `databases/${kind}`;
  const name = working ? 'SQLite working copies' : 'SQLite snapshots';
  const type = working ? 'SQLite working copy' : 'SQLite · read-only';
  const profile = inventory.profiles.get(id);
  const description = working ? 'Each profile has its own permissions. Edits affect every profile for this copy.'
    : 'Share a specific read-only generation. New generations need separate profiles and grants.';
  const details = working && profile
    ? `SQLite · copy …${profile.writableId.slice(-8)} · profile …${profile.id.slice(-8)}`
    : profile ? `${type} · ${sqliteLabel(profile)}` : description;
  page(id ? profile?.name || 'Profile unavailable' : name, details,
    button('Refresh', reload, false, 'refresh'));
  const back = button(id ? name : 'Databases', () => go(id ? directory : 'databases'), false, 'earlier');
  back.classList.add('admin-sqlite-back');
  body.prepend(back);
  for (const warning of inventory.warnings) body.append(el('p', {
    className: 'admin-warning admin-sqlite-warning', text: warning, attrs: { role: 'status' },
  }));
  if (id) {
    if (!profile) return body.append(paragraph(`Return to ${name} to review current registrations.`));
    return profileDetails(context, kind, profile);
  }
  body.append(section(working ? 'Register a working copy' : 'Register a dataset',
    working ? 'Profiles for the same copy share all changes.' : 'Only operator-approved snapshots can be registered.',
    [picker(context, kind, inventory)]));
  if (!inventory.savedLoaded) return;
  const rows = [...inventory.profiles.values()].map(item => {
    const manage = button('Manage access', () => go(`${directory}/${item.id}`));
    manage.setAttribute('aria-label', `Manage access to ${sqliteLabel(item)}`);
    return record(sqliteLabel(item), `${type} · ${item.status}`, '', manage);
  });
  body.append(section(working ? 'Registered profiles' : 'Registered snapshots', '', [
    searchList(working ? 'working copies' : 'snapshots', rows, 'No saved profiles. Register a dataset above to get started.'),
  ]));
}
