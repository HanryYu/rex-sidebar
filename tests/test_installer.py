import importlib.util
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("rex_sidebar_installer", Path(__file__).resolve().parents[1] / "install.py")
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rex-sidebar-installer-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.home = self.root / "empty home"
        self.home.mkdir()
        self.source = self.root / "source"
        (self.source / "workspace/lua").mkdir(parents=True)
        for name in installer.PYTHON_PAYLOAD:
            (self.source / "workspace" / name).write_text("# runtime payload\n")
        for name in installer.LUA_PAYLOAD:
            (self.source / "workspace/lua" / name).write_text("-- runtime payload\n")
        (self.source / "LICENSES").mkdir()
        for name in installer.NOTICE_PAYLOAD:
            (self.source / name).write_text("license or attribution\n")
        skill = self.source / "integrations/skills/rex-sidebar/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: rex-sidebar\n---\n@REX_SIDEBAR_CLI@ scripts list\n")
        self.rex = self.root / "native rex"
        self.rex.write_text("#!/bin/sh\nexit 0\n")
        self.rex.chmod(0o700)
        self.environment = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": "", "XDG_CONFIG_HOME": str(self.home / ".config")}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        for name, value in (("ROOT", self.source),):
            patch = mock.patch.object(installer, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        platform_patch = mock.patch.object(installer.platform, "system", return_value="Darwin")
        platform_patch.start()
        self.addCleanup(platform_patch.stop)
        builder_patch = mock.patch.object(installer, "build_panel", side_effect=self.build_panel)
        self.builder = builder_patch.start()
        self.addCleanup(builder_patch.stop)
        stopper_patch = mock.patch.object(installer, "stop_watcher")
        self.stopper = stopper_patch.start()
        self.addCleanup(stopper_patch.stop)
        self.prefix = self.home / ".local/share/rex-sidebar"
        self.bin_dir = self.home / ".local/bin"
        self.config = self.home / ".config/rex/init.lua"

    @staticmethod
    def build_panel(destination):
        destination.write_bytes(b"native panel fixture")
        destination.chmod(0o700)

    def arguments(self, action="install", *extra):
        return installer.parser().parse_args([action, "--rex", str(self.rex), "--no-reload", *extra])

    def perform(self, args):
        current = installer.load_install(self.prefix)
        paths = installer.locations(args, current)
        return (installer.install if args.action == "install" else installer.uninstall)(args, self.prefix, current, paths)

    def installed(self, *extra):
        self.perform(self.arguments("install", *extra))
        return installer.load_install(self.prefix)

    def test_empty_home_payload_whitelist_and_shims(self):
        (self.source / "workspace/settings.json").write_text('{"private": true}')
        (self.source / "workspace/secret.py").write_text("private = True\n")
        state = self.installed()
        self.assertEqual(set(state["workspace"]), set(installer.PYTHON_PAYLOAD) |
                         {"lua/" + name for name in installer.LUA_PAYLOAD} |
                         set(installer.NOTICE_PAYLOAD) | {"rex-workspace-panel", "tui-entry"})
        shim = (self.bin_dir / "rex-sidebar").read_text()
        argv = shlex.split(shim.splitlines()[2])
        self.assertEqual(argv[:4], ["exec", sys.executable, "-B", str(self.prefix / "workspace/launcher.py")])
        self.assertIn(str(self.prefix / "sources"), argv)
        self.assertNotIn("--omp-bin", argv)
        lua = self.config.read_text()
        for name in ("module", "python", "rex", "scan_dir", "state_dir"):
            self.assertIn(name + " = ", lua)
        tui = (self.prefix / "workspace/tui-entry").read_text()
        self.assertIn('"$@"', tui)
        self.assertIn(str(self.prefix / "workspace/rex-workspace-panel"), tui)
        self.assertTrue(installer.status(self.prefix, state)["healthy"])

    def test_coexisting_config_restores_exactly_and_reinstall_is_idempotent(self):
        original = b'local user_setting = true\n-- BEGIN rex-agent-workspace (managed)\nlegacy()\n-- END rex-agent-workspace (managed)'
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes(original)
        first = self.installed()
        first_config = self.config.read_bytes()
        second = self.installed()
        self.assertEqual(first, second)
        self.assertEqual(self.config.read_bytes(), first_config)
        self.stopper.assert_called_once_with(self.prefix, first["paths"])
        self.perform(self.arguments("uninstall"))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse((self.bin_dir / "rex-sidebar").exists())
        self.assertTrue((self.prefix / "state").is_dir())
        self.assertTrue((self.prefix / "sources").is_dir())
        self.assertIsNone(installer.load_install(self.prefix))
        self.installed()

    def test_pi_option_upgrades_legacy_installation_in_place_and_is_retained(self):
        legacy = self.installed()
        del legacy["paths"]["pi"]
        (self.prefix / installer.MARKER).write_bytes(installer.json_bytes(legacy))
        retained = self.prefix / "state/user-state.json"
        retained.write_text('{"retained":true}\n')
        pi = self.root / "native pi"
        pi.write_text("#!/usr/bin/env node\n")
        pi.chmod(0o700)
        upgraded = self.installed("--pi-bin", str(pi))
        self.assertEqual(upgraded["paths"]["pi"], str(pi))
        self.assertEqual(upgraded["prefix"], legacy["prefix"])
        self.assertEqual(retained.read_text(), '{"retained":true}\n')
        argv = shlex.split((self.bin_dir / "rex-sidebar").read_text().splitlines()[2])
        self.assertEqual(argv[argv.index("--pi-bin") + 1], str(pi))
        self.assertEqual(self.installed()["paths"]["pi"], str(pi))

    def test_default_follows_path_and_auto_clears_an_existing_pin(self):
        bin_dir = self.root / "old bin"
        bin_dir.mkdir()
        binary = bin_dir / "codex"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
            state = self.installed()
        self.assertIsNone(state["paths"]["codex"])
        self.assertNotIn("--codex-bin", (self.bin_dir / "rex-sidebar").read_text())
        self.installed("--codex-bin", str(binary))
        self.assertEqual(self.installed()["paths"]["codex"], str(binary))
        binary.unlink()
        self.assertIsNone(self.installed("--codex-bin", "auto")["paths"]["codex"])
        self.assertNotIn("--codex-bin", (self.bin_dir / "rex-sidebar").read_text())

    def test_claude_and_opencode_are_added_to_an_existing_installation(self):
        legacy = self.installed()
        for provider in ("claude", "opencode"):
            del legacy["paths"][provider]
        (self.prefix / installer.MARKER).write_bytes(installer.json_bytes(legacy))
        commands = []
        for provider in ("claude", "opencode"):
            binary = self.root / f"native {provider}"
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o700)
            commands.extend((f"--{provider}-bin", str(binary)))
        upgraded = self.installed(*commands)
        args = shlex.split((self.bin_dir / "rex-sidebar").read_text().splitlines()[2])
        for option, binary in zip(commands[::2], commands[1::2]):
            self.assertEqual(args[args.index(option) + 1], binary)
        self.assertEqual(upgraded["paths"]["claude"], self.installed()["paths"]["claude"])

    def test_unrelated_binary_and_nonempty_prefix_are_preserved(self):
        self.bin_dir.mkdir(parents=True)
        command = self.bin_dir / "rex-sidebar"
        command.write_bytes(b"user binary")
        with self.assertRaisesRegex(installer.InstallError, "unrelated"):
            self.installed()
        self.assertEqual(command.read_bytes(), b"user binary")
        self.builder.assert_not_called()
        command.unlink()
        self.prefix.mkdir(parents=True, exist_ok=True)
        (self.prefix / "private.txt").write_bytes(b"user data")
        with self.assertRaisesRegex(installer.InstallError, "ownership marker"):
            self.installed()
        self.assertEqual((self.prefix / "private.txt").read_bytes(), b"user data")

    def test_modified_managed_file_blocks_uninstall(self):
        self.installed()
        command = self.bin_dir / "rex-sidebar"
        command.write_bytes(command.read_bytes() + b"# user edit\n")
        with self.assertRaisesRegex(installer.InstallError, "modified"):
            self.perform(self.arguments("uninstall"))
        self.assertTrue((self.prefix / "workspace").is_dir())
        self.stopper.assert_not_called()

    def test_reload_failure_rolls_back_prior_install(self):
        before = self.installed()
        command = (self.bin_dir / "rex-sidebar").read_bytes()
        lua = self.config.read_bytes()
        (self.source / "workspace/worker.py").write_text("# updated runtime\n")
        args = self.arguments()
        args.no_reload = False
        with mock.patch.object(installer, "reload_rex", side_effect=[installer.InstallError("reload refused"), None]) as reload:
            with self.assertRaisesRegex(installer.InstallError, "reload refused"):
                self.perform(args)
        self.assertEqual(reload.call_count, 2)
        self.assertEqual(self.stopper.call_count, 2)
        self.assertEqual(installer.load_install(self.prefix), before)
        self.assertEqual(installer.tree_hashes(self.prefix / "workspace"), before["workspace"])
        self.assertEqual((self.bin_dir / "rex-sidebar").read_bytes(), command)
        self.assertEqual(self.config.read_bytes(), lua)

    def test_first_failed_install_can_be_retried(self):
        args = self.arguments()
        args.no_reload = False
        with mock.patch.object(installer, "reload_rex", side_effect=[installer.InstallError("not running"), None]):
            with self.assertRaisesRegex(installer.InstallError, "not running"):
                self.perform(args)
        self.assertFalse((self.prefix / "workspace").exists())
        self.assertFalse((self.prefix / installer.MARKER).exists())
        self.assertFalse(self.config.exists())
        self.installed()

    def test_hook_merge_preserves_legacy_and_only_removes_own_node(self):
        hooks = self.home / ".gemini/config/hooks.json"
        hooks.parent.mkdir(parents=True)
        legacy = {"rex-session-start": {"SessionStart": [{"command": "legacy"}]}, "other": {"Stop": []}}
        hooks.write_text(json.dumps(legacy))
        self.installed("--agy-hooks")
        state = json.loads(hooks.read_bytes())
        self.assertEqual({key: value for key, value in state.items() if key not in ("rex-sidebar", "rex-sidebar-tasks")}, legacy)
        for event, action in (("SessionStart", "start"), ("PreInvocation", "prompt")):
            argv = shlex.split(state["rex-sidebar"][event][0]["command"])
            self.assertIn(action, argv)
            self.assertIn(str(self.prefix / "workspace/agy_title.py"), argv)
        tasks_node = state["rex-sidebar-tasks"]
        self.assertIn("PreToolUse", tasks_node)
        self.assertIn("PostToolUse", tasks_node)
        self.assertIn("Stop", tasks_node)
        self.assertIn(str(self.prefix / "workspace/agy_tasks.py"), tasks_node["SessionStart"][0]["command"])
        self.installed()
        self.perform(self.arguments("uninstall"))
        self.assertEqual(json.loads(hooks.read_bytes()), legacy)

    def test_agy_hook_toggle_survives_install_without_allowing_command_changes(self):
        hooks = self.home / ".gemini/config/hooks.json"
        hooks.parent.mkdir(parents=True)
        state = self.installed("--agy-hooks")
        saved = json.loads(hooks.read_text())
        saved["rex-sidebar"]["enabled"] = False
        hooks.write_text(json.dumps(saved))
        self.assertTrue(installer.status(self.prefix, state)["healthy"])
        self.installed()
        self.assertEqual(json.loads(hooks.read_text()), saved)
        saved["rex-sidebar"]["SessionStart"][0]["command"] = "unmanaged"
        hooks.write_text(json.dumps(saved))
        with self.assertRaisesRegex(installer.InstallError, "modified"):
            self.installed()

    def test_unowned_hook_node_is_never_overwritten(self):
        hooks = self.root / "hooks.json"
        hooks.write_text('{"rex-sidebar": {"SessionStart": []}}')
        before = hooks.read_bytes()
        with self.assertRaisesRegex(installer.InstallError, "unowned"):
            self.installed("--agy-hooks", str(hooks))
        self.assertEqual(hooks.read_bytes(), before)

    def test_all_coding_agent_hooks_merge_preserve_existing_and_uninstall_cleanly(self):
        claude_settings = self.home / ".claude/settings.json"
        claude_settings.parent.mkdir(parents=True)
        claude_original = {
            "env": {"ANTHROPIC_MODEL": "claude-sonnet-4-6"},
            "hooks": {
                "SubagentStart": [{"hooks": [{"type": "command", "command": "/usr/local/bin/other-hook"}]}],
                "Notification": [{"matcher": "*", "hooks": [{"type": "command", "command": "/usr/local/bin/notify"}]}],
            },
        }
        claude_settings.write_text(json.dumps(claude_original))

        codex_hooks = self.home / ".codex/hooks.json"
        codex_hooks.parent.mkdir(parents=True)
        codex_original = {
            "hooks": {
                "SubagentStart": [{"hooks": [{"type": "command", "command": "/usr/local/bin/codex-other", "timeout": 5}]}],
            },
        }
        codex_hooks.write_text(json.dumps(codex_original))

        agy_hooks = self.home / ".gemini/config/hooks.json"
        agy_hooks.parent.mkdir(parents=True)
        agy_original = {"other-plugin": {"Stop": [{"type": "command", "command": "true"}]}}
        agy_hooks.write_text(json.dumps(agy_original))

        state = self.installed("--all-hooks")
        self.assertTrue(installer.status(self.prefix, state)["healthy"])

        # Verify Claude Code and Codex preserved existing config and appended rex-sidebar hooks.
        claude_after = json.loads(claude_settings.read_text())
        self.assertEqual(claude_after["env"], claude_original["env"])
        self.assertEqual(claude_after["hooks"]["Notification"], claude_original["hooks"]["Notification"])
        self.assertEqual(len(claude_after["hooks"]["SubagentStart"]), 2)
        self.assertEqual(claude_after["hooks"]["SubagentStart"][0], claude_original["hooks"]["SubagentStart"][0])
        self.assertEqual(claude_after["hooks"]["SubagentStart"][1]["hooks"][0]["statusMessage"], "rex-sidebar")

        codex_after = json.loads(codex_hooks.read_text())
        self.assertEqual(len(codex_after["hooks"]["SubagentStart"]), 2)
        self.assertTrue(codex_after["hooks"]["SubagentStart"][1]["hooks"][0]["async"])

        # Verify OpenCode, Pi, and OMP standalone plugins/extensions were created.
        opencode_plugin = self.home / ".config/opencode/plugins/rex-sidebar.ts"
        pi_ext = self.home / ".pi/agent/extensions/rex-sidebar.ts"
        omp_ext = self.home / ".omp/agent/extensions/rex-sidebar.ts"
        for target in (opencode_plugin, pi_ext, omp_ext):
            self.assertTrue(target.is_file(), f"missing {target}")
            self.assertIn("agent_hooks.py", target.read_text())

        # Reinstall without repeating --all-hooks retains and updates all configured hooks idempotently.
        reinstalled = self.installed()
        self.assertEqual(reinstalled["paths"], state["paths"])
        self.assertTrue(installer.status(self.prefix, reinstalled)["healthy"])

        # Tampering with a managed Claude hook entry is detected and blocks unsafe uninstall.
        tampered = json.loads(claude_settings.read_text())
        tampered["hooks"]["SubagentStart"][1]["hooks"][0]["command"] = "tampered"
        claude_settings.write_text(json.dumps(tampered))
        self.assertFalse(installer.status(self.prefix, reinstalled)["healthy"])
        with self.assertRaisesRegex(installer.InstallError, "modified"):
            self.perform(self.arguments("uninstall"))
        # Restore managed entry and verify uninstall cleanly restores every config file.
        claude_settings.write_text(json.dumps(claude_after))
        self.perform(self.arguments("uninstall"))
        self.assertEqual(json.loads(claude_settings.read_text()), claude_original)
        self.assertEqual(json.loads(codex_hooks.read_text()), codex_original)
        self.assertEqual(json.loads(agy_hooks.read_text()), agy_original)
        for target in (opencode_plugin, pi_ext, omp_ext):
            self.assertFalse(target.exists(), f"stale {target}")

    def test_skills_are_opt_in_repeated_and_shell_quoted(self):
        first = self.home / "custom skills/rex-sidebar"
        second = self.home / "other skills/rex-sidebar"
        self.installed("--skills", str(first), "--skills", str(second))
        for directory in (first, second):
            content = (directory / "SKILL.md").read_text()
            self.assertIn(shlex.quote(str(self.bin_dir / "rex-sidebar")), content)
            self.assertNotIn("@REX_SIDEBAR_CLI@", content)
        self.perform(self.arguments("uninstall"))
        self.assertFalse((first / "SKILL.md").exists())
        self.assertFalse((second / "SKILL.md").exists())

    def test_symlink_installation_target_is_refused(self):
        self.bin_dir.mkdir(parents=True)
        private = self.root / "unrelated"
        private.write_bytes(b"private")
        (self.bin_dir / "rex-sidebar").symlink_to(private)
        with self.assertRaisesRegex(installer.InstallError, "symlink"):
            self.installed()
        self.assertEqual(private.read_bytes(), b"private")

    def test_insecure_lock_is_refused(self):
        lock = self.root / "install.lock"
        lock.write_bytes(b"")
        lock.chmod(0o644)
        with self.assertRaisesRegex(installer.InstallError, "Unsafe installation lock"):
            with installer.locks([lock]):
                self.fail("unsafe lock acquired")

    def test_replacement_error_restores_all_original_files(self):
        before = self.installed()
        lua = self.config.read_bytes()
        (self.source / "workspace/worker.py").write_text("# updated runtime\n")
        replace = installer.os.replace
        failed = False

        def fail_once(source, target):
            nonlocal failed
            if Path(target) == self.prefix / installer.MARKER and not failed:
                failed = True
                raise OSError("replacement denied")
            return replace(source, target)

        with mock.patch.object(installer.os, "replace", side_effect=fail_once):
            with self.assertRaisesRegex(OSError, "replacement denied"):
                self.installed()
        self.assertEqual(installer.load_install(self.prefix), before)
        self.assertEqual(installer.tree_hashes(self.prefix / "workspace"), before["workspace"])
        self.assertEqual(self.config.read_bytes(), lua)

    def test_config_environment_and_reload_never_autostarts(self):
        custom = self.home / "custom/init.lua"
        with mock.patch.dict(os.environ, {"REX_CONFIG": str(custom)}):
            args = self.arguments()
            paths = installer.locations(args, None)
        self.assertEqual(paths["config"], str(custom))
        with mock.patch.object(installer, "run") as run:
            installer.reload_rex(paths)
        self.assertEqual(run.call_args.args[0], [str(self.rex), "config", "reload", "--autostart=false"])

    def test_build_uses_locked_release_and_external_target(self):
        source = self.source / "workspace/native-panel"
        source.mkdir()
        (source / "Cargo.lock").write_text("version = 4\n")
        destination = self.root / "panel"
        with mock.patch.object(installer, "run") as run:
            def produce(argv, cwd=None, timeout=None):
                self.assertIn("--locked", argv)
                self.assertIn("--release", argv)
                target = Path(argv[argv.index("--target-dir") + 1])
                self.assertNotIn(source, target.parents)
                binary = target / "release/rex-workspace-panel"
                binary.parent.mkdir(parents=True)
                binary.write_bytes(b"built fixture")
                binary.chmod(0o700)
            run.side_effect = produce
            with mock.patch.object(installer.shutil, "which", return_value="/fixture/cargo"):
                # Keep the original function captured before the setUp patch.
                REAL_BUILD_PANEL(destination)
        self.assertEqual(destination.read_bytes(), b"built fixture")


REAL_BUILD_PANEL = installer.build_panel

if __name__ == "__main__":
    unittest.main()
