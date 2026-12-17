# stack-run

`stack-run` runs a local command and bounds how much of its output reaches your terminal, while keeping the complete log on disk when the output is large. It is a small, zero-dependency wrapper for shells, scripts, CI steps, and AI coding agents that need command output without flooding their context.

## How it works

`stack-run COMMAND [ARG ...]` runs `COMMAND` with stdin connected to `/dev/null` and stdout/stderr combined into a private log file. By default logs live in `$TMPDIR/stack-run-<uid>` (mode `0700`).

- **Small output** (at most `MAX_INLINE` bytes, default `6000`): printed verbatim, and the log file is removed.
- **Large output**: the first `HEAD_BYTES` bytes (default `3000`) and the last `TAIL_BYTES` bytes (default `3000`) are printed, separated by a marker with the number of omitted bytes and the path to the full log. The full log is kept.
- **Cleanup**: log files older than 24 hours are removed on the next run.
- **Streaming**: output is not streamed while the command runs; the bounded result is printed after the command exits.

## Requirements

Python 3.10 or newer on macOS or Linux (POSIX). No third-party dependencies.

## Install

```sh
# Run directly from a checkout, no installation needed
./bin/stack-run echo hi

# Or install the console script
python3 -m pip install .
stack-run echo hi

# Or link the wrapper into a directory on PATH
ln -s "$(pwd)/bin/stack-run" ~/.local/bin/stack-run
```

## Usage

```text
stack-run [OPTION ...] [--] COMMAND [ARG ...]
```

Options must appear before `COMMAND`, or before `--`. Everything after the first non-option argument, or after `--`, is passed to `COMMAND` unchanged. `stack-run` never invokes a shell, so metacharacters, spaces, quotes, and empty arguments reach the command exactly as written.

| Option | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--max-inline N` | `STACK_RUN_MAX_INLINE` | `6000` | Print the log verbatim when it is at most `N` bytes. |
| `--head-bytes N` | `STACK_RUN_HEAD_BYTES` | `3000` | Bytes from the start of a large log to print. |
| `--tail-bytes N` | `STACK_RUN_TAIL_BYTES` | `3000` | Bytes from the end of a large log to print. |
| `--log-dir PATH` | `STACK_RUN_LOG_DIR` | `$TMPDIR/stack-run-<uid>` | Directory for full logs. |
| `-h`, `--help` | | | Show help and exit `0`. |
| `-V`, `--version` | | | Show the version and exit `0`. |

`N` must be a non-negative integer; both `--option N` and `--option=N` forms are accepted. Command-line options take precedence over environment variables, which take precedence over defaults. Empty environment variables are treated as unset. Invalid values are reported as usage errors.

When the output is too large, the omitted marker looks like this:

```text
[stack-run: 18342 bytes omitted; full log: /tmp/stack-run-1000/stack-run-3f2c...9a.log]
```

If `--head-bytes` plus `--tail-bytes` would cover the whole log, the slices are clamped so no bytes are printed twice.

## Examples

```sh
stack-run git status
stack-run --max-inline 1200 --tail-bytes 800 python3 -m pytest -q
STACK_RUN_LOG_DIR="$HOME/.cache/stack-run" stack-run make
stack-run -- bash -c 'echo out; echo err >&2; exit 3'
echo $?   # 3
```

## Exit status

| Code | Meaning |
| --- | --- |
| `0`–`255` | The exit status of `COMMAND`. If `COMMAND` was killed by signal `N`, `stack-run` exits with `128 + N`. |
| `1` | Internal error, such as an unsafe log directory or a log that cannot be read. |
| `2` | Usage error: missing command, unknown option, or invalid option/environment value. |
| `126` | `COMMAND` cannot be executed (permission denied or another execution error). |
| `127` | `COMMAND` was not found. |

## Safety

- The log directory must be a real directory (not a symlink or file) owned by the current user, and is kept at mode `0700`.
- Log files are created with `O_EXCL` and mode `0600`, so they cannot overwrite or follow an existing path.
- Cleanup only removes regular files owned by the current user whose names match `stack-run-*.log` and whose modification time is older than 24 hours. Symlinks, directories, and unrelated files are left alone.
- `SIGINT`, `SIGTERM`, and `SIGHUP` are forwarded to the command's process group, so the whole child process tree is stopped.
- If the command cannot be started, its empty log file is removed before exiting.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The test suite runs the real CLI from `bin/stack-run` against temporary directories and covers output bounds, exit codes, signal forwarding, environment overrides, log cleanup, and unsafe log directories.

## License

MIT. See [LICENSE](LICENSE).
