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

- **A single object somebody triggered and is waiting on** is dispatched in the interactive band,
  the highest Loom publishes in. That is the file upload (`POST /v1/files`), the single-file
  re-index (`POST /v1/files/{file_id}/index`) and the archive import
  (`POST /v1/archive/import`). "A single object" means that object and the
  work of opening it — its extraction, its rendering, its thumbnail — and stops there. A file
  extracted out of it starts again as a file of its own and is ranked on its own by the decision
  model (the bullet below), so a PST or a nested zip uploaded through the browser is itself
  interactive while each member is dispatched in the band it was ranked into. Pressing upload buys
  the container and the extraction, not the top band for everything the container turns out to
  hold.
- **A sweep over a result set gets a band of its own**, under the interactive one and over
  everything the decision model ranks. `POST /v1/files/index` re-indexes everything a query
  matches, which can be the whole corpus. Somebody pressed it, so it goes ahead of the intake the
  crawler is working through; nobody is sitting in front of its fifty thousand files, so it stays
  behind the one file a person is looking at. A sweep started before going to lunch therefore
  overtakes the stick and not the upload.
- **A schedule an operator pressed** (`POST /v1/beat/{schedule_name}`) has its beat message
  dispatched in the interactive band, which buys "did it start" latency and no more. For a name in
  `PRIORITY_AWARE_SCHEDULES` the run also fans out into indexing work, and that work takes the
  sweep band rather than the message's — `reindex-lost-files-on-idle` is the only such name today,
  it puts up to `reindex_lost_files_max_files` files on the dispatch queue, and that is a sweep
  however it was started. The two bands are `trigger_scheduled_task`'s `priority` and its
  `dispatched_work_priority`.
- **Every other file is ranked on its own by the decision model** — see the `index_prioritization`
  client in [AI features](ai.md#system-one-models). That is every object the crawler takes in and
  every file extracted out of another one, each asked about for what it is rather than for where it
  came from. Its three answers reach three bands of their own, all of them below the two above: a
  press outranks a guess, so the file the model ranks most urgent still goes behind the sweep
  somebody started.

The bands are `TaskPriority` in `backend/common/common/celery_app/_priority.py`, exported as
`IndexingPriority` from `task_scheduling_service.py`. `LOW`, `MEDIUM` and `HIGH` are what the
decision model ranks unasked-for work into and what anything unranked falls back to;
`BULK_ACTION` and `INTERACTIVE_ACTION` are the two the API dispatches a press under.

Three limits are worth knowing before reading anything into a band:

- **Priority is strict, so the lowest band can starve.** Loom declares quorum queues only, and on
  the RabbitMQ `RABBIT_IMAGE_VERSION` pins in `Rabbit/Dockerfile` they carry the graded priority
  levels `BROKER_PRIORITY_LEVELS` counts (`backend/common/common/celery_app/_priority.py`),
  dispatched strictly: there is no interleaving between them,
  and a sustained stream in a higher band delays every lower one for as long as it lasts. A
  corpus-wide `POST /v1/files/index` really does hold the crawler's intake until it drains — and
  it accumulates that intake rather than merely slowing it. The task queues are declared with
  `x-delivery-limit` and neither `x-max-length` nor `x-message-ttl` (`_queues.py`), and the
  crawler has no queue-depth backpressure, so the held-back messages pile up in the broker until
  `vm_memory_high_watermark` (`charts/templates/rabbit/configMap.yaml`) trips publisher flow
  control and blocks the API and the crawler alike. The symptom an operator sees is then "RabbitMQ
  out of memory", not "somebody pressed re-index". Work that needs a guaranteed share rather than
  an ordering needs a queue of its own, not a band.
- **A message published with no band rides in `LOW`.** Nothing here depends on how the broker
  treats an absent priority property, because this stack never sends one: kombu's
  `Producer.publish` defaults `priority` to `0` and py-amqp puts that on the wire as a property
  that is present. `0` is `LOW`, the band that starves. Every publisher therefore names a band —
  `task_default_priority` supplies `MEDIUM` to `.delay()` and `.apply_async()`, and the two send
  helpers in `TaskService` pass it themselves because `app.send_task` does not read that setting.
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
  `unzip_loom_archive` restores the corpus in `MEDIUM`, because restoring an archive is a sweep.

Worker capacity is a separate question from ordering: one undifferentiated pool subscribes to every
task queue except the graveyard, dead, terminal and persister-shard queues, which the `reaper` and
`persister` deployments serve. Every indexing and AI task type therefore competes for the same
prefork slots whatever its band.
