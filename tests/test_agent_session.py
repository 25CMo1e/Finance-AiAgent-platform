import json
import tempfile
import unittest
from pathlib import Path

from comps_agent.agent_session import AgentSessionStore


class AgentSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AgentSessionStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_session_round_trip_and_artifact(self):
        session = self.store.create()
        session.append_message("user", "比较同花顺和东方财富")
        session.append_event("tool", "调用 get_stock_financials")
        path = session.save_artifact("raw", "call-1", {"value": 1})

        loaded = self.store.load(session.id)
        self.assertEqual(loaded.messages[0]["content"], "比较同花顺和东方财富")
        self.assertEqual(loaded.events[0]["kind"], "tool")
        self.assertTrue(path.is_file())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": 1})

    def test_rejects_path_traversal(self):
        with self.assertRaises(ValueError):
            self.store.load("../../secret")
        with self.assertRaises(ValueError):
            self.store.load("NOT-HEX")

    def test_rejects_artifact_namespace_and_call_id_traversal(self):
        session = self.store.create()
        with self.assertRaises(ValueError):
            session.save_artifact("../raw", "call-1", {})
        with self.assertRaises(ValueError):
            session.save_artifact("raw", "../../call", {})

    def test_state_changes_are_persisted(self):
        session = self.store.create()
        session.update_state("running", current_goal="查同花顺")
        loaded = self.store.load(session.id)
        self.assertEqual(loaded.state, "running")
        self.assertEqual(loaded.current_goal, "查同花顺")

    def test_missing_session_has_actionable_error(self):
        with self.assertRaises(FileNotFoundError):
            self.store.load("abcdef123456")

    def test_owner_is_enforced_when_requested(self):
        session = self.store.create(owner="browser-a")
        self.assertEqual(self.store.load(session.id, owner="browser-a").id, session.id)
        with self.assertRaises(PermissionError):
            self.store.load(session.id, owner="browser-b")
