"""Exercise rejection without loading a model or starting a web server."""
import ast
import logging
import math
import unittest
from pathlib import Path
from types import SimpleNamespace

source = Path(__file__).parent / "asr/server.py"
function = next(node for node in ast.parse(source.read_text()).body
                if isinstance(node, ast.FunctionDef) and node.name == "reliable_text")
namespace = {"math": math, "logging": logging}
exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
reliable_text = namespace["reliable_text"]

def segment(text, **overrides):
    values = dict(text=text, avg_logprob=-0.2, no_speech_prob=0.02, compression_ratio=1.1)
    values.update(overrides)
    return SimpleNamespace(**values)

class ReliabilityTests(unittest.TestCase):
    def test_valid_and_silent(self):
        self.assertEqual(reliable_text([segment("講個笑話")]), "講個笑話")
        self.assertEqual(reliable_text([]), "")
        self.assertEqual(reliable_text([segment("講個笑話", avg_logprob=-1.4, no_speech_prob=0.0)]), "講個笑話")

    def test_uncertainty_rejects_entire_utterance_including_negation(self):
        for metric in [dict(avg_logprob=-1.2, no_speech_prob=0.9),
                       dict(compression_ratio=3.2), dict(avg_logprob=float("nan"))]:
            self.assertEqual(reliable_text([segment("不要", **metric), segment("開大燈")]), "")

if __name__ == "__main__":
    unittest.main()
