# Try your own catalog

Follow the [optional web setup](../README.md#experimental-web-connector). The
[editable script](../examples/catalog.py) comes with the project tree.
From the same shell as the web demo, copy it into a fresh `examples/` folder.

```sh
mkdir examples
cp "$ROOT/examples/catalog.py" examples/
```

Use a resolved path without symlinks. The script starts and stops its own
loopback HTTP server.

```sh
python examples/catalog.py "$PWD/my-catalog" --case ok
```

With the original list, expect two saved rows. The script prints the first
row and the path to the output relative to `my-catalog/`. Reopen it yourself.

```sh
python - <<'PY'
import json
from pathlib import Path

path, = Path("my-catalog/project/output/catalog").glob("*.jsonl")
for line in path.read_text().splitlines():
    row = json.loads(line)
    if row["type"] == "item":
        print(row["data"])
PY
```

```text
{'id': 'ink-01', 'name': 'Indigo ink'}
{'id': 'ink-02', 'name': 'Copper ink'}
```

## What if a field is missing?

```sh
python examples/catalog.py "$PWD/missing" --case missing
python examples/catalog.py "$PWD/empty" --case empty
python examples/catalog.py "$PWD/redirect" --case redirect
```

Each case should stop with `drained`, one request, no pending targets and
zero spend. Exit code zero means the example observed the expected outcome.
Check the target record before deciding whether the list is complete.

| Case | Target and reason | Saved rows | Interpretation |
|---|---|---:|---|
| ok | `ok` (complete) | 2 | Both expected IDs and names were present. |
| missing | `not_verifiable` (`missing_field`) | 1 | The name for `ink-02` was missing. Keep that ID unresolved. |
| empty | `ok` (`verified_empty`) | 0 | The list container was present, zero rows were expected and emptiness was allowed. |
| redirect | `not_verifiable` (`redirect_out_of_scope`) | 0 | The redirect to `/outside/` falls outside the grant. Only the original path was requested. |

## Change the input

Edit the script's `PRODUCTS` list. For example, add `("ink-03", "Violet ink")`.
Keep each ID unique and each name nonempty. Run the first command again
with a new destination. Expect three rows. The fixture creates a `main`
container with an `article` per row. The CSS selectors read the ID from
`code` and the name from `span`. If you change the markup, update the matching
selectors too.

The grant permits the local `/catalog/` prefix with at most two requests,
one page, 20 seconds and zero spend. A job may narrow that scope. Each
invocation creates a new server and run. To [resume](recovery.md) in your
own code, keep the server alive on the same port, reuse the same job,
storage and grant, and pass the original run ID. Use the main demo to try
an actual interruption.

Remove the trial directories after inspection. Never put live data, external
addresses or credentials into this fixture.
