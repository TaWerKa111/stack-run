#!/usr/bin/env python3
"""Tests for the stack-run CLI and its helpers."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "bin", "stack-run")
SRC = os.path.join(ROOT, "src")

if SRC not in sys.path:
    sys.path.insert(0, SRC)

import stack_run  # noqa: E402
from stack_run import cli  # noqa: E402

ENV_NAMES = (
    "STACK_RUN_MAX_INLINE",
    "STACK_RUN_HEAD_BYTES",
    "STACK_RUN_TAIL_BYTES",
    "STACK_RUN_LOG_DIR",
)

PAYLOAD_CODE = "import os,sys; os.write(1, bytes.fromhex(sys.argv[1]))"


class StackRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="stack-run-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log_dir = os.path.join(self.tmp, "stack-run-%d" % os.getuid())

    def run_stack(self, args, cwd=None, env_extra=None, input_data=None):
        env = dict(os.environ)
        env["TMPDIR"] = self.tmp
        env.pop("PYTHONPATH", None)
        for name in ENV_NAMES:
            env.pop(name, None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [SCRIPT] + list(args),
            cwd=cwd or self.tmp,
            env=env,
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )

    def py(self, code, *args):
        return [sys.executable, "-c", code] + list(args)

    def write_payload(self, code, payload, prefix=()):
        return self.py(code, payload.hex(), *prefix)

    def extract_log_path(self, stdout):
        marker = b"full log: "
        start = stdout.index(marker) + len(marker)
        end = stdout.index(b"]", start)
        return stdout[start:end].decode("utf-8")

    # --- Small and large output -------------------------------------------------

    def test_small_output_verbatim_exit_code_and_log_removed(self):
        code = (
            "import os,sys\n"
            "os.write(1, b'hello out\\n')\n"
            "os.write(2, b'hello err\\n')\n"
            "sys.exit(7)\n"
        )
        proc = self.run_stack(self.py(code))
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(proc.stdout, b"hello out\nhello err\n")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_binary_small_output_is_byte_exact(self):
        payload = b"\x00\xff\xfe\x80binary\n"
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, payload))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(proc.stdout, payload)
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_exactly_max_bytes_printed_verbatim_and_removed(self):
        payload = b"a" * 5996 + b"END\n"
        self.assertEqual(len(payload), 6000)
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, payload))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, payload)
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_truncation_head_tail_path_and_full_log_kept(self):
        payload = b"HEAD-" + b"x" * 20000 + b"-TAIL\n"
        code = PAYLOAD_CODE + "; os.write(2, b'ERR')"
        proc = self.run_stack(self.write_payload(code, payload))
        self.assertEqual(proc.returncode, 0)
        out = proc.stdout
        log_path = self.extract_log_path(out)
        self.assertEqual(os.path.dirname(log_path), self.log_dir)
        full = payload + b"ERR"
        expected_marker = (
            "\n[stack-run: %d bytes omitted; full log: %s]\n"
            % (len(full) - 6000, log_path)
        ).encode("utf-8")
        self.assertEqual(out, full[:3000] + expected_marker + full[-3000:] + b"\n")
        self.assertLess(len(out), 6500)
        st = os.lstat(log_path)
        self.assertTrue(stat.S_ISREG(st.st_mode))
        with open(log_path, "rb") as f:
            self.assertEqual(f.read(), full)

    def test_bounded_output_without_trailing_newline_adds_one(self):
        payload = b"S" + b"y" * 9000 + b"E"
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, payload))
        self.assertEqual(proc.returncode, 0)
        out = proc.stdout
        self.assertTrue(out.endswith(b"E\n"))
        self.assertFalse(out.endswith(b"E\n\n"))
        self.assertTrue(out.startswith(b"S" + b"y" * 2999))
        log_path = self.extract_log_path(out)
        with open(log_path, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_bounded_output_with_trailing_newline_keeps_single_newline(self):
        payload = b"S" + b"z" * 9000 + b"END\n"
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, payload))
        self.assertEqual(proc.returncode, 0)
        out = proc.stdout
        self.assertTrue(out.endswith(b"END\n"))
        self.assertFalse(out.endswith(b"END\n\n"))

    def test_nonzero_exit_code_preserved_with_bounded_output(self):
        code = "import sys; sys.stdout.write('x' * 10000); sys.exit(42)"
        proc = self.run_stack(self.py(code))
        self.assertEqual(proc.returncode, 42)
        self.assertIn(b"bytes omitted; full log: ", proc.stdout)
        log_path = self.extract_log_path(proc.stdout)
        st = os.lstat(log_path)
        self.assertTrue(stat.S_ISREG(st.st_mode))
        with open(log_path, "rb") as f:
            self.assertEqual(f.read(), b"x" * 10000)

    def test_killed_by_signal_reports_128_plus_signal(self):
        code = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
        proc = self.run_stack(self.py(code))
        self.assertEqual(proc.returncode, 128 + 9)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(os.listdir(self.log_dir), [])

    def _run_with_closed_stdout(self, code):
        env = dict(os.environ)
        env["TMPDIR"] = self.tmp
        env.pop("PYTHONPATH", None)
        for name in ENV_NAMES:
            env.pop(name, None)
        proc = subprocess.Popen(
            [SCRIPT] + self.py(code),
            cwd=self.tmp,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        proc.stdout.close()
        stderr = proc.stderr.read()
        proc.stderr.close()
        rc = proc.wait(timeout=10)
        return rc, stderr

    def test_broken_pipe_on_verbatim_output_removes_short_log(self):
        code = "import os, time; time.sleep(0.2); os.write(1, b'short output\\n')"
        rc, stderr = self._run_with_closed_stdout(code)
        self.assertEqual(rc, 0)
        self.assertNotIn(b"Traceback", stderr)
        self.assertEqual(stderr, b"")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_broken_pipe_on_bounded_output_prints_no_traceback(self):
        code = "import os, time; time.sleep(0.2); os.write(1, b'x' * 10000)"
        rc, stderr = self._run_with_closed_stdout(code)
        self.assertEqual(rc, 0)
        self.assertNotIn(b"Traceback", stderr)
        self.assertEqual(stderr, b"")
        self.assertEqual(len(os.listdir(self.log_dir)), 1)

    # --- Exact argv, cwd, and stdin --------------------------------------------

    def test_exact_argv_no_shell_eval_and_cwd_preserved(self):
        marker = os.path.join(self.tmp, "INJECTED")
        args = [
            "two words",
            "'single'",
            '"double"',
            "$(touch %s)" % marker,
            "; touch %s" % marker,
            "`touch %s`" % marker,
            "*",
            "",
        ]
        code = "import json,os,sys; print(json.dumps([sys.argv[1:], os.getcwd()]))"
        proc = self.run_stack(self.py(code, *args), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got_args, got_cwd = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(got_args, args)
        self.assertEqual(os.path.realpath(got_cwd), os.path.realpath(self.tmp))
        self.assertFalse(os.path.exists(marker))

    def test_child_stdin_is_devnull(self):
        code = "import sys; print(repr(sys.stdin.read()))"
        proc = self.run_stack(self.py(code), input_data=b"parent input\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"''\n")

    # --- Option parsing ---------------------------------------------------------

    def test_help_flag(self):
        for flag in ("--help", "-h"):
            proc = self.run_stack([flag])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, b"")
            text = proc.stdout.decode("utf-8")
            self.assertIn("usage: stack-run [OPTION ...] [--] COMMAND [ARG ...]", text)
            self.assertIn("--max-inline", text)
            self.assertIn("STACK_RUN_LOG_DIR", text)
            self.assertFalse(os.path.exists(self.log_dir))

    def test_version_flag(self):
        for flag in ("--version", "-V"):
            proc = self.run_stack([flag])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, b"")
            self.assertEqual(
                proc.stdout.decode("utf-8"), "stack-run %s\n" % stack_run.__version__
            )

    def test_no_arguments_is_usage_error(self):
        proc = self.run_stack([])
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"usage", proc.stderr)
        self.assertEqual(proc.stdout, b"")

    def test_options_without_command_is_usage_error(self):
        for args in (["--max-inline", "100"], ["--"], ["--log-dir", self.tmp]):
            proc = self.run_stack(args)
            self.assertEqual(proc.returncode, 2, args)
            self.assertIn(b"usage", proc.stderr)
            self.assertEqual(proc.stdout, b"")

    def test_unknown_option_is_usage_error(self):
        for args in (["--bogus", "echo", "hi"], ["-x", "echo", "hi"]):
            proc = self.run_stack(args)
            self.assertEqual(proc.returncode, 2, args)
            self.assertIn(b"unknown option", proc.stderr)
            self.assertEqual(proc.stdout, b"")
            self.assertFalse(os.path.exists(self.log_dir))

    def test_missing_option_value_is_usage_error(self):
        proc = self.run_stack(["--max-inline"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"requires a value", proc.stderr)
        proc = self.run_stack(["--log-dir"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"requires a value", proc.stderr)
        proc = self.run_stack(["--log-dir=", "echo", "hi"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"non-empty path", proc.stderr)

    def test_invalid_integer_option_is_usage_error(self):
        for args in (
            ["--max-inline", "abc", "echo", "hi"],
            ["--head-bytes=-1", "echo", "hi"],
            ["--tail-bytes", "3.5", "echo", "hi"],
            ["--max-inline=", "echo", "hi"],
        ):
            proc = self.run_stack(args)
            self.assertEqual(proc.returncode, 2, args)
            self.assertIn(b"must be a non-negative integer", proc.stderr)
            self.assertEqual(proc.stdout, b"")

    def test_invalid_integer_env_is_usage_error(self):
        for name in ("STACK_RUN_MAX_INLINE", "STACK_RUN_HEAD_BYTES", "STACK_RUN_TAIL_BYTES"):
            for value in ("abc", "-5", "1.5"):
                proc = self.run_stack(
                    ["echo", "hi"], env_extra={name: value}
                )
                self.assertEqual(proc.returncode, 2, (name, value))
                self.assertIn(name.encode("utf-8"), proc.stderr)
                self.assertIn(b"must be a non-negative integer", proc.stderr)
                self.assertEqual(proc.stdout, b"")

    def test_invalid_env_does_not_block_help_or_version(self):
        env = {
            "STACK_RUN_MAX_INLINE": "bad",
            "STACK_RUN_HEAD_BYTES": "bad",
            "STACK_RUN_TAIL_BYTES": "bad",
        }
        for args in (["--help"], ["-h"], ["--version"], ["-V"]):
            proc = self.run_stack(args, env_extra=env)
            self.assertEqual(proc.returncode, 0, (args, proc.stderr))
            self.assertEqual(proc.stderr, b"", args)
            self.assertTrue(proc.stdout, args)

    def test_cli_flag_overrides_invalid_env_value(self):
        cases = (
            ("STACK_RUN_MAX_INLINE", ["--max-inline", "100"]),
            ("STACK_RUN_HEAD_BYTES", ["--head-bytes", "50"]),
            ("STACK_RUN_TAIL_BYTES", ["--tail-bytes", "50"]),
            ("STACK_RUN_MAX_INLINE", ["--max-inline=100"]),
        )
        for name, flags in cases:
            proc = self.run_stack(
                flags + self.py("print('hello')"),
                env_extra={name: "bad"},
            )
            self.assertEqual(proc.returncode, 0, (name, flags, proc.stderr))
            self.assertEqual(proc.stdout, b"hello\n")
            self.assertEqual(proc.stderr, b"")
            self.assertEqual(os.listdir(self.log_dir), [])

    def test_unoverridden_invalid_env_still_errors(self):
        proc = self.run_stack(
            ["--max-inline", "100"] + self.py("print('hello')"),
            env_extra={"STACK_RUN_HEAD_BYTES": "bad"},
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"STACK_RUN_HEAD_BYTES", proc.stderr)
        self.assertEqual(proc.stdout, b"")

    def test_double_dash_stops_option_parsing(self):
        args = [
            "--max-inline",
            "100",
            "--",
            sys.executable,
            "-c",
            "import sys; print(' '.join(sys.argv[1:]))",
            "--help",
            "--version",
            "-x",
        ]
        proc = self.run_stack(args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"--help --version -x\n")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_arguments_after_command_are_passed_through(self):
        args = [
            sys.executable,
            "-c",
            "import sys; print(' '.join(sys.argv[1:]))",
            "--help",
            "--max-inline",
            "1",
            "-V",
        ]
        proc = self.run_stack(args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"--help --max-inline 1 -V\n")

    # --- Bounds and environment overrides --------------------------------------

    def test_env_overrides_bound_the_output(self):
        env = {
            "STACK_RUN_MAX_INLINE": "100",
            "STACK_RUN_HEAD_BYTES": "40",
            "STACK_RUN_TAIL_BYTES": "40",
        }
        payload = b"H" * 10 + b"m" * 180 + b"T" * 10
        proc = self.run_stack(
            self.write_payload(PAYLOAD_CODE, payload), env_extra=env
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        expected = (
            payload[:40]
            + ("\n[stack-run: 120 bytes omitted; full log: %s]\n" % log_path).encode()
            + payload[-40:]
            + b"\n"
        )
        self.assertEqual(proc.stdout, expected)
        with open(log_path, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_env_max_inline_boundary_is_verbatim(self):
        env = {"STACK_RUN_MAX_INLINE": "100", "STACK_RUN_HEAD_BYTES": "40", "STACK_RUN_TAIL_BYTES": "40"}
        at_limit = b"b" * 100
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, at_limit), env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, at_limit)
        self.assertEqual(os.listdir(self.log_dir), [])

        over_limit = b"b" * 101
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, over_limit), env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        expected = (
            over_limit[:40]
            + ("\n[stack-run: 21 bytes omitted; full log: %s]\n" % log_path).encode()
            + over_limit[-40:]
            + b"\n"
        )
        self.assertEqual(proc.stdout, expected)

    def test_cli_flags_override_env_vars(self):
        env = {"STACK_RUN_MAX_INLINE": "3", "STACK_RUN_HEAD_BYTES": "1", "STACK_RUN_TAIL_BYTES": "1"}
        proc = self.run_stack(
            ["--max-inline", "100", "--head-bytes", "50", "--tail-bytes", "50"] + self.py("print('hello')"),
            env_extra=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"hello\n")
        self.assertEqual(os.listdir(self.log_dir), [])

        env["STACK_RUN_MAX_INLINE"] = "100000"
        payload = bytes(range(32, 72))
        proc = self.run_stack(
            ["--max-inline=20", "--head-bytes=5", "--tail-bytes=5"]
            + self.write_payload(PAYLOAD_CODE, payload),
            env_extra=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        expected = (
            payload[:5]
            + ("\n[stack-run: 30 bytes omitted; full log: %s]\n" % log_path).encode()
            + payload[-5:]
            + b"\n"
        )
        self.assertEqual(proc.stdout, expected)

    def test_empty_env_values_are_treated_as_unset(self):
        env = {
            "STACK_RUN_MAX_INLINE": "",
            "STACK_RUN_HEAD_BYTES": "",
            "STACK_RUN_TAIL_BYTES": "",
            "STACK_RUN_LOG_DIR": "",
        }
        proc = self.run_stack(self.py("print('ok')"), env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"ok\n")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_max_inline_zero_bounds_any_nonempty_output(self):
        proc = self.run_stack(["--max-inline", "0"] + self.py("pass"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(os.listdir(self.log_dir), [])

        payload = b"abc"
        proc = self.run_stack(
            ["--max-inline", "0"] + self.write_payload(PAYLOAD_CODE, payload)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        self.assertEqual(
            proc.stdout,
            b"abc\n[stack-run: 0 bytes omitted; full log: "
            + log_path.encode("utf-8")
            + b"]\n\n",
        )
        with open(log_path, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_overlapping_head_and_tail_are_not_duplicated(self):
        payload = b"A" * 20 + b"B" * 20
        proc = self.run_stack(
            ["--max-inline", "10", "--head-bytes", "30", "--tail-bytes", "30"]
            + self.write_payload(PAYLOAD_CODE, payload)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        expected = (
            payload[:30]
            + ("\n[stack-run: 0 bytes omitted; full log: %s]\n" % log_path).encode()
            + payload[30:]
            + b"\n"
        )
        self.assertEqual(proc.stdout, expected)

    def test_head_and_tail_larger_than_log_are_clamped(self):
        payload = b"0123456789" * 5
        proc = self.run_stack(
            ["--max-inline", "10", "--head-bytes", "100", "--tail-bytes", "100"]
            + self.write_payload(PAYLOAD_CODE, payload)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        expected = (
            payload
            + ("\n[stack-run: 0 bytes omitted; full log: %s]\n" % log_path).encode()
            + b"\n"
        )
        self.assertEqual(proc.stdout, expected)

    def test_zero_head_and_tail_bytes_still_report_omitted_bytes(self):
        payload = b"0123456789"
        proc = self.run_stack(
            ["--max-inline", "5", "--head-bytes", "0", "--tail-bytes", "0"]
            + self.write_payload(PAYLOAD_CODE, payload)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        self.assertEqual(
            proc.stdout,
            b"\n[stack-run: 10 bytes omitted; full log: "
            + log_path.encode("utf-8")
            + b"]\n\n",
        )
        with open(log_path, "rb") as f:
            self.assertEqual(f.read(), payload)

    # --- Log directory selection and safety ------------------------------------

    def test_permissions_and_private_directory(self):
        payload = b"y" * 12000
        proc = self.run_stack(self.write_payload(PAYLOAD_CODE, payload))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        dir_st = os.lstat(self.log_dir)
        self.assertEqual(stat.S_IMODE(dir_st.st_mode), 0o700)
        names = os.listdir(self.log_dir)
        self.assertEqual(len(names), 1)
        log_st = os.lstat(os.path.join(self.log_dir, names[0]))
        self.assertEqual(stat.S_IMODE(log_st.st_mode), 0o600)

    def test_existing_log_dir_mode_is_forced_to_0700(self):
        os.mkdir(self.log_dir)
        os.chmod(self.log_dir, 0o755)
        proc = self.run_stack(self.py("print('ok')"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stat.S_IMODE(os.lstat(self.log_dir).st_mode), 0o700)

    def test_custom_log_dir_via_env_is_created_secured_and_cleaned(self):
        custom = os.path.join(self.tmp, "nested", "logs")
        os.makedirs(os.path.dirname(custom))
        os.mkdir(custom)
        os.chmod(custom, 0o755)
        old_log = os.path.join(custom, "stack-run-old.log")
        with open(old_log, "wb") as f:
            f.write(b"old")
        os.chmod(old_log, 0o600)
        old_time = time.time() - 25 * 3600
        os.utime(old_log, (old_time, old_time))

        payload = b"q" * 8000
        proc = self.run_stack(
            self.write_payload(PAYLOAD_CODE, payload),
            env_extra={"STACK_RUN_LOG_DIR": custom},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        self.assertEqual(os.path.dirname(log_path), custom)
        self.assertEqual(stat.S_IMODE(os.lstat(custom).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(log_path).st_mode), 0o600)
        self.assertFalse(os.path.exists(old_log))
        self.assertEqual(os.listdir(custom), [os.path.basename(log_path)])
        self.assertFalse(os.path.exists(self.log_dir))

    def test_custom_log_dir_creates_missing_parents(self):
        custom = os.path.join(self.tmp, "a", "b", "logs")
        proc = self.run_stack(
            self.py("print('ok')"), env_extra={"STACK_RUN_LOG_DIR": custom}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"ok\n")
        self.assertTrue(os.path.isdir(custom))
        self.assertEqual(stat.S_IMODE(os.lstat(custom).st_mode), 0o700)
        self.assertEqual(os.listdir(custom), [])

    def test_cli_log_dir_overrides_env_log_dir(self):
        env_dir = os.path.join(self.tmp, "env-logs")
        flag_dir = os.path.join(self.tmp, "flag-logs")
        payload = b"w" * 8000
        proc = self.run_stack(
            ["--log-dir", flag_dir]
            + self.write_payload(PAYLOAD_CODE, payload),
            env_extra={"STACK_RUN_LOG_DIR": env_dir},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log_path = self.extract_log_path(proc.stdout)
        self.assertEqual(os.path.dirname(log_path), flag_dir)
        self.assertFalse(os.path.exists(env_dir))
        self.assertFalse(os.path.exists(self.log_dir))

    def test_symlink_log_dir_is_rejected(self):
        target = os.path.join(self.tmp, "target")
        os.mkdir(target)
        os.symlink(target, self.log_dir)
        proc = self.run_stack(self.py("print('ok')"))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"not a regular directory", proc.stderr)
        self.assertEqual(os.listdir(target), [])

    def test_symlink_custom_log_dir_is_rejected(self):
        target = os.path.join(self.tmp, "target")
        os.mkdir(target)
        link = os.path.join(self.tmp, "link-logs")
        os.symlink(target, link)
        proc = self.run_stack(
            self.py("print('ok')"), env_extra={"STACK_RUN_LOG_DIR": link}
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(b"not a regular directory", proc.stderr)
        self.assertEqual(os.listdir(target), [])

    def test_file_log_dir_is_rejected(self):
        with open(self.log_dir, "w") as f:
            f.write("not a directory")
        proc = self.run_stack(self.py("print('ok')"))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"not a regular directory", proc.stderr)
        with open(self.log_dir) as f:
            self.assertEqual(f.read(), "not a directory")

    def test_log_dir_below_regular_file_fails_cleanly(self):
        blocker = os.path.join(self.tmp, "blocker")
        with open(blocker, "w") as f:
            f.write("file")
        log_dir = os.path.join(blocker, "logs")
        proc = self.run_stack(
            self.py("print('ok')"), env_extra={"STACK_RUN_LOG_DIR": log_dir}
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b"")
        self.assertTrue(proc.stderr.startswith(b"stack-run: "))

    def test_cleanup_only_own_old_regular_logs(self):
        os.mkdir(self.log_dir, 0o700)
        old = time.time() - 25 * 3600
        fresh = time.time() - 3600

        def make(name, age, data=b"old"):
            path = os.path.join(self.log_dir, name)
            with open(path, "wb") as f:
                f.write(data)
            os.chmod(path, 0o600)
            os.utime(path, (age, age))
            return path

        old_log = make("stack-run-old.log", old)
        fresh_log = make("stack-run-fresh.log", fresh)
        unrelated = make("other.log", old)
        wrong_prefix = make("xstack-run-old.log", old)
        wrong_suffix = make("stack-run-old.log.bak", old)
        nested = make("stack-run-nested.log", old)
        os.unlink(nested)
        os.mkdir(nested)
        os.utime(nested, (old, old))
        link_target = make("target.txt", old)
        symlink = os.path.join(self.log_dir, "stack-run-link.log")
        os.symlink(link_target, symlink)

        proc = self.run_stack(self.py("print('ok')"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"ok\n")
        self.assertFalse(os.path.lexists(old_log))
        self.assertTrue(os.path.exists(fresh_log))
        self.assertTrue(os.path.exists(unrelated))
        self.assertTrue(os.path.exists(wrong_prefix))
        self.assertTrue(os.path.exists(wrong_suffix))
        self.assertTrue(os.path.isdir(nested))
        self.assertTrue(os.path.islink(symlink))
        self.assertTrue(os.path.exists(link_target))

    # --- Invalid commands and signals -------------------------------------------

    def test_missing_command(self):
        proc = self.run_stack(["definitely-not-a-command-stack-run"])
        self.assertEqual(proc.returncode, 127)
        self.assertIn(b"command not found", proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_non_executable_command_permission_denied(self):
        path = os.path.join(self.tmp, "not-executable")
        with open(path, "w") as f:
            f.write("#!/bin/sh\necho hi\n")
        os.chmod(path, 0o600)
        proc = self.run_stack([path])
        self.assertEqual(proc.returncode, 126)
        self.assertIn(b"permission denied", proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_directory_as_command_is_not_executable(self):
        proc = self.run_stack([self.tmp])
        self.assertEqual(proc.returncode, 126)
        self.assertIn(b"stack-run:", proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(os.listdir(self.log_dir), [])

    def test_termination_reaches_child(self):
        ready = os.path.join(self.tmp, "ready")
        code = "import time; open('ready', 'w').close(); time.sleep(10)"
        env = dict(os.environ)
        env["TMPDIR"] = self.tmp
        for name in ENV_NAMES:
            env.pop(name, None)
        with subprocess.Popen(
            [SCRIPT] + self.py(code), cwd=self.tmp, env=env
        ) as proc:
            for _ in range(500):
                if os.path.exists(ready):
                    break
                time.sleep(0.01)
            proc.terminate()
            self.assertTrue(os.path.exists(ready))
            self.assertEqual(proc.wait(timeout=5), 143)


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="stack-run-helper-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_private_dir_creates_missing_directory_with_0700(self):
        path = os.path.join(self.tmp, "a", "b", "logs")
        result = cli.private_dir(path)
        self.assertEqual(result, os.path.abspath(path))
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o700)

    def test_private_dir_rejects_directory_owned_by_another_user(self):
        target = os.path.join(self.tmp, "logs")
        os.mkdir(target, 0o700)
        other_uid = os.getuid() + 1
        fake = os.stat_result((stat.S_IFDIR | 0o700, 0, 0, 1, other_uid, 0, 0, 0, 0, 0))

        with mock.patch.object(cli.os, "fstat", return_value=fake):
            with self.assertRaises(RuntimeError) as ctx:
                cli.private_dir(target)
        self.assertIn("not owned by the current user", str(ctx.exception))

    def test_private_dir_rejects_symlink_swap_via_fd_open(self):
        target = os.path.join(self.tmp, "target")
        os.mkdir(target, 0o755)
        link = os.path.join(self.tmp, "link-logs")
        os.symlink(target, link)
        fake = os.stat_result(
            (stat.S_IFDIR | 0o700, 0, 0, 1, os.getuid(), os.getgid(), 0, 0, 0, 0)
        )
        # Even a spoofed lstat that claims the path is a private directory must
        # not let the implementation follow the symlink.
        with mock.patch.object(cli.os, "lstat", return_value=fake):
            with self.assertRaises(RuntimeError) as ctx:
                cli.private_dir(link)
        self.assertIn("not a regular directory", str(ctx.exception))
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o755)

    def test_cleanup_with_dir_fd_stays_on_pinned_directory(self):
        real = os.path.join(self.tmp, "real")
        other = os.path.join(self.tmp, "other")
        moved = os.path.join(self.tmp, "moved")
        os.mkdir(real, 0o700)
        os.mkdir(other, 0o700)
        old_time = time.time() - 25 * 3600
        for directory in (real, other):
            path = os.path.join(directory, "stack-run-old.log")
            with open(path, "wb") as f:
                f.write(b"old")
            os.utime(path, (old_time, old_time))

        path, dir_fd = cli._open_private_dir(real)
        try:
            self.assertEqual(path, os.path.abspath(real))
            os.rename(real, moved)
            os.symlink(other, real)
            cli.cleanup_old_logs(real, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
        self.assertFalse(os.path.exists(os.path.join(moved, "stack-run-old.log")))
        self.assertTrue(os.path.exists(os.path.join(other, "stack-run-old.log")))

    def test_cleanup_skips_files_owned_by_another_user(self):
        old_path = os.path.join(self.tmp, "stack-run-old.log")
        with open(old_path, "wb") as f:
            f.write(b"old")
        old_time = time.time() - 25 * 3600
        os.utime(old_path, (old_time, old_time))
        real_lstat = os.lstat
        other_uid = os.getuid() + 1
        fake = os.stat_result(
            (stat.S_IFREG | 0o600, 0, 0, 1, other_uid, 0, 3, old_time, old_time, old_time)
        )

        def fake_lstat(path):
            if os.path.abspath(path) == os.path.abspath(old_path):
                return fake
            return real_lstat(path)

        with mock.patch.object(cli.os, "lstat", side_effect=fake_lstat):
            cli.cleanup_old_logs(self.tmp)
        self.assertTrue(os.path.exists(old_path))

    def test_make_log_creates_unique_private_files(self):
        first_path, first_fd = cli.make_log(self.tmp)
        os.close(first_fd)
        second_path, second_fd = cli.make_log(self.tmp)
        os.close(second_fd)
        self.assertNotEqual(first_path, second_path)
        for path in (first_path, second_path):
            base = os.path.basename(path)
            self.assertTrue(base.startswith("stack-run-"))
            self.assertTrue(base.endswith(".log"))
            self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
