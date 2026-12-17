"""AI adapters for the same owner-bound database sessions used by the console."""
from typing import Literal
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field, model_validator
from schemii.common.ai.targets import check_source, fingerprint
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.operations import TargetOperation
from .source_decision import LiveSource

OPERATIONS = ('create', 'list', 'inspect', 'execute', 'explain', 'begin', 'commit', 'rollback', 'cancel', 'close', 'copy_upload', 'copy_download')

class RawConsoleAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operation: Literal['create', 'list', 'inspect', 'execute', 'explain', 'begin', 'commit', 'rollback', 'cancel', 'close', 'copy_upload', 'copy_download']
    sessionId: str | None = Field(default=None, pattern=r'^raw_[0-9a-f]{32}$')
    expectedRevision: int | None = Field(default=None, ge=1, strict=True)
    executionId: str | None = Field(default=None, pattern=r'^rex_[0-9a-f]{32}$')
    sql: str | None = Field(default=None, min_length=1, max_length=1024 * 1024)
    commitMode: Literal['manual', 'each_statement', 'whole_run'] = 'manual'
    analyze: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def required_fields(self):
        if self.operation not in {'create', 'list'} and not self.sessionId:
            raise ValueError('Use a discovered sessionId')
        if self.operation in {'execute', 'explain', 'copy_upload', 'copy_download'} and not self.sql:
            raise ValueError('Supply the exact SQL')
        if self.operation not in {'create', 'list', 'inspect'} and self.expectedRevision is None:
            raise ValueError('Supply the reviewed session revision')
        return self


def required_actions(action):
    operation = action['operation']
    ids = [f'console.{operation}']
    if operation == 'explain':
        ids.append('query.analyze' if action.get('analyze') else 'query.explain')
        if action.get('analyze'):
            ids.append('console.execute')
    executes = operation in {'execute', 'copy_upload', 'copy_download'} or operation == 'explain' and action.get('analyze')
    if executes and action.get('commitMode', 'manual') != 'manual':
        ids.append('console.commit')
    if operation == 'execute':
        from schemii.common.postgres.query_plans import query_authorities
        ids.extend('query.' + authority for authority in query_authorities(action['sql']) if authority in {'explain', 'analyze'})
        from pglast import parse_sql
        from pglast.enums import TransactionStmtKind as Kind
        try:
            nodes = parse_sql(action['sql'])
        except Exception:
            # PostgreSQL may accept syntax newer than our parser. Unknown SQL
            # cannot silently acquire transaction or diagnostic authority.
            ids.extend(("console.begin", "console.commit", "console.rollback", "query.explain", "query.analyze"))
            nodes = ()
        for node in nodes:
            if type(node.stmt).__name__ == 'TransactionStmt':
                kind = node.stmt.kind
                ids.append('console.commit' if kind in {Kind.TRANS_STMT_COMMIT, Kind.TRANS_STMT_COMMIT_PREPARED, Kind.TRANS_STMT_PREPARE} else 'console.rollback' if kind in {Kind.TRANS_STMT_ROLLBACK, Kind.TRANS_STMT_ROLLBACK_PREPARED, Kind.TRANS_STMT_ROLLBACK_TO} else 'console.begin')
    return tuple(dict.fromkeys(ids))


def target_operations(action):
    name = action["operation"]
    required = [TargetOperation.RAW_SESSION]
    if name == "copy_upload":
        required.append(TargetOperation.BULK_IMPORT)
    if name == "copy_download":
        required.append(TargetOperation.CSV_EXPORT)
    if name == "explain" or name == "execute" and {"query.analyze", "query.explain"}.intersection(required_actions(action)):
        required.append(TargetOperation.EXPLAIN)
    # Unrestricted SQL and measured plans can change data. COPY TO can
    # also wrap a data-modifying statement with RETURNING.
    if (name in {"execute", "commit", "copy_upload"} or name == "explain" and action.get("analyze")
            or name == "copy_download" and (action.get("commitMode", "manual") != "manual"
                                           or _copy_can_write(action["sql"]))):
        required.append(TargetOperation.AI_WRITE)
    return tuple(required)


