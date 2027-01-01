# Diagnosing slow requests

The authenticated `GET /api/system/metrics` response includes the 64 most recent requests lasting at least one second, newest first. The timestamps are UTC. Entries use route templates with no request arguments. They expire at restart. Compare the time of an incident with the guest and host disk latency, memory pressure and the latest worker stage labels. Stage names describe the workload observed at completion and do not establish causation.

| Timing | Scope |
| --- | --- |
| checkout_ms | Time from the ORM call to obtaining a pooled connection when needed, including connection setup |
| sql_ms | Driver execution and any rows prefetched in that call |
| stream_fetch_ms | Iterating the streamed OBD series query, including conversion of the rows |
| sample_format_ms | Building the outgoing chart samples |
| first_byte_ms | Time until the response starts |
| send_ms | Time spent awaiting ASGI sends, including backpressure |
| total_ms | Entire request through the final response |

These measurements overlap. The sample timers apply to the OBD series route. SQL timings can include a wait for the event loop. A lock retry counter of zero still permits waiting inside SQLite.

Worker operation timings cover footage walks, scheduled and targeted discovery, post-scan maintenance and calls to the archive and CPU scheduling loops. The last two include idle checks. Use published decision counts for actual throughput. A targeted scan checks only committed arrivals and does not retire other files. Regular full scans continue to reconcile the library. An archive can reuse a recently measured file count after a same-path replacement. Deletion checks always walk the current tree.
