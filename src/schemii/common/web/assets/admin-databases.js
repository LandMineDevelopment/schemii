import { element as el } from './dom.js';
import { requestJson } from './http.js';
import { button as btn, dangerButton, field, label } from './accounts-controls.js';
import { count, paragraph, section } from './admin-components.js';
import { POOL, canAssign, canTest, denied, rolesByUser, sourceDetail, testProfile } from './admin-data.js';
import { accessPanel, directAccess, roleAiScopes, wrappingChoice } from './admin-access.js';
import { scopeIdentity } from './admin-policy.js';
import { reasoningLabel } from './ai-reasoning.js';
import { confirmAction } from './confirmation.js';

const API = '/api/v1/admin';

// Only the managed login contract supports password edits and deletion here.
export const loginProfile = ({ profile, mode, database }) => mode === 'server' &&
  typeof profile.host === 'string' && Number.isInteger(profile.port) &&
  typeof profile.username === 'string' && typeof profile.credentialStored === 'boolean' &&
  profile.database === database && Number.isSafeInteger(profile.revision) && profile.revision > 0;

export function databaseWorkspace(context) {
  const {
    users, roles, sources, body, page, editor, go, removed, roleSummary, appNames, signal, readPolicies, reload,
  } = context;
  function databasePage(source) {
    const { profile: connection } = source;
    const login = loginProfile(source);
    const access = login ? null : accessPanel(context, connection, source);
    page(connection.name, `${connection.backend} · ${sourceDetail(source)}`, login
      ? btn('Edit database profile', () => go(`databases/${encodeURIComponent(connection.id)}/edit`))
      : btn('Refresh', reload, false, 'refresh'));
    body.prepend(btn('Databases', () => go('databases'), false, 'earlier'));
    const testStatus = paragraph(source.available ? '' : 'Unavailable. You can review or revoke saved access.');
    testStatus.setAttribute('role', 'status');
    const test = canTest(source) ? btn('Test connection', async (event) => {
      const trigger = event.currentTarget;
      trigger.disabled = true;
      testStatus.textContent = 'Testing connection…';
      try {
        await testProfile(source, signal);
        testStatus.textContent = `Connected to ${login ? source.database : connection.name}.`;
        if (access) access.grants.hidden = false;
      } catch (error) {
        if (signal.aborted) return;
        if (!login && denied(error)) return context.leaveAdministration(error.status);
        testStatus.textContent = `Connection failed: ${error.message}`;
        if (access) access.grants.hidden = true;
      } finally {
        trigger.disabled = false;
      }
    }) : null;
    if (access) {
      if (test || !source.available) body.append(section('Connection status', '', [test, testStatus]));
      body.append(access.panel);
      return;
    }
    body.append(section('Installation-owned credential',
      `Credential ${connection.credentialStored ? 'stored' : 'missing'}. Database permissions and row policies apply to every user of this identity.`,
      [test, testStatus]));
    const userNames = new Map(users.map(user => [user.id, user.display_name || user.username]));
    const memberships = rolesByUser(roles);
    const owner = connection.ownerId || connection.owner_id || POOL;
    const grantsDb = (grant) => grant.connection_id === connection.id && grant.owner_id === owner;
    const scopedRoles = roles.filter((role) => role.connections.some(grantsDb));
    const directUsers = users.filter((user) => directAccess(user).connections.some(grantsDb));
    const policyCells = [];
    const table = el('table', { className: 'admin-access-table' });
    const head = el('tr');
    ['Access source', 'Apps & database use', 'Credential', 'AI policies', 'Manage'].forEach((text) =>
      head.append(el('th', { text, attrs: { scope: 'col' } })),
    );
    table.append(el('thead', {}, [head]));
    const rows = el('tbody');
    for (const [kind, subjects] of [
      ['role', scopedRoles],
      ['user', directUsers],
    ])
      for (const subject of subjects) {
        const access = kind === 'role' ? subject : directAccess(subject);
        const grant = access.connections.find(grantsDb);
        const policyCell = el('div', { className: 'admin-policy-cell', text: 'Loading…' });
        policyCells.push({ kind, subject, access, policyCell });
        const cells = [
          el('div', {}, [
            el('strong', { text: kind === 'role' ? subject.name : subject.display_name || subject.username }),
            el('small', {
              text:
                kind === 'role'
                  ? `Role · ${count(subject.user_ids.length, 'member')}${
                      subject.connections.length > 1 ? ` · ${subject.connections.length} databases` : ''
                    } · ${
                      subject.user_ids
                        .map(id => userNames.get(id) || 'Unavailable user')
                        .join(', ') || 'No members'
                    }`
                  : `Direct user access · ${subject.username}`,
            }),
          ]),
          el('div', {}, [
            paragraph(appNames(access) || 'No app access'),
            el('small', { text: grant.allow_authoring ? 'App tools enabled' : 'Dashboard use only' }),
          ]),
          el('span', { text: `${connection.username} · ${connection.credentialStored ? 'Stored' : 'Missing'}` }),
          policyCell,
          btn(kind === 'role' ? 'Edit role' : 'Edit user', () =>
            go(`${kind === 'role' ? 'roles' : 'users'}/${encodeURIComponent(subject.id)}`),
          ),
        ];
        rows.append(
          el(
            'tr',
            {},
            cells.map((cell, index) =>
              el(
                'td',
                {
                  attrs: {
                    'data-label': ['Access source', 'Apps & database use', 'Credential', 'AI policies', 'Manage'][index],
                  },
                },
                [cell],
              ),
            ),
          ),
        );
      }
    table.append(rows);
    body.append(
      section(
        'Access on this database',
        'Role membership grants the entire role, including its other database profiles. Direct grants affect one user. Open a role or user to stage app and AI changes.',
        [
          rows.children.length
            ? el('div', { className: 'admin-table-wrap' }, [table])
            : paragraph('No roles or users have access yet.'),
          canAssign(source) ? el('div', { className: 'account-actions' }, [
            btn('Create role for this database', () => go(`roles/new/${encodeURIComponent(connection.id)}`), true),
            btn('Assign a role to users', () => assignRole(connection, scopedRoles)),
            btn('Grant direct user access', () => chooseUser(connection, directUsers)),
          ]) : paragraph('New grants are unavailable. Edit a role or user to reduce saved access.'),
        ],
      ),
    );

    // Profile actions and membership are usable even when a provider is slow.
    if (policyCells.length) void showPolicies();
    async function showPolicies() {
      const status = el('div', { attrs: { role: 'status' } });
      let data;
      try {
        data = await readPolicies();
      } catch (error) {
        if (signal.aborted) return;
        for (const { policyCell } of policyCells) policyCell.textContent = 'Unavailable';
        status.append(paragraph(error.message), btn('Retry AI policies', () => {
          status.remove();
          for (const { policyCell } of policyCells) policyCell.textContent = 'Loading…';
          void showPolicies();
        }));
        body.append(status);
        return;
      }
      if (signal.aborted) return;
      const { providers, subjectPolicies } = data;
      for (const { kind, subject, access, policyCell } of policyCells) {
        const policies = subjectPolicies(kind, subject.id).filter(
          (p) => p.connectionOwnerId === owner && p.connectionId === connection.id,
        );
        if (!policies.length) {
          policyCell.textContent = 'No AI access';
          continue;
        }
        const allowedScopes =
          kind === 'role'
            ? roleAiScopes(subject, sources)
            : [...roleAiScopes(access, sources), ...(memberships.get(subject.id) || []).flatMap(role => roleAiScopes(role, sources))];
        const policyLines = policies.map((p) => {
          const provider = providers.find((item) => item.path === p.path);
          const active =
            !subject.disabled &&
            p.active !== false &&
            provider.state.connected &&
            allowedScopes.some((s) => scopeIdentity(s) === scopeIdentity(p)) &&
            (p.path !== 'shared-codex' || (provider.state.verifiedModels || []).some((model) => model.id === p.modelId));
          return el('div', {}, [
            el('strong', { text: `${p.product} · ${p.modelId || 'Zen'}` }),
            el('small', {
              text: `${p.modelId ? reasoningLabel(p.reasoningEffort) + ' · ' : ''}${active ? 'Active' : 'Inactive'}`,
            }),
          ]);
        });
        policyCell.replaceChildren(...policyLines);
      }
    }
  }
  function chooseUser(connection, directUsers) {
    const d = el('dialog', { className: 'account-dialog admin-small-dialog', attrs: { 'aria-label': 'Choose user' } }, [
      el('h2', { text: 'Choose user' }),
      el('p', { text: connection.name }),
    ]);
    const select = el('select', { attrs: { 'aria-label': 'User' } });
    users
      .filter((u) => !u.disabled)
      .forEach(user => select.append(el('option', {
        text: user.display_name ? `${user.display_name} (${user.username})` : user.username, attrs: { value: user.id },
      })));
    const choice = wrappingChoice('User', select);
    const guidance = el('p', { attrs: { role: 'status' } });
    const next = btn('Continue', () => {
      d.close();
      go(`users/${encodeURIComponent(select.value)}/${encodeURIComponent(connection.id)}`);
    }, true);
    next.disabled = select.disabled = !select.length;
    select.onchange = () => {
      guidance.textContent = !select.value ? 'No active users available.'
        : directUsers.some(user => user.id === select.value)
          ? 'This user already has direct access. Continue to review the saved grant.'
          : 'Direct access will be selected. Review app and tool permissions, then save the user.';
    };
    choice.sync();
    select.onchange();
    d.append(choice.node, guidance,
      el('div', { className: 'account-actions' }, [btn('Cancel', () => d.close()), next]));
    d.onclose = () => d.remove();
    document.body.append(d);
    d.showModal();
  }
  function assignRole(connection, scopedRoles) {
    const d = el(
      'dialog',
      { className: 'account-dialog admin-small-dialog', attrs: { 'aria-label': 'Assign database role' } },
      [
        el('h2', { text: 'Assign database role' }),
        paragraph('Choose a role, then edit its members. Review the complete scope before saving.'),
      ],
    );
    const select = el('select', { attrs: { 'aria-label': 'Role' } });
    [...scopedRoles]
      .sort((a, b) => a.connections.length - b.connections.length)
      .forEach((r) =>
        select.append(
          el('option', {
            text: `${r.name}${r.connections.length > 1 ? ' · multiple databases' : ''}`,
            attrs: { value: r.id },
          }),
        ),
      );
    const summary = el('div', { attrs: { role: 'status' } });
    const update = () => {
      const role = roles.find((r) => r.id === select.value);
      if (role) summary.replaceChildren(el('h3', { text: 'All members receive' }), roleSummary(role));
      else summary.textContent = 'Create a role for this database first.';
    };
    select.onchange = update;
    update();
    const next = btn(
      'Review role & members',
      () => {
        d.close();
        go(`roles/${encodeURIComponent(select.value)}/members`);
      },
      true,
    );
    next.disabled = !scopedRoles.length;
    d.append(
      label('Role', select),
      summary,
      el('div', { className: 'account-actions' }, [btn('Cancel', () => d.close()), next]),
    );
    d.onclose = () => d.remove();
    document.body.append(d);
    d.showModal();
  }
  function editConnection(connection) {
    const name = field('Profile name', { value: connection?.name });
    const host = field('PostgreSQL host', { value: connection?.host });
    const port = field('Port', { value: connection?.port ?? 5432, type: 'number' });
    const database = field('Database', { value: connection?.database });
    const username = field('PostgreSQL username', { value: connection?.username });
    const password = field(connection ? 'Replace password (leave blank to keep)' : 'PostgreSQL password', {
      type: 'password',
      required: !connection,
      maxLength: 4096,
      autocomplete: 'new-password',
    });
    const timeout = field('Connect timeout (seconds)', { value: connection?.connectTimeout ?? 10, type: 'number' });
    port.input.min = 1;
    port.input.max = 65535;
    timeout.input.min = 1;
    timeout.input.max = 30;
    const ssl = el('select', { attrs: { 'aria-label': 'SSL mode' } });
    ['verify-full', 'verify-ca', 'require', 'prefer', 'allow', 'disable'].forEach((value) =>
      ssl.append(el('option', { text: value, attrs: { value } })),
    );
    ssl.value = connection?.sslMode || 'verify-full';
    const detail = editor(
      connection ? `Edit ${connection.name}` : 'Add PostgreSQL profile',
      'Use a PostgreSQL login with the intended privileges and row policies. Testing checks connectivity only.',
      'databases',
      connection ? 'Save profile' : 'Add profile',
      async () => {
        const values = {
          name: name.input.value.trim(),
          host: host.input.value.trim(),
          port: Number(port.input.value),
          database: database.input.value.trim(),
          username: username.input.value.trim(),
          sslMode: ssl.value,
          connectTimeout: Number(timeout.input.value),
        };
        const payload = connection ? { expectedRevision: connection.revision } : values;
        if (connection)
          for (const [key, value] of Object.entries(values)) if (value !== connection[key]) payload[key] = value;
        if (password.input.value) payload.password = password.input.value;
        await requestJson(`${API}/schemii-connections${connection ? `/${encodeURIComponent(connection.id)}` : ''}`, {
          method: connection ? 'PATCH' : 'POST',
          body: payload,
        });
        password.input.value = '';
      },
    );
    detail.content.append(
      section('Connection details', '', [
        el('div', { className: 'admin-field-grid' }, [
          name.node,
          database.node,
          host.node,
          port.node,
          label('SSL mode', ssl),
          timeout.node,
        ]),
      ]),
      section('PostgreSQL credentials', 'People using this profile never see its password.', [
        el('div', { className: 'admin-field-grid' }, [username.node, password.node]),
      ]),
    );
    if (connection)
      detail.content.append(
        section(
          'Remove profile',
          'Remove dependent grants and saved work first. This does not delete the PostgreSQL login.',
          [
            dangerButton('Delete database profile', () =>
              confirmAction({
                title: 'Delete database profile?',
                message: `Delete “${connection.name}”?`,
                details: 'Dependent grants or saved work prevent deletion.',
                confirmLabel: 'Delete profile',
                onConfirm: async () => {
                  await requestJson(
                    `${API}/schemii-connections/${encodeURIComponent(connection.id)}?expectedRevision=${
                      connection.revision
                    }`,
                    { method: 'DELETE' },
                  );
                  await removed('databases', 'Database profile removed.');
                },
              }),
            ),
          ],
        ),
      );
  }
  return { databasePage, editConnection };
}
