# Laguna with a draft model on ubuntu03

Laguna S 2.1 runs in Ollama on ubuntu03 with poolside's DFlash draft model.
llama.cpp b13448, which Ollama 0.40.24 bundles, aborts when it loads that
pair, so the service runs a copy of Ollama in `/opt/ollama-laguna` with a
patched `libllama.so`. The installed Ollama in `/usr/local` is unchanged.

`draft_num_predict` is 2 because longer drafts slowed down prose.

## Install

1. Clone Ollama v0.40.24 to `ollama-src` and llama.cpp b13448 to
   `llama.cpp`, and apply `laguna-dflash.patch` to llama.cpp.
2. In `ollama-src/llama/server`, build only the library; no CUDA is needed:

   ```
   cmake --preset cpu -DGGML_CPU_ALL_VARIANTS=OFF -DGGML_NATIVE=OFF \
       -DFETCHCONTENT_SOURCE_DIR_LLAMA_CPP=/absolute/path/to/llama.cpp
   cmake --build ../../build/llama-server-cpu --target llama -j 16
   ```

3. Create `bin` and `lib` in `/opt/ollama-laguna`. Copy
   `/usr/local/bin/ollama` to `/opt/ollama-laguna/bin/` and
   `/usr/local/lib/ollama` to `/opt/ollama-laguna/lib/` with `cp -a`, which
   keeps the links to the libraries. Then replace the file that
   `libllama.so` leads to in the copy with the one from the build's `bin/`.
4. Install `laguna-draft.conf` as its first lines say.
5. Convert `laguna-s-2.1-DFlash-BF16.gguf` from poolside/Laguna-S-2.1-GGUF
   on Hugging Face, next to `Draft.Modelfile`:

   ```
   python3 convert_draft.py laguna-s-2.1-DFlash-BF16.gguf \
       laguna-s-2.1-DFlash-BF16-fcnorm.gguf
   ```

6. Keep the original model under a second name, then replace it:

   ```
   ollama cp laguna-s-2.1:ud-q4_k_xl laguna-s-2.1:ud-q4_k_xl-nodraft
   ollama create laguna-s-2.1:ud-q4_k_xl -f Draft.Modelfile
   ```

To update Ollama, repeat steps 1 and 2 with the new version and the llama.cpp
tag in its `LLAMA_CPP_VERSION`. Then stop the `ollama` service, delete the old
`bin` and `lib` in `/opt/ollama-laguna`, repeat step 3 and start the service.

## Undo

```
ollama cp laguna-s-2.1:ud-q4_k_xl-nodraft laguna-s-2.1:ud-q4_k_xl
sudo rm /etc/systemd/system/ollama.service.d/laguna-draft.conf
sudo systemctl daemon-reload && sudo systemctl restart ollama
```
