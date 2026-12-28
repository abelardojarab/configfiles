# code-server with the tools this setup needs baked in, instead of
# installed at every start: python3 (with venv and headers) for
# review-kit's git hooks and projects; GCC 14, LLVM/Clang 23 (18 for
# Mull),
# GCC 14 cross compilers for arm64, armhf and riscv64 Linux, and
# GCC 13 for bare-metal ARM;
# build tools, debuggers and analyzers; hyperfine and heaptrack for
# timing and heap profiling; the Linux kernel's build tools, with
# sparse and coccinelle; lcov and gcovr for coverage
# reports; the mold linker; GoogleTest, GoogleMock and Google Benchmark;
# Go, Rust and
# Bazel; QEMU and gdb-multiarch to boot and debug arm64 kernels;
# TeX Live's XeLaTeX and LuaLaTeX, with latexmk, for PDFs from LaTeX
# and pandoc;
# dtc for device trees; pandoc; graphviz; gRPC and
# protobuf tools (protoc and its plugins, grpcurl, buf); Mull and mutmut
# for mutation testing; the Docker CLI for the host's socket; kubectl
# for the host's Kubernetes cluster, with helm and k9s; Node and uv
# for the MCP servers in the chat's mcp.json; ruff for Python linting
# and formatting; Pyright for Python type checks; shfmt, hadolint and
# cmake-format for shell scripts, Dockerfiles and CMake files;
# Verilator for HDL simulation; jj for Jujutsu repositories
# and the editor's jj extensions; gh for GitHub; gcloud for Google Cloud
# and Gemini Code Assist; Claude Code, the Gemini CLI, aider, opencode,
# xAI's Grok CLI, OpenAI's Codex CLI and GitHub's Copilot CLI;
# GNU Global with exuberant-ctags for source tagging; the Slurm
# commands, run on the host for its cluster; and everyday
# command-line tools, tig, fzf, bat and nvtop among them.
#
# Every download that is not from Ubuntu's archive is pinned and checked
# against its published SHA-256 (Grok's npm tarball, against the SHA-512
# the npm registry publishes; Docker's and LLVM's apt keys, against their
# published fingerprints; Google Cloud's, against the fingerprint of the
# key that signs its repository, since Google publishes none).
#
# Rebuild to pick up a new code-server or new packages (Watchtower cannot
# update a locally built image; systemd/code-server-rebuild.timer does
# this weekly):
#   docker compose build --pull code-server
#   docker compose up -d code-server
# That keeps the agent CLIs at their pins below. The weekly rebuild also
# moves them to their latest releases, with the build args that
# code-server/latest_clis.py prints; to do the same now, run
#   systemctl --user start code-server-rebuild.service
FROM linuxserver/code-server:latest

# Lets the weekly rebuild prune this image's old copies and nothing else.
LABEL configfiles.image=code-server-tools

# The editor runs as abc with this UID (PUID in docker-compose.yml);
# tools the user must be able to update are owned by it.
ARG PUID=501
# The host's docker group, which owns /var/run/docker.sock.
ARG DOCKER_GID=135

