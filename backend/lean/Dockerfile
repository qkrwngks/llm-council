FROM ubuntu:24.04
# Anti-proxy options: a middlebox corrupts downloads, causing hash-sum mismatches.
RUN APT_OPTS="-o Acquire::http::Pipeline-Depth=0 -o Acquire::http::No-Cache=true -o Acquire::BrokenProxy=true -o Acquire::Retries=5" \
    && apt-get $APT_OPTS update \
    && apt-get $APT_OPTS install -y --no-install-recommends curl git ca-certificates zstd \
    && rm -rf /var/lib/apt/lists/*
ENV ELAN_HOME=/opt/elan
ENV PATH=/opt/elan/bin:$PATH
RUN curl --proto '=https' --tlsv1.2 -sSf https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o /tmp/elan-init.sh \
    && sh /tmp/elan-init.sh -y --default-toolchain leanprover/lean4:v4.19.0 \
    && rm /tmp/elan-init.sh
RUN git clone --depth 1 --branch v4.19.0 https://github.com/leanprover-community/mathlib4.git /opt/mathlib
WORKDIR /opt/mathlib
# One layer on purpose: splitting would duplicate ~9GB (chmod copies files into
# a new layer). The warm-up lets lake settle package state (re-clone moved
# repos) while the FS is writable and proves `import Mathlib` works; the
# container runs read-only at verification time.
RUN lake exe cache get \
    && printf 'import Mathlib\n' > /tmp/warmup.lean && lake env lean /tmp/warmup.lean \
    && rm /tmp/warmup.lean && chmod -R a+rX /opt/elan /opt/mathlib
# The verifier runs as an unprivileged user over root-owned repos; without this
# git refuses ("dubious ownership") and lake tries to re-clone on a read-only FS.
RUN git config --system --add safe.directory '*'
ENV HOME=/tmp
CMD ["lake", "env", "lean", "--version"]
