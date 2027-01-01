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

## Owner build inputs and local entry

Use [the build lock](../dev/android-owner.lock.json) with the named
android-shell-app commit. Verify each artifact's SHA-256 **before** unpacking.
The pure wheels supply Python sources. Build the two source archives with
the phone toolchain. Neither Linux wheels nor workstation shared objects
are Android inputs. Keep installation and compilation outside the APK.

Generate the import inventory on a clean CPython 3.14 build host. Stage the
eight pinned phone files and the three inputs from the separate
[scratch lock](../dev/android-scratch.lock.json) under their relative paths
in a private directory. The base package and protocol lock stays unchanged.
Use a separate target directory containing exactly the locked distributions
built for this host, including the C implementation of Psycopg.

```sh
python -ISB src/schemii/common/sqlite/android/build_graph.py "$PHONE_SOURCES" "$HOST_SITE" > owner-graph.json
```

The inventory separates the interpreter and build tool from bootstrap, phone
control, SQLite reads and authority. It includes first-loaded modules, source
hashes and native modules observed on this host. It does not prove the Android
link map or cover future lazy imports. Repeat it for changed inputs. The build
tool checks host sources, versions and import boundaries. The packager must
also authenticate the archives, final binaries and paired release.

- Freeze Python packages into isolated CPython with no site, writable imports
  or bytecode writes. Install only the built-in and frozen importers, in that
  order, and leave `sys.path` empty. Set `PSYCOPG_IMPL=c` before initialization.
  Register the lock's dotted module names and initializers with
  [PyImport_AppendInittab](https://docs.python.org/3.14/c-api/import.html#c.PyImport_AppendInittab)
  and supply the appropriate built-in standard library modules. Include
  ASCII, UTF-8, the inventory timestamp parser and the target's sysconfig
  data. Android ctypes needs the matching libpython in the same namespace.
  Do not copy Linux sysconfig or assume the host extension list is portable.
- Link both Psycopg modules against the same packaged libpq. Record its actual
  TLS libraries, the host's libffi dependency and all remaining transitive
  native dependencies. The existing phone file primitives use `_ctypes`.
  No SQLite probe or driver may use ctypes. Link `_sqlite3` and the scratch
  VFS to **one** SQLite image. Require deserialize. Web routes, the app's
  credential vault and the Python cryptography distribution are outside this
  import set. The owner still redeems permits with its own restricted login.
- The signed host must verify its client, CPython build, SOABI, ABI, native
  initializers, release digest and SQLite linkage before Python runs. Call
  [`schemii.common.sqlite.android.executor.attach(channel, boot, host)`](../src/schemii/common/sqlite/android/executor.py)
  with the local connected socket, verified `Bootstrap` and one `sqlite_ipc.host.Host`.
  The call takes ownership of the socket. Retain the returned control and
  invoke `serve()` once. On withdrawal call `invalidate()` and wait for service
  exit and confirmed cleanup. Never recycle a failed attachment or its epoch.
- This pairing advertises **no data operations**. Its startup probes check
  strict model decoding, an exact integer, deserialize availability and
  libpq parsing without opening files or logging in. Before product reads,
  prove these checks before unlock on the signed device, restricted redemption
  against disposable metadata, and actual native cleanup with the slice 6 VFS.
  Bind the final build inputs and outputs to both releases. A host graph or
  a successful HELLO alone cannot qualify the provider.

## Read-only VFS qualification

The bridge builds [binding.c](../src/schemii/common/sqlite/android/native/binding.c)
and [module.c](../src/schemii/common/sqlite/android/native/module.c) as C11.
Include the paired `arena.h`, SQLite and CPython headers. Link directly to
`libschemii_scratch.so` and the same private SQLite image as `_sqlite3`.
Register `_schemii_vfs` with `PyInit__schemii_vfs` before initializing CPython.
The graph records source digests separately from the observed host modules.
Keep `native/qualification` entirely outside the APK.

1. After acquiring the installation lock and before admitting workers, call
   `schemii_vfs_register_v1(locked_home_fd, driver_sqlite3_vfs_register)`.
   Pass the registrar from the actual driver linkage. Require `SQLITE_OK`.
   The default VFS remains unchanged. The host retains all anchors and supplies
   the scratch adapter around its already loaded image.
2. A trusted worker calls `vfs.working_read` with the retained READ scope after
   redemption. Keep the worker on one thread through cursor and connection
   close. The path comes from the verified directory. The VFS accepts only
   the fixed private read URI, verifies the database anchor around the Unix
   open, delegates shared locking and refuses sidecars. The operation uses
   one host reservation or one zero-size scope. The memory-only main database
   for `vfs.validate_design` keeps the existing 2,048-page ceiling. Both
   openings use file-backed TEMP with no SQLite worker threads.
3. Interrupt through the operation's cancellation object. Discard results on
   a failed check and revalidate delivery separately. Treat `UnconfirmedClose`
   as a failed worker even after its thread exits. Before SQLite closes, the
   binding blocks new operations and checks the disk or memory witness. New
   reads receive `snapshot_busy` until all overlapping closes finish. A missing
   witness or deferred close permanently fences the pool.
   After successful host drain call `schemii_vfs_stop_v1()` before
   releasing physical custody. A nonzero result forbids release or reuse.

For a Linux-only qualification, use a private build directory, matching
CPython 3.14 development files, the staged phone inputs and an SDK containing
the pinned SQLite header and shared libraries. Run from the checkout root
with the project Python dependencies. Use the same SDK for the Python driver.
The test executable registers the binding as a built-in and the fixture
substitutes disposable directories for device custody.

```sh
native=src/schemii/common/sqlite/android/native
cc -std=c11 -O2 -Wall -Wextra -Werror -fvisibility=hidden -pthread \
  -I"$SDK/include" -I"$PHONE_SOURCES/sqlite_owner/native" -I"$native" \
  $(python3.14-config --includes) "$native/binding.c" "$native/module.c" \
  "$native/qualification/probe.c" -L"$SDK/lib" -lschemii_scratch -lsqlite3 \
  $(python3.14-config --embed --ldflags) -o "$BUILD/probe"
LD_LIBRARY_PATH="$SDK/lib" PYTHONPATH="$PWD/src:$PHONE_SOURCES:$HOST_SITE" \
  "$BUILD/probe" -B "$native/qualification/verify.py"
```

The fixture checks the process lock from a separate interpreter, actual
TEMP and sorter use including after deserialize, quota refusal and recovery,
withdrawal, cancellation, file-free validation and deferred close. It does
not qualify a device, select the web service provider or authorize reads.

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