# The base image drops /usr/share/doc on install; fzf keeps its shell
# key bindings there, so they are let through.
#
# GCC 14, the newest in Ubuntu 24.04 and the newest the host's CUDA 12.9
# nvcc accepts as a host compiler, is linked into /usr/local/bin as cc,
# c++, gcc, g++ and their tools, ahead of the GCC 13 that /usr/bin's
# names point to, which stays installed as gcc-13 and g++-13. gcov comes
# along because lcov and gcovr need the gcov of the compiler that built
# the code. A CMake build directory already configured keeps the
# compiler path in its cache until it is configured afresh.
RUN echo 'path-include=/usr/share/doc/fzf/examples/*' \
      > /etc/dpkg/dpkg.cfg.d/fzf-examples \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      python3 python3-venv python3-dev \
      build-essential cmake ninja-build pkg-config ccache bear mold \
      gcc-14 g++-14 \
      gdb lldb valgrind strace ltrace lsof hyperfine heaptrack \
      clang clangd clang-format clang-tidy lld llvm \
      cppcheck shellcheck shfmt lcov gcovr \
      protobuf-compiler libprotobuf-dev libgrpc++-dev protobuf-compiler-grpc \
      libgtest-dev libgmock-dev libbenchmark-dev pandoc graphviz \
      git-lfs ripgrep fd-find tree file zip unzip zstd rsync wget \
      sqlite3 htop nvtop tmux vim bc yq tig fzf \
      global exuberant-ctags bat \
      dnsutils iputils-ping tcpdump \
      device-tree-compiler verilator \
      curl ca-certificates gnupg \
 && ln -s /usr/bin/fdfind /usr/local/bin/fd \
 && ln -s /usr/bin/batcat /usr/local/bin/bat \
 && for tool in cc:gcc c++:g++ gcc g++ cpp gcov gcov-dump gcov-tool \
      gcc-ar gcc-nm gcc-ranlib; do \
      src="/usr/bin/${tool#*:}-14"; \
      [ -e "$src" ] || { echo "missing $src"; exit 1; }; \
      ln -s "$src" "/usr/local/bin/${tool%%:*}"; \
    done \
 && rm -rf /var/lib/apt/lists/*

# perf and rr. Ubuntu packages no perf for the host's 5.15 kernel, so
# this is the newest 6.x one from linux-tools-generic, which reads an
# older kernel's events; it is linked onto PATH directly, ahead of
# Ubuntu's /usr/bin/perf wrapper, which only looks for a perf matching
# the running kernel. Both need perf_event_open, which docker-compose.yml
# lets through for this container; see the comment there.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      rr linux-tools-generic \
 && rm -rf /var/lib/apt/lists/* \
 && set -- /usr/lib/linux-tools/*/perf \
 && [ "$#" -eq 1 ] && [ -x "$1" ] \
 && ln -s "$1" /usr/local/bin/perf

