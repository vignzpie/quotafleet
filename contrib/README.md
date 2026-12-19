# contrib

Unsupported extras. Nothing here is installed by `pip install`.

## legacy_poll.py

The original v0.1 single-file poller, kept for reference and for anyone still running it.
It appended one JSON line per poll to `data/snapshots.jsonl` next to itself and read a
`config.json` in the same folder.

It is **not maintained**. To move to the current version, import the old data once:

```bash
usage-poller init
usage-poller import-legacy path/to/data/snapshots.jsonl
```

then install the new job (`usage-poller install poll`) and stop the old one.
