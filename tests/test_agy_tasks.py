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

import agy_tasks
import project


class AgyTasksHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rex-agy-tasks-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.conv_id = "11111111-1111-4111-8111-111111111111"
        self.sub_id = "22222222-2222-4222-8222-222222222222"
        self.sub_id_2 = "44444444-4444-4444-8444-444444444444"
        self.block_id = "block:33333333-3333-4333-8333-333333333333"
        self.brain = self.root / "brain"
        self.artifact_dir = self.brain / self.conv_id
        self.transcript = self.artifact_dir / ".system_generated/logs/transcript.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.tasks_dir = self.artifact_dir / ".system_generated/tasks"
        self.tasks_dir.mkdir(parents=True)

    def _append_transcript(self, record, path=None):
        target = path or self.transcript
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _payload(self, extra=None, conv_id=None, artifact_dir=None, transcript=None):
        data = {
            "conversationId": conv_id or self.conv_id,
            "artifactDirectoryPath": str(artifact_dir or self.artifact_dir),
            "transcriptPath": str(transcript or self.transcript),
            "cwd": str(self.root),
        }
        if extra:
            data.update(extra)
        return data

    def test_background_command_tracks_log_and_completes_from_transcript(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())
            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 10,
                "toolCall": {"id": "call-bg", "name": "run_command", "args": {
                    "CommandLine": "npm run dev", "toolSummary": "Start dev server", "WaitMsBeforeAsync": 500,
                }},
            }))
            log_file = self.tasks_dir / "task-10.log"
            log_file.write_text("server listening on :3000\n", encoding="utf-8")
            self._append_transcript({
                "step_index": 10, "type": "GENERIC", "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {self.conv_id}/task-10\n"
                           f"Task logs are available at: file://{log_file}",
            })
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 10,
                "toolCall": {"id": "call-bg", "name": "run_command", "args": {"CommandLine": "npm run dev"}},
            }))

            state_path, _ = agy_tasks.state_file_for(str(self.state_dir), self.block_id)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            task = saved["tasks"]["call-bg"]
            self.assertEqual(task["state"], "running")
            self.assertEqual(task["label"], "Start dev server")
            self.assertEqual(task["logFile"], str(log_file))
            self.assertEqual(task["taskId"], f"{self.conv_id}/task-10")

            project_state = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-state"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(project_state.close)
            uid = os.getuid()
            ps_out = (
                f"100 1 {uid} 10:00 Fri Dec 5 01:00:00 2026 /opt/homebrew/bin/agy\n"
                f"105 100 {uid} 00:05 Fri Dec 5 01:09:55 2026 npm run dev\n"
            ).encode()
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, ps_out, b"")):
                rows, subs, errors = project_state._agent_observations()
                self.assertEqual(errors, [])
                self.assertEqual(subs, [])
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["label"], "Start dev server")
                self.assertEqual(rows[0]["pid"], 105)
                self.assertTrue(rows[0]["stoppable"])
                opened = project_state.open_agent_task(rows[0]["id"])
                snap = project_state.agent_task_snapshot(opened)
                self.assertIn("server listening on :3000", snap["text"])
                self.assertEqual(snap["state"], "running")
                self.assertTrue(snap["stoppable"])

                self._append_transcript({
                    "step_index": 12, "type": "SYSTEM_MESSAGE", "status": "DONE",
                    "content": f'sender={self.conv_id}/task-10 content=Task id "{self.conv_id}/task-10" finished with result:\nCommand exited with code 0.',
                })
                done_snap = project_state.agent_task_snapshot(opened)
                self.assertEqual(done_snap["state"], "done")
                self.assertEqual(done_snap["exitCode"], 0)
                self.assertFalse(done_snap["stoppable"])

    def test_subagent_exposes_structured_progress_prefers_compact_transcript_and_wakes_on_message(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())
            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 2,
                "toolCall": {"id": "call-sync", "name": "run_command", "args": {"CommandLine": "git status"}},
            }))
            self._append_transcript({"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n"})
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 2,
                "toolCall": {"id": "call-sync", "name": "run_command", "args": {"CommandLine": "git status"}},
            }))

            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 3,
                "toolCall": {"id": "call-cron", "name": "schedule", "args": {"CronExpression": "*/5 * * * *", "Prompt": "Check CI"}},
            }))
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 3,
                "toolCall": {"id": "call-cron", "name": "schedule", "args": {"CronExpression": "*/5 * * * *", "Prompt": "Check CI"}},
            }))

            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 4,
                "toolCall": {"id": "call-sub", "name": "invoke_subagent", "args": {
                    "Role": "Codebase Researcher", "TypeName": "research", "Model": "pro", "Prompt": "Inspect hooks",
                }},
            }))
            sub_dir = self.brain / self.sub_id
            sub_transcript = sub_dir / ".system_generated/logs/transcript.jsonl"
            sub_full = sub_dir / ".system_generated/logs/transcript_full.jsonl"
            sub_transcript.parent.mkdir(parents=True)
            sub_full.write_text('{"type":"GENERIC","content":"oversized"}\n', encoding="utf-8")
            self._append_transcript({
                "step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T02:04:56Z",
                "content": "<SYSTEM_MESSAGE>\nThe following system message was injected by a SessionStart hook:\nYou're running in a Rex terminal.\n</SYSTEM_MESSAGE>",
            }, path=sub_transcript)
            self._append_transcript({
                "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T02:04:57Z",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T02:04:55Z sender={self.conv_id} priority=MESSAGE_PRIORITY_HIGH content=Inspect hooks and report findings.\n</SYSTEM_MESSAGE>",
            }, path=sub_transcript)
            self._append_transcript({
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-11T02:05:05Z", "model": "gemini-4-pro",
                "input_tokens": 12000, "cache_read_tokens": 30000, "output_tokens": 450,
                "thinking": "Reading hooks configuration and mapping lifecycle events.",
                "tool_calls": [
                    {"name": "update_steps", "args": {"steps": json.dumps([
                        {"title": "Read hooks.json", "status": "done"},
                        {"title": "Audit PreToolUse flow", "status": "in_progress"},
                        {"title": "Summarize findings", "status": "pending"},
                    ])}},
                    {"name": "read_file", "args": {"Path": "\"/repo/workspace/agy_tasks.py\""}},
                    {"name": "run_command", "args": {"CommandLine": "\"pytest -q\"", "toolSummary": "\"Run hook tests\""}},
                ],
            }, path=sub_transcript)
            self._append_transcript({"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "OK"}, path=sub_transcript)
            self._append_transcript({"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "Showing lines 1-10"}, path=sub_transcript)
            self._append_transcript({
                "step_index": 5, "type": "GENERIC", "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {self.sub_id}/task-5\nTask Description: pytest -q",
            }, path=sub_transcript)
            self._append_transcript({
                "step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-11T02:05:15Z", "model": "gemini-4-pro",
                "content": "Hook tests are running in the background.",
            }, path=sub_transcript)

            self._append_transcript({
                "step_index": 4, "type": "GENERIC", "status": "DONE",
                "content": (
                    "Created the following subagent:\n"
                    f'{{\n  "conversationId": "{self.sub_id}",\n'
                    f'  "logAbsoluteUri": "file://{sub_full}"\n}}'
                ),
            })
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 4,
                "toolCall": {"id": "call-sub", "name": "invoke_subagent", "args": {"Role": "Codebase Researcher"}},
            }))

            # Subagent progress messages mentioning "failed" must NOT prematurely end the subagent.
            self._append_transcript({
                "step_index": 5, "type": "SYSTEM_MESSAGE", "status": "DONE",
                "content": f"[Message] sender={self.sub_id} content=One test failed, retrying now.",
            })

            project_state = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-state-2"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(project_state.close)
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                tasks, subs, _ = project_state._agent_observations()
                self.assertEqual([row["kind"] for row in tasks], ["schedule"])
                self.assertEqual(len(subs), 1)
                sub = subs[0]
                self.assertEqual(sub["label"], "Codebase Researcher")
                self.assertEqual(sub["state"], "running")
                self.assertEqual(sub["detail"], "1/3")
                self.assertEqual(sub["stepsDone"], 1)
                self.assertEqual(sub["stepsTotal"], 3)
                self.assertEqual(sub["model"], "gemini-4-pro")
                self.assertEqual(sub["logFile"], str(sub_transcript))
                self.assertIn("Run hook tests", sub["activity"])
                self.assertIn(sub_transcript, project_state.agy_watch_paths())

                sub_opened = project_state.open_agent_task(sub["id"])
                sub_snap = project_state.agent_task_snapshot(sub_opened)
                self.assertEqual(sub_snap["kind"], "subagent")
                self.assertEqual(sub_snap["model"], "gemini-4-pro")
                self.assertEqual(sub_snap["stepsDone"], 1)
                self.assertEqual(sub_snap["stepsTotal"], 3)
                self.assertEqual(sub_snap["turnCount"], 2)
                self.assertEqual(sub_snap["toolCount"], 3)
                self.assertEqual(sub_snap["command"], "Inspect hooks and report findings.")
                self.assertEqual(len(sub_snap["activeTasks"]), 1)
                self.assertNotIn("Rex terminal", sub_snap["text"])
                self.assertIn("→ read_file  workspace/agy_tasks.py", sub_snap["text"])
                self.assertIn("→ run_command  Run hook tests  [bg task-5]", sub_snap["text"])
                self.assertIn("▸ Hook tests are running in the background.", sub_snap["text"])

            # Background command finishes inside the subagent.
            self._append_transcript({
                "step_index": 7, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T02:05:30Z",
                "content": f'<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T02:05:30Z sender={self.sub_id}/task-5 priority=MESSAGE_PRIORITY_HIGH content=Task id "{self.sub_id}/task-5" finished with result:\nDuration: 15s\nCommand exited with code 0.\n</SYSTEM_MESSAGE>',
            }, path=sub_transcript)
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                updated_snap = project_state.agent_task_snapshot(sub_opened)
                self.assertEqual(updated_snap["activeTasks"], [])
                self.assertIn("✓ Run hook tests (15s, exit 0)", updated_snap["text"])
                self.assertEqual(updated_snap["currentActivity"], "● Audit PreToolUse flow")

            # Subagent Stop hook marks it done (retained for inspection) without clearing root schedule.
            agy_tasks.handle_hook(str(self.state_dir), "Stop", self._payload(
                {"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
                conv_id=self.sub_id, artifact_dir=sub_dir, transcript=sub_full,
            ))
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                tasks, subs, _ = project_state._agent_observations()
                self.assertEqual([row["kind"] for row in tasks], ["schedule"])
                self.assertEqual(len(subs), 1)
                self.assertEqual(subs[0]["state"], "done")
                self.assertEqual(subs[0]["detail"], "done")

            # send_message wakes the completed subagent back to running.
            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 8,
                "toolCall": {"id": "call-msg", "name": "send_message", "args": {
                    "Recipient": self.sub_id, "Message": "Please also check worker.py",
                }},
            }))
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                _, subs, _ = project_state._agent_observations()
                self.assertEqual(subs[0]["state"], "running")

            # Root Stop with fullyIdle=True marks remaining non-daemon items done.
            agy_tasks.handle_hook(str(self.state_dir), "Stop", self._payload({"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}))
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                tasks, subs, _ = project_state._agent_observations()
                self.assertEqual(tasks, [])
                self.assertEqual(subs[0]["state"], "done")

    def test_transcript_fallback_discovery_and_swarm_tracking(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())

            # Subagent launched without PreToolUse hook is discovered from parent transcript.
            sub_dir = self.brain / self.sub_id_2
            sub_transcript = sub_dir / ".system_generated/logs/transcript.jsonl"
            self._append_transcript({
                "step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-flash",
                "tool_calls": [{"name": "read_file", "args": {"Path": "\"README.md\""}}],
            }, path=sub_transcript)
            self._append_transcript({
                "step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [{"name": "invoke_subagent", "args": {
                    "Role": "\"Recovered Researcher\"", "TypeName": "\"research\"", "Model": "\"flash\"", "Prompt": "\"Read README\"",
                }}],
            })
            self._append_transcript({
                "step_index": 10, "type": "GENERIC", "status": "DONE",
                "content": f'Created the following subagent:\n{{"conversationId": "{self.sub_id_2}", "logAbsoluteUri": "file://{sub_transcript}"}}',
            })

            # Swarm add and kill lifecycle.
            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 11,
                "toolCall": {"id": "call-swarm-add", "name": "swarm", "args": {
                    "action": "add", "name": "reviewer", "brief": "Review panel changes", "model": "pro",
                }},
            }))

            project_state = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-state-3"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(project_state.close)
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                _, subs, _ = project_state._agent_observations()
                by_label = {item["label"]: item for item in subs}
                self.assertIn("Recovered Researcher", by_label)
                self.assertIn("reviewer", by_label)
                self.assertEqual(by_label["Recovered Researcher"]["subagentId"], self.sub_id_2)
                self.assertEqual(by_label["reviewer"]["typeName"], "swarm")

            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 12,
                "toolCall": {"id": "call-swarm-kill", "name": "swarm", "args": {"action": "kill", "name": "reviewer"}},
            }))
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                _, subs, _ = project_state._agent_observations()
                by_label = {item["label"]: item for item in subs}
                self.assertEqual(by_label["reviewer"]["state"], "stopped")

    def test_worker_project_slot_opens_and_tails_agent_task_and_subagent(self):
        import worker

        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())
            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 20,
                "toolCall": {"id": "call-tail", "name": "run_command", "args": {"CommandLine": "sleep 5", "toolSummary": "Build watcher", "WaitMsBeforeAsync": 500}},
            }))
            log_file = self.tasks_dir / "task-20.log"
            log_file.write_text("line 1\n", encoding="utf-8")
            self._append_transcript({
                "step_index": 20, "type": "GENERIC", "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {self.conv_id}/task-20\n"
                           f"Task logs are available at: file://{log_file}",
            })
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 20,
                "toolCall": {"id": "call-tail", "name": "run_command", "args": {"CommandLine": "sleep 5"}},
            }))

            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 21,
                "toolCall": {"id": "call-sub-tail", "name": "invoke_subagent", "args": {"Role": "Live Worker", "Prompt": "Do work"}},
            }))
            sub_transcript = self.brain / self.sub_id / ".system_generated/logs/transcript.jsonl"
            self._append_transcript({
                "step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-pro",
                "tool_calls": [{"name": "update_steps", "args": {"steps": json.dumps([
                    {"title": "Step 1", "status": "in_progress"},
                    {"title": "Step 2", "status": "pending"},
                ])}}],
            }, path=sub_transcript)
            self._append_transcript({
                "step_index": 21, "type": "GENERIC", "status": "DONE",
                "content": f'{{"conversationId": "{self.sub_id}", "logAbsoluteUri": "file://{sub_transcript}"}}',
            })
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 21,
                "toolCall": {"id": "call-sub-tail", "name": "invoke_subagent", "args": {"Role": "Live Worker"}},
            }))

            source_root = self.root / "source-root"
            source_root.mkdir(mode=0o700)
            source = {
                "pid": os.getpid(),
                "sessionId": "sess-1",
                "anchor": self.block_id,
                "provider": "agy",
                "main": {"cwd": str(self.root)},
            }
            slot = worker.ProjectSlot(source, source_root, 1, hook_state_dir=str(self.state_dir))
            self.addCleanup(slot.project.close)
            with mock.patch.object(slot.project, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                rows, subs, _ = slot.project._agent_observations()
                self.assertEqual(len(rows), 1)
                self.assertEqual(len(subs), 1)
                task_id = rows[0]["id"]
                opened = slot.execute("open-agent-task", {"id": task_id, "taskToken": 7})
                self.assertEqual(opened["taskToken"], 7)
                self.assertIn("line 1", opened["task"]["text"])
                log_file.write_text("line 1\nline 2\n", encoding="utf-8")
                tailed = slot.execute("task-tail", None)
                self.assertIsNotNone(tailed)
                self.assertIn("line 2", tailed["task"]["text"])

                sub_opened = slot.execute("open-agent-task", {"id": subs[0]["id"], "taskToken": 8})
                self.assertEqual(sub_opened["task"]["stepsDone"], 0)
                self.assertEqual(sub_opened["task"]["stepsTotal"], 2)
                self._append_transcript({
                    "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-pro",
                    "tool_calls": [{"name": "update_steps", "args": {"steps": json.dumps([
                        {"title": "Step 1", "status": "done"},
                        {"title": "Step 2", "status": "in_progress"},
                    ])}}],
                }, path=sub_transcript)
                sub_tailed = slot.execute("task-tail", None)
                self.assertIsNotNone(sub_tailed)
                self.assertEqual(sub_tailed["task"]["stepsDone"], 1)
                self.assertEqual(sub_tailed["task"]["currentActivity"], "● Step 2")

    def test_system_message_preamble_and_pruned_subagent_never_resurrects(self):
        raw = "\n".join([
            json.dumps({
                "step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T04:04:26Z",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
                    "It is provided by the system as important information to pay attention to.\n\n"
                    "<SYSTEM_MESSAGE>\n"
                    f"[Message] timestamp=2026-12-11T04:04:23Z sender={self.conv_id} priority=MESSAGE_PRIORITY_HIGH "
                    "content=Read README first 5 lines.\n"
                    "</SYSTEM_MESSAGE>"
                ),
            }),
            json.dumps({
                "step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-11T04:04:27Z", "model": "gemini-3.5-flash-lite",
                "tool_calls": [{"name": "read_file", "args": {"Path": "\"/repo/README.md\"", "StartLine": "1", "EndLine": "5"}}],
            }),
        ])
        parsed = agy_tasks.parse_subagent_transcript(raw, parent_conv_id=self.conv_id)
        self.assertEqual(parsed["prompt"], "Read README first 5 lines.")
        self.assertEqual(len(parsed["events"]), 1)
        self.assertEqual(parsed["events"][0]["text"], "→ read_file  repo/README.md:1-5")

        # An old finished subagent that replied in the parent transcript and passed retention never resurrects.
        state = {
            "v": 1, "conversationId": self.conv_id, "artifactDir": str(self.artifact_dir),
            "cwd": str(self.root), "fullyIdle": False, "tasks": {},
        }
        old_records = [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-11T04:00:00Z",
                "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "\"Old Sub\"", "TypeName": "\"research\""}}],
            },
            {
                "step_index": 2, "type": "GENERIC", "status": "DONE",
                "created_at": "2026-12-11T04:00:01Z",
                "content": f'Created the following subagent:\n{{"conversationId": "{self.sub_id}"}}',
            },
            {
                "step_index": 3, "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T04:00:05Z",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T04:00:05Z sender={self.sub_id} content=Done\n</SYSTEM_MESSAGE>",
            },
        ]
        later_now = agy_tasks._record_timestamp(old_records[-1], 0) + agy_tasks.FINISHED_RETENTION_SECONDS + 30
        agy_tasks.reconcile_transcript(state, records=old_records, now=later_now)
        self.assertEqual(state["tasks"], {})

    def test_pr_activity_helpers_and_hook_tracking(self):
        # Create two fake git repos inside self.root
        repo_a = self.root / "b2b_agent"
        repo_b = self.root / "my repo"
        (repo_a / ".git").mkdir(parents=True)
        (repo_b / ".git").mkdir(parents=True)
        nested = repo_a / "src" / "main.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("print(1)\n")

        # find_git_root works for existing files, dirs, and non-existent files inside a repo
        self.assertEqual(agy_tasks.find_git_root(str(nested)), os.path.realpath(str(repo_a)))
        self.assertEqual(agy_tasks.find_git_root(str(repo_a / "new" / "file.py")), os.path.realpath(str(repo_a)))
        self.assertEqual(agy_tasks.find_git_root(str(self.root)), "")

        # extract_pr_urls handles direct URLs, GHE URLs, and gh pr -R/--repo before or after number
        urls = agy_tasks.extract_pr_urls(
            "Created https://github.com/org/b2b_agent/pull/88 and "
            "gh pr checks -R git.corp.example.com/team/app 42 && "
            "gh pr comment 99 --repo=org/tenon -b 'lgtm'"
        )
        self.assertEqual(urls, [
            "https://github.com/org/b2b_agent/pull/88",
            "https://git.corp.example.com/team/app/pull/42",
            "https://github.com/org/tenon/pull/99",
        ])

        # extract_command_repo_roots handles cd, pushd, git -C, quotes, and base_cwd
        roots = agy_tasks.extract_command_repo_roots(
            "cd 'my repo' && git -C ../b2b_agent push origin feat/x",
            str(self.root),
        )
        self.assertEqual(roots, [os.path.realpath(str(repo_b)), os.path.realpath(str(repo_a))])

        # File-edit tools and ordinary commands must NOT populate trackedRepos, prRepoModes, or prWakeAt
        state = {"v": 1, "conversationId": self.conv_id, "artifactDir": str(self.artifact_dir), "cwd": str(self.root), "tasks": {}}
        for tool_name, tool_args in (
            ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: b2b_agent/src/main.py\n*** End Patch"}),
            ("edit_file", {"Path": str(repo_a / "src" / "main.py")}),
            ("write_file", {"Path": str(repo_b / "new.txt")}),
            ("run_command", {"CommandLine": "cd b2b_agent && git status && git commit -m 'wip'"}),
            ("run_command", {"CommandLine": "pytest -q"}),
        ):
            self.assertFalse(agy_tasks.record_pr_activity(
                state,
                event="PreToolUse",
                tool_name=tool_name,
                tool_args=tool_args,
                cwd=str(self.root),
                now=100.0,
            ))
            self.assertFalse(agy_tasks.record_pr_activity(
                state,
                event="PostToolUse",
                tool_name=tool_name,
                tool_args=tool_args,
                cwd=str(self.root),
                output_text="On branch feat/x\n",
                now=101.0,
            ))
        self.assertNotIn("trackedRepos", state)
        self.assertNotIn("prRepoModes", state)
        self.assertNotIn("trackedPrs", state)
        self.assertNotIn("prWakeAt", state)

        repo_a_real = os.path.realpath(str(repo_a))
        repo_b_real = os.path.realpath(str(repo_b))

        # git push records trackedRepos with mode "git_push", and sets prWakeAt on successful PostToolUse
        self.assertTrue(agy_tasks.record_pr_activity(
            state,
            event="PreToolUse",
            tool_name="run_command",
            tool_args={"CommandLine": "cd b2b_agent && git push origin feat/x"},
            cwd=str(self.root),
            now=150.0,
        ))
        self.assertEqual(state["trackedRepos"], [repo_a_real])
        self.assertEqual(state["prRepoModes"], {repo_a_real: "git_push"})
        self.assertNotIn("prWakeAt", state)

        # Failed git push with no PR URL must NOT wake prWakeAt
        self.assertFalse(agy_tasks.record_pr_activity(
            state,
            event="PostToolUse",
            tool_name="run_command",
            tool_args={"CommandLine": "cd b2b_agent && git push origin feat/x"},
            cwd=str(self.root),
            output_text="error: failed to push some refs",
            now=155.0,
            failed=True,
        ))
        self.assertNotIn("prWakeAt", state)

        # Successful git push bumps prWakeAt
        self.assertTrue(agy_tasks.record_pr_activity(
            state,
            event="PostToolUse",
            tool_name="run_command",
            tool_args={"CommandLine": "cd b2b_agent && git push origin feat/x"},
            cwd=str(self.root),
            output_text="Everything up-to-date\n",
            now=160.0,
        ))
        self.assertEqual(state["prWakeAt"], 160.0)

        # gh pr create upgrades prRepoModes["git_push"] -> "gh_pr", records trackedPrs, and bumps prWakeAt
        self.assertTrue(agy_tasks.record_pr_activity(
            state,
            event="PostToolUse",
            tool_name="run_command",
            tool_args={"CommandLine": "cd b2b_agent && gh pr create --fill"},
            cwd=str(self.root),
            output_text="https://github.com/org/b2b_agent/pull/88\n",
            now=200.0,
        ))
        self.assertEqual(state["trackedPrs"], ["https://github.com/org/b2b_agent/pull/88"])
        self.assertEqual(state["prRepoModes"][repo_a_real], "gh_pr")
        self.assertEqual(state["prWakeAt"], 200.0)

        # Subsequent git push on same repo must NEVER downgrade "gh_pr" back to "git_push"
        self.assertTrue(agy_tasks.record_pr_activity(
            state,
            event="PostToolUse",
            tool_name="run_command",
            tool_args={"CommandLine": "cd b2b_agent && git push"},
            cwd=str(self.root),
            output_text="ok\n",
            now=210.0,
        ))
        self.assertEqual(state["prRepoModes"][repo_a_real], "gh_pr")
        self.assertEqual(state["prWakeAt"], 210.0)

        # Register subagent: edit_file in subagent does NOT add repo_b; gh pr checks in subagent DOES
        agy_tasks.apply_event(state, "PreToolUse", {
            "conversationId": self.conv_id,
            "artifactDirectoryPath": str(self.artifact_dir),
            "cwd": str(self.root),
            "toolCall": {"id": "sub-call-1", "name": "invoke_subagent", "args": {"Role": "Helper", "TypeName": "self"}},
        }, now=240.0)
        agy_tasks.apply_event(state, "PreToolUse", {
            "conversationId": self.sub_id,
            "artifactDirectoryPath": str(self.root / "brain" / self.sub_id),
            "cwd": str(self.root),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo_b / "a.txt")}},
        }, now=250.0)
        self.assertNotIn(repo_b_real, state["trackedRepos"])

        agy_tasks.apply_event(state, "PostToolUse", {
            "conversationId": self.sub_id,
            "artifactDirectoryPath": str(self.root / "brain" / self.sub_id),
            "cwd": str(repo_a),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "cd '../my repo' && gh pr checks 77 -R org/my-repo"}},
        }, now=260.0)
        self.assertIn(repo_b_real, state["trackedRepos"])
        self.assertEqual(state["prRepoModes"][repo_b_real], "gh_pr")
        self.assertIn("https://github.com/org/my-repo/pull/77", state["trackedPrs"])
        self.assertEqual(state["prWakeAt"], 260.0)

        # Brand-new root SessionStart clears trackedPrs/trackedRepos/prRepoModes/prWakeAt
        new_conv = "99999999-9999-9999-9999-999999999999"
        agy_tasks.apply_event(state, "SessionStart", {
            "conversationId": new_conv,
            "artifactDirectoryPath": str(self.artifact_dir),
            "cwd": str(self.root),
        }, now=300.0)
        self.assertNotIn("trackedPrs", state)
        self.assertNotIn("trackedRepos", state)
        self.assertNotIn("prRepoModes", state)
        self.assertNotIn("prWakeAt", state)

        # reconcile_transcript ignores edit_file/git status and only backfills from gh pr / git push / command outputs
        tx_records = [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": json.dumps(str(repo_b / "a.txt"))}},
                    {"name": "run_command", "args": {"CommandLine": '"cd \'my repo\' && git status"'}},
                    {"name": "run_command", "args": {"CommandLine": '"cd b2b_agent && git push"'}},
                ],
            },
            {
                "step_index": 2, "type": "GENERIC", "status": "DONE",
                "content": "Edited https://github.com/org/ignored/pull/1",
            },
            {
                "step_index": 3, "type": "GENERIC", "status": "DONE",
                "content": "On branch main",
            },
            {
                "step_index": 4, "type": "GENERIC", "status": "DONE",
                "content": "PR created: https://github.com/org/b2b_agent/pull/101",
            },
        ]
        self.assertTrue(agy_tasks.reconcile_transcript(state, records=tx_records, now=310.0))
        self.assertEqual(state["trackedRepos"], [repo_a_real])
        self.assertEqual(state["prRepoModes"], {repo_a_real: "git_push"})
        self.assertEqual(state["trackedPrs"], ["https://github.com/org/b2b_agent/pull/101"])

        # Non-actionable commands (gh pr list, gh pr status, gh api, curl, cat) and gh pr view body URLs must NOT pollute trackedPrs
        clean_state = {"v": 1, "conversationId": new_conv, "artifactDir": str(self.artifact_dir), "cwd": str(self.root), "tasks": {}}
        for cmd, out in (
            ("gh pr list --repo beejmaxx/awesome-rex --state all --limit 5", "https://github.com/beejmaxx/awesome-rex/pull/99\nhttps://github.com/beejmaxx/awesome-rex/pull/98\n"),
            ("gh pr status", "https://github.com/org/other/pull/12\n"),
            ("gh api repos/beejmaxx/awesome-rex/pulls", '{"html_url":"https://github.com/beejmaxx/awesome-rex/pull/70"}'),
            ("curl -fsSI https://github.com/org/other/pull/19", "https://github.com/org/other/pull/19"),
        ):
            self.assertFalse(agy_tasks.record_pr_activity(
                clean_state, event="PostToolUse", tool_name="run_command",
                tool_args={"CommandLine": cmd}, cwd=str(repo_a), output_text=out, now=320.0,
            ))
        self.assertNotIn("trackedPrs", clean_state)
        self.assertNotIn("trackedRepos", clean_state)
        self.assertNotIn("prWakeAt", clean_state)

        # gh pr view stdout mentioning another PR in body/comments must NOT scrape that incidental URL
        self.assertTrue(agy_tasks.record_pr_activity(
            clean_state, event="PostToolUse", tool_name="run_command",
            tool_args={"CommandLine": "cd b2b_agent && gh pr view 88 --repo org/b2b_agent"},
            cwd=str(self.root),
            output_text="See also https://github.com/bedirhangull/rex-plugin-registry/pull/19 for context\n",
            now=330.0,
        ))
        self.assertEqual(clean_state["trackedPrs"], ["https://github.com/org/b2b_agent/pull/88"])

        # reconcile_transcript also ignores gh pr list and gh api outputs
        tx_noisy = [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '"gh pr list --repo beejmaxx/awesome-rex --limit 5"'}},
                    {"name": "run_command", "args": {"CommandLine": '"gh api repos/beejmaxx/awesome-rex/pulls"'}},
                    {"name": "run_command", "args": {"CommandLine": '"gh pr create --repo beejmaxx/awesome-rex --title test"'}},
                ],
            },
            {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "https://github.com/beejmaxx/awesome-rex/pull/99"},
            {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "https://github.com/beejmaxx/awesome-rex/pull/98"},
            {"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "https://github.com/beejmaxx/awesome-rex/pull/100\n"},
        ]
        tx_state = {"v": 1, "conversationId": new_conv, "artifactDir": str(self.artifact_dir), "cwd": str(self.root), "tasks": {}}
        self.assertTrue(agy_tasks.reconcile_transcript(tx_state, records=tx_noisy, now=340.0))
        self.assertEqual(tx_state["trackedPrs"], ["https://github.com/beejmaxx/awesome-rex/pull/100"])

        # Backfill (wake=False) does not rotate older PRs ahead of newer ones and retains >16 PRs
        many_prs = [f"https://github.com/org/repo/pull/{i}" for i in range(1, 22)]
        long_state = {"v": 1, "trackedPrs": list(many_prs)}
        agy_tasks.record_pr_activity(
            long_state, event="PostToolUse", tool_name="run_command",
            tool_args={"CommandLine": "gh pr view https://github.com/org/repo/pull/1"},
            cwd=str(self.root), now=350.0, wake=False,
        )
        self.assertEqual(long_state["trackedPrs"][-1], "https://github.com/org/repo/pull/21")
        self.assertEqual(len(long_state["trackedPrs"]), 21)

    def test_subagent_detail_hydrates_full_transcript_and_preserves_multiturn_conversation(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())
            agy_tasks.handle_hook(str(self.state_dir), "PreToolUse", self._payload({
                "stepIdx": 10,
                "toolCall": {"id": "call-sub-conv", "name": "invoke_subagent", "args": {
                    "Role": "Conversation Auditor", "TypeName": "self", "Prompt": "Short fallback",
                }},
            }))
            sub_dir = self.brain / self.sub_id
            sub_compact = sub_dir / ".system_generated/logs/transcript.jsonl"
            sub_full = sub_dir / ".system_generated/logs/transcript_full.jsonl"
            sub_compact.parent.mkdir(parents=True)

            full_prompt = "Line 1: Audit all hooks.\nLine 2: Report full findings back to parent.\n" + ("Detail " * 60)
            full_thinking = "Thinking paragraph 1.\nThinking paragraph 2 with deeper analysis."
            full_report = "## Summary\n- Fixed send_message extraction\n- Hydrated full transcript\n\nAll checks passed."
            full_followup = "Follow-up from parent:\n1. Please also verify Codex wait_agent.\n2. Confirm Rust tests."

            # Compact transcript has truncated_fields on SYSTEM_MESSAGE and PLANNER_RESPONSE.
            self._append_transcript({
                "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T03:00:00Z", "truncated_fields": ["content"],
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T03:00:00Z sender={self.conv_id} content=Line 1: Audit <truncated 400 bytes>\n</SYSTEM_MESSAGE>",
            }, path=sub_compact)
            self._append_transcript({
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-11T03:00:05Z", "model": "gemini-4-pro",
                "truncated_fields": ["thinking", "tool_calls"],
                "thinking": "Thinking paragraph 1. <truncated 100 bytes>",
                "tool_calls": [
                    {"name": "send_message", "args": {"Recipient": json.dumps(self.conv_id), "Message": '"## Summary <truncated 99 bytes>"'}},
                    {"name": "run_command", "args": {"CommandLine": '"pytest -q"', "toolSummary": '"Run unit tests"'}},
                ],
                "content": "Initial status update.",
            }, path=sub_compact)
            self._append_transcript({"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "Message sent."}, path=sub_compact)
            self._append_transcript({"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n"}, path=sub_compact)
            self._append_transcript({
                "step_index": 5, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T03:01:00Z", "truncated_fields": ["content"],
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T03:01:00Z sender={self.conv_id} content=Follow-up <truncated 80 bytes>\n</SYSTEM_MESSAGE>",
            }, path=sub_compact)

            # Full transcript holds untruncated records plus a huge GENERIC record that must be skipped.
            self._append_transcript({
                "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T03:00:00Z",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T03:00:00Z sender={self.conv_id} content={full_prompt}\n</SYSTEM_MESSAGE>",
            }, path=sub_full)
            self._append_transcript({
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-11T03:00:05Z", "model": "gemini-4-pro",
                "thinking": full_thinking,
                "tool_calls": [
                    {"name": "send_message", "args": {"Recipient": json.dumps(self.conv_id), "Message": json.dumps(full_report)}},
                    {"name": "run_command", "args": {"CommandLine": '"pytest -q"', "toolSummary": '"Run unit tests"'}},
                ],
                "content": "Initial status update.",
            }, path=sub_full)
            self._append_transcript({"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "X" * 50000}, path=sub_full)
            self._append_transcript({
                "step_index": 5, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "created_at": "2026-12-11T03:01:00Z",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-11T03:01:00Z sender={self.conv_id} content={full_followup}\n</SYSTEM_MESSAGE>",
            }, path=sub_full)

            self._append_transcript({
                "step_index": 10, "type": "GENERIC", "status": "DONE",
                "content": f'{{"conversationId": "{self.sub_id}", "logAbsoluteUri": "file://{sub_full}"}}',
            })
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 10,
                "toolCall": {"id": "call-sub-conv", "name": "invoke_subagent", "args": {"Role": "Conversation Auditor"}},
            }))

            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-conv"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                _, subs, _ = proj._agent_observations()
                self.assertEqual(len(subs), 1)
                # List mode uses compact transcript without hydrating full file.
                self.assertIn("<truncated 400 bytes>", subs[0]["command"])

                # Detail snapshot hydrates truncated conversation records and extracts full send_message report.
                opened = proj.open_agent_task(subs[0]["id"])
                snap = proj.agent_task_snapshot(opened)
                self.assertIn("Line 2: Report full findings back to parent.", snap["command"])
                self.assertNotIn("<truncated", snap["command"])

                kinds = [ev["kind"] for ev in snap["events"]]
                self.assertIn("thinking", kinds)
                self.assertIn("report", kinds)
                self.assertIn("tool", kinds)
                self.assertIn("reply", kinds)
                self.assertIn("message", kinds)

                thinking_ev = next(ev for ev in snap["events"] if ev["kind"] == "thinking")
                self.assertIn("Thinking paragraph 2 with deeper analysis.", thinking_ev["text"])
                report_ev = next(ev for ev in snap["events"] if ev["kind"] == "report")
                self.assertEqual(report_ev.get("target"), "Parent")
                self.assertIn("Fixed send_message extraction", report_ev["text"])
                self.assertIn("All checks passed.", report_ev["text"])
                tool_ev = next(ev for ev in snap["events"] if ev["kind"] == "tool")
                self.assertIn("→ run_command  Run unit tests  ✓", tool_ev["text"])
                followup_ev = next(ev for ev in snap["events"] if ev["kind"] == "message")
                self.assertIn("2. Confirm Rust tests.", followup_ev["text"])

    def test_stale_orphaned_background_commands_without_live_pid_are_filtered(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())
            state_path, _ = agy_tasks.state_file_for(str(self.state_dir), self.block_id)
            state = agy_tasks._read_json(state_path)
            now = agy_tasks.time.time()

            stale_log = self.root / "stale-bg.log"
            stale_log.write_text("old output\n", encoding="utf-8")
            os.utime(stale_log, (now - 3600, now - 3600))

            fresh_log = self.root / "fresh-bg.log"
            fresh_log.write_text("active output\n", encoding="utf-8")
            os.utime(fresh_log, (now - 5, now - 5))

            state["tasks"] = {
                "dead-bg": {
                    "id": "agy-dead-bg", "kind": "command", "label": "Start Stage stack",
                    "command": "node start-stage.mjs", "cwd": str(self.root),
                    "logFile": str(stale_log), "background": True, "state": "running",
                    "startedAt": now - 3600,
                },
                "active-log-bg": {
                    "id": "agy-active-log-bg", "kind": "command", "label": "Active log task",
                    "command": "node active-log.mjs", "cwd": str(self.root),
                    "logFile": str(fresh_log), "background": True, "state": "running",
                    "startedAt": now - 300,
                },
                "live-pid-bg": {
                    "id": "agy-live-pid-bg", "kind": "command", "label": "Live daemon",
                    "command": "node live-daemon.mjs", "cwd": str(self.root),
                    "logFile": str(stale_log), "background": True, "state": "running",
                    "startedAt": now - 7200,
                },
            }
            agy_tasks._write_json(state_path, state)

            uid = os.getuid()
            ps_out = (
                f"100 1 {uid} 02:00:00 Thu Dec 24 08:00:00 2026 /opt/homebrew/bin/agy\n"
                f"250 100 {uid} 02:00:00 Thu Dec 24 08:00:00 2026 node live-daemon.mjs\n"
            ).encode("utf-8")
            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-stale-bg"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, ps_out, b"")):
                tasks, _, errors = proj._agent_observations()
            self.assertEqual(errors, [])
            labels = {t["label"] for t in tasks}
            self.assertNotIn("Start Stage stack", labels)
            self.assertIn("Active log task", labels)
            self.assertIn("Live daemon", labels)

    def test_one_shot_schedule_timers_retire_on_fire_or_expiry_and_mcp_proxy_is_filtered(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": self.block_id}):
            agy_tasks.handle_hook(str(self.state_dir), "SessionStart", self._payload())
            state_path, _ = agy_tasks.state_file_for(str(self.state_dir), self.block_id)
            state = agy_tasks._read_json(state_path)
            now = agy_tasks.time.time()

            # 1. Fired one-shot timer (Chinese prompt without English "finished" keyword).
            # 2. Expired one-shot timer (fired before transcript tail window).
            # 3. Active one-shot timer (still ticking).
            state["tasks"] = {
                "timer-fired": {
                    "id": "agy-timer-fired", "kind": "schedule", "taskId": f"{self.conv_id}/task-10",
                    "label": "timer 90s · 检查完成状态", "durationSeconds": 90, "cron": "",
                    "isDaemon": False, "state": "running", "startedAt": now - 40,
                },
                "timer-expired": {
                    "id": "agy-timer-expired", "kind": "schedule", "taskId": f"{self.conv_id}/task-11",
                    "label": "timer 45s · 过期检查", "durationSeconds": 45, "cron": "",
                    "isDaemon": False, "state": "running", "startedAt": now - 300,
                },
                "timer-active": {
                    "id": "agy-timer-active", "kind": "schedule", "taskId": f"{self.conv_id}/task-12",
                    "label": "timer 90s · 仍在倒计时", "durationSeconds": 90, "cron": "",
                    "isDaemon": False, "state": "running", "startedAt": now - 10,
                },
                "timer-cond-cancelled": {
                    "id": "agy-timer-cond", "kind": "schedule", "taskId": f"{self.conv_id}/task-13",
                    "label": "timer 120s · 条件取消", "durationSeconds": 120, "cron": "",
                    "timerCondition": "any", "isDaemon": False, "state": "running", "startedAt": now - 50,
                },
            }
            records = [{
                "step_index": 20, "type": "SYSTEM_MESSAGE", "status": "DONE",
                "content": f"<SYSTEM_MESSAGE>\n[Message] sender={self.conv_id}/task-10 content=检查 carbon.done 是否已完成\n</SYSTEM_MESSAGE>",
            }]
            self.assertTrue(agy_tasks.reconcile_transcript(state, records=records, now=now))
            self.assertEqual(state["tasks"]["timer-fired"]["state"], "done")
            self.assertEqual(state["tasks"]["timer-expired"]["state"], "done")
            self.assertEqual(state["tasks"]["timer-cond-cancelled"]["state"], "stopped")
            self.assertEqual(state["tasks"]["timer-active"]["state"], "running")

            agy_tasks._write_json(state_path, state)
            uid = os.getuid()
            ps_out = (
                f"100 1 {uid} 10:00:00 Tue Dec 29 01:00:00 2026 /opt/homebrew/bin/agy\n"
                f"1526 100 {uid} 10:00:00 Tue Dec 29 01:00:00 2026 /Users/u/.nvm/versions/node/v22/bin/node /Users/u/.openviking/agent-integrations/antigravity/servers/mcp-proxy.mjs\n"
                f"1527 100 {uid} 10:00:00 Tue Dec 29 01:00:00 2026 /usr/local/bin/node /opt/tools/custom-mcp-bridge.js\n"
            ).encode("utf-8")
            proj = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-timers"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(proj.close)
            with mock.patch.object(proj, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, ps_out, b"")):
                tasks, _, errors = proj._agent_observations()
            self.assertEqual(errors, [])
            self.assertEqual([t["label"] for t in tasks], ["timer 90s · 仍在倒计时"])
            self.assertTrue(tasks[0]["detail"].startswith("timer "))


if __name__ == "__main__":
    unittest.main()
