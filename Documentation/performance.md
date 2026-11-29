# Performance

How to find out what Loom is spending time on.

For the frontend specifically — profiling the running app, and measuring what the result list
does under a real corpus — see [Frontend debugging](frontend-debugging.md).

## Finding out which request is slow

Every API response carries a `Server-Timing` header reporting how long the API spent on it, under
the route template that served it:

```text
Server-Timing: total;dur=182.4;desc="/v1/files/{file_id}/preview"
```

Browser devtools shows this on the Timing tab of each request in the network panel, which is enough
to tell a slow search apart from slow document previews without reaching for the pod logs. The
route template is reported rather than the path, so every preview is one endpoint rather than one
entry per file. The header is exposed through CORS, so a frontend served from another origin can
read it too.

The header is added by `backend/api/api/server_timing.py` and exposed in
`backend/api/api/api.py`.

## Which indexing work goes first

An upload made through the browser while the crawler is working through a stick lands in the same
`dispatch_index_file` queue as the stick's objects. What decides the order is the priority on the
message, and who is entitled to raise it is a policy rather than a per-route decision:

- **A single object somebody triggered and is waiting on** is dispatched in the high band. That is
  the file upload (`POST /v1/files`), the single-file re-index (`POST /v1/files/{file_id}/index`)
  and the archive import (`POST /v1/archive/import`). "A single object" means that object and the
  work of opening it — its extraction, its rendering, its thumbnail — and stops there. A file
  extracted out of it starts again as a file of its own and is ranked on its own by the decision
  model (the bullet below), so a PST or a nested zip uploaded through the browser is itself high
  while each member is dispatched in the band it was ranked into. Pressing upload buys the
  container and the extraction, not a high band for everything the container turns out to hold.
- **A sweep over a result set stays in the normal band.** `POST /v1/files/index` re-indexes
  everything a query matches, which can be the whole corpus; raising it would make a fifty-thousand
  file sweep and one browser upload the same urgency, and the one file a person is looking at would
  queue behind the sweep they started before going to lunch.
- **A schedule an operator pressed** (`POST /v1/beat/{schedule_name}`) is dispatched in the high
  band, and for a name in `PRIORITY_AWARE_SCHEDULES` the band reaches the indexing work the run
  dispatches as well as the beat message itself. Today that is `reindex-lost-files-on-idle` alone,
  which is a sweep — the exception to the bullet above, and it holds only because
  `reindex_lost_files_max_files` caps the burst at a hundred files by default. Raise that setting
  far and the press starts competing with the upload it was meant to sit beside. For every other
  schedule the band moves the beat message and nothing else, which buys "did it start" latency and
  no more.
- **Every other file is ranked on its own by the decision model** — see the `index_prioritization`
  client in [AI features](ai.md#system-one-models). That is every object the crawler takes in and
  every file extracted out of another one, each asked about for what it is rather than for where it
  came from. The model can itself answer `HIGH`, so a file it ranks urgent shares the high band
  with interactive work.

The two bands the API chooses between are named at the call sites as `INTERACTIVE_ACTION` and
`BULK_ACTION` (`backend/common/common/services/task_scheduling_service.py`), beside the
`IndexingPriority` they resolve to.

Two limits are worth knowing before reading anything into a band:

- **The broker has two bands, not three levels.** Loom declares quorum queues only, and on
  RabbitMQ 4.x — pinned by `RABBIT_IMAGE_VERSION` in `Rabbit/Dockerfile` — they carry `[0, 4]` as
  normal and anything above `4` as high, at a 2:1 ratio. `LOW` and `MEDIUM` are therefore
  indistinguishable, and `HIGH` is the only value that moves a message at all.
- **A priority only ever orders a queue against itself.** Loom declares one queue per task name,
  and the band rides a file's whole pipeline rather than just the message that starts it:
  `index_file_task` republishes its chain with the band it was given, and hands it on to
  `tika_processing` → `schedule_attachments`. It reaches the end of that file there: the
  `dispatch_index_file` one level deeper carries the band the extracted file was ranked into, not
  its container's. So the queues this reorders are the two dispatch queues —
  `dispatch_index_file`, shared by the upload route, crawler intake, the archive import's
  plain-file fallback and the attachment fan-out, and `dispatch_reindex_file` — and then
  `index_file_task` and the tika, render and thumbnail queues beneath it, which is where contention
  shows up as interactive latency. Translation and summarisation sit inside the tika chain and are
  reached by messages carrying a band; only tagging and archive export take no band at all. (The
  short names here abbreviate the real queue names, which are the `loom:`-prefixed dotted task
  names `_queues.py` builds — the full name of the first is
  `loom:worker.index_file.dispatch_tasks.dispatch_index_file`.) An archive import hands its band on
  only as far as the blob being a file: when the blob really is an importable archive,
  `unzip_loom_archive` restores the corpus in the normal band, because restoring an archive is a
  sweep.

Worker capacity is a separate question from ordering: one undifferentiated pool subscribes to every
task queue except the graveyard, dead, terminal and persister-shard queues, which the `reaper` and
`persister` deployments serve. Every indexing and AI task type therefore competes for the same
prefork slots whatever its band.
