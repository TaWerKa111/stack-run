"""Command line interface for stack-run.

Run a local command, bound its combined output, and keep the full log.

Combined stdout/stderr is written to a private log file. If the log is at
most ``max_inline`` bytes it is printed verbatim and removed; otherwise a
bounded head/tail is printed together with the path to the full log.
"""

from __future__ import annotations

import errno
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from . import __version__

PROGRAM = "stack-run"

DEFAULT_MAX_INLINE = 6000
DEFAULT_HEAD_BYTES = 3000
DEFAULT_TAIL_BYTES = 3000
MAX_AGE_SECONDS = 24 * 60 * 60
LOG_PREFIX = "stack-run-"
LOG_SUFFIX = ".log"
LOG_DIR_MODE = 0o700
LOG_FILE_MODE = 0o600

# Directory and file access go through a pinned directory file descriptor so
# that a symlink swap at the log directory path cannot redirect chmod or file
# operations. Platforms without these flags fall back to 0.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

ENV_MAX_INLINE = "STACK_RUN_MAX_INLINE"
ENV_HEAD_BYTES = "STACK_RUN_HEAD_BYTES"
ENV_TAIL_BYTES = "STACK_RUN_TAIL_BYTES"
ENV_LOG_DIR = "STACK_RUN_LOG_DIR"

USAGE = "usage: stack-run [OPTION ...] [--] COMMAND [ARG ...]"

HELP_TEXT = """\
Run a command, bound its combined output, and keep the full log.

usage: stack-run [OPTION ...] [--] COMMAND [ARG ...]

Combined stdout and stderr are written to a private log file. If the log is
at most --max-inline bytes it is printed verbatim and removed; otherwise the
first --head-bytes and last --tail-bytes bytes are printed with a marker that
reports the number of omitted bytes and the path to the full log.

Options must come before COMMAND (or before --). Everything after the first
non-option argument, or after --, is passed to COMMAND unchanged.

Options:
  -h, --help            show this help message and exit
  -V, --version         show the program version and exit
      --max-inline N    print output verbatim when the log is at most N bytes
                        (default: 6000; env: STACK_RUN_MAX_INLINE)
      --head-bytes N    bytes from the start of a large log to print
                        (default: 3000; env: STACK_RUN_HEAD_BYTES)
      --tail-bytes N    bytes from the end of a large log to print
                        (default: 3000; env: STACK_RUN_TAIL_BYTES)
      --log-dir PATH    directory used to store full logs; it must be a real
                        directory owned by the current user and is kept at
                        mode 0700 (default: $TMPDIR/stack-run-<uid>;
                        env: STACK_RUN_LOG_DIR)

Environment:
  STACK_RUN_MAX_INLINE, STACK_RUN_HEAD_BYTES, STACK_RUN_TAIL_BYTES and
  STACK_RUN_LOG_DIR set defaults for the matching options. Command-line
  options take precedence over environment variables. Empty environment
  values are treated as unset.

Exit status:
  The exit status of COMMAND, or 128+N if COMMAND was killed by signal N.
  0 for --help and --version, 1 for internal errors, 2 for usage errors,
  126 if COMMAND cannot be executed, and 127 if COMMAND is not found.
"""


class UsageError(Exception):
    """Raised for invalid command-line or environment settings."""


class Options:
    """Parsed command-line options for a single stack-run invocation."""

    __slots__ = (
        "max_inline",
        "head_bytes",
        "tail_bytes",
        "log_dir",
        "command",
        "show_help",
        "show_version",
    )

    def __init__(self) -> None:
        self.max_inline = DEFAULT_MAX_INLINE
        self.head_bytes = DEFAULT_HEAD_BYTES
        self.tail_bytes = DEFAULT_TAIL_BYTES
        self.log_dir: Optional[str] = None
        self.command: List[str] = []
        self.show_help = False
        self.show_version = False


def _parse_non_negative_int(value: str, source: str) -> int:
    text = value.strip()
    try:
        number = int(text, 10)
    except ValueError:
        raise UsageError("%s must be a non-negative integer, got %r" % (source, value)) from None
    if number < 0:
        raise UsageError("%s must be a non-negative integer, got %r" % (source, value))
    return number


def _env_value(env: Mapping[str, str], name: str) -> Optional[str]:
    value = env.get(name)
    if value is None or value == "":
        return None
    return value


