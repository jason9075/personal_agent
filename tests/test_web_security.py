from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import create_autospec, patch

from fastapi.testclient import TestClient

from src.bot.schedule_db import ensure_db
from src.bot.scheduler import FinanceScheduler
from src.bot.workflow_db import ensure_workflow_db
from src.web.app import create_app


class WebSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp_dir)
        node_dir = self.root / "nodes" / "example"
        node_dir.mkdir(parents=True)
        (node_dir / "run.py").write_text("# node executor", encoding="utf-8")
        (node_dir / "node.md").write_text("Node prompt", encoding="utf-8")
        outside_file = self.root / "outside.txt"
        outside_file.write_text("Outside preview root", encoding="utf-8")
        (node_dir / "post_hook.py").symlink_to(outside_file)

        self.enterContext(patch("src.web.app._REPO_ROOT", self.root))
        workflow_db = self.root / "workflow.sqlite3"
        schedule_db = self.root / "schedule.sqlite3"
        ensure_workflow_db(workflow_db)
        ensure_db(schedule_db)
        self.scheduler = create_autospec(FinanceScheduler, instance=True)
        app = create_app(workflow_db, schedule_db, scheduler=self.scheduler)
        self.client = self.enterContext(TestClient(app, base_url="http://localhost:8765"))

    def test_preview_reads_contained_files_and_skips_outside_hooks(self) -> None:
        response = self.client.post(
            "/api/node-details-preview",
            json={
                "executor_path": str(self.root / "nodes/example/run.py"),
                "node_prompt_path": "nodes/example/node.md",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["execution_code"]["run"], "# node executor")
        self.assertEqual(response.json()["execution_code"]["post_hook"], "(none)")
        self.assertEqual(response.json()["node_prompt"], "Node prompt")

    def test_preview_rejects_paths_outside_nodes(self) -> None:
        response = self.client.post(
            "/api/node-details-preview",
            json={
                "executor_path": "nodes/../outside.txt",
                "pre_hook_path": str(self.root / "outside.txt"),
                "post_hook_path": "nodes/example/post_hook.py",
                "node_prompt_path": "outside.txt",
            },
        )
        self.assertEqual(response.status_code, 200)
        for result in response.json()["execution_code"].values():
            self.assertIn("must resolve inside nodes/", result)
        self.assertIn("must resolve inside nodes/", response.json()["node_prompt"])

    def test_node_update_rejects_paths_outside_nodes(self) -> None:
        response = self.client.put(
            "/api/nodes/example",
            json={"executor_path": "nodes/example/post_hook.py"},
        )
        self.assertEqual(response.status_code, 422)

    def test_job_run_checks_host_and_browser_origin(self) -> None:
        run_url = "/api/schedule/jobs/1/run"
        for headers, status in (
            ({"Host": "example.test"}, 400),
            ({"Origin": "https://example.test"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.post(run_url, headers=headers).status_code, status)
        self.scheduler.run_job_now.assert_not_awaited()

        response = self.client.post(run_url, headers={"Origin": "http://localhost:8765"})
        self.assertEqual(response.status_code, 200)
        self.scheduler.run_job_now.assert_awaited_once_with(1)
