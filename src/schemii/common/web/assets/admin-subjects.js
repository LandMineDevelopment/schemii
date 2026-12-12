import { element as el } from './dom.js';
import { requestJson } from './http.js';
import { button as btn, field, check } from './accounts-controls.js';
import { paragraph, record, section, searchList } from './admin-components.js';
import { accessEditor, directAccess, roleAiScopes, aiScopeLabel } from './admin-access.js';
import { stagedAi } from './admin-policy-editor.js';
import { scopeIdentity } from './admin-policy.js';
import { reasoningLabel } from './ai-reasoning.js';
import { confirmAction } from './confirmation.js';

const API = '/api/v1/admin';
const POOL = 'user_schemii_connection_pool';

function groupedAccess(access) {
  const cards = [
    section('App access without a database', 'Choose app permissions here. Enable tools separately for each database.', [
      el(
        'div',
        { className: 'admin-capabilities' },
        access.capabilities.map((item) => item.node),
      ),
    ]),
  ];
  function grants(name, items, describe) {
    const rows = items.map((item) => item.node);
    return rows.length > 5 ? [searchList(name, rows, undefined, { searchText: i => describe(items[i]) })] : rows;
  }
  cards.push(
    section(
      'Database access',
      'PostgreSQL controls the rows, columns and operations available to these profiles.',
      access.profiles.length
        ? grants('profiles', access.profiles, ({ connection }) => `${connection.name || connection.database} ${connection.username}`)
        : [paragraph('No database profiles are available. Add one in Databases.')],
    ),
  );
  if (access.dashboards.length)
    cards.push(
      section(
        'Shared dashboards',
        'Enable Schemer and the matching database in this access set.',
        grants('dashboards', access.dashboards, ({ dashboard, enabled, select }) => {
          const connection = enabled.input.checked && select.value ? select.selectedOptions[0].text : '';
          return `${dashboard.name || dashboard.id} ${connection}`;
        }),
      ),
    );
  return cards;
}

