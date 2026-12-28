"""Owner-scoped Pi transport. Credentials cross only the private sidecar boundary."""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.authorization import (
    read_instance_grants,
    role_has_instance_scope as role_has_instance_scope,
)
from schemii.common.ai.pi_bindings import PiBindings
from schemii.common.ai.pi_wire import (
    MESSAGES, PiError as PiError, PiReply as PiReply, decode_reply, runtime_notice, size_error,
)
from schemii.common.ai.credential_lease import CredentialBusy, CredentialChanged
from schemii.common.ai.context import compact_tool_context
from schemii.common.metadata.limit_events import LimitEventNotice


class PiRuntime:
    SHARED_CODEX_ID = "instance-codex"

    def __init__(self, client, store, catalog, policy=None, *, opener=None,
                 instance_store=None, auth=None):
        self.client, self.store, self.catalog = client, store, catalog
        self.instance_store, self.auth = instance_store, auth
        self.policy = policy or AiPolicy()
        self._open = opener
        self.bindings = client if isinstance(client, PiBindings) else None
        self._catalog_lock = threading.Lock()
        self._supported = None
        self._supported_until = 0
        # Adapter catalogs describe supported models, not account entitlements.
        # Keep only short-lived, generation-scoped denials, never provider text.
        self._model_denials = {}
        # Account discovery retains only supported model IDs, timestamps and safe
        # errors in memory. Credential generations isolate reconnects and owners.
        self._account_catalogs = {}
        self._instance_codex_catalog = None

    def _account_catalog(self, owner, provider_id, generation):
        now = time.monotonic()
        with self._catalog_lock:
            # A status snapshot can predate a concurrent reconnect. Only prune
            # older generations and always serve the exact observed generation.
            self._account_catalogs = {key: value for key, value in self._account_catalogs.items()
                if now - value["updated"] < self.policy.catalog_max_stale_seconds
                and (key[:2] != (owner, provider_id) or key[2] >= generation)}
            return self._account_catalogs.get((owner, provider_id, generation), {})

    @staticmethod
    def _busy():
        return PiError("busy", status=429, limit_event=LimitEventNotice(
            "ai_provider_credential", "credential_overlap_guard", 1, 1))

    def _discover(self, owner, lease):
        body = {
            "owner": owner, "providerId": lease.provider_id,
            "credentialId": lease.credential_id, "generation": lease.generation,
            "credential": lease.credential,
        }
        client = self.client
        if self.bindings:
            client, ticket = self.bindings.exchange(owner, lease, "refresh")
            body.update(operationId=str(ticket), credentialId=str(ticket))
        else:
            lease.dispatch()
        reply = client.call("/models/refresh", body)
        if reply.get("type") not in ("result", "error") or reply.get("generation") != lease.generation:
            raise CredentialChanged()
        if self.bindings:
            self.bindings.publish(client, ticket, lease, reply)
        else:
            lease.publish(reply)
        if reply.get("type") == "error":
            code = reply.get("code")
            raise PiError(code if code in MESSAGES else "provider_failed")
        models = reply.get("models")
        if reply.get("type") != "result" or not isinstance(models, list) or any(
                not isinstance(item, dict) or item.get("providerId") != lease.provider_id
                or not isinstance(item.get("id"), str) for item in models):
            raise PiError("invalid_response")
        return {item["id"] for item in models}

    def _refresh_account_catalog(self, owner, metadata):
        provider_id, credential_id = metadata["provider_id"], metadata["credential_id"]
        generation = metadata["generation"]
        key = (owner, provider_id, generation)
        previous = self._account_catalog(owner, provider_id, generation)
        acquired = False
        result = {**previous, "updated": time.monotonic(), "checkedAt": datetime.now(timezone.utc).isoformat()}
        try:
            with self.store.lease(owner, credential_id, provider_id) as lease:
                if lease.generation != generation:
                    raise CredentialChanged()
                acquired = True
                ids = self._discover(owner, lease)
            result.update(ids=frozenset(ids), success=time.monotonic(), error=None)
        except Exception as error:
            code = ("busy" if isinstance(error, CredentialBusy) else
                    "credentials_changed" if isinstance(error, CredentialChanged) else
                    error.code if isinstance(error, PiError) else "unavailable")
            result["error"] = (
                "Model availability could not be checked while this account is in use. Try again after the current request finishes."
                if code == "busy" else
                "Connect your provider account again to check model availability."
                if code in {"credentials_required", "credentials_changed"} else
                "Could not refresh this provider's model list. Previously listed models may be outdated; reopen the list to retry."
            )
        # Late discovery must not restore a disconnected/replaced account's list.
        current = next((row for row in self.store.list(owner)
                        if row["credential_id"] == credential_id and row.get("connected")), None)
        if acquired and current and current["generation"] == generation:
            with self._catalog_lock:
                self._account_catalogs[key] = result
        return result

    def _denied_models(self, owner, credentials):
        current = time.monotonic()
        generations = {row["provider_id"]: row["generation"] for row in credentials if row.get("connected")}
        with self._catalog_lock:
            self._model_denials = {key: until for key, until in self._model_denials.items()
                if until > current and (key[0] != owner or key[2] >= generations.get(key[1], 0))}
            return {(key[1], key[3]) for key in self._model_denials
                    if key[0] == owner and key[2] == generations.get(key[1], 0)}

    def _deny_model(self, owner, provider_id, model_id, generation):
        with self._catalog_lock:
            current = time.monotonic()
            self._model_denials = {key: until for key, until in self._model_denials.items() if until > current}
            self._model_denials[owner, provider_id, generation, model_id] = current + self.policy.catalog_refresh_seconds

    def _supported_models(self, owner=None, provider=None, model=None):
        if self.bindings:
            return self.bindings.models(owner, provider, model)
        with self._catalog_lock:
            if self._supported is None or time.monotonic() >= self._supported_until:
                models = self.client.call("/models")["models"]
                if not isinstance(models, list):
                    raise PiError("invalid_response")
                self._supported = models
                self._supported_until = time.monotonic() + self.policy.runtime_status_cache_seconds
            return self._supported

    @staticmethod
    def credential_id(provider_id):
        return {"openai-codex": "codex-prototype", "openai": "openai"}.get(provider_id)

    @staticmethod
    def _instance_scope(zen_scope):
        scope = zen_scope() if callable(zen_scope) else None
        if not isinstance(scope, tuple) or len(scope) != 3:
            raise PiError("instance_access_denied", status=403)
        return scope

    def _status_grants(self, owner, zen_scope, selected):
        if self.instance_store is None:
            return {}
        providers = {actual: public for actual, public in (
            ("opencode", "opencode"), ("openai-codex", self.SHARED_CODEX_ID)
        ) if selected is None or selected == public}
        if not providers:
            return {}
        if zen_scope is None:
            grants = read_instance_grants(self.instance_store, self.auth, owner, providers)
        else:
            # Avoid loading a saved resource when neither instance provider is set up.
            if not any(self.instance_store.status(p)["connected"] for p in providers):
                return {}
            try:
                scope = self._instance_scope(zen_scope)
                grants = read_instance_grants(self.instance_store, self.auth, owner, providers, scope)
            except Exception:
                return {}  # An inaccessible resource is never selectable.
        return {providers[key]: value for key, value in grants.items()}

    def status(self, owner, *, refresh=False, zen_scope=None):
        return self._status(owner, refresh=refresh, zen_scope=zen_scope)

    def _status(self, owner, *, refresh=False, zen_scope=None, selected=None, model=None):
        try:
            supported = self._supported_models(owner, selected, model)
            credentials = self.store.list(owner)
            refresh_results = {}
            if refresh and self.policy.enabled:
                records = [row for row in credentials if row.get("connected")
                           and row["provider_id"] in {"openai-codex", "openai"}]
                # Providers are independent, but each identity shares the turn's
                # credential lease so OAuth rotation cannot race a running chat.
                if records:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(lambda row: self._refresh_account_catalog(owner, row), records))
                        refresh_results = {(row["provider_id"], row["generation"]): result
                                           for row, result in zip(records, results)}
                credentials = self.store.list(owner)
            connected = {row["provider_id"] for row in credentials if row.get("connected")}
            instance_grants = self._status_grants(owner, zen_scope, selected)
            connected.update(instance_grants)
            generations = {row["provider_id"]: row["generation"] for row in credentials if row.get("connected")}
            denied = self._denied_models(owner, credentials)
            zen = self.catalog.snapshot() if self.catalog else {"models": [], "error": None, "checkedAt": None}
            verified_zen = {model["id"] for model in zen["models"]}
            providers = []
            for provider_id, name in (("openai-codex", "ChatGPT Codex"),
                                      ("openai", "OpenAI"), ("opencode", "OpenCode Zen"),
                                      (self.SHARED_CODEX_ID, "Shared ChatGPT Codex")):
                generation = generations.get(provider_id, 0)
                account = self._account_catalog(owner, provider_id, generation)
                refresh_error = refresh_results.get((provider_id, generation), {}).get("error")
                ids = account.get("ids")
                if time.monotonic() - account.get("success", 0) >= self.policy.catalog_max_stale_seconds:
                    ids = None
                models = [{"id": item["id"], "name": item.get("name", item["id"]),
                           "reasoningLevels": item.get("reasoningLevels", ["default"]),
                           "status": "unavailable" if (provider_id, item["id"]) in denied
                               or (ids is not None and item["id"] not in ids) else "active"}
                          for item in supported if item.get("providerId") == (
                              "openai-codex" if provider_id == self.SHARED_CODEX_ID else provider_id)
                          and (provider_id != "opencode" or item["id"] in verified_zen)]
                if provider_id == self.SHARED_CODEX_ID:
                    grants = instance_grants.get(provider_id, [])
                    allowed: dict[str, set[str]] = {}
                    for grant in grants:
                        allowed.setdefault(grant["modelId"], set()).add(grant["reasoningEffort"])
                    if grants:
                        models = [model for model in models if model["id"] in allowed]
                        for model in models:
                            levels = [level for level in model["reasoningLevels"]
                                      if level in allowed[model["id"]]]
                            if "default" in allowed[model["id"]] and "default" not in levels:
                                levels.insert(0, "default")
                            model["reasoningLevels"] = levels
                            if not levels:
                                model["status"] = "unavailable"
                    else:
                        models = []
                authenticated = provider_id in connected
                available = any(model["status"] == "active" for model in models) and authenticated
                item = {"id": provider_id, "name": name, "available": available,
                        "authenticated": authenticated, "models": models,
                        "authMethods": [], "catalogError": refresh_error or account.get("error"),
                        "catalogCheckedAt": account.get("checkedAt")}
                if provider_id == "opencode":
                    item["privacy"] = "Free Zen models may use prompts and selected context for training. Do not send confidential or personal data."
                    item["catalogCheckedAt"] = zen.get("checkedAt")
                    if zen.get("error"):
                        item["catalogError"] = "Could not refresh the free-model catalog. The list uses its last unexpired snapshot."
                if provider_id == self.SHARED_CODEX_ID:
                    item["adminManaged"] = True
                    policies = {(grant["modelId"], grant["reasoningEffort"])
                                for grant in instance_grants.get(provider_id, [])}
                    if len(policies) == 1:
                        item["selectedModelId"], item["selectedReasoningEffort"] = next(iter(policies))
                providers.append(item)
            errors = [f'{provider["name"]}: {provider["catalogError"]}' for provider in providers if provider["catalogError"]]
            return {"enabled": self.policy.enabled, "healthy": True, "providers": providers,
                    "message": " ".join(errors) or None}
        except Exception:
            return {"enabled": self.policy.enabled, "healthy": False, "providers": [],
                    "message": MESSAGES["unavailable"]}

    def cancel(self, owner, turn_id):
        try:
            if self.bindings:
                return self.bindings.cancel(owner, turn_id)
            self.client.call("/turns/cancel", {"owner": owner, "turnId": turn_id})
            return True
        except Exception:
            return False  # Durable cancellation and late-result checks remain authoritative.

    def require_available_model(self, owner, provider_id, model_id):
        """Validate the current owner/provider selection before admitting work."""
        if not self.policy.enabled:
            raise PiError("unavailable", status=503)
        provider = self._provider(owner, provider_id, model_id)
        model = next((m for m in provider.get("models", []) if m["id"] == model_id
                      and m["status"] == "active"), None)
        if not provider.get("available") or model is None:
            raise PiError("model_unavailable", status=409)
        return model

    def _provider(self, owner, provider_id, model=None):
        status = self._status(owner, selected=provider_id,model=model)
        return next((p for p in status["providers"] if p["id"] == provider_id), {})

    def _require_instance_grants(self, owner, zen_scope, provider_id):
        if self.instance_store is None:
            raise PiError("instance_access_denied", status=403)
        scope = self._instance_scope(zen_scope)
        grants = read_instance_grants(self.instance_store, self.auth, owner, [provider_id], scope)
        if not grants:
            raise PiError("instance_access_denied", status=403)
        return scope, grants[provider_id]

    def require_instance_access(self, owner, zen_scope, provider_id="opencode"):
        scope, _ = self._require_instance_grants(owner, zen_scope, provider_id)
        return scope

    def require_instance_policy(self, owner, provider_id, model_id, reasoning_effort, scope):
        if provider_id != self.SHARED_CODEX_ID:
            return None
        _, grants = self._require_instance_grants(owner, scope, "openai-codex")
        return self._select_policy(grants, model_id, reasoning_effort)

    @staticmethod
    def _select_policy(grants, model_id, reasoning_effort):
        grant = next((item for item in grants if item["modelId"] == model_id
                      and item["reasoningEffort"] == reasoning_effort), None)
        if grant is None:
            raise PiError("instance_policy_changed", status=409)
        return grant

    def require_reasoning_effort(self, owner, provider_id, model_id, reasoning_effort="default"):
        if reasoning_effort == "default":
            return
        provider = self._provider(owner, provider_id, model_id)
        model: dict = next((item for item in provider.get("models", []) if item["id"] == model_id), {})
        self._check_reasoning(model, reasoning_effort)

    @staticmethod
    def _check_reasoning(model, reasoning_effort):
        if reasoning_effort != "default" and reasoning_effort not in model.get("reasoningLevels", ()):
            raise PiError("reasoning_unsupported", status=422)

    def test_instance_codex(self, actor="schemii-instance"):
        """Verify the installation credential against Codex's live model endpoint."""
        if self.instance_store is None:
            raise PiError("unavailable", status=503)
        try:
            with self.instance_store.lease("openai-codex") as lease:
                generation = lease.generation
                available_ids = self._discover(actor, lease)
                result = {"connected": True, "checkedAt": datetime.now(timezone.utc).isoformat(),
                          "models": [item for item in self._supported_models(actor)
                                     if item.get("providerId") == "openai-codex"
                                     and item.get("id") in available_ids]}
                lease.check()
            with self._catalog_lock:
                self._instance_codex_catalog = {**result, "generation": generation,
                                                "updated": time.monotonic()}
            return result
        except CredentialBusy:
            raise self._busy() from None
        except Exception as error:
            with self._catalog_lock:
                self._instance_codex_catalog = None
            if isinstance(error, CredentialChanged):
                raise PiError("credentials_changed", status=409) from None
            raise

    def instance_codex_catalog(self):
        status = self.instance_store.status("openai-codex") if self.instance_store else None
        generation = status["generation"] if status and status["connected"] else None
        with self._catalog_lock:
            cached = self._instance_codex_catalog
            if cached and cached["generation"] == generation and (
                    time.monotonic() - cached["updated"] < self.policy.catalog_max_stale_seconds):
                return {"verifiedModels": cached["models"], "catalogCheckedAt": cached["checkedAt"]}
        return {"verifiedModels": [], "catalogCheckedAt": None}

    def disconnect(self, owner, credential_id="codex-prototype"):
        revoked = self.store.delete(owner, credential_id)
        if revoked is not None:
            self.invalidate_credential(owner, credential_id, revoked)

    def invalidate_credential(self, owner, credential_id, revoked):
        """Stop work through the generation retired by a committed replacement or delete."""
        provider_id = {"codex-prototype": "openai-codex", "openai": "openai"}.get(credential_id)
        with self._catalog_lock:
            for cache in (self._account_catalogs, self._model_denials):
                for key in list(cache):
                    if key[:2] == (owner, provider_id) and key[2] <= revoked:
                        del cache[key]
        try:
            if self.bindings:
                self.bindings.reap()
                return
            self.client.call("/credentials/remove", {
                "owner": owner, "credentialId": credential_id, "generation": revoked,
            })
        except Exception:
            pass  # Persisted generation fencing still rejects every late completion.

    def run(self, owner, turn_id, provider_id, model_id, system, prompt, tools,
            on_text=lambda text: None, is_authorized=lambda: True, messages=None,
            reasoning_effort="default", zen_scope=None):
        model = self.require_available_model(owner, provider_id, model_id)
        instance_scope = grant_policy = None
        if provider_id == self.SHARED_CODEX_ID:
            actual_provider = "openai-codex"
            instance_scope, grants = self._require_instance_grants(owner, zen_scope, actual_provider)
            grant_policy = self._select_policy(grants, model_id, reasoning_effort)
        self._check_reasoning(model, reasoning_effort)
        if provider_id == "opencode":
            actual_provider = "opencode"
            instance_scope, grants = self._require_instance_grants(owner, zen_scope, actual_provider)
            grant_policy = grants[0]
        if instance_scope is not None:
            exchange = self.instance_store.lease(actual_provider)
        else:
            credential_id = self.credential_id(provider_id)
            if not credential_id:
                raise PiError("credentials_required", status=401)
            exchange = self.store.lease(owner, credential_id, provider_id)
        try:
            with exchange as lease:
                return self._run(owner, turn_id, provider_id, model_id, system, prompt, tools,
                                 on_text, is_authorized, messages, reasoning_effort, zen_scope,
                                 instance_scope, grant_policy, lease)
        except CredentialBusy:
            raise self._busy() from None
        except CredentialChanged:
            raise PiError("credentials_changed", status=409) from None

    def _run(self, owner, turn_id, provider_id, model_id, system, prompt, tools,
             on_text, is_authorized, messages, reasoning_effort, zen_scope,
             instance_scope, grant_policy, lease):
        if messages is not None and (not isinstance(messages, list) or not messages
                                    or any(not isinstance(message, dict) or message.get("role") not in
                                           {"user", "assistant", "toolResult"} for message in messages)):
            raise PiError("invalid_response")
        context = {"systemPrompt": system,
                   "messages": messages if messages is not None else [
                       {"role": "user", "content": prompt, "timestamp": int(time.time() * 1000)}],
                   "tools": tools}
        context["messages"] = compact_tool_context(system, context["messages"], tools,
                                                    self.policy.context_bytes)
        context_bytes = len(json.dumps(context, ensure_ascii=False).encode())
        if context_bytes > self.policy.context_bytes:
            raise PiError("context_too_large", status=413, limit_event=LimitEventNotice(
                "ai_turn", "ai.context_bytes", self.policy.context_bytes, context_bytes))
        body = {"owner": owner, "turnId": turn_id,
                "providerId": "openai-codex" if provider_id == self.SHARED_CODEX_ID else provider_id,
                "modelId": model_id, "context": context,
                "limits": {"maxConcurrent": self.policy.maximum_concurrent_turns,
                           "maxPerOwner": self.policy.maximum_concurrent_turns_per_user,
                           "timeoutMs": self.policy.provider_timeout_seconds * 1000,
                           "contextBytes": self.policy.context_bytes,
                           "responseBytes": self.policy.response_bytes}}
        if reasoning_effort != "default":
            body["reasoningEffort"] = reasoning_effort
        body.update(credentialId=lease.credential_id, generation=lease.generation,
                    credential=lease.credential)

        def authority():
            if instance_scope is not None:
                if zen_scope() != instance_scope:
                    raise PiError("permission_changed", status=409)
                current_grants = read_instance_grants(
                    self.instance_store, self.auth, owner, [lease.provider_id], instance_scope,
                    generation=lease.generation)
                if grant_policy not in current_grants.get(lease.provider_id, ()):
                    raise PiError("permission_changed", status=409)
            if not is_authorized():
                raise PiError("permission_changed", status=409)
            lease.check()

        ticket = None
        def stop():
            if not self.bindings:
                self.cancel(owner, turn_id)
            elif ticket:
                try:
                    self.bindings.stop(ticket)
                except Exception:
                    # No release on a coordination failure. The durable call
                    # remains due for cleanup independently of the timer.
                    return False

        timer = threading.Timer(self.policy.provider_timeout_seconds, stop)
        timer.daemon = True
        attempted = False
        try:
            authority()
            client = self.client
            if self.bindings:
                client, ticket = self.bindings.exchange(owner, lease, "turn",
                        timeout=self.policy.provider_timeout_seconds + 10, turn=turn_id, model=model_id)
                body.update(operationId=str(ticket), credentialId=str(ticket), turnId=str(ticket))
                authority()
            request = client.request("/turns", body, stream=True)
            timer.start()
            deadline = time.monotonic() + self.policy.provider_timeout_seconds + 10
            # Native replay context has its own bound. Terminal JSON also repeats
            # public content and carries refreshed credentials. NDJSON envelopes
            # must not penalize providers streaming one character at a time.
            event_limit = self.policy.response_bytes * 6 + self.policy.context_bytes + 131072
            total_limit = event_limit + self.policy.response_bytes * 32 + 65536
            total = 0
            text_bytes = 0
            next_authority_check = time.monotonic() + 1
            if not self.bindings:
                lease.dispatch(self.policy.provider_timeout_seconds + 10)
            attempted = True
            with (self._open or client.open)(request, timeout=self.policy.provider_timeout_seconds + 10) as response:
                while True:
                    if time.monotonic() >= deadline:
                        raise PiError("timeout", status=504)
                    raw = response.readline(event_limit + 1)
                    if not raw:
                        raise PiError("invalid_response")
                    total += len(raw)
                    if len(raw) > event_limit or total > total_limit:
                        raise PiError("response_too_large", status=413)
                    event = json.loads(raw)
                    if not isinstance(event, dict):
                        raise PiError("invalid_response")
                    kind = event.get("type")
                    if kind == "text":
                        if time.monotonic() >= next_authority_check:
                            authority()
                            next_authority_check = time.monotonic() + 1
                        text = event.get("text")
                        if not isinstance(text, str):
                            raise PiError("invalid_response")
                        text_bytes += len(text.encode())
                        if text_bytes > self.policy.response_bytes:
                            raise size_error(self.policy, "response_bytes", text_bytes, "response_stream")
                        on_text(text)
                    elif kind in ("result", "error"):
                        if self.bindings:
                            self.bindings.publish(client, ticket, lease, event)
                        else:
                            lease.publish(event)
                        authority()
                        if kind == "error":
                            code = event.get("code")
                            if code == "model_unavailable":
                                self._deny_model(owner, provider_id, model_id, lease.generation)
                            raise PiError(code if code in MESSAGES else "provider_failed",
                                          limit_event=runtime_notice(self.policy, event.get("limit")))
                        return decode_reply(event,self.policy)
                    else:
                        raise PiError("invalid_response")
        except (PiError, CredentialChanged):
            stop()
            raise
        except Exception:
            stop()
            if self.bindings:
                raise PiError("runtime_interrupted", status=503) from None
            raise PiError("provider_failed") from None
        finally:
            timer.cancel()
            body.pop("credential", None)
            if ticket is not None and not attempted:
                lease.withdraw_unsent()
