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
before closing results. A failed metadata close still retires the matching
local lease without replaying the write. Shutdown stops admission and joins
both sources and pending delivery before the console and metadata close.

Shutdown before response headers returns the same retryable 503. Once headers
are committed, interrupted streams abort the transfer. The authentication and
request middleware forward ASGI body frames directly, so only the producer can
signal a complete download. Discard partial CSV files even if the initial HTTP
status was 200. A completed transfer remains valid.

## Slow clients

Each preview reserves delivery capacity before response headers or cursors.
One request-owned producer drains tiles sequentially in the original execution
([#13](https://github.com/LandMineDevelopment/schemii/issues/13)). It publishes
the start, execution ID and each page immediately. Even a stalled first send
cannot pause a fetch. Each request stores only its own encoded frames in memory,
sharing the column prefix within a tile. No result files or cross-request cache
are involved. Delivery rechecks current access before each frame and discards
pending data on denial. The default 120-second deadline includes sends. An
interrupted request joins its producer and native cleanup before returning
delivery capacity, so cleanup can extend past the deadline.

Each process allows eight previews and 640 MiB of preview reservations. For
`T` executable tiles, use the smaller of the dashboard limit and `T` times
the per-tile limit for both rows `R` and bytes `B`. Defaults are 10,000 rows
and 8 MiB per tile, 50,000 rows and 32 MiB overall. The reservation is
`B + 260 × (R + 2T + 5) + (T + 3) × page_bytes + 16 MiB`. This covers row
framing and bookkeeping, one lookahead per cursor, working and encoding
space, a frame in delivery and 8 MiB of metadata with assembly space.
Metadata overflow or a frame over the browser's 20 MiB limit ends the stream
with `report_delivery_limit`. These are payload budgets. Size the process for
Python objects, database drivers, socket buffers and other work as well.

Full CSV always runs a fresh query. It keeps its export source during download,
streams one formula-protected page at a time and has a separate 900-second
deadline, two delivery slots and 128 MiB per process. Each reserves
`6 × page_bytes + 16 MiB` for source, conversion and send buffers. A batch
over `2 × page_bytes + 8 MiB` aborts the transfer. Preview caps do not truncate
exports. Both budgets reject immediately with the same retryable 503 if either
slots or bytes are exhausted, including when a configured page or preview is
too large to admit. A rejected stream drops its plan and releases its source
before sending the 503. That send has at most one second or the shorter
stream deadline. The default Console page is 4 MiB. Multiply both budgets
by the number of application processes.

## Short synthetic control

On one local process, a synthetic Console served four 100-row pages of an
integer and 80 ASCII characters, with a no-op grant check. From middleware
entry to first rows send, the median of seven single requests after one warmup
was 0.832 ms at `16a6e4ff` and 1.342 ms with independent delivery. At 50 ms
after four concurrent first-row sends stalled, closed results and free source
permits both went from zero to four. A separate mounted test used one source
slot, five delivery slots and 180 MiB. Four clients stalled at headers, start,
execution and rows. The fifth received 503 before reservation, and revocation
withheld all further rows. These checks do not measure production viewer
capacity, PostgreSQL latency or browser rendering speed.
