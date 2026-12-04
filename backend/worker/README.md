# Loom Worker

The Celery worker: file content extraction and indexing (`worker/index_file/`), AI summarisation,
RAG and translation (`worker/ai/`), archive generation (`worker/create_archive/`) and the scheduled
background jobs (`worker/periodic/`). Entry point `main.py`, tasks in `tasks.py`.

Run its tests with `backend-test worker/tests/...`.

## Retry classification

A Celery task's `autoretry_for` must name exactly the exception the code below it raises for a
*transient* failure — nothing wider, nothing narrower. Getting it wrong is silent in both
directions: too narrow and a service outage is treated as a property of the document, too wide and
a deterministic failure occupies a worker for the task's whole backoff budget, multiplied by the
chunk count of every affected document.

**The service layer classifies**, because it is the only layer that sees the status code. It raises
a distinct type per outcome under one base — see `TikaTransientError` / `TikaPermanentError` in
`worker/services/tika_service.py`, and the matching pairs in `rspamd_service.py` and
`backend/common/common/llm/exceptions.py`. A service that wraps an exception
(`raise XError from exc`) has to be checked against what the task declares: `TikaError` wrapping
`requests.HTTPError` while the task declares `RequestException` means no Tika 5xx is ever retried,
and every affected PDF is degraded to the strings extractor instead.

**Classify from what the service actually reports, not from the status class.** The default for an
unrecognised failure is transient, because a wasted retry budget is cheaper than silently
discarding work that would have succeeded — but check each 5xx before assuming it:

- Gotenberg answers `500` on a document's own route when LibreOffice cannot open the file, so there
  it is a verdict and only `503`/`502`/`429`/`408` are worth retrying.
- Tika answers `5xx` when its forked parser was killed, and reports the parser's own exception
  under `4xx` — so a `4xx` is a refusal only when the body blames the document. A parse that could
  not get a temp file arrives as `422` and is transient; a body past the CXF spool ceiling arrives
  as `5xx` and is permanent. `classify_tika_http_error` reads the body for both, which is what
  `returnStackTrace` in `charts/files/tika/tika-config.xml.tpl` is on for.

Misreading a verdict as transient is not a wasted budget: it holds the file out of the index for
the entire backoff before degrading to the same answer.

**The task decides degrade-vs-fail with `BaseTask.is_last_attempt`**, never by comparing
`self.request.retries` against the limit by hand.

**A task that degrades logs a warning.** A silent degradation leaves no trace but
`tika_handled_by` on the indexed document, which is nobody's alert.
