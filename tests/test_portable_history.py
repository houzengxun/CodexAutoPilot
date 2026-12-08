import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from cap import config, detect


class PortableHistory(unittest.TestCase):
    def test_structured_turns_without_history_db(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "CODEX_HOME", Path(tmp)):
            tid, first, second = (str(uuid.uuid4()) for _ in range(3))
            folder = Path(tmp) / "sessions"
            folder.mkdir()
            path = folder / f"rollout-2026-01-01-{tid}.jsonl"

            def write(kind, **payload):
                with path.open("a", encoding="utf-8") as stream:
                    print(json.dumps(dict(type=kind, payload=payload)), file=stream)

            write("session_meta", id=tid, cwd=tmp)
            write("event_msg", type="task_started", turn_id=first, started_at=100)
            write("response_item", type="message", text="usageLimitExceeded")
            write("event_msg", type="agent_message", message="usage_limit_exceeded")
            self.assertEqual(detect.detect_all(), [])
            write("event_msg", type="task_complete", turn_id=first, completed_at=102,
                  error={"codex_error_info": "usage_limit_exceeded"})
            self.assertEqual([x["turn_id"] for x in detect.detect_all()], [first])
            self.assertIsNone(detect.latest_turn("*"))
            write("event_msg", type="task_started", turn_id=second, started_at=103)
            self.assertEqual(detect.latest_turn(tid)["status"], "inProgress")
            self.assertEqual(detect.detect_all(), [])
            write("event_msg", type="task_complete", turn_id=second, completed_at=105, error=None)
            self.assertEqual(detect.latest_turn(tid)["status"], "completed")
            write("session_meta", id=str(uuid.uuid4()), cwd=tmp)
            self.assertIsNone(detect.latest_turn(tid))
