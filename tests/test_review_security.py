import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import ops
import store
import vault_approvals


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ReviewSecurityTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "DATA", self.directory))
        self.enterContext(patch.object(store, "DB_PATH", self.directory / "test.db"))
        connections = threading.local()
        self.enterContext(patch.object(store, "_local", connections))
        def close_connections():
            for db in getattr(connections, "conns", {}).values():
                db.close()

        self.addCleanup(close_connections)
        self.enterContext(patch.object(ops, "OPS", self.directory))
        self.routes = {}

        def route(method, path):
            def register(callback):
                self.routes[method, path] = callback
                return callback
            return register

        with patch.object(ops.threading.Thread, "start"):
            ops.register(route, ApiError)

    def call(self, method, path, query=None, body=None, **headers):
        request = SimpleNamespace(server=SimpleNamespace(server_port=8800), headers={
            "Host": "127.0.0.1:8800", "Origin": "http://127.0.0.1:8800",
            "Content-Type": "application/json", **headers,
        })
        return self.routes[method, "/api" + path](request, query or {}, body or {})

    def approval(self, service="Switch console", mission=""):
        return ops._request_approval("helpdesk", service, "Review device export", mission)

    def test_vault_decisions_require_operator_token_and_cannot_be_changed_by_review(self):
        token = "isolated-test-operator-token"
        with patch.object(ops, "_operator_digest", hashlib.sha256(token.encode()).digest()):
            request_id = self.approval(mission="NX-1001")
            body = {"id": request_id, "status": "approved"}
            with self.assertRaises(ApiError) as denied:
                self.call("POST", "/vault/approvals/decision", body=body)
            self.assertEqual(denied.exception.status, 403)
            with self.assertRaises(ApiError):
                self.call("POST", "/ops/status", body={"id": request_id, "status": "fixed"})
            self.assertEqual(ops.mission_vault_approval("NX-1001")["status"], "pending")

            body["operator_token"] = token
            with self.assertRaises(ApiError) as origin:
                self.call("POST", "/vault/approvals/decision", body=body, Origin="https://example.invalid")
            self.assertEqual(origin.exception.status, 403)
            with self.assertRaises(ApiError) as content_type:
                self.call("POST", "/vault/approvals/decision", body=body, **{"Content-Type": "text/plain"})
            self.assertEqual(content_type.exception.status, 415)
            self.assertEqual(self.call("POST", "/vault/approvals/decision", body=body)["status"], "approved")
            self.assertEqual(self.call("POST", "/vault/approvals/decision", body=body)["status"], "approved")
            with self.assertRaises(ApiError) as conflict:
                self.call("POST", "/vault/approvals/decision", body={**body, "status": "declined"})
            self.assertEqual(conflict.exception.status, 409)
            self.assertEqual(len(store.query("SELECT * FROM audit")), 1)
            self.assertIsNone(ops.vault_approval_block(ops.mission_vault_approval("NX-1001"), required=True))

    def test_vault_decisions_fail_closed_without_operator_configuration(self):
        with patch.object(ops, "_operator_digest", None):
            request_id = self.approval()
            approval = self.call("GET", "/vault/approvals", query={"id": str(request_id)})
            self.assertFalse(approval["decisions_configured"])
            with self.assertRaises(ApiError) as disabled:
                self.call("POST", "/vault/approvals/decision", body={"id": request_id, "status": "approved"})
            self.assertEqual(disabled.exception.status, 503)

    def test_legacy_decisions_are_migrated_by_id_and_excluded_from_review(self):
        store.execute("DELETE FROM settings WHERE key=?", (ops._MIGRATION,))
        for i, (status, suffix) in enumerate((("fixed", "g"), ("ignored", "h")), start=1):
            store.execute(
                "INSERT INTO ops_issues(id,fingerprint,kind,severity,agent,summary,detail,source,first_at,last_at,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (i, str(i), "suggestion", "low", "helpdesk", "Vault approval " + suffix * 12,
                 json.dumps({"service": "Console", "purpose": f"Review access for NX-100{i}"}),
                 "operator", 1, 1, status),
            )
        self.assertEqual(self.call("GET", "/ops")["issues"], [])
        self.assertEqual(self.call("GET", "/vault/approvals", query={"id": "1"})["request"]["status"], "pending")
        self.assertEqual(ops.mission_vault_approval("NX-1002"), {"id": 2, "status": "declined"})
        with self.assertRaises(ApiError):
            self.call("POST", "/ops/status", body={"id": 1, "status": "fixed"})

    def test_vault_queue_pages_and_cli_uses_direct_id_lookup(self):
        ids = [self.approval(f"Device {i}") for i in range(51)]
        first = self.call("GET", "/vault/approvals")
        second = self.call("GET", "/vault/approvals", query={"after": str(first["next"])})
        self.assertEqual([row["id"] for row in first["requests"] + second["requests"]], ids)
        self.assertIsNone(second["next"])
        with patch.object(vault_approvals, "api", return_value={"request": {"id": ids[0], "status": "pending"}}) as api:
            self.assertEqual(vault_approvals.check("main", ids[0]), {"id": ids[0], "status": "pending"})
            api.assert_called_once_with("main", f"/vault/approvals?id={ids[0]}")

    def test_partial_note_and_failed_write_are_retried_without_duplication(self):
        path = self.directory / "agent-notes.jsonl"
        first = b'{"summary":"First report"}\n'
        second = b'{"summary":"Second report"}'
        path.write_bytes(first + second)
        ops._harvest_notes()
        self.assertEqual(store.query("SELECT summary,count FROM ops_issues"), [{"summary": "First report", "count": 1}])
        with path.open("ab") as log:
            log.write(b'\n{"summary":"Third report"}\n')
        record = ops._record

        def fail_after_write(db, *args):
            record(db, *args)
            raise RuntimeError("database write interrupted")

        with patch.object(ops, "_record", side_effect=fail_after_write), self.assertRaises(RuntimeError):
            ops._harvest_notes()
        ops._harvest_notes()
        ops._harvest_notes()
        self.assertEqual(store.query("SELECT summary,count FROM ops_issues ORDER BY id"), [
            {"summary": f"{label} report", "count": 1} for label in ("First", "Second", "Third")
        ])

    def test_collection_discards_raw_tool_errors_and_redacts_notes(self):
        with store.con() as db:
            ops._record_log_line(db, "agent", "2026-12-11 12:00:00,000 ERROR tools: "
                                 "Tool read returned error (0.25s): private customer details")
        self.call("POST", "/ops/add", body={"summary": "Caller reported an error",
                                          "detail": 'Authorization: Bearer synthetic-credential'})
        response = json.dumps(self.call("GET", "/ops"))
        export = (self.directory / "REVIEW.md").read_text(encoding="utf-8")
        for output in (response, export):
            self.assertIn("read failed; see the source log.", output)
            self.assertNotIn("private customer details", output)
            self.assertNotIn("synthetic-credential", output)

    def test_manual_collection_reports_source_failures(self):
        with patch.object(ops, "harvest", return_value=["agent notes"]):
            with self.assertRaisesRegex(ApiError, "agent notes") as error:
                self.call("POST", "/ops/harvest")
        self.assertEqual(error.exception.status, 500)
