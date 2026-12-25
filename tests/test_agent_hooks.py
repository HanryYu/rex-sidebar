import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

WORKSPACE = Path(__file__).resolve().parents[1] / "workspace"
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

import agent_hooks
import project
import worker


class MultiAgentHooksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rex-agent-hooks-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.block_id = "block:55555555-5555-4555-8555-555555555555"

    def _write_jsonl(self, path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as stream:
            for item in records:
                stream.write(json.dumps(item, ensure_ascii=False) + "\n")

    def test_claude_code_subagent_lifecycle_transcript_and_background_bash(self):
        parent_tx = self.root / "claude-proj/47572cb7-e524-4d63-93d6-8884c8d54716.jsonl"
        sub_id = "a810da3dddacba4c0"
        sub_tx = parent_tx.with_suffix("") / "subagents" / f"agent-{sub_id}.jsonl"
        self._write_jsonl(sub_tx, [
            {
                "type": "user", "timestamp": "2026-12-10T10:00:00Z", "isSidechain": True, "agentId": sub_id,
                "message": {"role": "user", "content": "Audit OAuth revocation paths"},
            },
            {
                "type": "user", "timestamp": "2026-12-10T10:00:01Z", "isMeta": True,
                "message": {"role": "user", "content": "<system-reminder>meta</system-reminder>"},
            },
            {
                "type": "assistant", "timestamp": "2026-12-10T10:00:03Z",
                "message": {
                    "id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 3000, "cache_read_input_tokens": 9000, "output_tokens": 220},
                    "content": [{"type": "thinking", "thinking": "Inspecting token revocation handlers."}],
                },
            },
            {
                "type": "assistant", "timestamp": "2026-12-10T10:00:04Z",
                "message": {
                    "id": "msg_1", "role": "assistant", "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 3000, "cache_read_input_tokens": 9000, "output_tokens": 220},
                    "content": [
                        {"type": "tool_use", "id": "tu_1", "name": "TodoWrite", "input": {"todos": [
                            {"content": "Read OAuth controller", "status": "completed"},
                            {"content": "Verify family revocation", "status": "in_progress"},
                        ]}},
                        {"type": "tool_use", "id": "tu_2", "name": "Read", "input": {"file_path": "/repo/src/oauth.ts"}},
                    ],
                },
            },
            {
                "type": "user", "timestamp": "2026-12-10T10:00:05Z",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu_2", "content": "ok", "is_error": False},
                ]},
            },
            {
                "type": "assistant", "timestamp": "2026-12-10T10:00:08Z",
                "message": {
                    "id": "msg_2", "role": "assistant", "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 4000, "cache_read_input_tokens": 11000, "output_tokens": 180},
                    "content": [{"type": "text", "text": "Found missing sid validation in oauth.ts."}],
                },
            },
        ])

        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agent_hooks.handle_hook(str(self.state_dir), "claude", "SessionStart", {
                "session_id": "47572cb7-e524-4d63-93d6-8884c8d54716",
                "transcript_path": str(parent_tx),
                "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "claude", "PreToolUse", {
                "session_id": "47572cb7-e524-4d63-93d6-8884c8d54716",
                "tool_name": "Agent",
                "tool_use_id": "call_agent_1",
                "tool_input": {
                    "description": "OAuth Security Auditor",
                    "subagent_type": "Explore",
                    "prompt": "Audit OAuth revocation paths",
                    "run_in_background": True,
                },
                "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "claude", "SubagentStart", {
                "session_id": "47572cb7-e524-4d63-93d6-8884c8d54716",
                "agent_id": sub_id,
                "agent_type": "Explore",
                "transcript_path": str(parent_tx),
                "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "claude", "PreToolUse", {
                "session_id": "47572cb7-e524-4d63-93d6-8884c8d54716",
                "tool_name": "Bash",
                "tool_use_id": "call_bash_bg",
                "tool_input": {"command": "npm run dev", "description": "Dev server", "run_in_background": True},
                "cwd": str(self.root),
            })

            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-claude"),
                provider="claude", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                tasks, subs, errors = proj._agent_observations()
                self.assertEqual(errors, [])
                self.assertEqual(len(tasks), 1)
                self.assertEqual(tasks[0]["label"], "Dev server")
                self.assertEqual(len(subs), 1)
                sub = subs[0]
                self.assertEqual(sub["label"], "OAuth Security Auditor")
                self.assertEqual(sub["state"], "running")
                self.assertEqual(sub["detail"], "1/2")
                self.assertEqual(sub["model"], "claude-sonnet-4-6")
                self.assertEqual(sub["logFile"], str(sub_tx))
                self.assertEqual(sub["turnCount"], 2)
                self.assertIn(sub_tx, proj.agy_watch_paths())

                opened = proj.open_agent_task(sub["id"])
                snap = proj.agent_task_snapshot(opened)
                self.assertEqual(snap["stepsDone"], 1)
                self.assertEqual(snap["stepsTotal"], 2)
                self.assertIn("→ Read  src/oauth.ts  ✓", snap["text"])
                self.assertIn("Found missing sid validation", snap["text"])
                self.assertNotIn("system-reminder", snap["text"])

            agent_hooks.handle_hook(str(self.state_dir), "claude", "SubagentStop", {
                "session_id": "47572cb7-e524-4d63-93d6-8884c8d54716",
                "agent_id": sub_id,
                "last_assistant_message": "Audit complete.",
            })
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                _, subs, _ = proj._agent_observations()
                self.assertEqual(subs[0]["state"], "done")
                self.assertEqual(subs[0]["detail"], "done")

            # SendMessage wakes the completed subagent back to running.
            agent_hooks.handle_hook(str(self.state_dir), "claude", "PreToolUse", {
                "session_id": "47572cb7-e524-4d63-93d6-8884c8d54716",
                "tool_name": "SendMessage",
                "tool_use_id": "call_wake",
                "tool_input": {"to": sub_id, "message": "Check token rotation too"},
            })
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                _, subs, _ = proj._agent_observations()
                self.assertEqual(subs[0]["state"], "running")

    def test_codex_subagent_rollout_parsing_and_followup_lifecycle(self):
        rollout = self.root / "codex-sessions/rollout-2026-12-10-01a24e42-17fd-7043-a723-32bc985cbb0f.jsonl"
        sub_thread = "01a24e42-17fd-7043-a723-32bc985cbb0f"
        self._write_jsonl(rollout, [
            {"timestamp": "2026-12-10T11:00:00Z", "type": "session_meta", "payload": {"id": sub_thread, "cwd": str(self.root)}},
            {"timestamp": "2026-12-10T11:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.1-terra"}},
            {"timestamp": "2026-12-10T11:00:01Z", "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": "2026-12-10T11:00:02Z", "type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Implement cache invalidation"}],
            }},
            {"timestamp": "2026-12-10T11:00:03Z", "type": "response_item", "payload": {
                "type": "function_call", "name": "update_plan", "call_id": "c1",
                "arguments": json.dumps({"plan": [
                    {"step": "Read cache module", "status": "completed"},
                    {"step": "Patch invalidation", "status": "in_progress"},
                    {"step": "Run tests", "status": "pending"},
                ]}),
            }},
            {"timestamp": "2026-12-10T11:00:04Z", "type": "response_item", "payload": {
                "type": "function_call", "name": "exec_command", "call_id": "c2",
                "arguments": json.dumps({"cmd": "pytest tests/test_cache.py"}),
            }},
            {"timestamp": "2026-12-10T11:00:06Z", "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "c2", "output": "Command exited with code 0",
            }},
            {"timestamp": "2026-12-10T11:00:08Z", "type": "token_usage_record", "payload": {
                "model": "gpt-6.1-terra", "thread_token_usage": {"input_tokens": 18000, "output_tokens": 900},
            }},
            {"timestamp": "2026-12-10T11:00:09Z", "type": "response_item", "payload": {
                "type": "message", "id": "m1", "role": "assistant",
                "content": [{"type": "output_text", "text": "Cache unit tests passed."}],
            }},
        ])

        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agent_hooks.handle_hook(str(self.state_dir), "codex", "SessionStart", {
                "session_id": "root-thread-1", "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "codex", "PreToolUse", {
                "session_id": "root-thread-1", "tool_name": "spawn_agent", "tool_use_id": "spawn_1",
                "tool_input": {"role": "Cache Worker", "prompt": "Implement cache invalidation"},
            })
            agent_hooks.handle_hook(str(self.state_dir), "codex", "SubagentStart", {
                "session_id": sub_thread, "parent_thread_id": "root-thread-1", "agent_id": sub_thread,
                "transcript_path": str(rollout), "cwd": str(self.root),
            })

            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-codex"),
                provider="codex", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            _, subs, _ = proj._agent_observations()
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0]["label"], "Cache Worker")
            self.assertEqual(subs[0]["detail"], "1/3")
            self.assertEqual(subs[0]["model"], "gpt-6.1-terra")

            snap = proj.agent_task_snapshot(proj.open_agent_task(subs[0]["id"]))
            self.assertEqual(snap["turnCount"], 1)
            self.assertEqual(snap["stepsDone"], 1)
            self.assertEqual(snap["stepsTotal"], 3)
            self.assertIn("18.0k ctx", snap["tokens"])
            self.assertIn("→ exec_command  pytest tests/test_cache.py  ✓", snap["text"])
            self.assertIn("Cache unit tests passed.", snap["text"])

            agent_hooks.handle_hook(str(self.state_dir), "codex", "PreToolUse", {
                "session_id": "root-thread-1", "tool_name": "close_agent", "tool_input": {"target": sub_thread},
            })
            _, subs, _ = proj._agent_observations()
            self.assertEqual(subs[0]["state"], "stopped")

    def test_opencode_pi_and_stock_omp_live_hook_events_without_transcript_files(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            # OpenCode child session with todos and tool calls (no transcript file required).
            agent_hooks.handle_hook(str(self.state_dir), "opencode", "SessionStart", {"session_id": "oc-root", "cwd": str(self.root)})
            agent_hooks.handle_hook(str(self.state_dir), "opencode", "SubagentStart", {
                "session_id": "oc-sub-1", "parent_session_id": "oc-root", "agent_id": "oc-sub-1",
                "label": "Docs Reviewer", "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "opencode", "TodoUpdate", {
                "session_id": "oc-sub-1", "agent_id": "oc-sub-1",
                "todos": [{"content": "Check README", "status": "done"}, {"content": "Fix links", "status": "in_progress"}],
            })
            agent_hooks.handle_hook(str(self.state_dir), "opencode", "PreToolUse", {
                "session_id": "oc-sub-1", "agent_id": "oc-sub-1", "tool_name": "read",
                "tool_use_id": "c1", "tool_input": {"filePath": "/repo/README.md"},
            })
            agent_hooks.handle_hook(str(self.state_dir), "opencode", "PostToolUse", {
                "session_id": "oc-sub-1", "agent_id": "oc-sub-1", "tool_name": "read", "tool_use_id": "c1",
            })

            oc_proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-oc"),
                provider="opencode", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(oc_proj.close)
            _, oc_subs, _ = oc_proj._agent_observations()
            self.assertEqual(len(oc_subs), 1)
            self.assertEqual(oc_subs[0]["label"], "Docs Reviewer")
            self.assertEqual(oc_subs[0]["detail"], "1/2")
            oc_snap = oc_proj.agent_task_snapshot(oc_proj.open_agent_task(oc_subs[0]["id"]))
            self.assertEqual(oc_snap["stepsDone"], 1)
            self.assertEqual(oc_snap["stepsTotal"], 2)
            self.assertIn("→ read  repo/README.md  ✓", oc_snap["text"])

            # Pi extension subagent tool + stock OMP extension subagent.
            agent_hooks.handle_hook(str(self.state_dir), "pi", "SessionStart", {"session_id": "pi-root", "cwd": str(self.root)})
            agent_hooks.handle_hook(str(self.state_dir), "pi", "PreToolUse", {
                "session_id": "pi-root", "tool_name": "subagent", "tool_use_id": "pi-sub-call",
                "tool_input": {"agent": "scout", "task": "Inspect build scripts"},
            })
            pi_proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-pi"),
                provider="pi", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(pi_proj.close)
            _, pi_subs, _ = pi_proj._agent_observations()
            self.assertEqual(len(pi_subs), 1)
            self.assertEqual(pi_subs[0]["label"], "scout")

            # Stock OMP (omp-cli) observes omp hooks; native rex-omp (provider="omp") stays untouched.
            agent_hooks.handle_hook(str(self.state_dir), "omp", "SubagentStart", {
                "session_id": "omp-sub-1", "parent_session_id": "omp-root", "is_subagent": True,
                "label": "Test Runner", "cwd": str(self.root),
            })
            omp_cli_proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-omp-cli"),
                provider="omp-cli", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(omp_cli_proj.close)
            _, omp_cli_subs, _ = omp_cli_proj._agent_observations()
            self.assertEqual(len(omp_cli_subs), 1)
            self.assertEqual(omp_cli_subs[0]["label"], "Test Runner")

            native_omp_proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-omp-native"),
                provider="omp", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(native_omp_proj.close)
            _, native_omp_subs, _ = native_omp_proj._agent_observations()
            self.assertEqual(native_omp_subs, [])

            # Worker ProjectSlot opens Claude/OpenCode subagent via open-agent-task.
            source_root = self.root / "slot-root"
            source_root.mkdir(mode=0o700)
            slot = worker.ProjectSlot(
                {"pid": os.getpid(), "sessionId": "oc-s1", "anchor": self.block_id, "provider": "opencode", "main": {"cwd": str(self.root)}},
                source_root, 1, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(slot.project.close)
            slot.snapshot = slot.project.refresh()
            self.assertEqual(len(slot.snapshot["subagents"]), 1)
            opened = slot.execute("open-agent-task", {"id": slot.snapshot["subagents"][0]["id"], "taskToken": 3})
            self.assertEqual(opened["task"]["label"], "Docs Reviewer")

    def test_pr_activity_tracking_for_root_subagent_and_omitted_post_tool_input(self):
        repo_a = self.root / "b2b_agent"
        repo_b = self.root / "tenon"
        (repo_a / ".git").mkdir(parents=True)
        (repo_b / ".git").mkdir(parents=True)
        repo_a_real = os.path.realpath(str(repo_a))
        repo_b_real = os.path.realpath(str(repo_b))

        state = {}
        # Root SessionStart
        agent_hooks.apply_event(state, "claude", "SessionStart", {"session_id": "s1", "cwd": str(self.root)}, now=100.0)

        # Root Edit / Write and ordinary git status/commit must NOT populate trackedRepos, prRepoModes, or prWakeAt
        self.assertFalse(agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "tool_name": "Edit", "tool_use_id": "e1",
            "tool_input": {"file_path": str(repo_a / "app.py")},
        }, now=102.0))
        self.assertFalse(agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "tool_name": "Write", "tool_use_id": "w1",
            "tool_input": {"file_path": str(repo_b / "index.ts")},
        }, now=103.0))
        agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-0",
            "tool_input": {"command": "cd b2b_agent && git status && git commit -m 'test'"},
        }, now=104.0)
        agent_hooks.apply_event(state, "claude", "PostToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-0",
            "output": "nothing to commit",
        }, now=105.0)
        self.assertNotIn("trackedRepos", state)
        self.assertNotIn("prRepoModes", state)
        self.assertNotIn("prWakeAt", state)

        # Failed git push (PostToolUseFailure) with no PR URL must NOT set prWakeAt
        agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-fail",
            "tool_input": {"command": "cd b2b_agent && git push origin feat/pr"},
        }, now=108.0)
        agent_hooks.apply_event(state, "claude", "PostToolUseFailure", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-fail",
            "output": "fatal: rejected",
        }, now=109.0)
        self.assertEqual(state["trackedRepos"], [repo_a_real])
        self.assertEqual(state["prRepoModes"], {repo_a_real: "git_push"})
        self.assertNotIn("prWakeAt", state)

        # OpenCode-style PreToolUse + PostToolUse where tool_input is omitted on PostToolUse
        agent_hooks.apply_event(state, "opencode", "PreToolUse", {
            "session_id": "s1", "tool_name": "bash", "tool_use_id": "cmd-1",
            "tool_input": {"command": "cd b2b_agent && git push origin feat/pr"},
        }, now=110.0)
        self.assertNotIn("prWakeAt", state)
        agent_hooks.apply_event(state, "opencode", "PostToolUse", {
            "session_id": "s1", "tool_name": "bash", "tool_use_id": "cmd-1",
            "output": "remote: https://github.com/org/b2b_agent/pull/88",
        }, now=115.0)
        self.assertEqual(state["trackedPrs"], ["https://github.com/org/b2b_agent/pull/88"])
        self.assertEqual(state["prRepoModes"], {repo_a_real: "git_push"})
        self.assertEqual(state["prWakeAt"], 115.0)

        # gh pr checks upgrades repo_a from "git_push" -> "gh_pr" and never downgrades on later git push
        agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-2",
            "tool_input": {"command": "cd b2b_agent && gh pr checks"},
        }, now=116.0)
        agent_hooks.apply_event(state, "claude", "PostToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-2",
            "output": "All checks passing",
        }, now=117.0)
        self.assertEqual(state["prRepoModes"][repo_a_real], "gh_pr")
        self.assertEqual(state["prWakeAt"], 117.0)

        agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-3",
            "tool_input": {"command": "cd b2b_agent && git push"},
        }, now=118.0)
        agent_hooks.apply_event(state, "claude", "PostToolUse", {
            "session_id": "s1", "tool_name": "Bash", "tool_use_id": "cmd-3",
            "output": "ok",
        }, now=119.0)
        self.assertEqual(state["prRepoModes"][repo_a_real], "gh_pr")
        self.assertEqual(state["prWakeAt"], 119.0)

        # Subagent Bash also records repo & PR with "gh_pr" mode (even when PostToolUse omits tool_input)
        agent_hooks.apply_event(state, "claude", "PreToolUse", {
            "session_id": "s1", "agent_id": "sub-1", "tool_name": "Bash", "tool_use_id": "sc1",
            "tool_input": {"command": "cd tenon && gh pr view 12 -R org/tenon"},
        }, now=120.0)
        agent_hooks.apply_event(state, "claude", "PostToolUse", {
            "session_id": "s1", "agent_id": "sub-1", "tool_name": "Bash", "tool_use_id": "sc1",
            "output": "title: Tenon PR",
        }, now=125.0)
        self.assertIn(repo_b_real, state["trackedRepos"])
        self.assertEqual(state["prRepoModes"][repo_b_real], "gh_pr")
        self.assertIn("https://github.com/org/tenon/pull/12", state["trackedPrs"])
        self.assertEqual(state["prWakeAt"], 125.0)

        # New root SessionStart clears trackedPrs, trackedRepos, prRepoModes, and prWakeAt
        agent_hooks.apply_event(state, "claude", "SessionStart", {"session_id": "s2", "cwd": str(self.root)}, now=200.0)
        self.assertNotIn("trackedPrs", state)
        self.assertNotIn("trackedRepos", state)
        self.assertNotIn("prRepoModes", state)
        self.assertNotIn("prWakeAt", state)

    def test_claude_and_codex_full_multiturn_conversation_and_wait_agent_resolution(self):
        # Claude Code: list-formatted user content blocks (initial + follow-up) and SubagentHandback report.
        claude_raw = "\n".join([
            json.dumps({
                "type": "user", "timestamp": "2026-12-10T12:00:00Z",
                "message": {"role": "user", "content": [
                    {"type": "text", "text": "<system-reminder>ignore me</system-reminder>"},
                    {"type": "text", "text": "Line 1: Inspect auth middleware.\nLine 2: Check refresh flow."},
                ]},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-10T12:00:04Z",
                "message": {"id": "m1", "role": "assistant", "content": [
                    {"type": "thinking", "thinking": "Step 1: check token TTL.\nStep 2: inspect revocation."},
                    {"type": "text", "text": "Initial findings:\n- Refresh token rotates cleanly."},
                ]},
            }),
            json.dumps({
                "type": "user", "timestamp": "2026-12-10T12:00:10Z",
                "message": {"role": "user", "content": [
                    {"type": "text", "text": "Follow-up:\nPlease also check PKCE verifier length."},
                ]},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-12-10T12:00:15Z",
                "message": {"id": "m2", "role": "assistant", "content": [
                    {"type": "tool_use", "id": "tu_hb", "name": "SubagentHandback", "input": {
                        "message": "Final audit:\n- Refresh OK\n- PKCE verifier validated (43-128 chars).",
                    }},
                ]},
            }),
        ])
        claude_parsed = agent_hooks.parse_transcript(claude_raw, provider="claude", detail=True)
        self.assertIn("Line 2: Check refresh flow.", claude_parsed["prompt"])
        self.assertNotIn("ignore me", claude_parsed["prompt"])
        msg_ev = next(e for e in claude_parsed["events"] if e["kind"] == "message")
        self.assertIn("Please also check PKCE verifier length.", msg_ev["text"])
        thinking_ev = next(e for e in claude_parsed["events"] if e["kind"] == "thinking")
        self.assertIn("Step 2: inspect revocation.", thinking_ev["text"])
        report_ev = next(e for e in claude_parsed["events"] if e["kind"] == "report")
        self.assertEqual(report_ev.get("target"), "Parent")
        self.assertIn("PKCE verifier validated", report_ev["text"])

        # Codex: late rollout creation resolved via wait_agent / ProjectState fallback + multi-turn user follow-ups.
        sessions_dir = self.root / "codex-late"
        parent_rollout = sessions_dir / "rollout-2026-12-10-root-thread-99.jsonl"
        sub_thread = "019d2026-7000-7000-8000-000000000099"
        sub_rollout = sessions_dir / f"rollout-2026-12-10-{sub_thread}.jsonl"
        self._write_jsonl(parent_rollout, [{"type": "session_meta", "payload": {"id": "root-thread-99"}}])

        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agent_hooks.handle_hook(str(self.state_dir), "codex", "SessionStart", {
                "session_id": "root-thread-99", "transcript_path": str(parent_rollout), "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "codex", "PreToolUse", {
                "session_id": "root-thread-99", "tool_name": "spawn_agent", "tool_use_id": "sp-99",
                "tool_input": {"role": "Codex Researcher", "prompt": "Check rollout"},
            })
            # spawn_agent returns before sub_rollout exists on disk.
            agent_hooks.handle_hook(str(self.state_dir), "codex", "PostToolUse", {
                "session_id": "root-thread-99", "tool_name": "spawn_agent", "tool_use_id": "sp-99",
                "tool_response": json.dumps({"agent_id": sub_thread}),
            })

            # Later the child rollout is written with multi-turn dialogue and wait_agent finishes.
            self._write_jsonl(sub_rollout, [
                {"timestamp": "2026-12-10T13:00:00Z", "type": "session_meta", "payload": {"id": sub_thread}},
                {"timestamp": "2026-12-10T13:00:01Z", "type": "response_item", "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context>cwd=/repo</environment_context>"}],
                }},
                {"timestamp": "2026-12-10T13:00:02Z", "type": "response_item", "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "Initial task:\nInspect Codex hooks."}],
                }},
                {"timestamp": "2026-12-10T13:00:05Z", "type": "response_item", "payload": {
                    "type": "message", "id": "cm1", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Checked hooks.py.\nFound missing follow-up branch."}],
                }},
                {"timestamp": "2026-12-10T13:00:10Z", "type": "response_item", "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "Follow-up question:\nDoes wait_agent mark done?"}],
                }},
                {"timestamp": "2026-12-10T13:00:15Z", "type": "event_msg", "payload": {
                    "type": "agent_message", "message": "Yes, wait_agent now resolves rollout and marks done.",
                }},
            ])

            agent_hooks.handle_hook(str(self.state_dir), "codex", "PostToolUse", {
                "session_id": "root-thread-99", "tool_name": "wait_agent", "tool_use_id": "wt-99",
                "tool_input": {"ids": [sub_thread]},
                "tool_response": {"status": {sub_thread: {"completed": "Yes, wait_agent now resolves rollout and marks done."}}},
            })

            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-codex-late"),
                provider="codex", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            _, subs, _ = proj._agent_observations()
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0]["state"], "done")
            self.assertEqual(subs[0]["logFile"], str(sub_rollout))

            snap = proj.agent_task_snapshot(proj.open_agent_task(subs[0]["id"]))
            self.assertEqual(snap["command"], "Initial task:\nInspect Codex hooks.")
            codex_followup = next(e for e in snap["events"] if e["kind"] == "message")
            self.assertIn("Does wait_agent mark done?", codex_followup["text"])
            replies = [e["text"] for e in snap["events"] if e["kind"] == "reply"]
            self.assertTrue(any("Found missing follow-up branch." in r for r in replies))
            self.assertTrue(any("wait_agent now resolves rollout" in r for r in replies))

    def test_codex_phantom_commands_and_mcp_helpers_do_not_clog_running(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agent_hooks.handle_hook(str(self.state_dir), "codex", "SessionStart", {
                "session_id": "codex-phantom-1", "cwd": str(self.root),
            })
            # Simulate missed PostToolUse for older synchronous commands.
            state_path, _ = agent_hooks.state_file_for(str(self.state_dir), "codex", self.block_id)
            state = agent_hooks.agy_tasks._read_json(state_path)
            now = agent_hooks.time.time()
            agent_hooks.apply_event(state, "codex", "PreToolUse", {
                "session_id": "codex-phantom-1", "tool_name": "exec_command", "tool_use_id": "exec-old",
                "tool_input": {"command": "tail -5 /tmp/foo.log; date", "cwd": str(self.root)},
            }, now=now - 20.0)
            agent_hooks.apply_event(state, "codex", "PreToolUse", {
                "session_id": "codex-phantom-1", "tool_name": "exec_command", "tool_use_id": "exec-new",
                "tool_input": {"command": "cat /tmp/bar.log", "cwd": str(self.root)},
            }, now=now - 3.0)
            agent_hooks.agy_tasks._write_json(state_path, state)
            # Older synchronous command was auto-retired when newer command arrived.
            self.assertEqual(state["tasks"]["exec-old"]["state"], "done")
            self.assertEqual(state["tasks"]["exec-new"]["state"], "running")

            # Live ps only contains Codex itself + MCP/helper processes; none should match or show up.
            uid = os.getuid()
            ps_out = (
                f"100 1 {uid} 01:00:00 Thu Dec 24 10:00:00 2026 codex resume codex-phantom-1\n"
                f"201 100 {uid} 01:00:00 Thu Dec 24 10:00:00 2026 /Users/u/.codex/packages/standalone/bin/codex-code-mode-host --listen grpc+stdio://\n"
                f"202 100 {uid} 01:00:00 Thu Dec 24 10:00:00 2026 /Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl\n"
                f"203 100 {uid} 01:00:00 Thu Dec 24 10:00:00 2026 node ./mcp/server.bundle.mjs\n"
                f"204 100 {uid} 01:00:00 Thu Dec 24 10:00:00 2026 /Users/u/.local/share/skydive-mcp/.venv/bin/python -IB /Users/u/.local/share/skydive-mcp/src/machome.py\n"
            ).encode("utf-8")
            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-codex-phantom"),
                provider="codex", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, ps_out, b"")):
                tasks, _, errors = proj._agent_observations()
            self.assertEqual(errors, [])
            self.assertEqual(tasks, [])

    def test_codex_subagent_completion_inferred_from_rollout_and_scoped_to_parent(self):
        sessions_dir = self.root / "codex-lifecycle"
        root_id = "01a26a3a-8919-71d1-8111-685195bf3105"
        other_root_id = "01a26a3a-9999-71d1-8111-685195bf9999"
        parent_rollout = sessions_dir / f"rollout-2026-12-24-{root_id}.jsonl"
        self._write_jsonl(parent_rollout, [{"type": "session_meta", "payload": {"id": root_id}}])

        from datetime import datetime, timezone
        now = agent_hooks.time.time()
        old_iso = datetime.fromtimestamp(now - 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        recent_iso = datetime.fromtimestamp(now - 10, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        start_iso = datetime.fromtimestamp(now - 5, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        sub_old = "01a2a874-83d5-7f63-a15b-571b59a5eb8f"
        sub_recent = "01a2abc2-6229-79c2-a9d9-ae88684e2e52"
        sub_active = "01a2abc0-d100-7f12-b144-0d2aeafbcf42"
        sub_foreign = "01a2ffff-0000-7f12-b144-0d2aeafbcfff"

        self._write_jsonl(sessions_dir / f"rollout-2026-12-24-{sub_old}.jsonl", [
            {"timestamp": old_iso, "type": "session_meta", "payload": {"id": sub_old, "parent_thread_id": root_id, "thread_source": "subagent"}},
            {"timestamp": old_iso, "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": old_iso, "type": "event_msg", "payload": {"type": "task_complete"}},
        ])
        self._write_jsonl(sessions_dir / f"rollout-2026-12-24-{sub_recent}.jsonl", [
            {"timestamp": recent_iso, "type": "session_meta", "payload": {"id": sub_recent, "parent_thread_id": root_id, "thread_source": "subagent"}},
            {"timestamp": recent_iso, "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": recent_iso, "type": "event_msg", "payload": {"type": "task_complete"}},
        ])
        self._write_jsonl(sessions_dir / f"rollout-2026-12-24-{sub_active}.jsonl", [
            {"timestamp": old_iso, "type": "session_meta", "payload": {"id": sub_active, "parent_thread_id": root_id, "thread_source": "subagent"}},
            {"timestamp": old_iso, "type": "event_msg", "payload": {"type": "task_complete"}},
            {"timestamp": start_iso, "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": start_iso, "type": "response_item", "payload": {"type": "reasoning", "summary": [{"text": "Working on layout"}]}},
        ])
        self._write_jsonl(sessions_dir / f"rollout-2026-12-24-{sub_foreign}.jsonl", [
            {"timestamp": start_iso, "type": "session_meta", "payload": {"id": sub_foreign, "parent_thread_id": other_root_id, "thread_source": "subagent"}},
            {"timestamp": start_iso, "type": "event_msg", "payload": {"type": "task_started"}},
        ])

        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agent_hooks.handle_hook(str(self.state_dir), "codex", "SessionStart", {
                "session_id": root_id, "transcript_path": str(parent_rollout), "cwd": str(self.root),
            })
            for sid, label in [
                (sub_old, "old-worker"),
                (sub_recent, "recent-worker"),
                (sub_active, "active-worker"),
                (sub_foreign, "foreign-worker"),
            ]:
                agent_hooks.handle_hook(str(self.state_dir), "codex", "SubagentStart", {
                    "session_id": root_id, "agent_id": sid, "label": label,
                    "agent_transcript_path": str(sessions_dir / f"rollout-2026-12-24-{sid}.jsonl"),
                })

            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-codex-lifecycle"),
                provider="codex", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            _, subs, _ = proj._agent_observations()
            by_label = {s["label"]: s for s in subs}
            self.assertNotIn("old-worker", by_label)
            self.assertNotIn("foreign-worker", by_label)
            self.assertEqual(by_label["recent-worker"]["state"], "done")
            self.assertEqual(by_label["active-worker"]["state"], "running")

    def test_subagents_and_running_scoped_to_current_conversation_only(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agent_hooks.handle_hook(str(self.state_dir), "claude", "SessionStart", {
                "session_id": "conv-A", "cwd": str(self.root),
            })
            agent_hooks.handle_hook(str(self.state_dir), "claude", "SubagentStart", {
                "session_id": "conv-A", "agent_id": "sub-A", "label": "Old Subagent",
            })
            agent_hooks.handle_hook(str(self.state_dir), "claude", "PreToolUse", {
                "session_id": "conv-A", "tool_name": "Bash", "tool_use_id": "bg-A",
                "tool_input": {"command": "npm run dev", "run_in_background": True},
            })

            # New conversation starts without SessionStart (directly PreToolUse with new session_id).
            agent_hooks.handle_hook(str(self.state_dir), "claude", "PreToolUse", {
                "session_id": "conv-B", "tool_name": "Bash", "tool_use_id": "bg-B",
                "tool_input": {"command": "pytest -q", "run_in_background": True},
            })

            # Manually inject a stray task tagged with conv-A to verify ProjectState also filters by sessionId.
            state_path, _ = agent_hooks.state_file_for(str(self.state_dir), "claude", self.block_id)
            state = agent_hooks.agy_tasks._read_json(state_path)
            self.assertEqual(state["sessionId"], "conv-B")
            self.assertNotIn("sub-sub-A", state["tasks"])
            self.assertNotIn("bg-A", state["tasks"])
            state["tasks"]["stray-A"] = {
                "id": "claude-stray-a", "sessionId": "conv-A", "kind": "command",
                "label": "stray old command", "command": "sleep 99", "background": True,
                "state": "running", "startedAt": agent_hooks.time.time(),
            }
            agent_hooks.agy_tasks._write_json(state_path, state)

            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-conv-scope"),
                provider="claude", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            tasks, subs, _ = proj._agent_observations()
            self.assertEqual(subs, [])
            self.assertEqual([t["command"] for t in tasks], ["pytest -q"])


if __name__ == "__main__":
    unittest.main()
