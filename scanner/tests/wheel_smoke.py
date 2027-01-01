"""Run this test in a clean environment after installing the scanner wheel."""

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from menhir_scanner import preview
from menhir_scanner.__main__ import main
from menhir_scanner.snapshot.observation import decode_observation, observation_contract
from menhir_scanner.snapshot.upload_client import ObservationUploader


class InstalledScannerTest(unittest.TestCase):
    def test_lean_theorem_in_installed_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "Example.lean").write_text(
                "theorem wheelExample : True := by trivial\n", encoding="utf-8"
            )
            data = decode_observation(preview(root))
        (symbol,) = data["symbols"]
        self.assertEqual(symbol[:4], ["Example.lean", "wheelExample", "", "theorem"])

    def test_explicit_staging_only(self) -> None:
        env = {
            "MENHIR_BACKEND_URL": "https://example.invalid",
            "MENHIR_OPERATOR_KEY": "private-key",
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, env):
            root = Path(folder)
            (root / "app.py").write_text("def f(): pass\n", encoding="utf-8")
            payload = preview(root)
            begin = {
                "observation_schema": 1,
                "upload_id": "receipt-1",
                "chunk_bytes": 1024,
                "total_chunks": 1,
            }
            args = ["menhir_scanner", folder, "--send-observation", "sample"]
            with (
                patch.object(sys, "argv", args),
                patch.object(sys, "stdout", io.StringIO()) as output,
                patch.object(
                    ObservationUploader,
                    "_call",
                    side_effect=[
                        begin,
                        {},
                        {"state": "VALIDATED"},
                        {"applied": True, "outcome": "written", "project_id": "p-1"},
                    ],
                ) as call,
            ):
                main()
                self.assertIn("receipt-1", output.getvalue())
                self.assertIn(
                    "Applied observation: written (project p-1, scan generation unknown)",
                    output.getvalue(),
                )
                self.assertNotIn("private-key", output.getvalue())
                self.assertEqual(
                    [item.args[0] for item in call.call_args_list],
                    [
                        "begin_project_observation",
                        "put_project_observation_chunk",
                        "get_project_observation_status",
                        "apply_project_observation",
                    ],
                )
                self.assertEqual(
                    call.call_args_list[0].args[1]["project_key"], "sample"
                )
                self.assertEqual(
                    call.call_args_list[0].args[1]["root_path"], str(root.resolve())
                )
                self.assertEqual(
                    call.call_args_list[3].args[1], {"upload_id": "receipt-1"}
                )
                contract = observation_contract()
                begin_args = call.call_args_list[0].args[1]
                self.assertEqual(begin_args["schema"], contract["schema"])
                self.assertEqual(begin_args["scanner"], contract["scanner"])
                self.assertEqual(begin_args["policy"], contract["policy"])
                self.assertEqual(begin_args["languages"], contract["languages"])
                self.assertEqual(
                    base64.b64decode(call.call_args_list[1].args[1]["data_b64"]),
                    payload,
                )
                call.reset_mock()
                os.environ.pop("MENHIR_OPERATOR_KEY")
                with self.assertRaisesRegex(SystemExit, "MENHIR_OPERATOR_KEY"):
                    main()
                call.assert_not_called()

    def test_agent_key_alone_is_accepted(self) -> None:
        env = {
            "MENHIR_BACKEND_URL": "https://example.invalid",
            "MENHIR_AGENT_KEY": "agent-private-key",
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, env):
            os.environ.pop("MENHIR_OPERATOR_KEY", None)
            (Path(folder) / "app.py").write_text("def f(): pass\n", encoding="utf-8")
            begin = {
                "observation_schema": 1,
                "upload_id": "receipt-2",
                "chunk_bytes": 1024,
                "total_chunks": 1,
            }
            args = ["menhir_scanner", folder, "--send-observation", "sample"]
            with (
                patch.object(sys, "argv", args),
                patch.object(sys, "stdout", io.StringIO()) as output,
                patch.object(
                    ObservationUploader,
                    "_call",
                    side_effect=[
                        begin,
                        {},
                        {"state": "VALIDATED"},
                        {"applied": True, "outcome": "written", "project_id": "p-2"},
                    ],
                ) as call,
            ):
                main()
                self.assertIn(
                    "Applied observation: written (project p-2, scan generation unknown)",
                    output.getvalue(),
                )
                self.assertNotIn("agent-private-key", output.getvalue())
                self.assertEqual(call.call_count, 4)

    def test_expected_observation_matches_when_configured(self) -> None:
        expected_path = os.environ.get("MENHIR_EXPECTED_OBSERVATION")
        if not expected_path:
            return
        expected = Path(expected_path).read_bytes()
        fixture = os.environ.get("MENHIR_EXPECTED_FIXTURE")
        if fixture:
            self.assertEqual(preview(Path(fixture)), expected)
            return
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "app.py").write_text(
                'def greet():\n    return "canary-private"\n', encoding="utf-8"
            )
            (root / "web.ts").write_text(
                "export function hello() { return 42; }\n", encoding="utf-8"
            )
            try:
                data = json.loads(expected)
                for row in data.get("files", []):
                    target = root / row[0]
                    if target.is_file():
                        os.utime(target, (row[4], row[4]))
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                pass
            self.assertEqual(preview(root), expected)

    def test_offline_preview(self) -> None:
        self.assertIsNone(importlib.util.find_spec("menhir"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "app.py").write_text(
                'def greet():\n    return "canary-private"\n', encoding="utf-8"
            )
            (root / "web.ts").write_text(
                "export function hello() { return 42; }\n", encoding="utf-8"
            )
            payload = preview(root)
            result = subprocess.run(
                [sys.executable, "-I", "-m", "menhir_scanner", str(root)],
                capture_output=True,
                check=True,
                timeout=30,
            )
        self.assertEqual(result.stdout, payload)
        self.assertIn(f"{len(payload)} bytes".encode(), result.stderr)
        self.assertNotIn(b"canary-private", payload)
        data = decode_observation(payload)
        self.assertEqual(data, json.loads(payload))
        self.assertEqual({symbol[1] for symbol in data["symbols"]}, {"greet", "hello"})


if __name__ == "__main__":
    unittest.main()