def parse_options(args: Sequence[str], env: Optional[Mapping[str, str]] = None) -> Options:
    """Parse arguments (without the program name) and environment defaults."""
    if env is None:
        env = os.environ

    options = Options()
    explicit: set = set()

    size_options: Dict[str, str] = {
        "--max-inline": "max_inline",
        "--head-bytes": "head_bytes",
        "--tail-bytes": "tail_bytes",
    }

    index = 0
    while index < len(args):
        arg = args[index]

        if arg == "--":
            options.command = list(args[index + 1 :])
            break

        if arg in ("-h", "--help"):
            options.show_help = True
            return options

        if arg in ("-V", "--version"):
            options.show_version = True
            return options

        if arg.startswith("--"):
            name, sep, inline_value = arg.partition("=")

            if name in size_options:
                if sep:
                    raw_value = inline_value
                    index += 1
                else:
                    if index + 1 >= len(args):
                        raise UsageError("option %s requires a value" % name)
                    raw_value = args[index + 1]
                    index += 2
                attr = size_options[name]
                setattr(options, attr, _parse_non_negative_int(raw_value, name))
                explicit.add(attr)
                continue

            if name == "--log-dir":
                if sep:
                    raw_value = inline_value
                    index += 1
                else:
                    if index + 1 >= len(args):
                        raise UsageError("option %s requires a value" % name)
                    raw_value = args[index + 1]
                    index += 2
                if raw_value == "":
                    raise UsageError("option --log-dir requires a non-empty path")
                options.log_dir = raw_value
                explicit.add("log_dir")
                continue

            raise UsageError("unknown option: %s" % name)

        if arg.startswith("-") and arg != "-":
            raise UsageError("unknown option: %r" % arg)

        options.command = list(args[index:])
        break

    env_sizes = (
        ("max_inline", ENV_MAX_INLINE),
        ("head_bytes", ENV_HEAD_BYTES),
        ("tail_bytes", ENV_TAIL_BYTES),
    )
    for attr, env_name in env_sizes:
        if attr in explicit:
            continue
        value = _env_value(env, env_name)
        if value is not None:
            setattr(options, attr, _parse_non_negative_int(value, env_name))
    if "log_dir" not in explicit:
        value = _env_value(env, ENV_LOG_DIR)
        if value is not None:
            options.log_dir = value

    return options


def _open_private_dir(base_dir: Optional[str] = None) -> Tuple[str, int]:
    """Create/validate the private log directory and return (path, dir_fd).

    The directory is opened with O_NOFOLLOW|O_DIRECTORY and validated with
    fstat on the open descriptor, then chmodded with fchmod, so a symlink swap
    cannot redirect the validation or the permission change.
    """
    if base_dir is None:
        path = os.path.join(tempfile.gettempdir(), "%s%d" % (LOG_PREFIX, os.getuid()))
    else:
        path = os.path.abspath(os.path.expanduser(base_dir))

    try:
        os.makedirs(path, mode=LOG_DIR_MODE, exist_ok=True)
    except FileExistsError:
        # The path exists as a non-directory; opening it below reports that.
        pass

    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        dir_fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RuntimeError("log directory is not a regular directory: %s" % path) from None
        raise

    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError("log directory is not a regular directory: %s" % path)
        if st.st_uid != os.getuid():
            raise RuntimeError("log directory is not owned by the current user: %s" % path)
        if stat.S_IMODE(st.st_mode) != LOG_DIR_MODE:
            os.fchmod(dir_fd, LOG_DIR_MODE)
    except BaseException:
        os.close(dir_fd)
        raise
    return path, dir_fd


def private_dir(base_dir: Optional[str] = None) -> str:
    """Create or validate the private log directory and return its path."""
    path, dir_fd = _open_private_dir(base_dir)
    os.close(dir_fd)
    return path


def cleanup_old_logs(directory: str, dir_fd: Optional[int] = None) -> None:
    """Remove stack-run log files in *directory* older than MAX_AGE_SECONDS."""
    cutoff = time.time() - MAX_AGE_SECONDS
    try:
        names = os.listdir(directory if dir_fd is None else dir_fd)
    except OSError:
        return
    for name in names:
        if not (name.startswith(LOG_PREFIX) and name.endswith(LOG_SUFFIX)):
            continue
        try:
            if dir_fd is None:
                st = os.lstat(os.path.join(directory, name))
            else:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_uid != os.getuid():
            continue
        if st.st_mtime >= cutoff:
            continue
        try:
            if dir_fd is None:
                os.unlink(os.path.join(directory, name))
            else:
                os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass


