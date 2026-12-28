# Resume one job

The demo resumes its own worker. Invoking the demo again creates a new
experiment. To resume in an application, keep the original run ID, job,
engine, local fixture address, grant and storage pair. Stay on the same
reviewed build. The loopback fixture must still be available at its original
address. A retained demo folder preserves evidence after the server shuts down.

## Save the right files

Use two separate absolute directories with neither inside the other.

| Location | Contents |
|---|---|
| `project/output/<job>/<run>.jsonl` | Header, events, items, sources, target records and final footer. A resume may append another header. |
| `project/targets.jsonl` | Target references, when present. |
| `project/ledger.sqlite` | Project progress and request accounting. |
| `state/state.sqlite` | Shared state for cooperating jobs, including waits and decisions. Keep the entire directory, including lock files. |

Use the same shared state for cooperating jobs on one machine under one user.
Supply its directory through `state=` or explicitly set `GUNSMITH_PUBLIC_STATE_DIR`.
A caller that creates a `SharedState` object must close it. Use fresh, isolated
paths for unrelated trials. URLs, labels, project data and selected evidence
can reach files and error messages. Keep credentials out of inputs, including
query strings. Treat logs and exports as private.

## Python interface

The following helper accepts a version 1 job mapping, an absolute private
root, a tuple of allowed URL prefixes, and current exclusions. For a web
job, leave `connector` unset and install the local web extra. For base,
supply your own experimental connector. The limits below suit a small
read-only fixture. The job can narrow them. See the `job` mapping in
[the catalog example](../examples/catalog.py). For that synthetic fixture
only, construct empty exclusions with
`from gunsmith_core.optout import OptOut` and `exclusions = OptOut()`.
Supply the required exclusions for your own job.

```python
from gunsmith_core import engines, envelope, job, runner

def collect(data, root, prefixes, exclusions, *, run_id=None, connector=None):
    grant = job.Grant(scope=prefixes, requests=11, pages=11, seconds=120)
    store = envelope.ProjectStorage(root / "project", state=root / "state")
    try:
        options = dict(resume=run_id, optout=exclusions, ask=False)
        if connector is None:
            report = engines.run_web_job(data, grant, store, **options)
        else:
            report = runner.run_job(data, grant, connector, store, **options)
        print(report.run, report.stop, report.requests, report.spent)
        print(report.transport)
        print(report.outcomes, report.pending, report.output)
        return report
    finally:
        store.close()
```

1. Start with `run_id=None`. Keep the returned `runner.Report.run`. After a
   hard stop, identify the correct output by its header and recover the
   same `run` from it. If you cannot verify the ID, stop. A rejected job may
   have no run or output.
2. Confirm that the previous worker has exited. Preserve both directories
   together while all writers are stopped. Review any uncertain side effects
   before allowing another attempt. A reserved request may never have arrived.
   A sent request may have succeeded even if its response was lost.
3. Pass the saved ID as `run_id` to the same helper. This forwards
   `resume=run_id` and preserves the original ceilings. Pass a current
   `optout.OptOut` each time. Verify any required exclusion file yourself
   before loading it because a missing file can be treated as empty.
   Robots checks default to off. On resume the original setting applies.
4. Reopen `report.output` and check the final footer, saved IDs and fields.
   `Report.requests` counts reservations across the whole run.
   `Report.transport` counts `responses`, `timeouts` and `other_errors`
   for this invocation only. An early refusal can leave the mapping empty.
   Neither count proves receipt by the server. Check an independent arrival
   log where available. `pages` is a separate budget.
   `spent` should be zero in this trial. `pending` counts waiting targets,
   while `outcomes` describes recorded decisions. A `drained` stop alone
   cannot establish complete coverage.

## Diagnose gaps

| Observation | Next check |
|---|---|
| `ok` | Reconcile fields and IDs. A declared empty list can be valid. |
| `absent` | Check the supporting source for the absence. |
| `not_verifiable` | The evidence is insufficient. A row with an ID and no required name still needs investigation. |
| `blocked` or `failed` | Check the refusal or failure reason. Neither proves absence. |
| `opted_out` | Keep the exclusion in force. Reconcile these separately. |
| Pending target or missing final footer | Work is outstanding or completion is unverified. Check elapsed time, waits and remaining retries. |

For erasure, durably exclude the ID first, stop writers, then use
`deletion.forget(identifier, storage, state)` with the bound shared state.
Check returned counts and reopen the files. Omitting shared state limits
the operation to the project. Account separately for copies and backups.
If output vanished, preserve the remaining stores and report the gap.
Resuming alone cannot prove the missing records were recovered.

## Troubleshooting and compatibility

- **Wrong command or version.** Check the active virtual environment and
  the [wheel digest](verification.md#archive-digests). The module entry point avoids a conflicting console alias.
- **Loopback denied.** Stop until local loopback is available. Keep the
  fixture local. For a missing web connector, follow the [optional installation](../README.md#experimental-web-connector).
- **Existing destination.** Choose a new absolute directory for a new demo.
  For an application resume, keep the original pair.
- **`run_in_use`, `unknown_run` or `job_changed`.** Verify worker exit,
  project, ID, unchanged job and grant. Never remove a lock to force recovery.
- **`StateError` or incompatible output.** Stop and preserve both stores.
  Restore only a matched backup with its original build in isolation.
  Never edit the SQLite tables. No migration or rollback between builds is
  supported. The job and JSON Lines formats here use version 1 independently
  of package version 0.2.0a4. No cross-version compatibility is promised.

Custom connector callbacks and shared grants remain experimental.
If a local reservation fails before dispatch, the shared budget hold
is released only when a closed transaction and an absent reservation
establish that the attempt did not commit. A committed, open or
unreadable ledger can leave a hold in place. A failed withdrawal can also
leave a hold. Preserve both stores
for reconciliation. Do not manually grant the same budget again.
Tests use synthetic costs. No live paid connector is included. When a
site connector cannot signal the actual send, a positive delay starts from
the observed answer or failure before the next permit. This can slow a run.
A zero delay leaves parallel capacity unchanged. Actual arrival times depend
on the network. Do not infer a minimum gap across independent clean jobs.

For a reproducible problem, follow [the reporting guide](../CONTRIBUTING.md).
Keep security details in [a private report](../SECURITY.md).
