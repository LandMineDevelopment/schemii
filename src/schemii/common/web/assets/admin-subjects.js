import { element as el } from './dom.js';
import { requestJson, verifyFileGrants } from './http.js';
import { button as btn, field, check } from './accounts-controls.js';
import { lookupWarning, paragraph, record, section, searchList } from './admin-components.js';
import { accessEditor, directAccess, roleAiScopes, aiScopeLabel } from './admin-access.js';
import {
  POOL, accountGrantChecks, accountPatch, canAssign, checkSavedSubject, databaseRoute, editableSubject, grantSummary,
  managedGrants, needsGrantCheck, reviewedRole, sourceLabel,
} from './admin-data.js';
import { scopeIdentity } from './admin-policy.js';
import { reasoningLabel } from './ai-reasoning.js';
import { confirmAction } from './confirmation.js';

const API = '/api/v1/admin';
export function editSubject(
  { users, roles, resources, sources, reload, editor, go, removed, dbName, roleSummary, dashboardSummary,
    appNames, signal, actor, refreshAccess, readPolicies },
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
      for (const grant of set.connections) {
        rows.push(record(dbName(grant), grantSummary(grant), `Source: ${set.name}`));
      }
      for (const dashboard of set.dashboards) {
        const source = dbName({ owner_id: dashboard.connection_owner_id, connection_id: dashboard.connection_id });
        rows.push(record(dashboardSummary(dashboard), source, `Source: ${set.name}`));
      }
    }
    return section(
      'Saved access',
      user.disabled ? 'Sign-in is disabled. These assignments cannot be used.' :
        'Permissions by source, before pending changes. Availability depends on the database.',
      rows.length ? rows : [paragraph('This user has no saved app or database access.')],
    );
  }

  const isRole = kind === 'role';
  const accessTab = isRole ? 'permissions' : 'access';
  const directory = isRole ? 'roles' : 'users';
  const reviewingFile = ['read_only', 'read_write'].includes(selectedConnection?.mode);
  // A failed lookup still identifies a saved SQLite grant by its profile ID.
  const profileId = selectedConnection?.profile.id;
  const fileKind = profileId?.startsWith('work_') ? 'working-copies' : profileId?.startsWith('sqlite_') ? 'snapshots' : null;
  const returnTo = reviewingFile ? databaseRoute(selectedConnection) : fileKind ? `databases/${fileKind}/${profileId}` : directory;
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
  const access = accessEditor(isRole ? subject : direct, { resources, sources, reload, direct: !isRole }, selectedConnection);
  const originalMembers = new Set(subject?.user_ids);
  let includedActor = originalMembers.has(actor);
  const memberships = (isRole ? users : roles).map((item) => ({
    item: isRole ? item : reviewedRole(item),
    ...check(
      isRole ? `${item.display_name || item.username} (${item.username})` : item.name,
      isRole ? originalMembers.has(item.id) : !!subject && item.user_ids.includes(subject.id),
    ),
  }));
  const membershipValues = () => memberships.filter((m) => m.input.checked).map((m) => m.item);
  // A replace-all save cannot safely infer revocation from a missing row in
  // either directory. The account and role inventories are separate reads.
  const savedMemberships = isRole ? subject?.user_ids : subject?.role_ids;
  const represented = new Set(membershipValues().map(item => item.id));
  let expected = subject && editableSubject(kind, isRole ? subject : {
    ...subject, role_ids: subject.role_ids ?? represented, direct_access: direct,
  });
  const incompleteMemberships = savedMemberships && (savedMemberships.length !== represented.size ||
    savedMemberships.some(id => !represented.has(id)));
  const unavailable = role => managedGrants(role).some(grant => !canAssign(sources?.get(grant.connection_id)));
  const blockNewMembers = isRole && unavailable(subject);
  for (const member of memberships) {
    if (!member.input.checked && (isRole ? blockNewMembers : unavailable(member.item))) member.input.disabled = true;
  }
  const getScopes = providers => {
    const own = access.values();
    const scopes = roleAiScopes(own, sources);
    if (!isRole) {
      const selected = membershipValues();
      const capabilities = new Set(own.capabilities);
      for (const role of selected) {
        scopes.push(...roleAiScopes(role, sources));
        for (const capability of role.capabilities) capabilities.add(capability);
      }
      // Existing personal database profiles remain eligible for direct AI policies.
      for (const provider of providers)
        for (const connection of provider.state.connections || []) {
          if (connection.userId !== subject?.id || connection.ownership === 'schemii') continue;
          const connectionId = connection.connectionId ?? connection.id;
          if (capabilities.has(`${connection.product}:access`))
            scopes.push({
              product: connection.product,
              connectionOwnerId: connection.connectionOwnerId ?? connection.owner_id,
              connectionId,
            });
        }
    }
    return [...new Map(scopes.map(scope => [scopeIdentity(scope), scope])).values()];
  };
  const legacyGrants = (isRole ? subject?.connections || [] : directAccess(subject).connections).filter(
    (g) => g.owner_id !== POOL,
  );
  const acknowledgeLegacy = check('Remove these inactive legacy grants when saving', false);
  let ai, activate, refreshInheritedAi;
  const detail = editor(
    subject
      ? `Edit ${isRole ? subject.name : subject.display_name || subject.username}`
      : `Add ${isRole ? 'role' : 'user'}`,
    reviewingFile ? sourceLabel(selectedConnection)
      : isRole ? 'All members inherit these permissions.' : 'Manage this account, its roles and direct permissions.',
    returnTo,
    isRole ? 'Save role' : subject ? 'Save user' : 'Create user',
    async () => {
      if (incompleteMemberships) {
        activate(isRole ? 'members' : accessTab);
        throw new Error('Saved memberships no longer match the directory. Reload the editor before changing access.');
      }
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
        ai?.validate();
      } catch (error) {
        activate('ai');
        throw error;
      }
      const selected = membershipValues();
      const ids = selected.map(item => item.id);
      const savedName = isRole ? expected?.name : expected?.display_name;
      const nextName = name.input.value === savedName ? savedName : name.input.value.trim();
      const next = editableSubject(kind, isRole
        ? { name: nextName, user_ids: ids, ...values }
        : {
            display_name: nextName, is_admin: admin.input.checked, disabled: disabled.input.checked,
            role_ids: ids, direct_access: values,
          });
      // Even an AI-only save must pass the server's comparison first. Sending
      // unchanged assignments would unnecessarily revalidate unavailable datasets.
      const payload = !expected ? { ...next } : isRole ? { ...next, expected } : accountPatch(expected, next);
      if (!isRole) {
        if (payload.role_ids?.length) {
          const existing = new Set(expected?.role_ids);
          const additions = selected.filter(role => !existing.has(role.id));
          if (additions.length) payload.expected_roles = additions;
        }
        if (password.input.value) payload.password = password.input.value;
        if (!savedId) {
          delete payload.disabled;
          payload.username = username.input.value.trim();
        }
      }
      signal.throwIfAborted();
      let result;
      try {
        const changing = isRole
          ? (needsGrantCheck(expected, payload) ? [payload] : [])
          : accountGrantChecks(expected, payload);
        const files = new Set(changing.flatMap(managedGrants).map(grant => grant.connection_id).filter(id => {
          const source = sources?.get(id);
          return source?.mode !== 'server' && canAssign(source);
        }));
        await verifyFileGrants(files, signal);
        signal.throwIfAborted();
        result = await requestJson(
          `${API}/${isRole ? 'roles' : 'accounts'}${savedId ? `/${encodeURIComponent(savedId)}` : ''}`,
          { method: savedId ? (isRole ? 'PUT' : 'PATCH') : 'POST', body: payload },
        );
      } catch (error) {
        const invalidField = error.code === 'username_taken' ? 'username' : error.code === 'role_name_taken' ? 'name'
          : error.details?.fields?.find(issue => issue.location?.length === 2)?.location[1];
        const identityField = {
          name: [name, 'Enter a role name of up to 128 characters.'],
          display_name: [name, 'Enter a display name of up to 128 characters.'],
          username: [username, 'Use 3–64 letters (A–Z), numbers, dots, underscores, @ or hyphens for the username.'],
          password: [password, 'Use 12–256 characters for the password.'],
        }[invalidField];
        if (Array.isArray(identityField)) {
          activate(isRole ? 'permissions' : 'account');
          error.field = identityField[0].input;
          if (error.status === 422) error.message = identityField[1];
        } else if (['snapshot_stale', 'target_changed', 'target_backend_unavailable', 'sqlite_unavailable',
          'snapshot_unavailable', 'working_stale', 'working_unavailable'].includes(error.code)) {
          access.invalidate();
          activate(accessTab);
        } else if (error.status === 409 && (savedId || payload.expected_roles)) {
          const source = payload.expected_roles ? 'a selected role' : 'the record';
          error.message += ` No AI changes were sent by this save. If ${source} changed, cancel and reopen the editor to review current permissions.`;
        }
        throw error;
      }
      savedId = result.id || savedId;
      // Refresh and AI requests can fail independently after this write commits.
      // A manual retry must compare against the saved state and omit any password.
      expected = next;
      password.input.value = '';
      password.input.required = false;
      const affectsActor = isRole ? includedActor || payload.user_ids.includes(actor) : savedId === actor;
      if (isRole) includedActor = payload.user_ids.includes(actor);
      refreshInheritedAi?.();
      if (affectsActor && !signal.aborted) {
        try {
          await refreshAccess();
        } catch (error) {
          if (error.status === 401) throw error;
          throw new Error(`Permissions saved. Could not refresh your account. Review pending AI changes before retrying: ${error.message}`);
        }
      }
      try {
        if (!signal.aborted) await ai?.save(savedId);
      } catch (error) {
        throw new Error(
          `The ${kind} and its app/database permissions were saved. Some AI changes remain unsaved: ${error.message}. Retry Save to finish, or cancel to leave the saved changes in place.`,
        );
      }
      return data => {
        checkSavedSubject(data[directory], savedId, next, kind);
        return `${isRole ? 'Role' : 'User'} saved. Details and permissions verified.`;
      };
    },
    { existing: !!subject, roleName: isRole ? name.input : null },
  );

  const accountFields = [name.node];
  if (!isRole) {
    if (!subject) accountFields.push(username.node);
    accountFields.push(password.node);
  }
  const identity = section(isRole ? 'Role details' : subject ? `Account · ${subject.username}` : 'Account', '', [
    el('div', { className: 'admin-field-grid' }, accountFields),
  ]);
  if (!isRole) {
    if (!subject) identity.append(paragraph('Use at least 12 characters for the initial password.'));
    identity.append(admin.node);
    if (subject) identity.append(disabled.node);
  }
  const lastAdmin = !isRole && subject?.is_admin && !subject.disabled &&
    !users.some(user => user.id !== subject.id && user.is_admin && !user.disabled);
  if (lastAdmin) {
    admin.input.disabled = disabled.input.disabled = true;
    identity.append(paragraph('Keep at least one active administrator. Assign another before disabling or removing this account.'));
  }
  const accessCards = [];
  if (!isRole && subject) accessCards.push(effectiveAccess(subject, membershipValues()));
  const memberSummary = paragraph('');
  memberSummary.setAttribute('role', 'status');
  const syncMembers = () => {
    const selected = membershipValues();
    if (!isRole) access.showRoleAccess(selected);
    const count = originalMembers.size + selected.filter(item => !originalMembers.has(item.id)).length;
    memberSummary.textContent = isRole
      ? `This save affects ${count} ${count === 1 ? 'user' : 'users'}, including removed members.`
      : `${selected.length} of ${memberships.length} roles selected`;
  };
  memberships.forEach((m) => m.input.addEventListener('change', syncMembers));
  syncMembers();
  const memberRows = memberships.map((m) =>
    el(
      'div',
      { className: 'account-grant' },
      [m.node, isRole ? null : roleSummary(m.item)],
    ),
  );
  const members = section(
    isRole ? 'Members & impact' : 'Access through roles',
    isRole
      ? 'Each member receives all permissions in this role.'
      : 'Each selected role grants its full set of permissions.',
    [
      memberSummary,
      !sources ? lookupWarning(reload) : null,
      isRole && subject ? el('div', {}, [el('strong', { text: 'Saved access' }), roleSummary(subject)]) : null,
      sources && memberships.some(member => member.input.disabled)
        ? paragraph('Roles with unavailable profiles cannot receive new members. Refresh or revoke those grants first.')
        : null,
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
  if (access.review) {
    const first = isRole ? [access.apps, access.review] : [access.review, access.apps];
    accessCards.unshift(...first, ...access.cards);
  } else accessCards.push(access.apps, ...access.cards);
  const aiPanel = el('div');
  let loading = false;
  async function openPolicies(tab) {
    if (tab !== 'ai' || ai || loading || signal.aborted) return;
    loading = true;
    aiPanel.replaceChildren(el('p', { text: 'Loading AI access…', attrs: { role: 'status' } }));
    try {
      const [{ stagedAi }, { providers, subjectPolicies }] = await Promise.all([
        import('./admin-policy-editor.js'), readPolicies(),
      ]);
      if (signal.aborted) return;
      ai = stagedAi({
        kind, subject, getScopes: () => getScopes(providers), changed: detail.markDirty,
        providers, resources, policies: subjectPolicies(kind, subject?.id),
      });
      aiPanel.replaceChildren(ai.node);
      detail.content.addEventListener('change', event => {
        if (!event.target.closest('.admin-ai-composer') && event.target.type !== 'search') ai.refresh();
      });
      if (!isRole) showInherited(providers, subjectPolicies);
    } catch (error) {
      if (signal.aborted) return;
      aiPanel.replaceChildren(section('AI access unavailable', error.message, [
        btn('Retry', () => openPolicies('ai'), false, 'refresh'),
      ]));
    } finally {
      loading = false;
    }
  }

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
            await removed(returnTo, isRole ? 'Role deleted.' : 'Account removed.',
              isRole ? includedActor : subject.id === actor);
          },
        }),
      false,
      'delete',
    );
    remove.classList.add('danger');
    remove.disabled = lastAdmin;
    removal.push(
      section(
        'Remove access',
        isRole
          ? 'Deleting this role revokes its grants for all members.'
          : 'Revokes sign-in and grants. Saved work remains.',
        [remove],
      ),
    );
  }
  if (isRole) {
    activate = detail.tabs(
      [
        ['permissions', 'Permissions', [identity, ...accessCards, ...removal]],
        ['members', 'Members', [members]],
        ['ai', 'AI', [aiPanel]],
      ],
      initialTab || 'permissions', openPolicies,
    );
  } else {
    activate = detail.tabs(
      [
        ['account', 'Account', [identity, ...removal]],
        ['access', 'Access', accessCards],
        ['ai', 'AI', [aiPanel]],
      ],
      selectedConnection || subject ? 'access' : 'account', openPolicies,
    );
  }
  if (access.preselect) detail.markDirty();

  function showInherited(providers, subjectPolicies) {
    const inheritedAi = section('AI access through roles');
    aiPanel.append(inheritedAi);
    refreshInheritedAi = () => {
      const savedRoles = new Set(expected?.role_ids);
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
                active ? (savedRoles.has(role.id) ? 'Active' : 'Active after save') : 'Inactive'
              } · Source: role ${role.name}${savedRoles.has(role.id) ? '' : ' · Pending role assignment'}`,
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
    for (const membership of memberships) membership.input.addEventListener('change', refreshInheritedAi);
    disabled.input.addEventListener('change', refreshInheritedAi);
  }
}
