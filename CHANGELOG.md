# Changelog

## 0.1.0 (2026-12-15)

- First release: `model_probe.watch()` records LLM calls made through httpx / httpx2 / requests (OpenAI-compatible,
  Anthropic and Gemini APIs), checks each provider's model list in the background, and warns when a model you use
  is delisted. `model-probe report` and `model-probe ack` read the local SQLite file.
