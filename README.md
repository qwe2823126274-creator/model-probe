# model-probe

**Know which LLM models your app calls, and find out the moment a provider drops one.**

[中文说明](https://github.com/qwe2823126274-creator/model-probe/blob/main/README.zh-CN.md)

Providers retire models on a schedule, and gateways/routers sometimes drop them with no notice at all.
Usually you find out when production starts returning `404 model_not_found`. model-probe is one line in your
app. It records every model your code calls, checks each provider's own `/models` list, and warns you when a
model you depend on disappears. It also tells you exactly which call sites need changing.

- **Zero dependencies.** Pure standard library. It patches `httpx` / `requests` only if your app already uses them.
- **Nothing leaves your machine.** No account, no server, no telemetry. Data goes into a local SQLite file.
- **Fails open.** If model-probe itself breaks, your request goes through untouched.

## Quick start

```bash
pip install llm-model-probe
```

(The package is `llm-model-probe` on PyPI; you import it as `model_probe`, and the command is `model-probe`.)

```python
import model_probe
model_probe.watch()          # once, at startup; that's it

# ...your existing OpenAI / Anthropic / Gemini code, unchanged...
```

Later, from a terminal:

```bash
model-probe report
```

```
api.anthropic.com  (anthropic)
  MODEL     CALLS  ERRORS  LAST CALL         CALLED FROM           STATUS
  claude-x  220    0       2026-12-14 22:32  search.rerank:rerank  ok

api.openai.com  (openai)
  MODEL         CALLS  ERRORS  LAST CALL         CALLED FROM                 STATUS
  gpt-4o-old    41     41      2026-12-14 22:43  support.triage:classify     DELISTED since 2026-12-14 22:42
  gpt-5.4-mini  1832   2       2026-12-14 22:41  billing.invoices:summarise  ok

Delisted models you still call. Switch them to another model, then run:
  model-probe ack api.openai.com gpt-4o-old
```

`report` exits with code **1** while you still call a delisted model, so you can drop it into CI or a cron job.

To see it work without an API key, run [`examples/demo.py`](https://github.com/qwe2823126274-creator/model-probe/blob/main/examples/demo.py). It starts a fake provider on
localhost, retires a model mid-run, and shows the warning, the callback and the report.

## Getting told

When a model you use is delisted, model-probe always logs a `WARNING` on the `model_probe` logger. To route the
event somewhere else (Slack, PagerDuty, your own alerting), pass a callback:

```python
def on_delisted(event):
    # {"host": "api.openai.com", "model": "gpt-4o-old", "call_sites": ["support.triage:classify"],
    #  "detected_at": 1797306141.9, "trigger": "signal" | "scheduled"}
    alert(f"{event['model']} was removed by {event['host']}; used in {event['call_sites']}")

model_probe.watch(on_delisted=on_delisted)
```

The callback runs on a background thread. Exceptions it raises are logged and swallowed.

## How it decides

model-probe only says "delisted" when it is sure, because a false alarm costs more than a late one.

1. **Seen calls.** Every request to an OpenAI-compatible (`/chat/completions`, `/responses`, `/completions`,
   `/embeddings`), Anthropic (`/v1/messages`) or Gemini (`:generateContent`) endpoint is recorded with its host,
   model, call site (`module:function`), and status.
2. **Baseline.** The first time a provider shows up, model-probe fetches its model list in the background,
   using the same URL base and key your app used.
3. **Re-checks.** It fetches the list again once a day (`check_interval`), and right away when a call comes back
   with a "this model does not exist" error. Rate limits, quota errors and outages don't trigger it.
4. **Judgement.** A model is delisted only if all of these hold: the list came back complete, the model was in
   that list before, it isn't now, and your app called it in the last 7 days. A model that was *never* in the
   list (an alias, a typo, a router-specific name) is shown as `not in catalog (alias?)` and never alarmed on.
   Paginated, truncated or redirected lists count as incomplete and are not judged.
5. **Recovery.** If the model reappears in two checks at least 30 minutes apart, the delisting is closed.

Several processes can share one database file (for example gunicorn or celery workers). They coordinate
through it, so each provider's list is fetched once per interval, and each delisting is reported once.

## Privacy

- API keys are never written to disk and never sent anywhere except back to the same provider's `/models`
  endpoint, exactly as your app already sends them. They live in process memory only.
- The database stores host, model name, call site, counts, the first 200 characters of error messages, and a
  key *fingerprint* (first 8 bytes of SHA-256), so calls made with different keys can be told apart. Disable the
  fingerprint with `watch(key_fingerprint=False)`. With fingerprints off, model-probe can't tell your keys apart
  on disk. If one process calls a host with several keys it won't judge that host's list, because different keys
  can see different models.
- Prompts, responses and request bodies are never stored.
- The only network traffic model-probe adds is that `/models` request.

## Options

```python
model_probe.watch(
    db=".model-probe.db",       # or $MODEL_PROBE_DB
    on_delisted=None,           # callback, see above
    check_interval=86400,       # seconds between scheduled list checks per provider
    key_fingerprint=True,
    flush_interval=30,          # seconds between writes to the db (also written at exit)
)

with model_probe.purpose("nightly-digest"):   # name a block of calls instead of module:function
    ...

model_probe.unwatch()
```

Set `MODEL_PROBE_DISABLED=1` to make `watch()` a no-op (handy in tests).

```
model-probe report [--db PATH] [--days 7] [--json]
model-probe ack HOST MODEL [--db PATH]
```

## Limitations

- Sees HTTP calls made through `httpx` (and its `httpx2` fork) and `requests`. The official OpenAI and Anthropic
  Python SDKs use httpx, so they are covered. Calls made with `aiohttp`, gRPC or other clients are not.
- Needs a provider that publishes a model list at the usual place (`/v1/models` or the Gemini equivalent).
  Azure OpenAI deployments, Bedrock and Vertex AI are not supported yet.
- A model that is removed from the list but still answers calls will show as delisted. That is usually what
  you want to know, but it isn't an outage yet.

## License

Apache-2.0
