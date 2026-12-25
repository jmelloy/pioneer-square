"""Run with: python -m unittest discover -s scripts -p 'test_render_compaction_diff.py'."""

import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from render_compaction_diff import load_calls, render


class CompactionDiffTests(unittest.TestCase):
    def setUp(self):
        self.call = {
            "id": "42",
            "conversation_id": 1864,
            "source": {
                "prior_summary": None,
                "new_source": [{"id": 100, "role": "user", "content": "<script>bad()</script>"}],
            },
            "summary": {
                "goals": [{"text": "Keep <evidence>", "source_ids": [100, 99]}],
            },
            "summary_text": "a small summary",
        }

    def test_sources_and_citations_are_linked_without_executing_source_html(self):
        page = render([self.call])
        self.assertIn('id="turn-100"', page)
        self.assertIn('href="#turn-100"', page)
        self.assertIn("#99 (not exported)", page)
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", page)
        self.assertNotIn("<script>bad()</script>", page)
        self.assertIn("Keep &lt;evidence&gt;", page)
        self.assertIn("not proof of a published checkpoint", page)

    def test_conflicting_source_is_rejected(self):
        other = dict(
            self.call, source={"new_source": [{"id": 100, "role": "user", "content": "changed"}]}
        )
        with self.assertRaisesRegex(ValueError, "Conflicting source"):
            render([self.call, other])

    def test_independent_windows_render_together(self):
        other = json.loads(json.dumps(self.call))
        other["id"] = "43"
        other["source"]["new_source"][0]["id"] = 101
        other["source"]["new_source"][0]["content"] = "next hour"
        other["source"]["new_source"][0]["created_at"] = "2026-12-25T02:00:00+00:00"
        other["summary"]["goals"][0]["source_ids"] = [101]
        page = render([self.call, other])
        self.assertEqual(page.count('class="summary"'), 2)
        self.assertIn('href="#turn-101"', page)
        self.assertIn("Exported source #101–#101", page)
        self.assertIn("2026-12-25T02:00:00+00:00", page)

    def test_rolling_call_replaces_earlier_candidate(self):
        other = json.loads(json.dumps(self.call))
        other["id"] = "43"
        other["source"]["prior_summary"] = self.call["summary"]
        other["source"]["new_source"][0]["id"] = 101
        other["summary"]["goals"][0]["source_ids"] = [100, 101]
        page = render([self.call, other])
        self.assertEqual(page.count('class="summary"'), 1)
        self.assertIn("Call #42 · 1 new messages</summary>", page)

    def test_extended_sparse_window_replaces_earlier_candidate(self):
        other = json.loads(json.dumps(self.call))
        other["id"] = "43"
        other["source"]["new_source"].append({"id": 101, "role": "user", "content": "next hour"})
        page = render([self.call, other])
        self.assertEqual(page.count('class="summary"'), 1)
        self.assertIn("Call #43 · 2 new messages</h3>", page)

    def test_partially_overlapping_independent_windows_are_rejected(self):
        first = json.loads(json.dumps(self.call))
        first["source"]["new_source"].append({"id": 101, "role": "user", "content": "next hour"})
        other = json.loads(json.dumps(first))
        other["id"] = "43"
        other["source"]["new_source"].pop(0)
        other["source"]["new_source"].append({"id": 102, "role": "user", "content": "later"})
        with self.assertRaisesRegex(ValueError, "overlapping source ranges"):
            render([first, other])

    def test_repeated_candidate_does_not_duplicate_summary(self):
        other = dict(self.call, id="43")
        page = render([self.call, other])
        self.assertEqual(page.count('class="summary"'), 1)
        self.assertIn("Call #43 · 1 new messages</h3>", page)

    def test_cli_reads_gzip_and_replaces_output_with_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "42"
            folder.mkdir()
            request = {
                "conversation_id": 1864,
                "system": "Compress historical conversation evidence",
                "messages": [{"content": json.dumps(self.call["source"])}],
            }
            response = {
                "stop_reason": "end_turn",
                "content": [{"text": json.dumps(self.call["summary"])}],
            }
            for kind, payload in [("request", request), ("response", response)]:
                (folder / f"{kind}.json.gz").write_bytes(
                    gzip.compress(json.dumps(payload).encode())
                )
            output = root / "report.html"
            output.write_text("old output")
            output.chmod(0o644)
            previous_umask = os.umask(0o022)
            try:
                subprocess.run(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("render_compaction_diff.py")),
                        str(root),
                        str(output),
                    ],
                    check=True,
                    capture_output=True,
                )
            finally:
                os.umask(previous_umask)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertIn('id="turn-100"', output.read_text())

    def test_load_rejects_mixed_conversations(self):
        with tempfile.TemporaryDirectory() as directory:
            for call_id, conversation_id in [(42, 1864), (43, 1955)]:
                folder = Path(directory) / str(call_id)
                folder.mkdir()
                request = {
                    "conversation_id": conversation_id,
                    "system": "Compress historical conversation evidence",
                    "messages": [{"content": json.dumps(self.call["source"])}],
                }
                response = {
                    "stop_reason": "end_turn",
                    "content": [{"text": json.dumps(self.call["summary"])}],
                }
                (folder / "request.json").write_text(json.dumps(request))
                (folder / "response.json").write_text(json.dumps(response))
            with self.assertRaisesRegex(ValueError, "one conversation"):
                load_calls(Path(directory))


if __name__ == "__main__":
    unittest.main()
