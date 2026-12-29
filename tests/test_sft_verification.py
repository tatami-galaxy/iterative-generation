"""Regression tests for regrading previously accepted DeepMath SFT traces."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from expts.sft.config import DataConfig
from expts.sft.data import load_sft_datasets
from expts.sft_data.verify_sft_dataset import rejection_reason


def trace(sample_id, final):
    """An older trace whose original verifier accepted the answer."""
    return {
        "source": "deepmath",
        "sample_id": sample_id,
        "drafts": [{"content": r"\boxed{4}"}, {"content": final}],
        "final_response": final,
        "metadata": {"final_answer": "4"},
        "answer_match": True,
        "sft_valid": True,
    }


class SFTVerificationTests(unittest.TestCase):
    def test_regrade_only_last_draft(self):
        self.assertEqual(rejection_reason(trace("a", "$4$")), "no_box")
        self.assertEqual(rejection_reason(trace("b", r"\boxed{5}")), "boxed_verification_failed")
        self.assertIsNone(rejection_reason(trace("c", r"\boxed{4}")))
        self.assertIsNone(rejection_reason({"source": "writing"}))

    def test_filter_before_sample_limit_and_preserve_holdout_on_resume(self):
        records = [
            trace("a", "$4$"), trace("b", r"\boxed{4}"),
            trace("c", r"\boxed{5}"), trace("d", r"\boxed{4}"),
        ]
        split = {"train_ids": ["a", "b"], "val_ids": ["c", "d"]}
        tokenizer = Mock()
        tokenizer.encode.return_value = [1]

        # Inspect the exact rows sent to tokenization without loading a model.
        def ids_only(rows, *args):
            return [r["sample_id"] for r in rows], {"num_examples": len(rows)}

        with TemporaryDirectory() as tmp, patch("expts.sft.data._tokenize_split", ids_only):
            data = Path(tmp) / "data.jsonl"
            data.write_text("".join(json.dumps(r) + "\n" for r in records))
            manifest = Path(tmp) / "split_manifest.json"
            manifest.write_text(json.dumps(split))
            cfg = DataConfig(data_path=str(data), split_manifest=str(manifest), max_train_samples=1)
            train, val, saved, stats = load_sft_datasets(cfg, tokenizer, 12800)
            self.assertEqual((train, val), (["b"], ["d"]))
            self.assertEqual(saved, {"train_ids": ["b"], "val_ids": ["c", "d"]})
            self.assertEqual(stats["excluded_by_verifier"], 2)

            manifest.write_text(json.dumps(saved))
            self.assertEqual(load_sft_datasets(cfg, tokenizer, 12800), (train, val, saved, stats))
