# Android SQLite owner protocol v1

This is a private interface for paired builds. Android write support stays disabled.
Migration 0082 creates no login, installation, grant or provider. Leave Linux
registration, file evidence and custody checks in force. Do not provision this
interface by exposing a socket or giving the client access to a database file.

## APK bootstrap

The separately installed owner verifies the launcher, installation and pinned
release. Bind one client per installation using
`connect(1, clientDeathToken, clientNonce) → (1, ownerNonce, epoch, channel)`.
The two nonces and the epoch are independent random 32-byte values. Transfer a
connected local stream endpoint once. Close unused copies, restore close-on-exec
and reject ancillary data. Retire the epoch on either process death, revocation,
EOF, malformed traffic or a missed liveness deadline, even if a duplicate exists.

Give the owner endpoint and the verified bootstrap facts to the pinned Schemii
executor inside the owner. The APK does not translate operations or SQL. Both
endpoints use [the same codec](../src/schemii/common/sqlite/android/protocol.py).
Represent installation and release digests, nonces, epoch, handles and permits
as 64 lowercase hex digits. Get the expected release digest from trusted
installation state independently of the stream.

- Prefix each UTF-8 JSON object with its unsigned four-byte big-endian size.
  Max 8 MiB, 64 levels. Encode in compact sorted-key order without ASCII escaping.
  JSON numbers are safe integers only. See [scalar tags](../src/schemii/common/sqlite/android/frames.py)
  and [independent vectors](../testing/android-frames.mjs) for lossless values.
- Create one `Transcript(Bootstrap(...), owner=...)` per endpoint and serialize
  access. The client sends `issue("HELLO", boot.hello(), deadline_ms)` first.
  The owner calls `request(receive_frame(sock))`, then
  `answer(request, result=boot.hello())`. The client checks `reply(receive_frame(sock))`.
  A mismatched release, epoch, version, contract or nonce ends the connection.
- [The HELLO fixture](../testing/android-hello.json) includes both full frames.
  For its synthetic bootstrap use the digits 1 through 5 repeated 64 times
  respectively for installation, release, epoch, client nonce and owner nonce.
  Sequence 1 and deadline 3000 use a test clock at 1000 ms. The contract is SHA-256
  of a compact sorted JSON object mapping each of `fields.py`, `frames.py`,
  `operations.py` and `protocol.py` to its lowercase SHA-256. Update the pin and
  vectors together. This check complements the signed release pin.
- Enforce absolute boot-time deadlines including suspend, queue and transport
  waits. The host must bound I/O and interrupt stalled workers independently of
  frame decoding. Ping every 5 seconds when idle. Check for expiry at 15 seconds
  without peer traffic. Never extend a handle's deadline for paging or retry.
  Keep control processing available during work. If a cancellation crosses a
  completed reply, `request` returns an encoded `STALE` reply. Send those bytes
  directly without dispatching work. Otherwise cancel the exact request, await
  its disposition, close retained handles, drain and release before detaching.
- An already expired data request also returns reply bytes without dispatch.
  Discard any owner-side allocation that `answer` did not register. The client
  must call `reply` before delivering anything. On `ExpiredReply`, discard the
  payload, close its `retired_handle` if present and leave siblings running.
  A timed-out mutation is uncertain. Never replay it. A timed-out lease
  transition invalidates the channel.

## Private authority

Installation controls require the authenticated host lease. For each data request
(`OPEN_READ`, `CALL`, `NEXT`, `VALIDATE_DESIGN`, `PLAN`, `MUTATE`), supply
`authorize=lambda binding: issuer.issue(session, binding)` to `issue`.
The owner redeems `request.permit` against `request.binding()` before dispatch.
The input digest covers canonical argument bytes excluding the length prefix.
No raw SQL, cookie, credential or file contents belong in a permit row or log.

Issuance and redemption require different installation-bound PostgreSQL logins.
Each needs schema usage, `pin_session`, only its own entry point, and the
minimal scope lookups. Neither can own the schema, inspect the permit table,
change roles or acquire the other's rights. Scope resolution is trusted local
code on the supplied transaction cursor. It checks the initiating session and
applicable product, grants, revisions, evidence and approval at both ends.
Redemption commits consumption before revalidation. Deny ambiguous outcomes.
No automatic retransmission. Existing claim, commit and delivery checks still
apply. Use authorized receipt lookup to resolve an uncertain mutation.

The protocol rejects operations missing a required domain validator. This slice
does not install an executor, resolve live product operations or open a target.
The recovery fixture exercises the role split on a disposable metadata upgrade.

## Versioned working-file evidence

The private manifest and object fixtures in
`src/schemii/common/sqlite/android/test_inventory.py` define version 2.
The host supplies the installation, exact byte pin and live root records
independently. It owns publication freshness, retirement of writable IDs,
the generation probe, inode marks, backup qualification and kernel locks.
Decoding a manifest alone grants no access.

Migration 0083 keeps the untagged Linux file and its existing review bytes.
Android stores the full directory and database records under a tagged
`file` with no birth time. Its PostgreSQL physical key matches
`physical_key` in the working-file contract and follows the database
across aliases. A direct busy refusal never established a binding. A
reservation that later finished busy did. Earlier receipts lack this
distinction and conservatively keep their evidence.

Use a fresh writable ID, profile, grants, baseline and approvals after
replacement. An unresolved claim survives relabeling, restart and disposal
of its old profile. Never downgrade metadata or a writer while tagged
evidence is present. Android activation stays off pending joint acceptance.

## Verification

Run `python -m unittest schemii.common.sqlite.android.test_frames schemii.common.sqlite.android.test_protocol schemii.common.sqlite.android.test_operations testing.test_owner_handoff`
with `PYTHONPATH=src`, the project dependencies and Node installed. Run
`./start.sh --test-adapters --recovery` for PostgreSQL concurrency and stale
authority, and `./start.sh --test-adapters` for registered providers.


Check both identity encodings with `python -m unittest testing.test_working_identity testing.test_working_review_identity schemii.common.sqlite.android.test_inventory`.
The recovery and `./start.sh --test-adapters --owners 3 --files` fixtures
exercise real PostgreSQL admission and custody with synthetic Android
records. Device qualification is separate.
