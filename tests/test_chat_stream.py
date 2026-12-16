import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import chat


class FakeProcess:
    def __init__(self, output, error="", return_code=0):
        self.stdin = io.StringIO()
        self.stdout = io.StringIO(output)
        self.stderr = io.StringIO(error)
        self.return_code = return_code

    def poll(self):
        return self.return_code

    def wait(self, timeout=None):
        return self.return_code

    def kill(self):
        self.return_code = -9

    def terminate(self):
        self.return_code = -15


class ChatStreamTests(unittest.TestCase):
    def test_uses_gateway_default_source_and_keeps_named_conversation(self):
        with patch.object(chat, "hermes_bin", return_value="hermes"):
            command = chat._cmd("research", "nexora-re")

        self.assertEqual(command, ["hermes", "-p", "research", "chat", "--query-file", "-", "-Q",
                                   "-c", "nexora-re", "--create-if-missing"])

    def test_streams_text_deltas_and_persists_final_answer(self):
        lines = [
            {"type": "system", "subtype": "init"},
            {"type": "text", "text": "The VLAN is "},
            {"type": "text", "text": "40."},
            {"type": "result", "exit_code": 0, "text": "The VLAN is 40."},
        ]
        process = FakeProcess("".join(json.dumps(item) + "\n" for item in lines))
        with patch.object(chat, "_cmd", return_value=["hermes"]), \
                patch.object(chat.company, "env", return_value={}), \
                patch.object(chat.subprocess, "Popen", return_value=process), \
                patch.object(chat.store, "execute") as execute:
            frames = list(chat._stream_chat_turn("helpdesk", "nexora-hd", "question", None, 17, []))

        text_events = [json.loads(frame.split("data: ", 1)[1].strip())
                       for frame in frames if frame.startswith("event: text")]
        self.assertEqual([event["delta"] for event in text_events], ["The VLAN is ", "40."])
        self.assertTrue(any(frame.startswith("event: done") for frame in frames))
        self.assertTrue(any(call.args[0].startswith("UPDATE chat_turns SET text=") and
                            call.args[1][0] == "The VLAN is 40." for call in execute.call_args_list))

    def test_stream_reports_model_failure_and_removes_thinking_turn(self):
        process = FakeProcess("", error="provider unavailable", return_code=1)
        with patch.object(chat, "_cmd", return_value=["hermes"]), \
                patch.object(chat.company, "env", return_value={}), \
                patch.object(chat.subprocess, "Popen", return_value=process), \
                patch.object(chat.store, "execute") as execute:
            frames = list(chat._stream_chat_turn("helpdesk", "nexora-hd", "question", None, 18, []))

        error = next(frame for frame in frames if frame.startswith("event: error"))
        self.assertIn("provider unavailable", error)
        self.assertTrue(any(call.args[0] == "DELETE FROM chat_turns WHERE id=?" for call in execute.call_args_list))


if __name__ == "__main__":
    unittest.main()
