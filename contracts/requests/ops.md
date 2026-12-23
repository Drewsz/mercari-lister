# Requests from ops

## 1. eval: take the Claude key from the pipe (eval/)

- **Need:** `eval/__main__.py` reads `ANTHROPIC_API_KEY` from the environment. A variable set before
  the start stays visible in `ps eww`, so the scripts now pass keys through a pipe.
- **Smallest change:** in `evaluate`, replace `os.environ.get(ENV_ANTHROPIC_KEY)` with
  `take_keys()[1]` from `dealfinder.ops.keys` (the guards allow eval to import it; it falls back to
  the variable). Say "run scripts/eval.sh" in the error. Then `scripts/eval.sh` can start
  `python -m eval` directly and `scripts/eval_with_key.py` can go.
- **Meanwhile:** `scripts/eval_with_key.py` reads the pipe and sets the variable inside the process.

## 2. contracts/config.py: answered

The first docstring says that secrets "arrive in the environment". Now: through a pipe
(`dealfinder.ops.keys`); the environment only in a container.
