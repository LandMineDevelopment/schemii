"""Bounded product chat documents; inference context and rows never enter here."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from threading import RLock

from psycopg.types.json import Jsonb
from schemii.common.ai.turns import Attempt, TurnOwners, current_attempt
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.permits import PermitBusy
from schemii.common.metadata.maintenance import Page
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.common.metadata.users import ensure_local_metadata_user


class ConversationStore:
    def __init__(self, factory, policy, product, subject_key="modelId", *, turns=None):
        self.turns = turns or TurnOwners(policy, factory)
        self.factory, self.policy, self.product, self.subject_key = factory, policy, product, subject_key
        self.lock = RLock()
        self.memory, self.preferences = {}, {}

    @contextmanager
    def session(self, owner):
        with self.lock:
            if self.factory is None:
                yield None
            else:
                with self.factory() as connection:
                    with connection.cursor() as cursor:
                        ensure_local_metadata_user(cursor, owner)
                        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"ai:{self.product}:{owner}",))
                        yield cursor

    def settings(self, owner, value=None):
        with self.session(owner) as cursor:
            if cursor is None:
                if value is not None: self.preferences[owner] = deepcopy(value)
                return deepcopy(self.preferences.get(owner, {}))
            if value is not None:
                cursor.execute("INSERT INTO metadata.ai_preferences VALUES (%s,%s,%s) ON CONFLICT(owner_id,product) DO UPDATE SET document=excluded.document RETURNING document", (owner,self.product,Jsonb(value)))
            else:
                cursor.execute("SELECT document FROM metadata.ai_preferences WHERE owner_id=%s AND product=%s", (owner,self.product))
            row = cursor.fetchone()
            return row["document"] if row else {}

    def list(self, owner, subject=None):
        self.prune()
        with self.session(owner) as cursor:
            if cursor is not None:
                cursor.execute("SELECT document - ARRAY['messages','activity','pending'] AS document FROM metadata.ai_conversations WHERE owner_id=%s AND product=%s AND updated_at >= %s AND (%s::text IS NULL OR subject_id=%s) ORDER BY updated_at DESC", (owner,self.product,self._cutoff(),subject,subject))
                return [row["document"] for row in cursor.fetchall()]
            return [deepcopy({k: val for k, val in value.items() if k not in {"messages", "activity", "pending"}})
                    for (actor, _), value in self.memory.items()
                    if actor == owner and (subject is None or value[self.subject_key] == subject)]

    def _cutoff(self):
        return (datetime.now(timezone.utc) - timedelta(days=self.policy.chat_retention_days)).isoformat()

    def subject(self, owner, chat_id):
        """Read the current binding for a turn check without loading its transcript."""
        with self.session(owner) as cursor:
            if cursor is None:
                value = self.memory.get((owner, chat_id))
                if value is not None and value["updatedAt"] >= self._cutoff():
                    return value[self.subject_key]
            else:
                cursor.execute("SELECT subject_id FROM metadata.ai_conversations WHERE owner_id=%s AND product=%s AND id=%s AND updated_at >= %s",
                               (owner, self.product, chat_id, self._cutoff()))
                row = cursor.fetchone()
                if row:
                    return row["subject_id"]
            raise ApiProblem(404, "ai_chat_not_found", "This conversation is unavailable or has expired.")

    def _get(self, cursor, owner, chat_id):
        # Reopening a known chat goes straight to this read, without listing first.
        cutoff = self._cutoff()
        if cursor is None:
            stored = self.memory.get((owner, chat_id))
            value = deepcopy(stored) if stored and stored["updatedAt"] >= cutoff else None
        else:
            cursor.execute("SELECT document FROM metadata.ai_conversations WHERE owner_id=%s AND product=%s AND id=%s AND updated_at >= %s FOR UPDATE",
                           (owner, self.product, chat_id, cutoff))
            row = cursor.fetchone(); value = row["document"] if row else None
        if value is None: raise ApiProblem(404,"ai_chat_not_found","This conversation is unavailable or has expired.")
        return value

    def get(self, owner, chat_id):
        with self.session(owner) as cursor: return self._get(cursor,owner,chat_id)

    def _trim(self, value):
        value["messages"] = value["messages"][-self.policy.message_history_limit:]
        value["activity"] = value["activity"][-self.policy.activity_history_limit:]
        limit = self.policy.context_bytes + self.policy.proposal_bytes_per_turn
        # The existing budget uses ASCII-escaped JSON and the default ", "
        # separator. Dropping the last item leaves [] and removes no separator.
        observed = len(json.dumps(value))
        for key, keep in (("messages", 1), ("activity", 0)):
            items = value[key]
            drop = 0
            while observed > limit and len(items) - drop > keep:
                observed -= len(json.dumps(items[drop]))
                drop += 1
                if drop < len(items):
                    observed -= 2
            if drop:
                del items[:drop]
        if observed > limit:
            raise ApiProblem(413,"ai_chat_size_limit","This conversation exceeds the configured chat size budget. Start a new chat or reduce the action batch.",
                limit_event=LimitEventNotice(f"{self.product}_ai_chat", "ai.context_bytes + ai.proposal_bytes_per_turn", limit, observed))

    def _save(self, cursor, owner, value, *, start=False):
        self._trim(value)
        if start:
            self._start(cursor, owner, value)
        if cursor is None: self.memory[owner,value["id"]] = deepcopy(value)
        else:
            cursor.execute("INSERT INTO metadata.ai_conversations(id,owner_id,product,subject_id,document,updated_at) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET subject_id=excluded.subject_id,document=excluded.document,updated_at=excluded.updated_at", (value["id"],owner,self.product,value[self.subject_key],Jsonb(value),value["updatedAt"]))

    def create(self, owner, value):
        self.prune()
        with self.session(owner) as cursor:
            if cursor is None:
                count = sum(actor == owner for actor, _ in self.memory)
            else:
                cursor.execute("SELECT count(*) AS count FROM metadata.ai_conversations WHERE owner_id=%s AND product=%s AND (updated_at >= %s OR document->>'status'='working')",
                               (owner, self.product, self._cutoff()))
                count = cursor.fetchone()["count"]
            if count >= self.policy.maximum_chats_per_workspace:
                raise ApiProblem(409,"ai_chat_limit",f"The configured conversation limit across your {self.product.title()} resources has been reached. Delete an old chat first.",
                    limit_event=LimitEventNotice(f"{self.product}_ai_chat", "ai.maximum_chats_per_workspace", self.policy.maximum_chats_per_workspace, count))
            self._save(cursor,owner,value)
        return value

    def _start(self, cursor, owner, value):
        attempt = Attempt.message(self.product, owner, value["id"], value["turnId"])
        try:
            self.turns.reserve(cursor, attempt, value["providerId"])
        except PermitBusy as error:
            limit = "maximum_concurrent_turns_per_user" if error.kind == "actor" else "maximum_concurrent_turns"
            raise ApiProblem(429, "ai_busy", "Assistant capacity is in use. Wait for another turn to finish.",
                retryable=True, limit_event=LimitEventNotice(f"{self.product}_ai", f"ai.{limit}", error.limit, error.limit)) from error

    def check_turn(self, owner, chat_id, turn_id, *, include_pending=False):
        with self.session(owner) as cursor:
            try:
                self.turns.check(cursor, Attempt.message(self.product, owner, chat_id, turn_id))
            except MembershipLost:
                return False
            if cursor is None:
                stored = self.memory.get((owner,chat_id), {})
            else:
                cursor.execute("""
                    SELECT document->>'status' AS status, document->>'turnId' AS "turnId"
                      FROM metadata.ai_conversations WHERE product=%s AND owner_id=%s AND id=%s
                """, (self.product, owner, chat_id))
                stored = cursor.fetchone() or {}
            return stored.get("turnId") == turn_id and (
                stored.get("status") == "working" or include_pending and stored.get("status") == "waiting_approval"
            )

    def update(self, owner, chat_id, change, expected=None, *, start=False):
        with self.session(owner) as cursor:
            key=current_attempt.get()
            if key is not None:
                self.turns.require(cursor,self.product,owner,chat_id,key.turn)
            value = self._get(cursor,owner,chat_id)
            if expected is not None and value["revision"] != expected:
                raise ApiProblem(409,"ai_chat_revision_conflict","This chat changed. Refresh before trying again.")
            if key is not None:
                key.match(self.product,owner,chat_id,value.get("turnId"))
                if value["status"] not in {"working","waiting_approval"}:
                    raise ApiProblem(409, "ai_chat_changed", "This assistant turn has ended.")
            change(value)
            value["revision"] += 1
            value["updatedAt"] = datetime.now(timezone.utc).isoformat()
            self._save(cursor,owner,value,start=start)
            return deepcopy(value)

    def delete(self, owner, chat_id):
        with self.session(owner) as cursor:
            self._get(cursor,owner,chat_id)
            if cursor is None: del self.memory[owner,chat_id]
            else: cursor.execute("DELETE FROM metadata.ai_conversations WHERE owner_id=%s AND product=%s AND id=%s", (owner,self.product,chat_id))

    def maintain(self, cursor) -> Page:
        if self.turns.permits is None:
            raise RuntimeError("Shared retention requires an admitted product")
        stale = self.turns.interrupted(cursor, self.product)
        for item in stale:
            self.interrupt(cursor, item)
        cursor.execute("""
            DELETE FROM metadata.ai_conversations WHERE id IN (
                SELECT id FROM metadata.ai_conversations c
                 WHERE product=%s AND document->>'status' IS DISTINCT FROM 'working'
                   AND updated_at < statement_timestamp() - %s * interval '1 day'
                   AND NOT EXISTS (SELECT FROM metadata.ai_attempts a
                       WHERE a.product=c.product AND a.actor=c.owner_id AND a.chat_id=c.id)
                 ORDER BY updated_at, id LIMIT 64 FOR UPDATE OF c SKIP LOCKED
            )
        """, (self.product, self.policy.chat_retention_days))
        count = cursor.rowcount
        return Page(count + len(stale), count == 64 or len(stale) == 64)

    def prune(self, recover=False):
        self.turns.settle_pending()
        if self.turns.permits is not None:
            # The fleet scheduler owns persisted expiry. Local refresh and
            # requests must never delete another member's active chat.
            if recover:
                with self.factory() as connection, connection.cursor() as cursor:
                    for item in self.turns.interrupted(cursor, self.product):
                        self.interrupt(cursor, item)
            return
        cutoff = self._cutoff()
        with self.lock:
            if self.factory is None:
                self.memory = {key:value for key,value in self.memory.items() if value["updatedAt"] >= cutoff}
                if recover:
                    for value in self.memory.values(): self._recover(value)
            else:
                with self.factory() as connection, connection.cursor() as cursor:
                    cursor.execute("DELETE FROM metadata.ai_conversations WHERE product=%s AND updated_at < %s", (self.product,cutoff))
                    if recover:
                        self.turns.interrupted(cursor, self.product)
                        cursor.execute("SELECT owner_id,document FROM metadata.ai_conversations WHERE product=%s AND document->>'status'='working' FOR UPDATE", (self.product,))
                        for row in cursor.fetchall():
                            value=row["document"]; self._recover(value); self._save(cursor,row["owner_id"],value)

    def interrupt(self, cursor, key):
        if cursor is None:
            with self.lock:
                value = self.memory.get((key.actor, key.chat))
                if value and value.get("turnId") == key.turn:
                    self._recover(value)
            return
        cursor.execute("""
            SELECT document FROM metadata.ai_conversations
            WHERE product=%s AND owner_id=%s AND id=%s
              AND document->>'turnId'=%s AND document->>'status'='working' FOR UPDATE
        """,(key.product,key.actor,key.chat,key.turn))
        row = cursor.fetchone()
        if row:
            self._recover(row["document"])
            self._save(cursor,key.actor,row["document"])

    @staticmethod
    def _recover(value):
        if value["status"] == "working":
            value.update(status="failed", pending=None, error="The server restarted during this turn. Inspect the current resource before retrying; actions are never replayed automatically.")
            value["revision"] += 1