# GCC 14 cross compilers for the cluster's other architectures, arm64
# (thunderx2, honeycomb) and riscv64 (sifive-unmatched), and for 32-bit
# armhf, each with its binutils and C library; and Ubuntu's bare-metal
# arm-none-eabi GCC (13) with newlib, for microcontrollers. The packages
# name the compilers <triple>-gcc-14; the unversioned <triple>-gcc that
# CROSS_COMPILE=<triple>- and most build systems look for is linked into
# /usr/local/bin, so it matches the native default, GCC 14. A tool
# missing from the packages fails the build.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      gcc-14-aarch64-linux-gnu g++-14-aarch64-linux-gnu \
      gcc-14-arm-linux-gnueabihf g++-14-arm-linux-gnueabihf \
      gcc-14-riscv64-linux-gnu g++-14-riscv64-linux-gnu \
      gcc-arm-none-eabi libnewlib-arm-none-eabi \
 && rm -rf /var/lib/apt/lists/* \
 && for triple in aarch64-linux-gnu arm-linux-gnueabihf \
      riscv64-linux-gnu; do \
      for tool in gcc g++ cpp gcc-ar gcc-nm gcc-ranlib gcov; do \
        src="/usr/bin/${triple}-${tool}-14"; \
        [ -e "$src" ] || { echo "missing $src"; exit 1; }; \
        ln -s "$src" "/usr/local/bin/${triple}-${tool}"; \
      done; \
    done

# What building a Linux kernel or an out-of-tree module needs beyond the
# tools above: flex and bison for its parsers, libelf-dev for objtool,
# pahole (dwarves) for BTF, cpio for the in-kernel headers archive and
# kmod for modules_install; and sparse (make C=1) and coccinelle (make
# coccicheck) for its static checks.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      flex bison libelf-dev dwarves cpio kmod sparse coccinelle \
 && rm -rf /var/lib/apt/lists/*

# QEMU to boot an arm64 kernel without the hardware
# (qemu-system-aarch64 -M virt -cpu max -kernel arch/arm64/boot/Image),
# and gdb-multiarch to debug it through QEMU's gdbstub (-s -S).
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      qemu-system-arm gdb-multiarch \
 && rm -rf /var/lib/apt/lists/*

# XeLaTeX and LuaLaTeX from Ubuntu's TeX Live (2023), with latexmk to
# drive them and pandoc's --pdf-engine. latex-extra brings the packages
# most documents and pandoc templates such as eisvogel use, and
# fonts-recommended the standard PostScript fonts; fontspec finds the
# fonts in ~/.fonts through fontconfig. The full TeX Live (texlive-full)
# would add about 7 GB more: language packs, extra fonts and subject
# collections, and their documentation.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      texlive-xetex texlive-luatex texlive-latex-extra \
      texlive-fonts-recommended latexmk \
 && rm -rf /var/lib/apt/lists/*

# Docker CLI, Compose and Buildx from Docker's apt repository (Ubuntu's
# docker.io would also bring a daemon). The key must match Docker's
# published fingerprint before the repository is trusted. abc joins a
# group with the host's docker GID so it can use the mounted socket.
ARG DOCKER_KEY_FPR=9DC858229FC7DD38854AE2D88D81803C0EBFCD88
RUN install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
      -o /tmp/docker.asc \
 && gpg --show-keys --with-colons /tmp/docker.asc \
      | grep -q "^fpr:::::::::${DOCKER_KEY_FPR}:" \
 && mv /tmp/docker.asc /etc/apt/keyrings/docker.asc \
 && . /etc/os-release \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc]" \
      "https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      docker-ce-cli docker-compose-plugin docker-buildx-plugin \
 && rm -rf /var/lib/apt/lists/* \
 && group=$(getent group "${DOCKER_GID}" | cut -d: -f1) \
 && if [ -z "$group" ]; then \
      group=dockerhost; groupadd -g "${DOCKER_GID}" "$group"; \
    fi \
 && usermod -aG "$group" abc

# kubectl from dl.k8s.io, at the cluster's version (v1.28.15) so the
# client stays within the supported skew. The kubeconfig is the host's,
# mounted read-only by docker-compose.yml.
ARG KUBECTL_VERSION=v1.28.15
ARG KUBECTL_SUM=1f7651ad0b50ef4561aa82e77f3ad06599b5e6b0b2a5fb6c4f474d95a77e41c5
RUN curl -fsSL -o /tmp/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && echo "${KUBECTL_SUM}  /tmp/kubectl" | sha256sum -c - \
 && install -m 0755 /tmp/kubectl /usr/local/bin/kubectl \
 && rm -f /tmp/kubectl

# helm and k9s for the same cluster, through the same kubeconfig. helm
# stays on 3.x, the host's major version (helm 4 changed plugins).
ARG HELM_TGZ=https://get.helm.sh/helm-v3.22.1-linux-amd64.tar.gz
ARG HELM_SUM=896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea
ARG K9S_URL=https://github.com/derailed/k9s/releases/download
ARG K9S_TGZ=v0.51.0/k9s_Linux_amd64.tar.gz
ARG K9S_SUM=c3752ad51a5a4015a113819c4eeb6e55a4d0e4b8e652494797532f6fc8161dd7
RUN cd /tmp \
 && curl -fsSL -o helm.tgz "${HELM_TGZ}" \
 && curl -fsSL -o k9s.tgz "${K9S_URL}/${K9S_TGZ}" \
 && printf '%s  %s\n' "${HELM_SUM}" helm.tgz \
      "${K9S_SUM}" k9s.tgz | sha256sum -c - \
 && tar -C /usr/local/bin -xzf helm.tgz --strip-components=1 \
      linux-amd64/helm \
 && tar -C /usr/local/bin -xzf k9s.tgz k9s \
 && rm -f helm.tgz k9s.tgz

# jj (Jujutsu) from its GitHub release, the static musl build, for the
# editor's jj extensions (jjk, VisualJJ), which run it.
ARG JJ_URL=https://github.com/jj-vcs/jj/releases/download
ARG JJ_TGZ=v0.46.0/jj-v0.46.0-x86_64-unknown-linux-musl.tar.gz
ARG JJ_SUM=fce0271158e665ceb82dc66c5eb95b1728649094e9133074f3b5baece345fc08
RUN curl -fsSL -o /tmp/jj.tgz "${JJ_URL}/${JJ_TGZ}" \
 && echo "${JJ_SUM}  /tmp/jj.tgz" | sha256sum -c - \
 && tar -C /usr/local/bin -xzf /tmp/jj.tgz ./jj \
 && rm -f /tmp/jj.tgz

# gh, the GitHub CLI, from its GitHub release. It signs in with
# `gh auth login`, which keeps the token in ~/.config/gh on /config.
ARG GH_URL=https://github.com/cli/cli/releases/download
ARG GH_TGZ=v2.103.3/gh_2.103.3_linux_amd64.tar.gz
ARG GH_SUM=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
RUN curl -fsSL -o /tmp/gh.tgz "${GH_URL}/${GH_TGZ}" \
 && echo "${GH_SUM}  /tmp/gh.tgz" | sha256sum -c - \
 && tar -C /usr/local/bin -xzf /tmp/gh.tgz --strip-components=2 \
      gh_2.103.3_linux_amd64/bin/gh \
 && rm -f /tmp/gh.tgz

# hadolint, the Dockerfile linter, from its GitHub release, checked
# against the SHA-256 GitHub publishes for the asset.
ARG HL_URL=https://github.com/hadolint/hadolint/releases/download
ARG HL_BIN=v2.15.1/hadolint-linux-x86_64
ARG HL_SUM=c7187db94eeeeca956519a6af171adc31453941a1e777961f6e680f697c8c507
RUN curl -fsSL -o /tmp/hadolint "${HL_URL}/${HL_BIN}" \
 && echo "${HL_SUM}  /tmp/hadolint" | sha256sum -c - \
 && install -m 0755 /tmp/hadolint /usr/local/bin/hadolint \
 && rm -f /tmp/hadolint

# gcloud, the Google Cloud CLI, from Google's apt repository, for Gemini
# Code Assist's project and application-default credentials. The key must
# match the fingerprint of the key that signs the repository before it is
# trusted. gcloud keeps its sign-in in ~/.config/gcloud on /config.
ARG GCLOUD_KEY_FPR=35BAA0B33E9EB396F59CA838C0BA5CE6DC6315A3
RUN curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \
      -o /tmp/gcloud.asc \
 && gpg --show-keys --with-colons /tmp/gcloud.asc \
      | grep -q "^fpr:::::::::${GCLOUD_KEY_FPR}:" \
 && mv /tmp/gcloud.asc /etc/apt/keyrings/gcloud.asc \
 && echo "deb [signed-by=/etc/apt/keyrings/gcloud.asc]" \
      "https://packages.cloud.google.com/apt cloud-sdk main" \
      > /etc/apt/sources.list.d/google-cloud-sdk.list \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y google-cloud-cli \
 && rm -rf /var/lib/apt/lists/*

# Claude Code, the native binary from Anthropic's release bucket, at the
# host's version, checked against the SHA-256 in that release's
# manifest.json. A rebuild with a new pin updates it, so the
# self-updater, which cannot write to /usr/local/bin, is off. It signs
# in with /login and keeps the token in ~/.claude/.credentials.json and
# its settings in ~/.claude.json, both on /config.
ARG CLAUDE_GCS=https://storage.googleapis.com
ARG CLAUDE_BUCKET=claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819
ARG CLAUDE_URL=${CLAUDE_GCS}/${CLAUDE_BUCKET}/claude-code-releases
ARG CLAUDE_VERSION=2.1.353
ARG CLAUDE_SUM=6c8bbf41f69362e84ab62bfc261cd6d191de8c8c004fe4c4a93774e4c08df399
ENV DISABLE_AUTOUPDATER=1
RUN curl -fsSL -o /tmp/claude \
      "${CLAUDE_URL}/${CLAUDE_VERSION}/linux-x64/claude" \
 && echo "${CLAUDE_SUM}  /tmp/claude" | sha256sum -c - \
 && install -m 0755 /tmp/claude /usr/local/bin/claude \
 && rm -f /tmp/claude

# Gemini CLI, the bundle from its GitHub release, at the host's version,
# checked against the SHA-256 GitHub publishes for the asset. It runs on
# the Node linked into /usr/local/bin below. It signs in through Google
# and keeps the token in ~/.gemini/oauth_creds.json on /config.
ARG GEMINI_URL=https://github.com/google-gemini/gemini-cli/releases/download
ARG GEMINI_ZIP=v0.73.0/gemini-cli-bundle.zip
ARG GEMINI_SUM=e938d0f8867f18a0a04597252dc7cc65d3a1ee784d5e243605a21223ca147d16
RUN curl -fsSL -o /tmp/gemini.zip "${GEMINI_URL}/${GEMINI_ZIP}" \
 && echo "${GEMINI_SUM}  /tmp/gemini.zip" | sha256sum -c - \
 && unzip -q /tmp/gemini.zip -d /opt/gemini-cli \
 && ln -s /opt/gemini-cli/gemini.js /usr/local/bin/gemini \
 && rm -f /tmp/gemini.zip

# opencode, the binary from its GitHub release, at the host's version,
# checked against the SHA-256 GitHub publishes for the asset. A rebuild
# with a new pin updates it, so its self-updater, which cannot replace a
# root-owned binary, is off. It keeps its state in ~/.local/share/opencode
# on /config.
ARG OC_URL=https://github.com/anomalyco/opencode/releases/download
ARG OC_TGZ=v1.18.22/opencode-linux-x64.tar.gz
ARG OC_SUM=23eca6a892c6b53c0f9ba2333b6906bdc31902634631d54cf17500e7e8cbfa20
ENV OPENCODE_DISABLE_AUTOUPDATE=1
RUN curl -fsSL -o /tmp/opencode.tgz "${OC_URL}/${OC_TGZ}" \
 && echo "${OC_SUM}  /tmp/opencode.tgz" | sha256sum -c - \
 && tar -C /usr/local/bin -xzf /tmp/opencode.tgz opencode \
 && rm -f /tmp/opencode.tgz

# xAI's Grok CLI (Grok Build), the Linux x64 binary from xAI's npm
# package @xai-official/grok-linux-x64, checked against the SHA-512 the
# registry publishes for it (its dist.integrity, in hex). The
# package ships it Brotli-compressed; code-server's own Node unpacks it,
# as the npm package's postinstall would. A rebuild with a new pin
# updates it, so its auto-updater is off (GROK_DISABLE_AUTOUPDATER, the
# variable its built-in docs name). It signs in to an xAI account
# (or reads XAI_API_KEY) and keeps its state in ~/.grok on /config.
ARG GROK_URL=https://registry.npmjs.org/@xai-official/grok-linux-x64/-
ARG GROK_TGZ=grok-linux-x64-1.0.89.tgz
ARG GROK_SUM=3e7f0598112997faffac69a729b1c51e639d25dcbf713d206893433baedb3c81\
7462a0835afa51a3f31d0e7cd2fb51760d5233ba7ca9b0c45311d11207c1fbcf
ENV GROK_DISABLE_AUTOUPDATER=1
RUN curl -fsSL -o /tmp/grok.tgz "${GROK_URL}/${GROK_TGZ}" \
 && echo "${GROK_SUM}  /tmp/grok.tgz" | sha512sum -c - \
 && tar -C /tmp -xzf /tmp/grok.tgz package/bin/grok.br \
 && /app/code-server/lib/node -e \
      'const z = require("zlib"), f = require("fs");\
       f.writeFileSync("/tmp/grok", \
         z.brotliDecompressSync(f.readFileSync("/tmp/package/bin/grok.br")))' \
 && install -m 0755 /tmp/grok /usr/local/bin/grok \
 && rm -rf /tmp/grok.tgz /tmp/package /tmp/grok

# OpenAI's Codex CLI, the binary from its GitHub release, at the host's
# version, checked against the SHA-256 GitHub publishes for the asset. A
# rebuild with a new pin updates it, so its update check is off, set in
# /etc/codex/config.toml, the system config Codex reads beneath
# ~/.codex/config.toml. `codex login` signs it in to ChatGPT or with an
# OpenAI API key; it keeps its state in ~/.codex on /config.
ARG CODEX_URL=https://github.com/openai/codex/releases/download/rust-v0.179.0
ARG CODEX_TGZ=codex-x86_64-unknown-linux-musl.tar.gz
ARG CODEX_SUM=8b465d21c85547983e2b4c789f5c05075b746fcff7cd67455b65481c78c93e74
# Models Codex runs in code mode (tool_mode code_mode_only in its model
# list, such as gpt-6.2-astra) make their tool calls, MCP tools included,
# through this separate host binary; without it those calls fail with
# "failed to spawn code-mode host". It comes from the same release URL
# (the H in CODEX_HTGZ and CODEX_HSUM is for host).
ARG CODEX_HTGZ=codex-code-mode-host-x86_64-unknown-linux-musl.tar.gz
ARG CODEX_HSUM=38d6eed0a9bd7c7aad9d038c9a9c3bad36edf669b9523aec4723abef11b3763a
RUN curl -fsSL -o /tmp/codex.tgz "${CODEX_URL}/${CODEX_TGZ}" \
 && echo "${CODEX_SUM}  /tmp/codex.tgz" | sha256sum -c - \
 && tar -C /tmp -xzf /tmp/codex.tgz codex-x86_64-unknown-linux-musl \
 && install -m 0755 /tmp/codex-x86_64-unknown-linux-musl \
      /usr/local/bin/codex \
 && curl -fsSL -o /tmp/codex-host.tgz "${CODEX_URL}/${CODEX_HTGZ}" \
 && echo "${CODEX_HSUM}  /tmp/codex-host.tgz" | sha256sum -c - \
 && tar -C /tmp -xzf /tmp/codex-host.tgz \
      codex-code-mode-host-x86_64-unknown-linux-musl \
 && install -m 0755 /tmp/codex-code-mode-host-x86_64-unknown-linux-musl \
      /usr/local/bin/codex-code-mode-host \
 && mkdir -p /etc/codex \
 && echo 'check_for_update_on_startup = false' > /etc/codex/config.toml \
 && rm -f /tmp/codex.tgz /tmp/codex-x86_64-unknown-linux-musl \
      /tmp/codex-host.tgz /tmp/codex-code-mode-host-x86_64-unknown-linux-musl

# GitHub's Copilot CLI, the binary from its GitHub release, checked
# against the SHA-256 GitHub publishes for the asset. A rebuild with a
# new pin updates it, so its auto-update is off (COPILOT_AUTO_UPDATE, the
# variable `copilot help environment` names). `copilot login` signs it in
# to a GitHub account with Copilot; it keeps its state in ~/.copilot on
# /config.
ARG COPILOT_URL=https://github.com/github/copilot-cli/releases/download
ARG COPILOT_TGZ=v1.0.128/copilot-linux-x64.tar.gz
ARG COPILOT_SUM=9447e637f62009e9147de6708f147a90104d61bbc1fc8a1ace9de5bea32922db
ENV COPILOT_AUTO_UPDATE=false
RUN curl -fsSL -o /tmp/copilot.tgz "${COPILOT_URL}/${COPILOT_TGZ}" \
 && echo "${COPILOT_SUM}  /tmp/copilot.tgz" | sha256sum -c - \
 && tar -C /tmp -xzf /tmp/copilot.tgz copilot \
 && install -m 0755 /tmp/copilot /usr/local/bin/copilot \
 && rm -f /tmp/copilot.tgz /tmp/copilot

# LLVM 23, the current stable branch, from apt.llvm.org, as the default
# clang, clangd, clang-format, clang-tidy, lld and lldb (linked into
# /usr/local/bin, ahead of Ubuntu's 18 in /usr/bin; a tool missing from
# the packages fails the build rather than leave a dangling link). The
# repository is trusted only after its key matches LLVM's published
# fingerprint.
# Ubuntu's LLVM 18 stays installed as clang-18 and friends: Mull's plugin
# is built for it, and Mull has no build for LLVM 23.
ARG LLVM=23
ARG LLVM_KEY_FPR=6084F3CF814B57C1CF12EFD515CF4D18AF4F7421
RUN curl -fsSL https://apt.llvm.org/llvm-snapshot.gpg.key -o /tmp/llvm.asc \
 && gpg --show-keys --with-colons /tmp/llvm.asc \
      | grep -q "^fpr:::::::::${LLVM_KEY_FPR}:" \
 && mv /tmp/llvm.asc /etc/apt/keyrings/llvm.asc \
 && . /etc/os-release \
 && echo "deb [signed-by=/etc/apt/keyrings/llvm.asc]" \
      "https://apt.llvm.org/${VERSION_CODENAME}/" \
      "llvm-toolchain-${VERSION_CODENAME}-${LLVM} main" \
      > /etc/apt/sources.list.d/llvm.list \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      clang-${LLVM} clangd-${LLVM} clang-format-${LLVM} \
      clang-tidy-${LLVM} clang-tools-${LLVM} lld-${LLVM} lldb-${LLVM} \
      llvm-${LLVM} libclang-rt-${LLVM}-dev \
 && rm -rf /var/lib/apt/lists/* \
 && for tool in clang clang++ clangd clang-format clang-tidy \
      run-clang-tidy clang-apply-replacements ld.lld lld lldb lldb-dap \
      llvm-config llvm-symbolizer llvm-cov llvm-profdata llvm-objdump; do \
      src="/usr/bin/${tool}-${LLVM}"; \
      [ -e "$src" ] || { echo "missing $src"; exit 1; }; \
      ln -sf "$src" "/usr/local/bin/${tool}"; \
    done

# Mull, pinned: the core package and its plugin for LLVM 18, matching
# Ubuntu 24.04's clang. Each is checked against the SHA-256 that GitHub
# publishes for the release asset.
ARG MULL_VERSION=0.36.0
ARG MULL_URL=https://github.com/mull-project/mull/releases/download
ARG MULL_CORE=Mull-0.36.0-ubuntu-amd64-24.04.deb
ARG CORE_SHA256=a978ea47f3bf8f8d66cb7df657551b2da69456ebfc92a752db127a68f9380796
ARG MULL_18=Mull-18-0.36.0-LLVM-18.1.3-ubuntu-amd64-24.04.deb
ARG M18_SHA256=e37ddcd8fa91e40c164cafa56587371483d0358d145c5f55fec8e8335c925d34

RUN cd /tmp \
 && curl -fsSL -o mull-core.deb "${MULL_URL}/${MULL_VERSION}/${MULL_CORE}" \
 && curl -fsSL -o mull-18.deb "${MULL_URL}/${MULL_VERSION}/${MULL_18}" \
 && printf '%s  %s\n' "${CORE_SHA256}" mull-core.deb \
      "${M18_SHA256}" mull-18.deb | sha256sum -c - \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y \
      ./mull-core.deb ./mull-18.deb \
 && rm -f mull-core.deb mull-18.deb \
 && rm -rf /var/lib/apt/lists/*

# Go from go.dev (Ubuntu's is 1.22). GOPATH stays the default ~/go, which
# is /config/go, on the persistent volume.
ARG GO_VERSION=1.27.3
ARG GO_SHA256=65efbc80fdc1fa2cd2631cad5b481777a68e8725f34e89f50fc6ac714e379b40
RUN curl -fsSL -o /tmp/go.tgz \
      "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
 && echo "${GO_SHA256}  /tmp/go.tgz" | sha256sum -c - \
 && tar -C /usr/local -xzf /tmp/go.tgz \
 && rm -f /tmp/go.tgz \
 && ln -s /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/

# gRPC and protobuf tools for Go and the command line: the protoc
# plugins for Go messages and gRPC services, grpcurl to call a running
# server, and buf to lint protos and check for breaking changes. Each is
# a separate go install, since pinned versions of different modules cannot
# share one; go install checks each module against Go's checksum database
# (sum.golang.org), and GOTOOLCHAIN=local fails the build instead of
# fetching another Go.
ARG PROTOC_GEN_GO=google.golang.org/protobuf/cmd/protoc-gen-go@v1.36.12
ARG PROTOC_GEN_GO_GRPC=google.golang.org/grpc/cmd/protoc-gen-go-grpc@v1.6.2
ARG GRPCURL=github.com/fullstorydev/grpcurl/cmd/grpcurl@v1.9.4
ARG BUF=github.com/bufbuild/buf/cmd/buf@v1.75.0
RUN for mod in "${PROTOC_GEN_GO}" "${PROTOC_GEN_GO_GRPC}" "${GRPCURL}" \
      "${BUF}"; do \
      GOBIN=/usr/local/bin GOPATH=/tmp/gopath GOCACHE=/tmp/gocache \
      GOTOOLCHAIN=local go install "$mod" || exit 1; \
    done \
 && rm -rf /tmp/gopath /tmp/gocache

# Bazel through bazelisk, which fetches the version each repository asks
# for, and buildifier, both from their GitHub releases.
ARG BZ_GH=https://github.com/bazelbuild
ARG BZ_ISK=bazelisk/releases/download/v1.30.0/bazelisk-linux-amd64
ARG BZ_ISK_SUM=a248ae2b2b62b5baebb748f6fba7203bff1a27e5d01b55399a8406744cb539e8
ARG BZ_FMT=buildtools/releases/download/v10.2.0/buildifier-linux-amd64
ARG BZ_FMT_SUM=470844069d710d0b7740e55007071c63e4d00be89a833dce5d1a91790e84dc28
RUN cd /tmp \
 && curl -fsSL -o bazel "${BZ_GH}/${BZ_ISK}" \
 && curl -fsSL -o buildifier "${BZ_GH}/${BZ_FMT}" \
 && printf '%s  %s\n' "${BZ_ISK_SUM}" bazel \
      "${BZ_FMT_SUM}" buildifier | sha256sum -c - \
 && install -m 0755 bazel buildifier /usr/local/bin/ \
 && rm -f bazel buildifier

# Rust through rustup, with the stable toolchain. Owned by the editor
# user so `rustup update` and `cargo install` work without root.
ARG RUSTUP_URL=https://static.rust-lang.org/rustup/archive
ARG RUSTUP_INIT=1.29.3/x86_64-unknown-linux-gnu/rustup-init
ARG RUSTUP_SUM=b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55
ENV RUSTUP_HOME=/opt/rust/rustup \
    CARGO_HOME=/opt/rust/cargo
RUN curl -fsSL -o /tmp/rustup-init "${RUSTUP_URL}/${RUSTUP_INIT}" \
 && echo "${RUSTUP_SUM}  /tmp/rustup-init" | sha256sum -c - \
 && chmod +x /tmp/rustup-init \
 && /tmp/rustup-init -y --no-modify-path --profile minimal \
      --default-toolchain stable --component rustfmt,clippy \
 && rm -f /tmp/rustup-init \
 && chown -R "${PUID}:${PUID}" /opt/rust
# The CUDA toolkit (nvcc, ncu, nsys, compute-sanitizer, cuda-gdb) is the
# host's, mounted at /usr/local/cuda by docker-compose.yml; last on PATH,
# so a tool in the mount never shadows one of the same name in the image.
ENV PATH=/opt/rust/cargo/bin:$PATH:/usr/local/cuda/bin

# Ubuntu's Node is 18, too old for the MCP servers; nodejs-wheel brings a
# current one. A venv keeps these out of the system Python, and only the
# tools are linked onto PATH: putting the venv itself first would shadow
# python3 and pip with a root-owned venv the editor user cannot install
# into.
RUN python3 -m venv /opt/tools \
 && /opt/tools/bin/pip install --no-cache-dir uv nodejs-wheel mutmut \
      ruff==0.17.3 cmakelang==0.6.13 \
 && /opt/tools/bin/npm install -g pyright@1.1.414 \
 && ln -s "$(/opt/tools/bin/npm prefix -g)"/bin/pyright* /opt/tools/bin/ \
 && for tool in node npm npx uv uvx mutmut ruff cmake-format \
      pyright pyright-langserver; do \
      ln -s "/opt/tools/bin/$tool" "/usr/local/bin/$tool"; \
    done

# aider, at the host's version, in a venv of its own: it pins most of
# its dependencies, which would clash with the tools above in
# /opt/tools. Only aider itself is linked onto PATH.
RUN python3 -m venv /opt/aider \
 && /opt/aider/bin/pip install --no-cache-dir aider-chat==0.86.2 \
 && ln -s /opt/aider/bin/aider /usr/local/bin/aider

# aider-gemini, which points aider at cli-proxy-api's Gemini 4 Neon
# or Gemini 4 Carbon, aider-opus, at litellm's Opus 5.5 route, and
# aider-copilot, at GitHub Copilot's API; see each script for how it
# reaches its proxy or API here.
COPY --chmod=0755 aider-gemini aider-opus aider-copilot /usr/local/bin/

# aider-qwen, aider on thunderx2's Ollama, aider-glimmer and
# aider-mistral5, on Muse Glimmer 1.5 and Mistral 5 Nano through litellm, and
# aider-orchestrator under the four names it picks its planner and
# editor models from, as on the host; see each script.
COPY --chmod=0755 aider-glimmer aider-mistral5 aider-qwen \
      aider-orchestrator /usr/local/bin/
RUN cd /usr/local/bin \
 && for planner in astra glimmer mistral5 qwen; do \
      ln -s aider-orchestrator "aider-orchestrator-$planner" || exit 1; \
    done

# Claude Code wrappers, as on the host: claude-qwen and claude-mistral5 on
# litellm's local models, and claude-orchestrator under the five names
# it picks its orchestrator agent from. claude-agents-json passes them
# their subagents. They read ~/.claude in /config; see each script.
COPY --chmod=0755 claude-qwen claude-mistral5 claude-orchestrator \
      claude-agents-json /usr/local/bin/
RUN cd /usr/local/bin \
 && for planner in astra glimmer mistral5 qwen sonnet; do \
      ln -s claude-orchestrator "claude-orchestrator-$planner" || exit 1; \
    done

# sinfo, squeue, sbatch, srun, salloc, scancel, sacct and scontrol, each
# run on the host; see the script for why.
COPY --chmod=0755 slurm-via-host /usr/local/bin/slurm-via-host
RUN for command in sinfo squeue sbatch srun salloc scancel sacct \
      scontrol; do \
      ln -s slurm-via-host "/usr/local/bin/$command"; \
    done

# The base image gives the editor's user, abc, /bin/false as login shell.
# tmux runs its commands in that when SHELL is not set, so every session
# ended at once.
RUN usermod -s /bin/bash abc

# Links the host's dotfiles into the editor's home at every start; see
# the script.
COPY --chmod=0755 home-links.sh /custom-cont-init.d/50-home-links.sh

# Links the host's kernel headers into /usr/src at every start; see
# the script.
COPY --chmod=0755 kernel-headers.sh \
      /custom-cont-init.d/60-kernel-headers.sh
