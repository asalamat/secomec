import sys
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import changes
import missions
import store


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ArchivesTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        connections = threading.local()
        self.enterContext(patch.object(store, "DATA", directory))
        self.enterContext(patch.object(store, "DB_PATH", directory / "test.db"))
        self.enterContext(patch.object(store, "_local", connections))
        self.enterContext(patch.object(missions, "_agents", return_value=[]))

        def close_connections():
            for db in connections.conns.values():
                db.close()

        self.addCleanup(close_connections)
        self.routes = {}

        def route(method, path):
            def register(callback):
                self.routes[method, path] = callback
                return callback
            return register

        with patch.object(threading.Thread, "start"), patch.object(missions.company, "each"):
            missions.register(route, ApiError)
            changes.register(route, ApiError)

    def call(self, method, path, query=None, body=None):
        req = SimpleNamespace(server=SimpleNamespace(server_port=8800), headers={
            "Host": "127.0.0.1:8800", "Origin": "http://127.0.0.1:8800", "Content-Type": "application/json",
        })
        return self.routes[method, "/api" + path](req, query or {}, body or {})

    def mission(self, status, cleared_at=None, number=1001):
        mid = f"NX-{number}"
        store.execute("INSERT INTO missions(id,num,objective,status,created_at,result,max_steps,time_limit_min,cleared_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?)", (mid, number, "Test mission", status, 1, "Mission report", 4, 60, cleared_at))
        return mid

    def change(self, status):
        db = store.con()
        with db:
            cid = db.execute(
                "INSERT INTO change_requests(title,target,plan,impact,rollback,verification,change_window,status,created_at) "
                "VALUES('Test change','Inventory device','Plan','Impact','Rollback','Verification','',?,1)", (status,),
            ).lastrowid
            changes.record(db, cid, status, "Original event", 1)
        return self.call("GET", "/changes", query={"id": str(cid)})["changes"][0]

    def mission_action(self, mid, action):
        return self.call("POST", "/missions/action", body={"id": mid, "action": action})["mission"]

    def archive_change(self, change, archived=True):
        return self.call("POST", "/changes/archive", body={
            "id": change["id"], "revision": change["revision"], "archived": archived,
        })

    def test_mission_archive_and_restore_preserve_status_report_and_history(self):
        mid = self.mission("review")
        saved = self.mission_action(mid, "archive")
        self.assertEqual(self.call("GET", "/missions")["missions"], [])
        old = self.call("GET", "/missions", query={"archived": "1"})["missions"]
        self.assertEqual([(m["id"], m["result"]) for m in old], [(mid, "Mission report")])
        self.assertEqual(self.mission_action(mid, "archive")["archived_at"], saved["archived_at"])
        self.assertEqual([event["kind"] for event in saved["events"]], ["archive"])
        with self.assertRaises(ApiError) as error:
            self.mission_action(mid, "accept")
        self.assertEqual(error.exception.status, 409)
        restored = self.mission_action(mid, "restore")
        self.assertIsNone(restored["archived_at"])
        self.assertEqual(restored["status"], "review")
        self.assertEqual([event["kind"] for event in restored["events"]], ["restore", "archive"])

    def test_older_cleared_missions_appear_in_archive_and_running_work_stays_visible(self):
        legacy = self.mission("delivered", 10)
        running = self.mission("running", number=1002)
        self.assertEqual([m["id"] for m in self.call("GET", "/missions", query={"archived": "1"})["missions"]], [legacy])
        with self.assertRaises(ApiError) as error:
            self.mission_action(running, "archive")
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(len(self.call("GET", "/missions", query={"all": "1"})["missions"]), 2)

    def test_archived_waiting_mission_is_skipped_by_scheduler(self):
        mid = self.mission("awaiting_credentials")
        self.mission_action(mid, "archive")
        with patch.object(missions, "_planning_vault_block") as check:
            missions._tick()
            check.assert_not_called()

    def test_directory_mission_requires_operator_and_preserves_private_result(self):
        mid = self.mission("delivered")
        store.execute("UPDATE missions SET objective=? WHERE id=?",
                      ("Find Alex Smith email address from domain controller", mid))
        token = "test-operator-token-for-directory"
        digest = hashlib.sha256(token.encode()).digest()
        approval = {"id": 20, "status": "pending"}
        result = {"status": "found", "server": "cabrasvacd001p.soc-grp.net",
                  "user": {"email": "test@example.com"}}
        with (patch.object(missions.ops, "_operator_digest", digest),
              patch.object(missions, "_vault_requirement", return_value=(True, approval)),
              patch.object(missions.soc_grp_directory, "lookup", return_value=result) as lookup):
            with self.assertRaises(ApiError) as error:
                self.call("POST", "/missions/directory-lookup", body={"id": mid, "operator_token": "wrong"})
            self.assertEqual(error.exception.status, 403)
            with self.assertRaises(ApiError) as error:
                self.call("POST", "/missions/directory-lookup", body={"id": mid, "operator_token": token})
            self.assertEqual(error.exception.status, 409)
            lookup.assert_not_called()
            approval["status"] = "approved"
            action = self.call("POST", "/missions/action", body={"id": mid, "action": "approve"})
            self.assertEqual(action["next_action"], "directory_lookup")
            self.assertEqual(action["mission"]["id"], mid)
            lookup.assert_not_called()
            response = self.call("POST", "/missions/directory-lookup", body={"id": mid, "operator_token": token})
            lookup.assert_called_once_with("Alex Smith", by_display_name=True)
        self.assertIn("test@example.com", response["reply"])
        self.assertNotIn("test@example.com", missions._mission(mid)["result"])

    def test_change_archive_keeps_history_and_restores_workflow_state(self):
        change = self.change("pending")
        self.assertEqual(self.archive_change(change)["status"], "archived")
        self.assertEqual(self.call("GET", "/changes")["changes"], [])
        old = self.call("GET", "/changes", query={"archived": "1"})["changes"][0]
        self.assertEqual(old["previous_status"], "pending")
        self.assertEqual(old["next"], ())
        self.assertEqual(old["plan"], "Plan")
        self.assertEqual([event["note"] for event in old["events"]], ["Original event", "Change moved to Archive."])
        with self.assertRaises(ApiError) as stale:
            self.archive_change(change)
        self.assertEqual(stale.exception.status, 409)
        self.assertEqual(self.archive_change(old, False)["status"], "pending")
        current = self.call("GET", "/changes")["changes"][0]
        self.assertIsNone(current["archived_at"])
        self.assertIn("approved", current["next"])

    def test_scheduled_change_cannot_be_archived_and_linked_mission_requires_closed_change(self):
        change = self.change("scheduled")
        mission = self.mission("change_control")
        store.execute("INSERT INTO mission_changes(mission_id,change_id) VALUES(?,?)", (mission, change["id"]))
        for action in (lambda: self.archive_change(change), lambda: self.mission_action(mission, "archive")):
            with self.assertRaises(ApiError) as error:
                action()
            self.assertEqual(error.exception.status, 409)
        db = store.con()
        with db:
            db.execute("UPDATE change_requests SET status='verified' WHERE id=?", (change["id"],))
            changes.record(db, change["id"], "verified", "Verified result", 2)
        self.assertIsNotNone(self.mission_action(mission, "archive")["archived_at"])

    def test_change_archive_paginates_older_records(self):
        db = store.con()
        with db:
            db.executemany("INSERT INTO change_requests(id,title,target,plan,impact,rollback,verification,change_window,status,created_at) "
                           "VALUES(?,'Test','Target','','','','','','archived',1)", [(i,) for i in range(1, 102)])
        first = self.call("GET", "/changes", query={"archived": "1"})
        self.assertEqual(len(first["changes"]), 100)
        second = self.call("GET", "/changes", query={"archived": "1", "before": str(first["next_before"])})
        self.assertEqual([change["id"] for change in second["changes"]], [1])
        self.assertIsNone(second["next_before"])
