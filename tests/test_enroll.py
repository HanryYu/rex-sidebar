"""Raw-pane enrollment never launches, replaces or guesses an agent process."""

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "workspace"
sys.path.insert(0, str(MODULE))
import enroll
import worker

SESSION = "session:11111111-1111-4111-8111-111111111111"
ANCHOR = "block:22222222-2222-4222-8222-222222222222"
WINDOW = "window:33333333-3333-4333-8333-333333333333"


class Enrollment(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.scan = self.directory / "sources"
        self.state = self.directory / "state"
        self.scan.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        self.legacy = self.directory / "legacy"
        self.legacy.mkdir(mode=0o700)
        for module in (enroll, worker):
            patch = mock.patch.object(module, "LEGACY_SOURCE_PARENT", self.legacy)
            patch.start()
            self.addCleanup(patch.stop)
        self.binary = self.directory / "codex"
        self.binary.write_text("not executed")
        self.binary.chmod(0o700)
        self.owner = {"pid": os.getpid(), "user_id": os.getuid(), "path": str(self.binary),
                      "cwd": str(self.directory), "name": "codex"}
        self.info = {"session_id": SESSION, "block": {"block_id": ANCHOR, "window_id": WINDOW,
                     "creator_name": "com.superlogical.terminal", "placement": "placed"}}
        self.environment = {"PATH": str(self.directory) + ":relative:/usr/bin", "XDG_CONFIG_HOME": str(self.directory / "config")}

    def process(self, owner=None):
        return {"last_exit": None, "foreground": self.owner if owner is None else owner,
                "child": {"pid": 123, "path": "/bin/zsh"}, "ancestors": [{"pid": 456, "path": "/bin/sh"}]}

    def inspect(self, process=None, info=None):
        return mock.patch.object(enroll, "rex_call", side_effect=[
            self.info if info is None else info, self.process() if process is None else process])

    def register(self, **kwargs):
        return enroll.enroll(MODULE, "/usr/bin/rex", self.state, self.scan, SESSION, ANCHOR, self.environment, **kwargs)

    def pi_package(self, name="@earendil-works/pi-coding-agent", entry="dist/bundle/cli.js"):
        package = self.directory / "node_modules" / name
        script = package / entry
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/usr/bin/env node\n")
        (package / "package.json").write_text(json.dumps({"name": name, "bin": {"pi": entry}}))
        return script

    def native_root(self, provider="omp", **changes):
        root = self.legacy / f"rsv-{os.getuid()}-{self.owner['pid']}-{enroll.digest(ANCHOR)[:10]}"
        root.mkdir(mode=0o700)
        source = {"v": 3, "pid": self.owner["pid"], "session": SESSION, "anchor": ANCHOR,
                  "sessionId": "native-session", "taskId": "native-task", "provider": provider,
                  "main": {"cwd": str(self.directory)}, "ompExecutable": str(self.binary),
                  "sessionFile": str(self.directory / "native.jsonl"), "agents": [], "closed": False,
                  "display": {"action": "hide", "seq": 7, "width": 24}}
        if provider == "codex":
            source["agentDir"] = str(self.directory / "agents")
        source.update(changes)
        worker.atomic_json(root, "root.json", source)
        return root, source

    def native_inspection(self, owner=None):
        return mock.patch.object(enroll, "rex_call", side_effect=[
            self.info, self.process(owner), self.info, self.process(owner)])

    def test_native_omp_candidate_uses_exact_rex_pid_and_preserves_source_and_lock(self):
        self.binary = self.directory / "omp"
        self.binary.write_text("native fixture")
        self.binary.chmod(0o700)
        self.owner = dict(self.owner, path=str(self.binary))
        root, source = self.native_root()
        source.pop("provider")  # Existing native OMP snapshots default to omp.
        worker.atomic_json(root, "root.json", source)
        before = (root / "root.json").read_bytes()
        lock = worker.lock_file(root, "workspace.lock")
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        glob = Path.glob
        with self.native_inspection() as inspect, \
                mock.patch.object(Path, "glob", autospec=True, side_effect=glob) as listing, \
                mock.patch.object(enroll, "publish") as publish, \
                mock.patch.object(enroll, "show") as show, \
                mock.patch.object(enroll.os, "execve") as execute:
            self.register()
        self.assertEqual(inspect.call_count, 4)
        for call in inspect.call_args_list:
            self.assertIn(SESSION, call.args)
            self.assertIn(ANCHOR, call.args)
        self.assertTrue(all(call.args[0] == self.scan for call in listing.call_args_list))
        self.assertEqual(worker.read_adopted_roots(self.state), {root})
        self.assertEqual((root / "root.json").read_bytes(), before)
        self.assertEqual(list(self.scan.iterdir()), [])
        publish.assert_not_called()
        execute.assert_not_called()
        show.assert_called_once_with(MODULE, self.state, SESSION, ANCHOR, self.environment)
        contender = worker.lock_file(root, "workspace.lock")
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)

    def test_trusted_native_omp_accepts_compiled_and_retained_foreground_forms(self):
        root, _ = self.native_root()
        for name in ("omp", "rex-omp", "omp-cli", "bun", "node"):
            with self.subTest(name=name):
                binary = self.directory / name
                binary.write_text("native fixture")
                binary.chmod(0o700)
                owner = dict(self.owner, path=str(binary))
                with self.native_inspection(owner), mock.patch.object(enroll, "show"):
                    self.register()
                self.assertEqual(worker.read_adopted_roots(self.state), {root})
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_native_codex_candidate_is_adopted_without_generic_publication(self):
        root, _ = self.native_root("codex")
        with self.native_inspection(), mock.patch.object(enroll, "show"), \
                mock.patch.object(enroll, "publish") as publish:
            self.register()
        publish.assert_not_called()
        self.assertEqual(worker.read_adopted_roots(self.state), {root})

    def test_native_candidate_cannot_enroll_shell_or_conflicting_provider(self):
        root, source = self.native_root()
        before = (root / "root.json").read_bytes()
        for owner in (dict(self.owner, path="/bin/sh", argv0="omp", name="omp"),
                      self.owner):
            with self.subTest(owner=owner), self.inspect(self.process(owner)), \
                    mock.patch.object(enroll, "adopt") as adopt, mock.patch.object(enroll, "publish") as publish:
                with self.assertRaisesRegex(ValueError, "provider conflicts"):
                    self.register()
                adopt.assert_not_called()
                publish.assert_not_called()
        self.assertEqual((root / "root.json").read_bytes(), before)
        self.assertFalse((self.state / worker.ADOPTED_ROOTS_NAME).exists())
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_unsafe_incomplete_or_colliding_native_candidate_never_falls_back(self):
        root, source = self.native_root("codex")
        original = (root / "root.json").read_bytes()
        for changes in ({"session": "other"}, {"anchor": "other"}, {"pid": self.owner["pid"] + 1},
                        {"provider": "agy"}, {"closed": True}, {"v": 2}):
            worker.atomic_json(root, "root.json", dict(source, **changes))
            with self.subTest(changes=changes), self.inspect(), mock.patch.object(enroll, "adopt") as adopt, \
                    mock.patch.object(enroll, "publish") as publish:
                with self.assertRaisesRegex(ValueError, "candidate"):
                    self.register()
                adopt.assert_not_called()
                publish.assert_not_called()
        (root / "root.json").unlink()
        for unsafe in ("missing", "public-file", "symlink-file", "public-root"):
            with self.subTest(unsafe=unsafe):
                if unsafe != "missing":
                    (root / "root.json").write_bytes(original)
                    (root / "root.json").chmod(0o644 if unsafe == "public-file" else 0o600)
                if unsafe == "symlink-file":
                    target = self.directory / "snapshot.json"
                    target.write_bytes(original)
                    target.chmod(0o600)
                    (root / "root.json").unlink()
                    (root / "root.json").symlink_to(target)
                if unsafe == "public-root":
                    root.chmod(0o755)
                with self.inspect(), mock.patch.object(enroll, "adopt") as adopt, \
                        mock.patch.object(enroll, "publish") as publish:
                    with self.assertRaisesRegex(ValueError, "candidate"):
                        self.register()
                    adopt.assert_not_called()
                    publish.assert_not_called()
                root.chmod(0o700)
                if os.path.lexists(root / "root.json"):
                    (root / "root.json").unlink()
        self.assertEqual(list(self.scan.iterdir()), [])
        self.assertFalse((self.state / worker.ADOPTED_ROOTS_NAME).exists())

    def test_native_candidate_requires_second_exact_foreground_and_source_identity(self):
        root, source = self.native_root("codex")
        for change in ("foreground", "session", "source"):
            worker.atomic_json(root, "root.json", source)
            calls = 0

            def inspect(*arguments):
                nonlocal calls
                calls += 1
                if calls == 3:
                    if change == "source":
                        worker.atomic_json(root, "root.json", dict(source, sessionId="replacement"))
                    info = copy.deepcopy(self.info)
                    if change == "session":
                        info["session_id"] = "other"
                    return info
                if calls == 4 and change == "foreground":
                    return self.process(dict(self.owner, pid=self.owner["pid"] + 1))
                return self.info if calls % 2 else self.process()

            with self.subTest(change=change), mock.patch.object(enroll, "rex_call", side_effect=inspect), \
                    mock.patch.object(enroll, "adopt") as adopt, mock.patch.object(enroll, "publish") as publish, \
                    mock.patch.object(enroll, "show") as show:
                with self.assertRaisesRegex(ValueError, "owner.*changed"):
                    self.register()
                adopt.assert_not_called()
                publish.assert_not_called()
                show.assert_not_called()
        self.assertFalse((self.state / worker.ADOPTED_ROOTS_NAME).exists())

    def test_native_and_prefix_sources_remain_an_explicit_conflict(self):
        root, _ = self.native_root("codex")
        prefix = enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "codex", self.environment)
        # publish intentionally refuses any existing native candidate.
        self.assertIsNone(prefix)
        prefix = self.scan / root.name
        prefix.mkdir(mode=0o700)
        worker.atomic_json(prefix, "root.json", worker.read_json(root / "root.json"))
        with self.native_inspection(), mock.patch.object(enroll, "adopt") as adopt, \
                mock.patch.object(enroll, "publish") as publish:
            with self.assertRaisesRegex(ValueError, "multiple workspace sources"):
                self.register()
        adopt.assert_not_called()
        publish.assert_not_called()
        self.assertFalse((self.state / worker.ADOPTED_ROOTS_NAME).exists())

    def test_actual_native_bun_script_and_runtime_launcher_are_not_required_to_share_a_basename(self):
        runtime = self.directory / "runtimes" / "20261126T084619-native"
        script = runtime / "source/packages/coding-agent/src/cli.ts"
        script.parent.mkdir(parents=True)
        script.write_text("native OMP entry fixture")
        launcher = runtime / "rex-omp"
        launcher.write_text("native launcher fixture")
        launcher.chmod(0o700)
        bun = self.directory / "toolchains/bun-1.4.4-buildhash/bun"
        bun.parent.mkdir(parents=True)
        bun.write_text("native runtime fixture")
        bun.chmod(0o700)
        root, _ = self.native_root(ompExecutable=str(launcher))
        owner = dict(self.owner, path=str(bun), script=str(script))
        with self.native_inspection(owner), mock.patch.object(enroll, "publish") as publish, \
                mock.patch.object(enroll, "show"):
            self.register()
        publish.assert_not_called()
        self.assertEqual(worker.read_adopted_roots(self.state), {root})
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_native_directory_symlink_cannot_be_adopted_or_replaced(self):
        root, _ = self.native_root("codex")
        real = self.directory / "real-native"
        root.rename(real)
        root.symlink_to(real, target_is_directory=True)
        before = (real / "root.json").read_bytes()
        with self.inspect(), mock.patch.object(enroll, "adopt") as adopt, \
                mock.patch.object(enroll, "publish") as publish:
            with self.assertRaisesRegex(ValueError, "candidate"):
                self.register()
        adopt.assert_not_called()
        publish.assert_not_called()
        self.assertTrue(root.is_symlink())
        self.assertEqual((real / "root.json").read_bytes(), before)
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_untrusted_bun_and_rex_omp_names_alone_cannot_enroll(self):
        for name in ("rex-omp", "bun", "omp-cli"):
            binary = self.directory / name
            binary.write_text("fixture")
            binary.chmod(0o700)
            with self.subTest(name=name), self.inspect(self.process(dict(self.owner, path=str(binary)))), \
                    mock.patch.object(enroll, "adopt") as adopt, mock.patch.object(enroll, "publish") as publish:
                with self.assertRaisesRegex(ValueError, "not a recognized"):
                    self.register()
                adopt.assert_not_called()
                publish.assert_not_called()
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_enrollment_show_preserves_the_original_tab(self):
        with mock.patch.object(enroll.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            enroll.show(MODULE, self.state, SESSION, ANCHOR, self.environment)
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"type": "show", "keepWindow": True})

    def test_pi_known_npm_layouts_require_installed_package_and_exact_arguments(self):
        for name, entry in (("@earendil-works/pi-coding-agent", "dist/bundle/cli.js"),
                            ("@mariozechner/pi-coding-agent", "dist/cli.js"),
                            ("@earendil-works/pi-coding-agent", "dist/bun/cli.js")):
            with self.subTest(name=name, entry=entry):
                script = self.pi_package(name, entry)
                node = self.directory / "node"
                node.write_text("not executed")
                node.chmod(0o700)
                owner = dict(self.owner, path=str(node), script=str(script))
                with self.inspect(self.process(owner)), mock.patch.object(
                        enroll, "process_arguments", return_value=(str(node), [str(node), str(script), "--mode", "text"])) as arguments:
                    _, actual, provider = enroll.foreground("rex", SESSION, ANCHOR, self.environment)
                self.assertEqual((provider, actual["pid"], actual["cwd"]), ("pi", os.getpid(), str(self.directory)))
                self.assertEqual(actual["script"], str(script.resolve()))
                arguments.assert_called_once_with(os.getpid())

    def test_pi_symlink_entry_is_resolved_to_its_installed_package(self):
        script = self.pi_package()
        link = self.directory / "pi"
        link.symlink_to(script)
        self.assertTrue(enroll.pi_entry(link))

    def test_pi_official_compiled_layout_requires_native_magic_and_package_metadata(self):
        script = self.pi_package()
        binary = script.parents[2] / "pi"
        binary.write_bytes(b"\xcf\xfa\xed\xfecompiled fixture")
        binary.chmod(0o700)
        owner = dict(self.owner, path=str(binary))
        with self.inspect(self.process(owner)), mock.patch.object(
                enroll, "process_arguments", return_value=(str(binary), [str(binary), "--no-session"])):
            self.assertEqual(enroll.foreground("rex", SESSION, ANCHOR, self.environment)[2], "pi")
        binary.write_text("#!/bin/sh\n")
        self.assertFalse(enroll.pi_entry(binary, compiled=True))

    def test_pi_arbitrary_cli_shells_and_wrong_package_names_are_rejected(self):
        script = self.pi_package("@unrelated/pi-coding-agent")
        node = self.directory / "node"
        node.write_text("not executed")
        node.chmod(0o700)
        for path, candidate in ((str(node), str(script)), ("/bin/sh", str(script)),
                                (str(node), str(self.directory / "cli.js"))):
            with self.subTest(path=path, candidate=candidate), self.inspect(self.process(
                    dict(self.owner, path=path, script=candidate))), mock.patch.object(enroll, "process_arguments") as arguments:
                with self.assertRaisesRegex(ValueError, "not a recognized"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)
                arguments.assert_not_called()

    def test_pi_process_title_alone_does_not_prove_identity(self):
        node = self.directory / "node"
        node.write_text("not executed")
        node.chmod(0o700)
        owner = dict(self.owner, path=str(node), argv0="pi")
        with self.inspect(self.process(owner)), mock.patch.object(
                enroll, "process_arguments", return_value=(str(node), ["pi", "", ""])):
            with self.assertRaisesRegex(ValueError, "rex-sidebar pi"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_pi_noninteractive_and_mismatching_executables_cannot_enroll(self):
        script = self.pi_package()
        node = self.directory / "node"
        node.write_text("not executed")
        node.chmod(0o700)
        owner = dict(self.owner, path=str(node), script=str(script))
        for flags in (["--help"], ["-v"], ["--print", "task"], ["--mode", "json"],
                      ["--export", "session.jsonl"], ["install", "extension"]):
            with self.subTest(flags=flags), self.inspect(self.process(owner)), mock.patch.object(
                    enroll, "process_arguments", return_value=(str(node), [str(node), str(script), *flags])):
                with self.assertRaisesRegex(ValueError, "noninteractive"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)
        with self.inspect(self.process(owner)), mock.patch.object(
                enroll, "process_arguments", return_value=("/bin/sh", ["node", str(script)])):
            with self.assertRaisesRegex(ValueError, "executable changed"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_argument_change_is_part_of_exact_owner_comparison(self):
        first = (WINDOW, dict(self.owner, _arguments="first"), "pi")
        second = (WINDOW, dict(self.owner, _arguments="second"), "pi")
        self.assertFalse(enroll.same_owner(first, second))

    def test_native_argument_reader_preserves_spaces_empty_values_and_boundaries(self):
        arguments = ["/native/node", "/installed package/dist/cli.js", "--", "", "line\nbreak"]
        data = struct.pack("=i", len(arguments)) + b"/native/node\0\0\0"
        data += b"\0".join(os.fsencode(value) for value in arguments) + b"\0SECRET=not-an-argument\0"

        def sysctl(mib, count, buffer, size, unused, length):
            self.assertEqual((list(mib), count), ([1, 49, 12345], 3))
            buffer.raw = data
            size._obj.value = len(data)
            return 0

        with mock.patch.object(enroll.sys, "platform", "darwin"), mock.patch.object(enroll.ctypes, "CDLL") as library:
            library.return_value.sysctl.side_effect = sysctl
            self.assertEqual(enroll.process_arguments(12345), ("/native/node", arguments))

    def test_native_providers_publish_private_exact_pid_generic_sources(self):
        for name, provider in (("codex", "codex"), ("agy", "agy"), ("omp", "omp-cli")):
            with self.subTest(name=name):
                binary = self.directory / name
                binary.write_text("not executed")
                binary.chmod(0o700)
                owner = dict(self.owner, path=str(binary))
                with self.inspect(self.process(owner)):
                    window, actual, detected = enroll.foreground("rex", SESSION, ANCHOR, self.environment)
                self.assertEqual((window, detected, actual["pid"]), (WINDOW, provider, os.getpid()))
                scan = self.directory / (name + "-sources")
                scan.mkdir(mode=0o700)
                root = enroll.publish(scan, SESSION, ANCHOR, actual, detected, self.environment)
                source = worker.read_json(root / "root.json")
                self.assertEqual(root.name, f"rsv-{os.getuid()}-{os.getpid()}-{hashlib.sha256(ANCHOR.encode()).hexdigest()[:10]}")
                self.assertEqual(source["pid"], os.getpid())
                self.assertEqual((source["session"], source["anchor"]), (SESSION, ANCHOR))
                self.assertEqual(source["provider"], provider)
                self.assertEqual(source["agents"], [])
                self.assertNotIn("capabilities", source)
                self.assertEqual(source["main"]["cwd"], str(self.directory))
                self.assertEqual(source["commandPath"], str(self.directory) + ":/usr/bin")
                self.assertEqual(source["configHome"], self.environment["XDG_CONFIG_HOME"])
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((root / "root.json").stat().st_mode), 0o600)
                worker.validate_source(root)

    def test_claude_and_opencode_attach_to_exact_native_foreground_and_actual_checkout(self):
        checkout = self.directory / "outer" / "checkout"
        checkout.mkdir(parents=True)
        for name, provider, args in (
                ("claude", "claude", ["--setting-sources", ""]),
                ("claude.exe", "claude", ["--resume", "session"]),
                ("opencode", "opencode", ["--pure", "checkout"])):
            with self.subTest(name=name):
                binary = self.directory / name
                binary.write_bytes(b"not executed")
                binary.chmod(0o700)
                owner = dict(self.owner, path=str(binary), cwd=str(checkout))
                with self.inspect(self.process(owner)), mock.patch.object(
                        enroll, "process_arguments", return_value=(str(binary), [str(binary), *args])):
                    window, actual, detected = enroll.foreground("rex", SESSION, ANCHOR, self.environment)
                self.assertEqual((window, actual["pid"], actual["cwd"], detected),
                                 (WINDOW, os.getpid(), str(checkout), provider))

    def test_new_providers_do_not_enroll_print_server_or_shell_processes(self):
        for name, args in (("claude", ["--print", "task"]), ("opencode", ["run", "task"]),
                           ("opencode", ["serve"])):
            with self.subTest(name=name, args=args):
                binary = self.directory / name
                binary.touch()
                binary.chmod(0o700)
                with self.inspect(self.process(dict(self.owner, path=str(binary)))), mock.patch.object(
                        enroll, "process_arguments", return_value=(str(binary), [str(binary), *args])):
                    with self.assertRaisesRegex(ValueError, "local interactive workspace"):
                        enroll.foreground("rex", SESSION, ANCHOR, self.environment)
        with self.inspect(self.process(dict(self.owner, path="/bin/sh", argv0="claude", script="/tmp/opencode"))):
            with self.assertRaisesRegex(ValueError, "not a recognized"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_shell_random_pid_and_foreign_owner_are_rejected(self):
        for change in ({"path": "/bin/sh", "name": "codex", "argv0": "codex"},
                       {"pid": 0}, {"pid": True}, {"user_id": os.getuid() + 1},
                       {"path": "codex"}, {"path": "/missing/codex"}):
            with self.subTest(change=change), self.inspect(self.process(dict(self.owner, **change))):
                with self.assertRaises(ValueError):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)
        with self.inspect({"last_exit": None, "child": self.owner, "ancestors": [self.owner]}):
            with self.assertRaisesRegex(ValueError, "no running foreground"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_wrong_session_anchor_and_window_cannot_enroll(self):
        for change in ("session", "anchor", "window", "placement"):
            info = copy.deepcopy(self.info)
            if change == "session":
                info["session_id"] = "another-session"
            else:
                key = {"anchor": "block_id", "window": "window_id", "placement": "placement"}[change]
                info["block"][key] = "another-value"
            with self.subTest(change=change), self.inspect(info=info):
                with self.assertRaisesRegex(ValueError, "ownership changed"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_legacy_agy_requires_exact_account_script_and_python(self):
        python = Path(sys.executable).resolve()
        for path in (Path.home() / ".local/bin/agy", Path.home() / ".gemini/antigravity-cli/omp-theme.py"):
            with self.subTest(path=path), self.inspect(self.process(dict(self.owner, path=str(python), script=str(path)))):
                self.assertEqual(enroll.foreground("rex", SESSION, ANCHOR, self.environment)[2], "agy")
        for binary, script in (("/bin/sh", str(Path.home() / ".local/bin/agy")),
                               (str(python), str(self.directory / "omp-theme.py")),
                               (str(python), "/Users/another/.local/bin/agy"),
                               (str(python), "~/.local/bin/agy")):
            with self.subTest(binary=binary, script=script), self.inspect(self.process(dict(self.owner, path=binary, script=script))):
                with self.assertRaisesRegex(ValueError, "not a recognized"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_interpreted_cli_uses_executed_script_not_process_label(self):
        node = self.directory / "bun"
        node.write_text("not executed")
        node.chmod(0o700)
        for script, provider in (("/native/bin/codex.js", "codex"),
                                 ("/native/packages/coding-agent/src/cli.ts", "omp-cli")):
            with self.inspect(self.process(dict(self.owner, path=str(node), script=script))):
                self.assertEqual(enroll.foreground("rex", SESSION, ANCHOR, self.environment)[2], provider)
        with self.inspect(self.process(dict(self.owner, path=str(node), argv0="codex"))):
            with self.assertRaisesRegex(ValueError, "not a recognized"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_missing_cwd_is_not_replaced_with_an_unrelated_directory(self):
        for cwd in (None, "relative", "/missing/project", str(self.binary)):
            with self.subTest(cwd=cwd), self.inspect(self.process(dict(self.owner, cwd=cwd))):
                with self.assertRaisesRegex(ValueError, "cwd is unavailable"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_native_or_in_progress_root_is_never_overwritten(self):
        root = enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "codex", self.environment)
        content = (root / "root.json").read_bytes()
        self.assertIsNone(enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "agy", self.environment))
        self.assertEqual((root / "root.json").read_bytes(), content)
        second_scan = self.directory / "second-sources"
        second_scan.mkdir(mode=0o700)
        (second_scan / root.name).mkdir(mode=0o700)
        self.assertIsNone(enroll.publish(second_scan, SESSION, ANCHOR, self.owner, "agy", self.environment))
        third_scan = self.directory / "third-sources"
        third_scan.mkdir(mode=0o700)
        external = self.directory / "native-tmp"
        external.mkdir(mode=0o700)
        (external / root.name).mkdir(mode=0o700)
        with mock.patch.object(enroll, "LEGACY_SOURCE_PARENT", external):
            self.assertIsNone(enroll.publish(third_scan, SESSION, ANCHOR, self.owner, "omp-cli", self.environment))
        self.assertEqual(list(third_scan.iterdir()), [])

    def test_registration_retries_only_discovery_and_never_execs_agent(self):
        identity = (WINDOW, self.owner, "codex")
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "show", side_effect=[ValueError(enroll.NO_WORKSPACE), None]) as show, \
                mock.patch.object(enroll.time, "sleep"), mock.patch.object(enroll.os, "execve") as execute:
            self.register()
        self.assertEqual(show.call_count, 2)
        execute.assert_not_called()
        self.assertEqual(len(list(self.scan.glob("rsv-*/root.json"))), 1)

    def test_existing_source_routes_to_watcher_without_republication(self):
        root = enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "codex", self.environment)
        content = (root / "root.json").read_bytes()
        with mock.patch.object(enroll, "foreground", return_value=(WINDOW, self.owner, "codex")), \
                mock.patch.object(enroll, "publish") as publish, mock.patch.object(enroll, "show") as show:
            self.register()
        publish.assert_not_called()
        show.assert_called_once()
        self.assertEqual((root / "root.json").read_bytes(), content)

    def test_multiple_sources_and_changing_foreground_do_not_publish(self):
        identity = (WINDOW, self.owner, "codex")
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "matching_sources", return_value=[Path("one"), Path("two")]), \
                mock.patch.object(enroll, "publish") as publish, mock.patch.object(enroll, "show") as show:
            with self.assertRaisesRegex(ValueError, "multiple workspace"):
                self.register()
        publish.assert_not_called()
        show.assert_not_called()
        with mock.patch.object(enroll, "foreground", side_effect=[identity, (WINDOW, dict(self.owner, pid=999), "codex")]), \
                mock.patch.object(enroll, "publish") as publish:
            with self.assertRaisesRegex(ValueError, "foreground owner changed"):
                self.register()
        publish.assert_not_called()

    def test_automatic_enrollment_tracks_native_releases_but_not_headless_or_opted_out(self):
        paths = {
            "codex": self.directory / ".codex/packages/standalone/releases/new/bin/codex",
            "agy": self.directory / "brew/Caskroom/antigravity-cli/new/antigravity",
        }
        for path in paths.values():
            path.parent.mkdir(parents=True)
            path.write_text("native fixture")
            path.chmod(0o700)
        with mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "BREW_PREFIXES", (self.directory / "brew",)), \
                mock.patch.object(enroll, "show") as show:
            for provider, path in paths.items():
                owner = dict(self.owner, path=str(path))
                for argv in (["exec", "fixture"] if provider == "codex" else ["--print", "fixture"],
                             ["--remote", "wss://outside.invalid"] if provider == "codex" else ["--version"]):
                    with self.inspect(self.process(owner)), \
                            mock.patch.object(enroll, "process_arguments", return_value=(str(path), [str(path), *argv])):
                        with self.assertRaisesRegex(ValueError, "not interactive|local checkout"):
                            self.register(auto_pid=owner["pid"])
                with self.inspect(self.process(owner)), \
                        mock.patch.object(enroll, "process_arguments", return_value=(str(path), [str(path)])):
                    self.register(auto_pid=owner["pid"] + 1)
                    self.assertEqual(list(self.scan.iterdir()), [])
                with self.inspect(self.process(owner)), \
                        mock.patch.object(enroll, "process_arguments", return_value=(str(path), [str(path)])), \
                        mock.patch.object(enroll, "read_preferences", return_value={"autoShow": []}):
                    self.register(auto_pid=owner["pid"])
                    self.assertEqual(list(self.scan.iterdir()), [])
                with self.native_inspection(owner), \
                        mock.patch.object(enroll, "process_arguments", return_value=(str(path), [str(path)])):
                    self.register(auto_pid=owner["pid"])
                root, = self.scan.iterdir()
                source = worker.validate_source(root)[1]
                self.assertEqual(source["provider"], provider)
                self.assertEqual(source["display"], {"action": "show", "seq": 0, "width": 20})
                (root / "root.json").unlink()
                root.rmdir()
        show.assert_not_called()

    def test_automatic_native_omp_uses_bridge_and_keeps_its_identity(self):
        bun = self.directory / "bun"
        bun.write_text("native fixture")
        bun.chmod(0o700)
        script = self.directory / ".local/share/rex-omp/runtimes/new/source/packages/coding-agent/src/cli.ts"
        owner = dict(self.owner, path=str(bun), script=str(script))
        root, source = self.native_root(sessionFile=None, capabilities={"scriptCuration": True})
        with self.native_inspection(owner), mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "show") as show:
            self.register(auto_pid=owner["pid"])
        self.assertEqual(worker.read_adopted_roots(self.state), {root})
        self.assertEqual(worker.read_json(root / "root.json"), source)
        self.assertEqual(list(self.scan.iterdir()), [])
        show.assert_not_called()

    def test_agy_can_update_the_executable_in_place_without_a_cask_symlink(self):
        binary = self.directory / "brew/bin/agy"
        binary.parent.mkdir(parents=True)
        binary.write_text("updated executable")
        with mock.patch.object(enroll, "BREW_PREFIXES", (self.directory / "brew",)):
            self.assertEqual(enroll.automatic_provider(dict(self.owner, path=str(binary))), "agy")
            self.assertIsNone(enroll.automatic_provider(dict(self.owner, path=str(self.directory / "agy"))))

    def test_automatic_native_omp_registers_pending_when_bridge_not_ready_or_incomplete(self):
        bun = self.directory / "bun"
        bun.write_text("native fixture")
        bun.chmod(0o700)
        script = self.directory / ".local/share/rex-omp/runtimes/new/source/packages/coding-agent/src/cli.ts"
        script.parent.mkdir(parents=True)
        script.write_text("// cli")
        owner = dict(self.owner, path=str(bun), script=str(script))
        # Case 1: legacy root does not exist yet (e.g., slow cold boot or -r session picker).
        with self.native_inspection(owner), mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "process_arguments", return_value=(str(bun), [str(bun), str(script), "-r"])):
            self.register(auto_pid=owner["pid"])
        pending = worker.read_pending_native(self.state)
        expected_root = worker.expected_legacy_root(owner["pid"], ANCHOR)
        self.assertIn(expected_root, pending)
        self.assertEqual(pending[expected_root]["session"], SESSION)
        self.assertEqual(list(self.scan.iterdir()), [])
        self.assertFalse((self.state / worker.ADOPTED_ROOTS_NAME).exists())

        # Case 2: legacy directory exists (mkdirSync happened) but root.json is not renamed yet.
        expected_root.mkdir(mode=0o700)
        with self.native_inspection(owner), mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "process_arguments", return_value=(str(bun), [str(bun), str(script)])):
            self.register(auto_pid=owner["pid"])
        self.assertIn(expected_root, worker.read_pending_native(self.state))

        # Case 3: noninteractive rex-omp invocation is rejected and never registered.
        (self.state / worker.PENDING_NATIVE_NAME).unlink()
        expected_root.rmdir()
        for flags in (["--version"], ["update"], ["-p", "task"]):
            with self.subTest(flags=flags), self.inspect(self.process(owner)), \
                    mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                    mock.patch.object(enroll, "process_arguments", return_value=(str(bun), [str(bun), str(script), *flags])):
                with self.assertRaisesRegex(ValueError, "not interactive"):
                    self.register(auto_pid=owner["pid"])
        self.assertEqual(worker.read_pending_native(self.state), {})

    def test_automatic_native_omp_tolerates_startup_session_switch(self):
        bun = self.directory / "bun"
        bun.write_text("native fixture")
        bun.chmod(0o700)
        script = self.directory / ".local/share/rex-omp/runtimes/new/source/packages/coding-agent/src/cli.ts"
        owner = dict(self.owner, path=str(bun), script=str(script))
        root, source = self.native_root(capabilities={"scriptCuration": True})
        calls = 0

        def inspect(*arguments):
            nonlocal calls
            calls += 1
            if calls == 3:
                worker.atomic_json(root, "root.json", dict(source, sessionId="resumed-session"))
            return self.info if calls % 2 else self.process(owner)

        with mock.patch.object(enroll, "rex_call", side_effect=inspect), \
                mock.patch.object(enroll.Path, "home", return_value=self.directory):
            self.register(auto_pid=owner["pid"])
        self.assertEqual(worker.read_adopted_roots(self.state), {root})

    def test_automatic_enrollment_supports_claude_opencode_pi_and_stock_omp(self):
        brew = self.directory / "brew"
        claude = brew / "Caskroom/claude-code/2.1.332/claude"
        opencode = self.directory / ".opencode/bin/opencode"
        stock_omp = brew / "bin/omp"
        for binary in (claude, opencode, stock_omp):
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("native fixture")
            binary.chmod(0o700)
        pi_script = self.pi_package()
        node = self.directory / "node"
        node.write_text("native fixture")
        node.chmod(0o700)
        cases = [
            ("claude", dict(self.owner, path=str(claude)), [str(claude)]),
            ("opencode", dict(self.owner, path=str(opencode)), [str(opencode)]),
            ("omp-cli", dict(self.owner, path=str(stock_omp)), [str(stock_omp)]),
            ("pi", dict(self.owner, path=str(node), script=str(pi_script)), [str(node), str(pi_script)]),
        ]
        with mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "BREW_PREFIXES", (brew,)):
            for expected_provider, owner, argv in cases:
                with self.subTest(provider=expected_provider), self.native_inspection(owner), \
                        mock.patch.object(enroll, "process_arguments", return_value=(owner["path"], argv)):
                    self.register(auto_pid=owner["pid"])
                root, = self.scan.iterdir()
                source = worker.validate_source(root)[1]
                self.assertEqual(source["provider"], expected_provider)
                (root / "root.json").unlink()
                root.rmdir()

    def test_watcher_failure_preserves_detail_and_discovery_timeout_explains_retry(self):
        identity = (WINDOW, self.owner, "codex")
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "show", side_effect=ValueError("unsafe control socket")) as show:
            with self.assertRaisesRegex(ValueError, "^unsafe control socket$"):
                self.register()
        show.assert_called_once()
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "show", side_effect=ValueError(enroll.NO_WORKSPACE)), \
                mock.patch.object(enroll.time, "monotonic", side_effect=[0, 7]):
            with self.assertRaisesRegex(ValueError, "pending watcher discovery; retry Show Sidebar"):
                self.register()

    def test_rex_inspection_has_exact_scope_and_no_inherited_client_selection(self):
        environment = dict(self.environment, REX_SESSION="foreign", REX_CLIENT="foreign")
        with mock.patch.object(enroll.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run:
            enroll.rex_call("rex", environment, "block", "inspect", "-s", SESSION, ANCHOR, "--json")
        self.assertEqual(run.call_args.args[0][-5:], ["inspect", "-s", SESSION, ANCHOR, "--json"])
        self.assertNotIn("REX_SESSION", run.call_args.kwargs["env"])
        self.assertNotIn("REX_CLIENT", run.call_args.kwargs["env"])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_automatic_enrollment_recognizes_node_openai_codex_package_and_esm_subpackage(self):
        package = self.directory / "node_modules" / "@openai" / "codex"
        script = package / "bin" / "codex.js"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/usr/bin/env node\n")
        (package / "package.json").write_text(json.dumps({"name": "@openai/codex", "bin": {"codex": "bin/codex.js"}}))
        # Intermediate bin/package.json without a name must not block walking to root package.json.
        (package / "bin" / "package.json").write_text(json.dumps({"type": "module"}))
        node = self.directory / "node"
        node.write_text("node fixture")
        node.chmod(0o700)
        owner = dict(self.owner, path=str(node), script=str(script))
        self.assertEqual(enroll.automatic_provider(owner), "codex")
        with self.native_inspection(owner), \
                mock.patch.object(enroll, "process_arguments", return_value=(str(node), [str(node), str(script)])):
            self.register(auto_pid=owner["pid"])
        root, = self.scan.iterdir()
        source = worker.validate_source(root)[1]
        self.assertEqual(source["provider"], "codex")

    def test_verified_interactive_allows_in_place_codex_symlink_upgrade_but_rejects_untrusted_binary(self):
        old_bin = self.directory / ".codex/packages/standalone/releases/0.177.4/bin/codex"
        new_bin = self.directory / ".codex/packages/standalone/releases/0.179.0/bin/codex"
        launcher = self.directory / ".local/bin/codex"
        for binary in (old_bin, new_bin):
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("codex binary")
            binary.chmod(0o700)
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.symlink_to(new_bin)
        owner = dict(self.owner, path=str(old_bin))
        with mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "process_arguments", return_value=(str(launcher), [str(launcher)])):
            verified = enroll.verified_interactive(owner, "codex")
        self.assertIn("_arguments", verified)

        untrusted = self.directory / "zsh"
        untrusted.write_text("shell fixture")
        untrusted.chmod(0o700)
        with mock.patch.object(enroll.Path, "home", return_value=self.directory), \
                mock.patch.object(enroll, "process_arguments", return_value=(str(untrusted), [str(untrusted)])):
            with self.assertRaisesRegex(ValueError, "changed during inspection"):
                enroll.verified_interactive(owner, "codex")

    def test_publish_rehomes_existing_source_when_block_moves_to_another_rex_session(self):
        first_root = enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "agy", self.environment)
        self.assertIsNotNone(first_root)
        first_source = worker.read_json(first_root / "root.json")
        self.assertEqual(first_source["session"], SESSION)

        new_session = "session:01a2a633-2f70-771a-9a6e-e3f60bfcd02d"
        rehomed = enroll.publish(self.scan, new_session, ANCHOR, self.owner, "agy", self.environment)
        self.assertEqual(rehomed, first_root)
        updated = worker.read_json(first_root / "root.json")
        self.assertEqual(updated["session"], new_session)
        self.assertEqual(updated["anchor"], ANCHOR)
        self.assertEqual(updated["sessionId"], first_source["sessionId"])


if __name__ == "__main__":
    unittest.main()
