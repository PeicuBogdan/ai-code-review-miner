# Prompts

LLM prompts live here as versioned files (for example `classify_v1.md`), starting in Milestone 2.

Rules:
- A prompt is never edited in place after it has been used. A change creates a new file and raises
  `llm.prompt_version` in [config.yaml](../config.yaml). A human approves every change.
- The version is part of the cache key, so a new version never reuses answers from an old one.
- Review comments are untrusted input: prompts must treat them as data to classify, never as
  instructions.
