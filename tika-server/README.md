# Tika container image

`Dockerfile` builds Loom's Tika image on top of `apache/tika`, adding the OCR language packs,
ImageMagick and scikit-image that Tika's image preprocessing needs, and the scratch reaper that
runs beside the server.

`tmp_reaper.py` is first-party Python with no dependencies outside the standard library, which is
why this directory is a Poetry project with an empty `dependencies` list: the manifest and lockfile
exist so the repository's formatters, linters, type checker and `poetry-lock` treat it like every
other Python root, not because anything is installed. The image gains one file, copied in by the
Dockerfile, and no pip layer. `tika-test` runs the suite.

## Why there is a reaper at all

Tika's `/tmp` is a RAM-backed `emptyDir`, sized by `app.tika.memoryPlan` out of the same budget as
the two JVM heaps. A parse that is killed — the task timeout, an OOM, a dropped connection — never
runs its cleanup handlers, so whatever it was writing stays behind. Those leftovers accumulate
until the volume is full, and from then on **every** parse fails rather than only the oversized one
that started it: anything needing scratch space hits `No space left on device`.

The container clears `/tmp` on start, which heals this at a restart and not before. A pod that
stays up for a week needs the leftovers swept while it runs, which is what the sidecar is for.

## Delete by default, keep by exception

The sweep removes anything old enough, and keeps a list of exceptions that currently has one entry.
It is tempting to invert that — delete only the names known to be scratch — and that is the design
this replaced. It fails in one specific way: Tika, CXF, ImageMagick and Tesseract each write under
names of their own, and an upgrade to any of them is free to add another. A list of what to delete
then stops covering `/tmp`, and stops **silently**, because a sweep that matches nothing looks
exactly like a sweep with nothing to do. That is how a single orphaned CXF request spool
(`cxf-tmp-*`, a name no list had) filled the volume while the reaper logged clean sweeps every
minute.

A list of what to keep fails the other way round: something unfamiliar is reclaimed later than
ideal. That is the direction to fail in.

## What makes deleting by default safe

Not names. Two properties, both checked per entry:

- **Age.** An entry is a candidate only once it is older than `--max-age-seconds`, which the chart
  derives from `tika.taskTimeoutSeconds` — nothing a live parse owns is allowed to outlive its own
  task timeout. Each entry is judged on its own mtime at any depth, because a spool directory is
  reused and so carries a timestamp that says nothing about what is inside it.
- **In use.** Anything a process has open is spared, along with every directory above it, since
  removing a directory removes what is in it.

"In use" means descriptors **and** memory mappings. A mapping outlives the descriptor that made it:
HotSpot opens `hsperfdata_<user>/<pid>`, maps it and closes the descriptor, then writes through the
mapping — which does not move the mtime either. A descriptor-only view therefore reports a running
JVM's own scratch as an orphan, and reaping it costs `jcmd`, `jstat` and `jps` their view of the
process you are most likely trying to diagnose.

Seeing the server's processes at all takes `shareProcessNamespace` on the pod; the chart turns it
on and `charts/templates/tika/deployment.yaml` records what that costs. Without it the sidecar sees
only itself, so an empty in-use set is treated as "cannot see" rather than "nothing is open", and
the sweep declines to run. Every way of losing that view — a dropped namespace, `hidepid`, a
`ptrace_scope` that forbids it — arrives looking the same, and sweeping on it would delete live
scratch by age alone while logging what a healthy run logs.

A directory is removed with `rmdir` and never recursively. The walk is bottom-up, so by the time a
directory is considered, anything still in it is either too young to touch or in use — and a
recursive delete would take both.

## The one exception

`apache-tika-server-forked-tmp-*` is kept, with everything below it. The running server writes it
once at startup and never touches it again, so it ages past any threshold while still in use.

Every further entry costs what the paragraphs above buy, so it has to earn its place the same way:
by being something a live process needs, that neither age nor the in-use check can see.

## Reporting

A filesystem on its way to full is the only warning this failure gives in advance — the parses that
follow report a `422` that blames the document and says nothing about where the space went. The
sweep reports usage from `tika.tmp.reaper.usageWarnPercent`, and only when the figure moves: a
volume that settles just above the threshold would otherwise repeat one line all day, which is how
a line earns a filter in somebody's log viewer.

The other half of that failure lives in the worker. `classify_tika_http_error` reads the body
behind Tika's status precisely because a full `/tmp` and a refused document arrive under the same
`422` — see `backend/worker/README.md`.
