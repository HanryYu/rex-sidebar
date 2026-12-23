"""Native argv/exec and isolated Rex ownership; never start real CLIs or panes."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "workspace"
sys.path.insert(0, str(MODULE))
import launcher
import agy_title
import worker

SESSION = "session:11111111-1111-4111-8111-111111111111"
ANCHOR = "block:22222222-2222-4222-8222-222222222222"
WINDOW = "window:33333333-3333-4333-8333-333333333333"
CONVERSATION = "44444444-4444-4444-8444-444444444444"
BINARY = str(Path(sys.executable).absolute())


class Executed(Exception):
    pass


class Launchers(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.state = self.directory / "state"
        self.sources = self.directory / "sources"
        self.base = ["--rex", "/isolated/bin/rex", "--state-dir", str(self.state), "--scan-dir", str(self.sources)]

    def execute(self, provider, arguments, environment=None, tty=True, ownership=(SESSION, ANCHOR), native=False):
        with mock.patch.dict(os.environ, environment or {}, clear=True), \
                mock.patch.object(launcher.sys.stdin, "isatty", return_value=tty), \
                mock.patch.object(launcher.sys.stdout, "isatty", return_value=tty), \
                mock.patch.object(launcher, "own_rex", return_value=ownership) as own, \
                mock.patch.object(launcher, "native_omp", return_value=native) as probe, \
                mock.patch.object(launcher.os, "chdir") as chdir, \
                mock.patch.object(launcher.os, "execve", side_effect=Executed) as execute:
            with self.assertRaises(Executed):
                launcher.main([*self.base, "--" + provider + "-bin", BINARY, provider, *arguments])
        chdir.assert_not_called()
        return execute.call_args.args, own, probe

    def source(self):
        return next(self.sources.glob("rsv-*/root.json"))

    def test_native_argv_is_unchanged_for_all_providers(self):
        arguments = ["--model", "provider/model", "--", "prompt ; $(not-a-shell)", "line\nbreak", ""]
        for provider in worker.AGENTS:
            with self.subTest(provider=provider):
                call, _, _ = self.execute(provider, ["--", *arguments], tty=False)
                self.assertEqual(call[:2], (BINARY, [BINARY, *arguments]))
        self.assertFalse(self.sources.exists())

    def test_noninteractive_bypasses_rex_even_on_a_tty(self):
        cases = [("codex", ["--model", "exec", "exec", "task"]), ("codex", ["review"]),
                 ("codex", ["login"]), ("agy", ["--print=task"]), ("agy", ["-ptask"]),
                 ("agy", ["--prompt", "task"]), ("agy", ["acp"]), ("omp", ["-p", "task"]),
                 ("omp", ["--mode=rpc"]), ("omp", ["--export", "output.html"]),
                 ("omp", ["--model", "rpc", "models", "list"]), ("omp", ["--version"]),
                 ("pi", ["--help"]), ("pi", ["-v"]), ("pi", ["--version"]), ("pi", ["--print", "task"]),
                 ("pi", ["-ptask"]), ("pi", ["--export", "session.jsonl"]), ("pi", ["--list-models"]),
                 ("pi", ["--mode", "rpc"]), ("pi", ["--mode=json"]), ("pi", ["--mode"]),
                 ("claude", ["-p", "task"]), ("claude", ["-cp", "task"]), ("claude", ["--print"]),
                 ("claude", ["-v"]), ("claude", ["-wfeature"]), ("claude", ["--worktree=feature"]),
                 ("claude", ["--desktop"]), ("claude", ["--bg"]), ("claude", ["auth", "status"]),
                 ("opencode", ["-v"]), ("opencode", ["run", "task"]), ("opencode", ["--model", "run", "serve"]),
                 ("opencode", ["attach", "http://localhost:4096", "--dir", str(self.directory)]),
                 *(("pi", [command]) for command in launcher.NONINTERACTIVE["pi"])]
        for provider, arguments in cases:
            with self.subTest(provider=provider, arguments=arguments):
                _, own, probe = self.execute(provider, arguments)
                own.assert_not_called()
                probe.assert_not_called()
        self.assertFalse(self.sources.exists())

    def test_foreign_or_external_terminal_only_execs(self):
        call, _, probe = self.execute("omp", [], environment={"REX_SESSION": SESSION,
            "REX_WORKSPACE_SCAN_DIR": "/foreign", "REX_WORKSPACE_OMP": "/foreign/omp",
            "REX_SIDEBAR_AGY_ROOT": "/foreign/root", "OPENAI_API_KEY": "unchanged"}, ownership=None)
        self.assertEqual(call[2]["OPENAI_API_KEY"], "unchanged")
        for key in launcher.MANAGED_ENV:
            self.assertNotIn(key, call[2])
        probe.assert_not_called()
        self.assertFalse(self.sources.exists())

    def test_generic_sources_have_exact_provider_and_no_fabricated_agents(self):
        for provider in worker.AGENTS:
            with self.subTest(provider=provider):
                call, _, _ = self.execute(provider, [], environment={"REX_BLOCK": ANCHOR})
                path = self.source()
                source = worker.read_json(path)
                self.assertEqual(source["provider"], "omp-cli" if provider == "omp" else provider)
                self.assertEqual(source["agents"], [])
                self.assertNotIn("capabilities", source)
                self.assertNotIn("ompExecutable", source)
                self.assertEqual(source["pid"], os.getpid())
                self.assertEqual((source["session"], source["anchor"]), (SESSION, ANCHOR))
                self.assertEqual(call[2]["REX_WORKSPACE_SCAN_DIR"], str(self.sources))
                self.assertNotIn("PI_LINK_SCHEME", call[2])
                self.assertNotIn("PI_LINK_HOST", call[2])
                worker.validate_source(path.parent, live=False)
                if provider == "agy":
                    self.assertEqual(call[2]["REX_SIDEBAR_AGY_TOKEN"], source["sessionId"])
                    self.assertEqual(call[2]["REX_SIDEBAR_AGY_ROOT"], str(path.parent.resolve()))

    def test_native_omp_publishes_its_own_detailed_source(self):
        call, _, probe = self.execute("omp", ["--profile", "work", "--thinking", "high", "task"], native=True)
        probe.assert_called_once()
        self.assertEqual(call[2]["REX_WORKSPACE_OMP"], BINARY)
        self.assertEqual(call[2]["REX_SESSION"], SESSION)
        self.assertFalse(self.sources.exists())

    def test_cli_working_directory_is_metadata_not_process_chdir(self):
        relative = "project with spaces"
        for provider, args in (("codex", ["-C", relative]), ("codex", ["--cd=" + relative]),
                               ("codex", ["-C" + relative]), ("omp", ["--cwd", relative])):
            with self.subTest(provider=provider, args=args):
                self.execute(provider, args)
                self.assertEqual(worker.read_json(self.source())["main"]["cwd"], os.path.abspath(relative))

    def test_model_option_values_are_not_treated_as_subcommands(self):
        for provider in ("omp", "codex", "agy", "pi", "claude"):
            self.assertTrue(launcher.invocation(provider, ["--model", "help", "task"])[0])
        self.assertTrue(launcher.invocation("agy", ["--mode", "plan", "-i", "task"])[0])

    def test_opencode_project_argument_is_resolved_without_changing_native_argv(self):
        project = self.directory / "project with spaces"
        project.mkdir()
        relative = os.path.relpath(project)
        args = ["--model", "run", "--prompt", "serve", "--pure", relative]
        call, own, _ = self.execute("opencode", args)
        own.assert_called_once()
        self.assertEqual(call[1], [BINARY, *args])
        self.assertEqual(worker.read_json(self.source())["main"]["cwd"], str(project))
        self.assertFalse(launcher.invocation("opencode", [str(project / "missing")])[0])

    def test_claude_accepts_local_interactive_flags_without_confusing_option_values(self):
        for args in (["--setting-sources", ""], ["-r", "--model", "help"],
                     ["--allowed-tools", "auth", "Doctor", "--resume", "logs"]):
            with self.subTest(args=args):
                self.assertTrue(launcher.invocation("claude", args)[0])

    def test_pi_text_mode_and_extension_values_remain_interactive(self):
        for arguments in (["--mode", "text"], ["--mode=text"], ["--extension", "help", "task"],
                          ["-e", "install", "--model", "help"], ["--", "--print", "help"]):
            with self.subTest(arguments=arguments):
                self.assertTrue(launcher.invocation("pi", arguments)[0])

    def test_pi_npm_symlink_and_node_path_are_not_rewritten(self):
        package = self.directory / "node/lib/node_modules/@earendil-works/pi-coding-agent"
        script = package / "dist/bundle/cli.js"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env node\n")
        script.chmod(0o700)
        binary = self.directory / "node/bin/pi"
        binary.parent.mkdir(parents=True)
        binary.symlink_to(script)
        environment = {"PATH": str(binary.parent) + ":/usr/bin", "REX_BLOCK": ANCHOR}
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertEqual(launcher.native_binary("pi"), str(binary))
        call, _, probe = self.execute("pi", ["--no-extensions"], environment=environment)
        self.assertEqual(call[2]["PATH"], environment["PATH"])
        self.assertEqual(call[1], [BINARY, "--no-extensions"])
        probe.assert_not_called()

    def test_explicit_link_overrides_and_provider_settings_are_preserved(self):
        environment = {"PI_LINK_SCHEME": "custom", "PI_LINK_HOST": "mine", "OMP_AGENT_DIR": "/profile",
                       "CODEX_HOME": "/codex", "GEMINI_API_KEY": "unchanged", "REX_BLOCK": ANCHOR}
        call, _, _ = self.execute("agy", ["--model", "chosen-model", "--settings", '{"mode":"plan"}'], environment)
        for key, value in environment.items():
            self.assertEqual(call[2][key], value)
        self.assertEqual(call[1][-4:], ["--model", "chosen-model", "--settings", '{"mode":"plan"}'])

    def test_publication_failure_does_not_prevent_native_exec(self):
        with mock.patch.object(launcher, "publish", side_effect=ValueError("unsafe source")), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            call, _, _ = self.execute("codex", [])
        self.assertIn("unsafe source", errors.getvalue())
        self.assertNotIn("REX_SESSION", call[2])

    def test_deleted_cwd_never_blocks_cli_launch_and_uses_pwd_or_home_fallback(self):
        deleted = "/Users/henry/.codex/worktrees/a05a/jobright-autofill-mcp"
        with mock.patch.object(launcher.os, "getcwd", side_effect=FileNotFoundError(2, "No such file or directory")):
            call, _, _ = self.execute(
                "agy",
                ["--conversation=747234b0-8aaf-4fae-855d-8af01f6d8429"],
                environment={"REX_BLOCK": ANCHOR, "PWD": deleted, "PATH": ":" + str(Path(BINARY).parent)},
            )
        self.assertEqual(call[0], BINARY)
        self.assertEqual(call[1], [BINARY, "--conversation=747234b0-8aaf-4fae-855d-8af01f6d8429"])
        self.assertEqual(worker.read_json(self.source())["main"]["cwd"], deleted)

        # Even without PWD and with a relative PATH segment, native_binary & exec still succeed.
        with mock.patch.object(launcher.os, "getcwd", side_effect=FileNotFoundError(2, "No such file or directory")), \
                mock.patch.dict(os.environ, {"PATH": ":" + str(Path(BINARY).parent)}, clear=True):
            self.assertEqual(launcher.native_binary(Path(BINARY).name), BINARY)
        with mock.patch.object(launcher.os, "getcwd", side_effect=FileNotFoundError(2, "No such file or directory")):
            call2, _, _ = self.execute("agy", ["--conversation=747234b0-8aaf-4fae-855d-8af01f6d8429"],
                                       environment={"REX_BLOCK": ANCHOR})
        self.assertEqual(call2[0], BINARY)
        self.assertEqual(worker.read_json(self.source())["main"]["cwd"], str(Path.home()))

    def test_missing_native_is_a_visible_127(self):
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            code = launcher.main([*self.base, "--codex-bin", str(self.directory / "missing"), "codex", "--version"])
        self.assertEqual(code, 127)
        self.assertIn("unavailable", errors.getvalue())

    def test_explicit_wrapper_recursion_is_rejected_and_path_shims_are_skipped(self):
        shim_dir, native_dir = self.directory / "shims", self.directory / "native"
        shim_dir.mkdir()
        native_dir.mkdir()
        shim = shim_dir / "omp"
        shim.write_text('#!/bin/sh\nexec rex-sidebar omp "$@"\n')
        shim.chmod(0o700)
        native = native_dir / "omp"
        native.write_text('#!/bin/sh\nexec /bin/echo "$@"\n')
        native.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "must not be a Rex wrapper"):
            launcher.native_binary("omp", str(shim))
        with mock.patch.dict(os.environ, {"PATH": str(shim_dir) + os.pathsep + str(native_dir)}):
            self.assertEqual(launcher.native_binary("omp"), str(native))

    def test_retained_native_omp_launcher_is_not_sidebar_recursion(self):
        native = self.directory / "rex-omp"
        native.write_text('#!/bin/sh\n# Managed by rex-omp fork\n'
                          'exec /usr/bin/python3 /isolated/runtimes/pinned/source/scripts/rex.py '
                          '__entry /isolated/prefix pinned "$@"\n')
        native.chmod(0o700)
        self.assertEqual(launcher.native_binary("omp", str(native)), str(native))
        # A new sidebar shim cannot bypass the guard by borrowing that filename.
        native.write_text('#!/bin/sh\nexec /usr/bin/python3 /isolated/workspace/launcher.py omp "$@"\n')
        with self.assertRaisesRegex(ValueError, "must not be a Rex wrapper"):
            launcher.native_binary("omp", str(native))

    def test_own_rex_keeps_the_local_socket_and_drops_session_and_client_overrides(self):
        endpoint = "unix:///isolated/rex.sock"
        environment = {"REX_BLOCK": ANCHOR, "REX_SESSION": "stale", "REX_SERVER": endpoint, "REX_CLIENT": "other"}
        identity = {"block_id": ANCHOR, "session_id": SESSION, "endpoint": endpoint}
        result = subprocess.CompletedProcess([], 0, json.dumps(identity), "")
        with mock.patch.object(launcher.subprocess, "run", return_value=result) as run:
            self.assertEqual(launcher.own_rex("/bin/rex", environment), (SESSION, ANCHOR))
        passed = run.call_args.kwargs["env"]
        self.assertEqual(passed["REX_BLOCK"], ANCHOR)
        self.assertEqual(passed["REX_SERVER"], endpoint)
        for key in ("REX_SESSION", "REX_CLIENT"):
            self.assertNotIn(key, passed)
        for changes in ({"endpoint": "tcp://remote"}, {"block_id": WINDOW}, {"session_id": "session:bad"}):
            result.stdout = json.dumps({**identity, **changes})
            with mock.patch.object(launcher.subprocess, "run", return_value=result):
                self.assertIsNone(launcher.own_rex("/bin/rex", environment))
        with mock.patch.object(launcher.subprocess, "run") as run:
            self.assertIsNone(launcher.own_rex("/bin/rex", {}))
            self.assertIsNone(launcher.own_rex("/bin/rex", {**environment, "TMUX": "nested"}))
            self.assertIsNone(launcher.own_rex("/bin/rex", {**environment, "REX_SERVER": "tcp://remote:123"}))
        run.assert_not_called()

    def test_native_view_capability_requires_both_supported_flags(self):
        for output, code, expected in (("--root PATH --module PATH", 0, True), ("--root PATH", 0, False),
                                       ("--root PATH --module PATH", 1, False)):
            with mock.patch.object(launcher.subprocess, "run", return_value=subprocess.CompletedProcess([], code, output, "")):
                self.assertEqual(launcher.native_omp(BINARY, {}), expected)

    def test_request_autolocates_own_pane_without_consuming_stdin(self):
        with mock.patch.object(launcher, "own_rex", return_value=(SESSION, ANCHOR)), \
                mock.patch.object(worker, "main", return_value=0) as forward:
            self.assertEqual(launcher.main([*self.base, "request"]), 0)
        args = forward.call_args.args[0]
        self.assertIn(str(self.state), args)
        self.assertEqual(args[-6:], ["--session", SESSION, "--anchor", ANCHOR, "--view", "panel"])

    def test_request_explicit_target_works_outside_rex(self):
        for arguments in (["--root", "/isolated/root"], ["--session", SESSION, "--anchor", ANCHOR]):
            with mock.patch.object(launcher, "own_rex") as own, mock.patch.object(worker, "main", return_value=0):
                self.assertEqual(launcher.main([*self.base, "request", *arguments]), 0)
            own.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()), mock.patch.object(worker, "main") as forward:
            self.assertEqual(launcher.main([*self.base, "request", "--session", SESSION]), 1)
        forward.assert_not_called()

    def test_scripts_and_links_forward_existing_tools(self):
        with mock.patch.object(worker, "main", return_value=7) as forward:
            self.assertEqual(launcher.main([*self.base, "scripts", "--cwd", str(self.directory), "discover"]), 7)
        self.assertEqual(forward.call_args.args[0], ["scripts", "--cwd", str(self.directory), "discover"])
        import path_links
        with mock.patch.object(path_links, "main", return_value=0) as links:
            self.assertEqual(launcher.main([*self.base, "open-link", "rex-omp-file://opaque"]), 0)
        self.assertEqual(links.call_args.args[0][-2:], ["--url", "rex-omp-file://opaque"])


class AgyTitle(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        directory = Path(self.temporary.name)
        self.options = argparse.Namespace(event="start", state_dir=str(directory / "state"),
                                          scan_dir=str(directory / "sources"), rex="/isolated/bin/rex")
        self.root, self.token = launcher.publish("agy", BINARY, self.options.scan_dir,
                                                 (SESSION, ANCHOR), str(directory), {})
        self.environment = {"REX_BLOCK": ANCHOR, "REX_SIDEBAR_AGY_ROOT": str(self.root),
                            "REX_SIDEBAR_AGY_PID": str(os.getpid()), "REX_SIDEBAR_AGY_TOKEN": self.token,
                            "REX_WORKSPACE_STATE_DIR": self.options.state_dir,
                            "REX_WORKSPACE_SCAN_DIR": self.options.scan_dir,
                            "REX_WORKSPACE_REX": self.options.rex}
        self.payload = {"conversationId": CONVERSATION, "artifactDirectoryPath": "/isolated/brain/" + CONVERSATION,
                        "lastUserInput": "你好！修复侧栏刷新。不要更改登录。"}

    def state(self):
        return worker.read_json(Path(self.options.state_dir) / "agy-titles" / worker.digest(self.token) / "root.json")

    @contextlib.contextmanager
    def owned(self, label="Terminal"):
        with mock.patch.dict(os.environ, self.environment, clear=True), \
                mock.patch.object(agy_title, "direct_invocation", return_value=True), \
                mock.patch.object(agy_title, "own_rex", return_value=(SESSION, ANCHOR)), \
                mock.patch.object(agy_title, "owner", return_value=(WINDOW, label)) as owner, \
                mock.patch.object(agy_title, "rex_call", return_value={"renamed": True}) as rename:
            yield owner, rename

    def test_start_only_prepares_then_prompt_names_once_without_a_model(self):
        with self.owned() as (_, rename):
            agy_title.hook(self.options, self.payload)
            rename.assert_not_called()
            self.options.event = "prompt"
            agy_title.hook(self.options, self.payload)
            agy_title.hook(self.options, {**self.payload, "lastUserInput": "different follow-up"})
        rename.assert_called_once()
        args = json.loads(rename.call_args.args[-1])
        self.assertEqual(args["label"], "修复侧栏刷新")
        self.assertEqual(args["block"], ANCHOR)
        self.assertEqual(self.state()["status"], "renamed")
        self.assertNotIn("修复侧栏刷新", json.dumps(self.state(), ensure_ascii=False))

    def test_manual_title_is_preserved(self):
        with self.owned("my-reviewed-title") as (_, rename):
            agy_title.hook(self.options, self.payload)
            self.options.event = "prompt"
            agy_title.hook(self.options, self.payload)
        rename.assert_not_called()
        self.assertEqual(self.state()["status"], "preserved-label")

    def test_manual_rename_between_start_and_prompt_is_preserved(self):
        with self.owned() as (owner, rename):
            agy_title.hook(self.options, self.payload)
            owner.return_value = (WINDOW, "manual change")
            self.options.event = "prompt"
            agy_title.hook(self.options, self.payload)
        rename.assert_not_called()
        self.assertEqual(self.state()["status"], "ownership-or-label-changed")

    def test_sensitive_and_explicit_title_requests_never_become_labels(self):
        for message in ("api_key=sk-not-a-real-secret", "rename this tab please", "给窗口改名"):
            self.root, self.token = launcher.publish("agy", BINARY, self.options.scan_dir,
                                                     (SESSION, ANCHOR), os.getcwd(), {})
            self.environment.update(REX_SIDEBAR_AGY_TOKEN=self.token)
            with self.subTest(message=message), self.owned() as (_, rename):
                self.options.event = "prompt"
                agy_title.hook(self.options, {**self.payload, "lastUserInput": message})
                rename.assert_not_called()
                self.assertEqual(self.state()["status"], "preserved-input")

    def test_unwrapped_foreign_and_nested_agy_sessions_are_ignored(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(agy_title, "rex_call") as rex:
            agy_title.hook(self.options, self.payload)
        rex.assert_not_called()
        with self.owned() as (_, rename), mock.patch.object(agy_title, "direct_invocation", return_value=False):
            agy_title.hook(self.options, self.payload)
        rename.assert_not_called()
        with self.owned() as (_, rename), mock.patch.dict(os.environ, {"REX_SIDEBAR_AGY_TOKEN": "foreign"}):
            agy_title.hook(self.options, self.payload)
        rename.assert_not_called()
        self.assertFalse(Path(self.options.state_dir).exists())

    def test_different_conversation_does_not_take_over_the_wrapper(self):
        with self.owned() as (_, rename):
            agy_title.hook(self.options, self.payload)
            self.options.event = "prompt"
            other = "55555555-5555-4555-8555-555555555555"
            agy_title.hook(self.options, {**self.payload, "conversationId": other,
                                         "artifactDirectoryPath": "/isolated/brain/" + other})
        rename.assert_not_called()

    def test_second_wrapper_cannot_rename_the_same_window_twice(self):
        with self.owned() as (_, rename):
            self.options.event = "prompt"
            agy_title.hook(self.options, self.payload)
            # A later wrapper has a distinct identity but shares the per-window latch.
            self.root, self.token = launcher.publish("agy", BINARY, self.options.scan_dir,
                                                     (SESSION, ANCHOR), os.getcwd(), {})
            self.environment.update(REX_SIDEBAR_AGY_ROOT=str(self.root), REX_SIDEBAR_AGY_TOKEN=self.token)
            with mock.patch.dict(os.environ, self.environment):
                agy_title.hook(self.options, self.payload)
        rename.assert_called_once()
        self.assertEqual(self.state()["status"], "already-named")

    def test_hook_ancestry_rejects_nested_native_cli(self):
        responses = [subprocess.CompletedProcess([], 0, "20 /bin/sh\n", ""),
                     subprocess.CompletedProcess([], 0, "10 /bin/zsh\n", "")]
        with mock.patch.object(agy_title.os, "getppid", return_value=30), \
                mock.patch.object(agy_title.subprocess, "run", side_effect=responses):
            self.assertTrue(agy_title.direct_invocation(10, "/isolated/agy"))
        with mock.patch.object(agy_title.os, "getppid", return_value=30), \
                mock.patch.object(agy_title.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "10 /other/agy\n", "")):
            self.assertFalse(agy_title.direct_invocation(10, "/isolated/agy"))

    def test_hook_ancestry_accepts_only_the_immediate_agy_child_of_a_terminal_relay(self):
        for parent, expected in ((10, True), (11, False)):
            responses = [subprocess.CompletedProcess([], 0, "20 /bin/sh\n", ""),
                         subprocess.CompletedProcess([], 0, f"{parent} /opt/bin/agy\n", "")]
            with self.subTest(parent=parent), mock.patch.object(agy_title.os, "getppid", return_value=30), \
                    mock.patch.object(agy_title.subprocess, "run", side_effect=responses):
                self.assertEqual(agy_title.direct_invocation(10, "/local/agy-terminal-relay"), expected)

    def test_local_first_sentence_skips_greeting_commands_and_controls(self):
        self.assertEqual(agy_title.first_requirement("Hello! Fix\x00 the sidebar. More work."), "Fix the sidebar")
        self.assertEqual(agy_title.first_requirement("/help"), "")
        self.assertEqual(agy_title.first_requirement("你好"), "")


if __name__ == "__main__":
    unittest.main()
