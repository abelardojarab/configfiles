# Mistral 5 Nano on ubuntu03

This is the rollback for `ubuntu03/mistral5`, the vLLM service that replaced
it on 2026-12-26. Ollama is stopped there, and its copy of the model was
deleted on 2027-01-01 to free disk space. To get it back, check the free space
as `ubuntu03/mistral5/README.md` says, then follow "Install".

Ollama on ubuntu03 (DGX Spark) served Mistral 5 Nano, a 95B
mixture-of-experts model, as `mistral-5-nano:95b`. It replaced Laguna S 2.1
on 2026-12-25.

The download has a built-in draft head (MTP), which Ollama leaves off. The
Modelfile turns it on with one drafted token. Measured on 2026-12-25 with 500
tokens of output, in tokens per second:

| Drafted tokens | Code | Prose | After a 9,900-token prompt |
|---|---|---|---|
| 0 (off) | 48.0 | 48.7 | 45.4 |
| 1 | 55.5 | 56.1 | 55.8 |
| 2 | 58.6 | 55.3 | 56.7 |

Two tokens were a little faster on code (+3.1) and after the long prompt
(+0.9) and a little slower on prose (-0.8). Each number is one run, so such
differences can be chance, and the Modelfile uses one, as llama.cpp's
developers advise for this model. Prompts are read at about 1,350 tokens per
second. The model takes 56 GB of memory with two slots of 262,144 tokens.

The model always thinks before it answers. `reasoning_effort: low` makes that
short; `none` does not turn it off. Leave room for it in `max_tokens`. This
download reads no images.

## Install

It needs Ollama 0.40.25 or newer.

```
ollama pull mistral-5-nano:95b-a7b-q4_K_M
ollama create mistral-5-nano:95b -f Modelfile
```

Use only the name `mistral-5-nano:95b`: a request for the other one loads the
model again, without the draft.
