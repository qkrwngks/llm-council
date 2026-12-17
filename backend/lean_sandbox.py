"""The single definition of the Lean sandbox: no network, read-only root,
memory/pid/cpu limits, no capabilities, unprivileged user. Both the one-shot
verifier (lean_runner) and the persistent REPL workers (lean_repl) run inside it."""

LEAN_PATH_SETUP = ('export LEAN_PATH=/opt/mathlib/.lake/build/lib/lean; '
                   'for p in /opt/mathlib/.lake/packages/*/.lake/build/lib/lean; do LEAN_PATH="$LEAN_PATH:$p"; done; ')


def docker_run(name: str, image: str, shell: str, *, memory: str) -> list[str]:
    """argv for one sandboxed container running `shell` after LEAN_PATH is set."""
    return ["docker", "run", "--rm", "-i", "--name", name, "--network=none", "--read-only",
            f"--memory={memory}", "--cpus=2", "--pids-limit=64", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user=65534:65534",
            "--tmpfs=/tmp:rw,noexec,nosuid,size=64m", image, "sh", "-c", LEAN_PATH_SETUP + shell]
