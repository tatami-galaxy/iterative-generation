"""Check the inspection report without starting vLLM."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from expts.eval import inspect_drafts
from expts.sft.eval import EvalConfig


class InspectionReportTests(unittest.TestCase):
    def test_keeps_reasoning_and_unsynced_tail_in_order(self):
        record = {
            "drafts": [{"content": "first", "words": 1}, {"content": "second", "words": 1}],
            "assistant_trace": (
                "<think>start<draft>first</draft>\n<file_sync>response.txt updated (version 1, 1 words).</file_sync>\n"
                "revise</draft>stray<draft>second</draft>\n<file_sync>response.txt updated (version 2, 1 words).</file_sync>\n"
                "still thinking<draft>unfinished"
            ),
        }
        md = inspect_drafts.render_trace(record)
        self.assertEqual(md.count("### Draft "), 2)
        self.assertEqual(md.count(" · scored"), 1)
        parts = ["<think>start", "<draft>first", "revise</draft>stray", "<draft>second", "still thinking<draft>unfinished"]
        positions = [md.index(part) for part in parts]
        self.assertEqual(positions, sorted(positions))

    def test_replaces_one_report_even_without_a_synced_draft(self):
        cfg = EvalConfig(model_dir="/runs/my-model/final", num_samples=1)
        summary = {"config": asdict(cfg), "math_pass_on_draft": 0, "math_pass_on_draft_pct": 0.0}
        record = {
            "sample_id": "deepmath_1", "question": "2 + 2?", "ground_truth": "4",
            "math_on_draft": False, "clean_done": False, "hit_budget": True,
            "drafts": [], "draft_word_traj": [], "total_gen_tokens": 100,
            "assistant_trace": "<think>\n```python\n2 + 2\n```",
        }
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "deepmath_drafts.md"
            report.write_text("old run")
            with (
                patch.object(inspect_drafts, "REPORT", report),
                patch.object(inspect_drafts, "parse_config", return_value=cfg),
                patch.object(inspect_drafts, "evaluate", return_value=(summary, [record])),
            ):
                inspect_drafts.main()
            self.assertEqual(list(Path(tmp).iterdir()), [report])
            md = report.read_text()
            self.assertNotIn("old run", md)
            self.assertIn("my-model/final", md)
            self.assertIn("0/1 (0.0%)", md)
            self.assertIn("````text\n" + record["assistant_trace"] + "\n````", md)