def make_log(directory: str, dir_fd: Optional[int] = None) -> Tuple[str, int]:
    """Create a new unique log file with mode 0600 and return (path, fd)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
    for _ in range(10):
        name = "%s%s%s" % (LOG_PREFIX, uuid.uuid4().hex, LOG_SUFFIX)
        path = os.path.join(directory, name)
        try:
            if dir_fd is None:
                fd = os.open(path, flags, LOG_FILE_MODE)
            else:
                fd = os.open(name, flags, LOG_FILE_MODE, dir_fd=dir_fd)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, LOG_FILE_MODE)
        except OSError:
            os.close(fd)
            raise
        return path, fd
    raise RuntimeError("could not create a unique log file in %s" % directory)


def write_out(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _silence_broken_stdout() -> None:
    """Redirect stdout to /dev/null after a broken pipe to keep shutdown quiet."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)
    except (OSError, ValueError):
        pass


def _unlink_quietly(path: str, dir_fd: Optional[int] = None) -> None:
    try:
        if dir_fd is None:
            os.unlink(path)
        else:
            os.unlink(path, dir_fd=dir_fd)
    except OSError:
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point. *argv* excludes the program name; defaults to sys.argv[1:]."""
    args = list(sys.argv[1:] if argv is None else argv)

    try:
        options = parse_options(args)
    except UsageError as exc:
        sys.stderr.write("%s: %s\n" % (PROGRAM, exc))
        sys.stderr.write(USAGE + "\n")
        return 2

    if options.show_help:
        sys.stdout.write(HELP_TEXT)
        sys.stdout.flush()
        return 0

    if options.show_version:
        sys.stdout.write("%s %s\n" % (PROGRAM, __version__))
        sys.stdout.flush()
        return 0

    if not options.command:
        sys.stderr.write(USAGE + "\n")
        return 2

    try:
        directory, dir_fd = _open_private_dir(options.log_dir)
    except (OSError, RuntimeError) as exc:
        sys.stderr.write("%s: %s\n" % (PROGRAM, exc))
        return 1

    try:
        try:
            cleanup_old_logs(directory, dir_fd=dir_fd)
            log_path, fd = make_log(directory, dir_fd=dir_fd)
        except (OSError, RuntimeError) as exc:
            sys.stderr.write("%s: %s\n" % (PROGRAM, exc))
            return 1
        log_name = os.path.basename(log_path)

        command = options.command
        try:
            with os.fdopen(fd, "wb") as log:
                try:
                    proc = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )

                    def cancel(signum: int, frame: object) -> None:
                        try:
                            os.killpg(proc.pid, signum)
                        except ProcessLookupError:
                            pass

                    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
                    old = {sig: signal.signal(sig, cancel) for sig in signals}
                    try:
                        proc.wait()
                    finally:
                        for sig, handler in old.items():
                            signal.signal(sig, handler)
                except FileNotFoundError:
                    _unlink_quietly(log_name, dir_fd)
                    sys.stderr.write("%s: command not found: %s\n" % (PROGRAM, command[0]))
                    return 127
                except PermissionError:
                    _unlink_quietly(log_name, dir_fd)
                    sys.stderr.write("%s: permission denied: %s\n" % (PROGRAM, command[0]))
                    return 126
                except OSError as exc:
                    _unlink_quietly(log_name, dir_fd)
                    sys.stderr.write("%s: cannot execute %s: %s\n" % (PROGRAM, command[0], exc))
                    return 126
        except OSError as exc:
            sys.stderr.write("%s: %s\n" % (PROGRAM, exc))
            return 1

        rc = proc.returncode
        if rc < 0:
            rc = 128 + (-rc)

        max_inline = options.max_inline
        head_bytes = options.head_bytes
        tail_bytes = options.tail_bytes

        try:
            read_fd = os.open(
                log_name,
                os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC,
                dir_fd=dir_fd,
            )
            with os.fdopen(read_fd, "rb") as log:
                size = os.fstat(log.fileno()).st_size
                if size <= max_inline:
                    head = log.read(size)
                    tail = b""
                else:
                    head = log.read(min(head_bytes, size))
                    tail_start = max(len(head), size - tail_bytes)
                    log.seek(tail_start, os.SEEK_SET)
                    tail = log.read(size - tail_start)
        except OSError as exc:
            sys.stderr.write("%s: cannot read log %s: %s\n" % (PROGRAM, log_path, exc))
            return 1

        if size <= max_inline:
            try:
                write_out(head)
            except BrokenPipeError:
                _silence_broken_stdout()
            finally:
                _unlink_quietly(log_name, dir_fd)
        else:
            omitted = size - len(head) - len(tail)
            try:
                write_out(head)
                write_out(
                    (
                        "\n[stack-run: %d bytes omitted; full log: %s]\n"
                        % (omitted, log_path)
                    ).encode("utf-8")
                )
                write_out(tail)
                if not tail.endswith(b"\n"):
                    write_out(b"\n")
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                _silence_broken_stdout()
        return rc
    finally:
        os.close(dir_fd)