def _copy_can_write(sql):
    from pglast import parse_sql
    try:
        statement, = parse_sql(sql)
        query = statement.stmt.query
    except Exception:
        return True
    # Even a SELECT in a raw session can invoke a function with side effects.
    return query is not None


def raw_status(summary):
    """Keep only opaque handles and lifecycle information in history."""
    def status(item):
        return {key: item[key] for key in ("id", "sessionId", "revision", "status", "transactionStatus",
                                           "currentExecutionId", "closed", "pendingWorkRolledBack",
                                           "cancelRequested", "sqlExecuted")
                if key in item}

    outcome = status(summary)
    for key in ("session", "execution"):
        if key in summary:
            outcome[key] = status(summary[key])
    if "sessions" in summary:
        outcome["sessions"] = [status(item) for item in summary["sessions"]]
    return outcome


def _execution_metadata(receipt):
    # Never persist a result set, plan, notice or database error with an approval.
    fields = ("id", "sessionId", "status", "sqlstate", "elapsedMs", "transactionStatus",
              "completedStatements", "createdAt", "resultsTruncated")
    return {key: receipt[key] for key in fields if key in receipt}


def execute(ai, owner, chat, action, authorized, *, expected, sources=None):
    from schemii.schemii.console.raw_session import SessionCreate, SqlCreate
    from schemii.schemii.console.raw_session import build_raw_explain_sql
    request = RawConsoleAction.model_validate(action)
    manager = ai.raw_console
    def check():
        if not authorized():
            raise ApiProblem(409, 'ai_permission_changed', 'The request was stopped or its permissions changed')
    check()
    operation = request.operation
    if operation == 'create':
        workspace = ai.services.workspaces.get(owner, chat.workspace_id)
        return manager.create(owner, chat.workspace_id, SessionCreate(console_id='con_' + uuid4().hex,
            expected_workspace_revision=workspace.revision, expected_settings_revision=ai.services.console.settings(owner).revision), expected=expected)
    if operation == 'list':
        sessions = manager.list_sessions(owner, chat.workspace_id)
        check()
        return sessions
    session = manager.get(owner, chat.workspace_id, request.sessionId,
                          validate_target=operation not in {'close', 'cancel'}, expected=expected)
    if operation == 'inspect':
        def inspect():
            result = {'session': manager.view(session), 'activity': manager.activity(session)}
            check()
            return result

        if not request.executionId:
            return inspect()
        with manager.execution_receipt(session, request.executionId) as receipt:
            return {**inspect(), 'execution': _execution_metadata(receipt)}
    if operation == 'cancel':
        with session['signalLock']:
            if session['revision'] != request.expectedRevision or (request.executionId and session['currentExecutionId'] != request.executionId):
                raise ApiProblem(409, 'console_session_changed', 'The running command changed after review')
            check()
            manager.cancel(session)
        return {'sessionId': session['id'], 'cancelRequested': True}
    if operation == 'close':
        manager.close_session(session, expected_revision=request.expectedRevision)
        return {'sessionId': session['id'], 'closed': True, 'pendingWorkRolledBack': True}
    sql = {'begin': 'BEGIN', 'commit': 'COMMIT', 'rollback': 'ROLLBACK'}.get(operation, request.sql)
    if operation == 'explain':
        sql = build_raw_explain_sql(sql, analyze=request.analyze)
    body = SqlCreate(sql=sql, commit_mode=request.commitMode, expected_revision=request.expectedRevision)
    if operation.startswith('copy_'):
        # A browser chooses/uploads a file or downloads the stream. Models never
        # receive file bytes or an arbitrary filesystem/network capability.
        with session['signalLock']:
            if session['revision'] != request.expectedRevision:
                raise ApiProblem(409, 'console_session_changed', 'Review the current session revision')
            check()
            direction = 'upload' if operation == 'copy_upload' else 'download'
            ticket = manager.ticket(session, body, direction)
            session['tickets'][ticket['id']]['isAuthorized'] = authorized
            session['tickets'][ticket['id']]['expectedRevision'] = request.expectedRevision
        base = f'/api/v1/schemii/workspaces/{chat.workspace_id}/console/sessions/{session["id"]}/copy/{direction}s/{ticket["id"]}'
        return {'effect': 'browser_copy_handoff', 'direction': direction, 'sessionId': session['id'], 'ticketId': ticket['id'], 'url': base, 'method': 'PUT' if direction == 'upload' else 'GET', 'sql': sql, 'sqlExecuted': False}
    check()
    execution = manager.reserve(session, body, approved_sources=sources)
    from schemii.common.query_executions.cancellation import cancellable_connection
    try:
        with cancellable_connection(session["raw"].connection):
            manager.run(session, execution, body, is_authorized=authorized)
    finally:
        if execution["status"] == "reserved":
            execution.update(status="cancelled")
            manager.release(session)
    with manager.execution_receipt(session, execution["id"]) as receipt:
        summary = _execution_metadata(receipt)
        check()
        return summary