export function editSubject(
  { users, roles, providers, resources, editor, go, removed, dbName, roleSummary, subjectPolicies, appNames },
  kind,
  subject,
  selectedConnection,
  initialTab,
) {
  function effectiveAccess(user, memberships) {
    const sets = [
      { name: 'Direct access', ...directAccess(user) },
      ...memberships.map((r) => ({ ...r, name: `Role: ${r.name}` })),
    ];
    const rows = [];
    for (const set of sets) {
      if (set.capabilities.length) rows.push(record('App access', appNames(set), `Source: ${set.name}`, null));
      for (const grant of set.connections)
        rows.push(
          record(
            dbName(grant),
            `${appNames(set) || 'No app permissions'} · ${
              grant.allow_authoring ? 'App tools enabled' : 'Dashboard use only'
            }`,
            `Source: ${set.name}`,
            null,
          ),
        );
    }
    return section(
      'Saved effective access',
      `${
        user.disabled ? 'Sign-in is disabled; these saved assignments are currently unusable. ' : ''
      }Current permissions by source. Save to apply changes below.`,
      rows.length ? rows : [paragraph('This user has no saved app or database access.')],
    );
  }

  const isRole = kind === 'role';
  const accessTab = isRole ? 'permissions' : 'access';
  const returnTo = isRole ? 'roles' : 'users';
  let savedId = subject?.id;
  const name = field(isRole ? 'Role name' : 'Display name', {
    value: isRole ? subject?.name : subject?.display_name,
    maxLength: 128,
  });
  const username = field('Username', { value: subject?.username, maxLength: 64, minLength: 3 });
  const password = field(subject ? 'Reset password (leave blank to keep)' : 'Initial password', {
    type: 'password',
    required: !subject,
    autocomplete: 'new-password',
    minLength: 12,
    maxLength: 256,
  });
  const admin = check('Administrator — manage all users, roles, and connections', subject?.is_admin);
  const disabled = check('Disable sign-in and revoke sessions', subject?.disabled);
  const direct = directAccess(subject);
  const preselectDirect =
    !isRole &&
    selectedConnection &&
    !direct.connections.some((grant) => grant.connection_id === selectedConnection.id && grant.owner_id === POOL);
  const accessValue = isRole
    ? subject
    : preselectDirect
    ? {
        ...direct,
        connections: [
          ...direct.connections,
          { connection_id: selectedConnection.id, owner_id: POOL, allow_authoring: false },
        ],
      }
    : direct;
  const access = accessEditor(accessValue, resources, { selectedConnection });
  const memberships = (isRole ? users : roles).map((item) => ({
    item,
    ...check(
      isRole ? `${item.display_name || item.username} (${item.username})` : item.name,
      isRole ? subject?.user_ids.includes(item.id) : item.user_ids.includes(subject?.id),
    ),
  }));
  const membershipValues = () => memberships.filter((m) => m.input.checked).map((m) => m.item);
  const getScopes = () => {
    const own = access.values();
    const scopes = roleAiScopes(own);
    if (!isRole) {
      for (const role of membershipValues()) scopes.push(...roleAiScopes(role));
      // Existing personal database profiles remain eligible for direct AI policies.
      for (const provider of providers)
        for (const connection of provider.state.connections || []) {
          if (connection.userId !== subject?.id || connection.ownership === 'schemii') continue;
          const capabilities = [...own.capabilities, ...membershipValues().flatMap((role) => role.capabilities)];
          if (capabilities.includes(`${connection.product}:access`))
            scopes.push({
              product: connection.product,
              connectionOwnerId: connection.connectionOwnerId ?? connection.owner_id,
              connectionId: connection.connectionId ?? connection.id,
            });
        }
    }
    return scopes.filter((s, i, list) => list.findIndex((other) => scopeIdentity(other) === scopeIdentity(s)) === i);
  };
  const legacyGrants = (isRole ? subject?.connections || [] : directAccess(subject).connections).filter(
    (g) => g.owner_id !== POOL,
  );
  const acknowledgeLegacy = check('Remove these inactive legacy grants when saving', false);
  let ai, activate;
  const detail = editor(
    subject
      ? `Edit ${isRole ? subject.name : subject.display_name || subject.username}`
      : `Add ${isRole ? 'role' : 'user'}`,
    isRole ? 'All members inherit these permissions.' : 'Manage this account, its roles and direct permissions.',
    returnTo,
    isRole ? 'Save role' : subject ? 'Save user' : 'Create user',
    async () => {
      let values;
      try {
        if (legacyGrants.length && !acknowledgeLegacy.input.checked)
          throw new Error('Review and confirm removal of the inactive legacy database grants before saving.');
        values = access.values();
      } catch (error) {
        activate(accessTab);
        throw error;
      }
      try {
        ai.validate();
      } catch (error) {
        activate('ai');
        throw error;
      }
      const payload = isRole
        ? { name: name.input.value.trim(), user_ids: membershipValues().map((u) => u.id), ...values }
        : {
            display_name: name.input.value.trim(),
            is_admin: admin.input.checked,
            role_ids: membershipValues().map((r) => r.id),
            direct_access: values,
            ...(password.input.value ? { password: password.input.value } : {}),
            ...(savedId ? { disabled: disabled.input.checked } : { username: username.input.value.trim() }),
          };
      const result = await requestJson(
        `${API}/${isRole ? 'roles' : 'accounts'}${savedId ? `/${encodeURIComponent(savedId)}` : ''}`,
        { method: savedId ? (isRole ? 'PUT' : 'PATCH') : 'POST', body: payload },
      );
      savedId = result.id || savedId;
      password.input.value = '';
      password.input.required = false;
      try {
        await ai.save(savedId);
      } catch (error) {
        throw new Error(
          `The ${kind} and its app/database permissions were saved. Some AI changes remain unsaved: ${error.message}. Retry Save to finish, or cancel to leave the saved changes in place.`,
        );
      }
    },
  );

  const accountFields = [name.node];
  if (!isRole) {
    if (!subject) accountFields.push(username.node);
    accountFields.push(password.node);
  }
  const identity = section(isRole ? 'Role details' : 'Account', subject && !isRole ? subject.username : '', [
    el('div', { className: 'admin-field-grid' }, accountFields),
  ]);
  if (!isRole) {
    if (!subject) identity.append(paragraph('Use at least 12 characters for the initial password.'));
    identity.append(admin.node);
    if (subject) identity.append(disabled.node);
  }
  const accessCards = [];
  if (!isRole && subject)
    accessCards.push(
      effectiveAccess(
        subject,
        roles.filter((r) => r.user_ids.includes(subject.id)),
      ),
    );
  const memberSummary = paragraph('');
  memberSummary.setAttribute('role', 'status');
  const syncMembers = () => {
    const count = new Set([...(subject?.user_ids || []), ...membershipValues().map((u) => u.id)]).size;
    memberSummary.textContent = isRole
      ? `This save affects ${count} ${count === 1 ? 'user' : 'users'}, including removed members.`
      : `${membershipValues().length} of ${memberships.length} roles selected`;
  };
  memberships.forEach((m) => m.input.addEventListener('change', syncMembers));
  syncMembers();
  const memberRows = memberships.map((m) =>
    el(
      'div',
      { className: 'account-grant' },
      [m.node, !isRole && el('small', { text: roleSummary(m.item) })].filter(Boolean),
    ),
  );
  const members = section(
    isRole ? 'Members & impact' : 'Access through roles',
    isRole
      ? 'Each member receives all permissions in this role.'
      : 'Each selected role grants its full set of permissions.',
    [
      memberSummary,
      searchList(
        isRole ? 'members' : 'available roles',
        memberRows,
        isRole ? 'No users available.' : 'No roles yet. Create one in Roles.',
      ),
    ],
  );
  if (!isRole) accessCards.push(members);
  if (legacyGrants.length)
    accessCards.push(
      section(
        'Inactive legacy database grants',
        'Saving removes these inactive grants. The private profiles remain. Reassign their dashboards to replacement profiles before saving.',
        [paragraph(legacyGrants.map(dbName).join(', ')), acknowledgeLegacy.node],
      ),
    );
  accessCards.push(...groupedAccess(access));
  ai = stagedAi({
    kind,
    subject,
    getScopes,
    changed: detail.markDirty,
    providers,
    resources,
    policies: subjectPolicies(kind, subject?.id),
  });
  detail.content.addEventListener('change', (event) => {
    if (!event.target.closest('.admin-ai-composer') && event.target.type !== 'search') ai.refresh();
  });
  const removal = [];
  if (subject) {
    const confirmLabel = isRole ? 'Delete role' : 'Remove account';
    const remove = btn(
      confirmLabel,
      () =>
        confirmAction({
          title: isRole ? 'Delete role?' : 'Remove user account?',
          message: `Remove “${isRole ? subject.name : subject.display_name || subject.username}”?`,
          details: 'This takes effect immediately and discards pending edits on this page.',
          confirmLabel,
          onConfirm: async () => {
            await requestJson(`${API}/${isRole ? 'roles' : 'accounts'}/${encodeURIComponent(subject.id)}`, {
              method: 'DELETE',
            });
            await removed(returnTo, isRole ? 'Role deleted.' : 'Account removed.');
          },
        }),
      false,
      'delete',
    );
    remove.classList.add('danger');
    removal.push(
      section(
        'Remove access',
        isRole
          ? 'Deleting this role revokes its grants for all members.'
          : 'Removing an account revokes sign-in and grants. Their saved work remains.',
        [remove],
      ),
    );
  }
  if (isRole) {
    activate = detail.tabs(
      [
        ['permissions', 'Permissions', [identity, ...accessCards, ...removal]],
        ['members', 'Members', [members]],
        ['ai', 'AI', [ai.node]],
      ],
      initialTab || 'permissions',
    );
  } else {
    const inheritedAi = section('AI access through roles');
    const refreshInheritedAi = () => {
      const rows = [];
      for (const role of membershipValues())
        for (const policy of subjectPolicies('role', role.id)) {
          const provider = providers.find((p) => p.path === policy.path);
          const active =
            !disabled.input.checked &&
            policy.active !== false &&
            provider.state.connected &&
            (policy.path !== 'shared-codex' ||
              (provider.state.verifiedModels || []).some((model) => model.id === policy.modelId));
          rows.push(
            record(
              aiScopeLabel(policy, resources),
              `${provider.name}${policy.modelId ? ` · ${policy.modelId} · ${reasoningLabel(policy.reasoningEffort)}` : ''}`,
              `${
                active ? (role.user_ids.includes(subject?.id) ? 'Active' : 'Active after save') : 'Inactive'
              } · Source: role ${role.name}${role.user_ids.includes(subject?.id) ? '' : ' · Pending role assignment'}`,
              btn(`Edit role ${role.name}`, () => go(`roles/${encodeURIComponent(role.id)}`)),
            ),
          );
        }
      inheritedAi.replaceChildren(
        el('h2', { text: 'AI access through roles' }),
        paragraph(
          'These policies come from the selected roles. Edit the source role to change a policy for all its members.',
        ),
        ...(rows.length ? rows : [paragraph('The selected roles grant no AI access.')]),
      );
    };
    refreshInheritedAi();
    detail.content.addEventListener('change', refreshInheritedAi);

    activate = detail.tabs(
      [
        ['account', 'Account', [identity, ...removal]],
        ['access', 'Access', accessCards],
        ['ai', 'AI', [ai.node, inheritedAi]],
      ],
      selectedConnection || subject ? 'access' : 'account',
    );
  }
  if (preselectDirect || (isRole && !subject && selectedConnection)) detail.markDirty();
}
