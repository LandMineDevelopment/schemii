# Dashboard source capacity

Run one application process with one event loop behind the HTTPS proxy. Its
[ingress limits](runtime-parity.md) count sockets and active requests. Inside
the application, admission bounds report work before session resolution, body
parsing, planning, catalog access and PostgreSQL profile waits. Idle browsers
hold no report permit or dedicated database connection.

| Per process | Active sources | FIFO waiters | Maximum admission wait |
| --- | ---: | ---: | ---: |
| Dashboard reads, saves, context, selectors, plans, queries and previews | 4 | 8 | 200 ms |
| Fresh full CSV exports (tile form or query) | 2 | 4 | 200 ms |

The same gate covers compatibility and streaming execution URLs regardless of
query parameters. Order is by arrival within each class. A full queue rejects
immediately. Expiry and shutdown also reject new work. The application returns
HTTP 503 with `report_capacity_exceeded`, `retryable: true`, a request ID,
`Cache-Control: no-store` and `Retry-After: 1`. Wait at least that long and
stagger refreshes. A busy response makes no assertion about identity or report
existence. Every admitted request still undergoes normal origin, authentication,
capability, ownership, revision and current grant checks.

## Operating envelope

Four interactive slots allow concurrent readers on one profile. Two separate
exports keep long downloads from consuming all interactive slots. On the
default two-CPU, 2 GiB application, these are conservative concurrency bounds.
Each source can overlap one native operation with one live access check. A
private AnyIO limiter allows up to 12 such calls, including report authentication.
Two additional native slots are reserved for interrupting work. Synchronous
FastAPI handlers still use the ordinary AnyIO pool under the same source gate.
Report bursts cannot enqueue session lookups in the asyncio default executor.
Authenticated DELETE controls and independent readiness stay outside this gate.

Existing database limits apply independently. Defaults allow 16 regular metadata
connections plus separate readiness, 20 ordinary target connections overall and
4 per profile revision, with at most 19 and 3 retained respectively. Console
live reads have their own limit of 12. A hot profile can still hit its five-second
acquisition timeout. Other products compete for database capacity. Extra API
processes multiply these process-local budgets and split live cursor ownership.
The [capacity campaign](single-server-capacity.md) must measure sustainable
viewer counts under a representative mix of profiles, reports and clients.

## Source and delivery ownership

JSON releases its source once the response is materialized. For NDJSON and CSV,
the producer calls `schemii.schemer.admission.release_source()` after all native
work has joined and the final result has closed, before delivering completion.
This synchronous, idempotent call uses the request context inherited by producer
tasks. It returns only the source permit. The outer ASGI call provides fallback
release for validation errors, disconnects and failures. Cancellation joins
late native operations, retires late reservations and interrupts running work
before closing results. Shutdown stops admission and drains sources before the
console and metadata close.

Shutdown before response headers returns the same retryable 503. Once headers
are committed, interrupted streams abort the transfer. The authentication and
request middleware forward ASGI body frames directly, so only the producer can
signal a complete download. Discard partial CSV files even if the initial HTTP
status was 200. A completed transfer remains valid.

A producer that buffers results must reserve a separate delivery budget before
opening cursors and retain it through final send or discard. It must recheck
authority before sending sensitive buffered data. Source release grants no
storage or delivery rights. The current pull stream can still hold a source
while a rows send stalls, subject to the preview or export deadline. Decoupling
that delivery and bounding aggregate buffered bytes belongs to
[#362](https://github.com/LandMineDevelopment/schemii/issues/362).