class RawResults(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sessionId: str = Field(pattern=r'^raw_[0-9a-f]{32}$')
    executionId: str = Field(pattern=r'^rex_[0-9a-f]{32}$')


def results(ai, owner, chat, arguments, *, sources=None):
    request = RawResults.model_validate(arguments)
    if not chat.capabilities.structured_data_read:
        raise ApiProblem(403, 'ai_permission_required', 'Enable Analyze query results')
    workspace = ai.services.workspaces.get(owner, chat.workspace_id)
    binding = check_source(ai.connection_access, owner, workspace, TargetOperation.RAW_SESSION)
    session = ai.raw_console.get(owner, chat.workspace_id, request.sessionId, expected=binding)
    with ai.raw_console.execution_receipt(session, request.executionId, sources=sources) as receipt:
        if sources is not None:
            digest = fingerprint(binding)
            sources.add(LiveSource(digest, result=TargetOperation.RAW_SESSION))
            with session["signalLock"]:
                if request.executionId in session["plans"]:
                    sources.add(LiveSource(digest, result=TargetOperation.EXPLAIN))
        response = _sample_results(ai.policy, request, receipt)
        current = ai.repository.get_chat(owner, chat.id)
        if current.revision != chat.revision or not current.capabilities.structured_data_read:
            raise ApiProblem(409, 'ai_permission_changed', 'Result access changed during inspection')
        ai._check_delivery(binding)
        return response


def _sample_results(policy, request, receipt):
    import json
    response = {'sessionId': request.sessionId, 'executionId': request.executionId,
                'status': receipt['status'], 'results': [], 'transientData': True,
                'sampled': False, 'omittedResults': 0, 'notices': [],
                'sampleNotice': 'Values are bounded samples from this session. SQL was not replayed.'}
    budget = policy.result_context_bytes
    remaining = policy.result_context_rows
    def fits():
        return len(json.dumps(response, ensure_ascii=False, default=str).encode()) <= budget
    for source in receipt['results']:
        result = {key: value for key, value in source.items() if key != 'rows'}
        result.update(rows=[], returnedRows=0, sampled=bool(source.get('truncated')))
        response['results'].append(result)
        if not fits():
            response['results'].pop()
            response['omittedResults'] += 1
            response['sampled'] = True
            continue
        for row in source.get('rows', []):
            if remaining == 0:
                break
            result['rows'].append(row)
            if not fits():
                result['rows'].pop()
                break
            remaining -= 1
        result['returnedRows'] = len(result['rows'])
        result['sampled'] |= result['returnedRows'] != len(source.get('rows', []))
        response['sampled'] |= result['sampled']
    if receipt.get('errorMessage'):
        response['errorMessage'] = receipt['errorMessage']
        if not fits():
            response.pop('errorMessage')
            response['sampled'] = True
    for notice in receipt.get('notices', []):
        response['notices'].append(notice)
        if not fits():
            response['notices'].pop()
            response['sampled'] = True
            break
    # Counters and sampling flags can grow after the last row was considered.
    while not fits() and response['results']:
        response['results'].pop()
        response['omittedResults'] += 1
        response['sampled'] = True
    return response
