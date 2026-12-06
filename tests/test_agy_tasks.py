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
        self.block_id = "block:33333333-3333-4333-8333-333333333333"
        self.brain = self.root / "brain"
        self.artifact_dir = self.brain / self.conv_id
        self.transcript = self.artifact_dir / ".system_generated/logs/transcript.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.tasks_dir = self.artifact_dir / ".system_generated/tasks"
        self.tasks_dir.mkdir(parents=True)

    def _append_transcript(self, record):
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")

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
                rows, errors = project_state._agent_tasks()
                self.assertEqual(errors, [])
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

    def test_sync_command_finishes_cleanly_while_schedule_and_subagent_stay_visible(self):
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
                "toolCall": {"id": "call-sub", "name": "invoke_subagent", "args": {"Role": "Codebase Researcher", "TypeName": "research", "Prompt": "Inspect hooks"}},
            }))
            sub_dir = self.brain / self.sub_id
            sub_transcript = sub_dir / ".system_generated/logs/transcript.jsonl"
            sub_transcript.parent.mkdir(parents=True)
            sub_transcript.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": "hooks.md"}}]}) + "\n",
                encoding="utf-8",
            )
            self._append_transcript({"step_index": 4, "type": "GENERIC", "status": "DONE", "content": f"Launched subagent conversationId: {self.sub_id}"})
            agy_tasks.handle_hook(str(self.state_dir), "PostToolUse", self._payload({
                "stepIdx": 4,
                "toolCall": {"id": "call-sub", "name": "invoke_subagent", "args": {"Role": "Codebase Researcher"}},
            }))

            project_state = project.ProjectState(
                str(self.root), 100, str(self.root / "proj-state-2"),
                provider="agy", anchor=self.block_id, hook_state_dir=str(self.state_dir),
            )
            self.addCleanup(project_state.close)
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                rows, _ = project_state._agent_tasks()
                by_kind = {row["kind"]: row for row in rows}
                self.assertEqual(set(by_kind), {"schedule", "subagent"})
                self.assertEqual(by_kind["schedule"]["detail"], "cron")
                self.assertEqual(by_kind["subagent"]["detail"], "agent")
                sub_opened = project_state.open_agent_task(by_kind["subagent"]["id"])
                sub_snap = project_state.agent_task_snapshot(sub_opened)
                self.assertIn("→ read_file (hooks.md)", sub_snap["text"])

            # Subagent Stop hook closes only the subagent task without resetting the root conversation.
            agy_tasks.handle_hook(str(self.state_dir), "Stop", self._payload(
                {"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
                conv_id=self.sub_id, artifact_dir=sub_dir, transcript=sub_transcript,
            ))
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                rows, _ = project_state._agent_tasks()
                self.assertEqual([row["kind"] for row in rows], ["schedule"])

            # Root Stop with fullyIdle=True clears remaining non-daemon running tasks.
            agy_tasks.handle_hook(str(self.state_dir), "Stop", self._payload({"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}))
            with mock.patch.object(project_state, "_run", return_value=subprocess.CompletedProcess(["ps"], 0, b"", b"")):
                rows, _ = project_state._agent_tasks()
                self.assertEqual(rows, [])

    def test_worker_project_slot_opens_and_tails_agent_task(self):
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
                rows, _ = slot.project._agent_tasks()
                self.assertEqual(len(rows), 1)
                task_id = rows[0]["id"]
                opened = slot.execute("open-agent-task", {"id": task_id, "taskToken": 7})
                self.assertEqual(opened["taskToken"], 7)
                self.assertIn("line 1", opened["task"]["text"])
                log_file.write_text("line 1\nline 2\n", encoding="utf-8")
                tailed = slot.execute("task-tail", None)
                self.assertIsNotNone(tailed)
                self.assertIn("line 2", tailed["task"]["text"])


if __name__ == "__main__":
    unittest.main()
