import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import device_reports
import missions
import store


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ReportBatchTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "DATA", path))
        self.enterContext(patch.object(store, "DB_PATH", path / "test.db"))
        self.enterContext(patch.object(store, "_local", threading.local()))
        db = store.con()
        self.addCleanup(db.close)
        store.ensure(missions._SCHEMA, "missions")
        store.ensure(device_reports.switch_inventory.SCHEMA, "switch_inventory")

        # Reproduce the former schema and a cleared batch whose device rows survived.
        db.executescript("""
            CREATE TABLE device_report_batches(
                id INTEGER PRIMARY KEY, report_type TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE device_report_batch_items(
                batch_id INTEGER NOT NULL REFERENCES device_report_batches(id), device_id INTEGER NOT NULL,
                ip TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', mission_id TEXT REFERENCES missions(id),
                error TEXT, PRIMARY KEY(batch_id,device_id));
            INSERT INTO device_report_batches VALUES(3,'aos-cx',1);
            INSERT INTO device_report_batch_items(batch_id,device_id,ip) VALUES(3,1,'192.168.1.11');
            DELETE FROM device_report_batches WHERE id=3;
        """)
        device_reports._ensure()
        with db:
            db.execute("INSERT INTO network_switches(id,ip,name,site,vendor,model) VALUES(1,'192.168.1.11','Switch','','','')")
            db.execute("INSERT INTO device_vault_links(device_id,ip,credential) VALUES(1,'192.168.1.11',X'00')")
            db.execute("INSERT INTO device_ssh_host_keys VALUES(1,'192.168.1.11','ssh-ed25519',X'00','SHA256:test')")
        self.routes = {}

        def route(method, path):
            def register(callback):
                self.routes[method, path] = callback
                return callback
            return register

        with patch.object(device_reports.company, "each"):
            device_reports.register(route, ApiError)
        self.spawn = self.enterContext(patch.object(device_reports.company, "spawn"))
        self.enterContext(patch.object(device_reports.ssh, "local_host_keys", return_value=None))

    def call(self, method, body=None):
        req = SimpleNamespace(command=method, server=SimpleNamespace(server_port=8800), headers={
            "Host": "127.0.0.1:8800", "Origin": "http://127.0.0.1:8800",
        })
        return self.routes[method, "/api/switches/report-batch"](req, {}, body or {})

    def test_batch_collects_after_legacy_clear_and_ids_remain_unique(self):
        request = {"type": "aos-cx", "confirmed": True, "devices": [{"id": 1, "ip": "192.168.1.11"}]}
        batch = self.call("POST", request)["id"]
        self.assertGreater(batch, 3)
        self.spawn.assert_called_once()
        self.assertEqual(self.call("GET")["batch"]["items"][0]["status"], "queued")
        store.execute("UPDATE device_report_batch_items SET status='blocked' WHERE batch_id=?", (batch,))

        self.assertTrue(self.call("DELETE", {"id": batch})["removed"])
        self.assertEqual(store.query("SELECT batch_id FROM device_report_batch_items"), [{"batch_id": 3}])
        next_batch = self.call("POST", request)["id"]
        self.assertGreater(next_batch, batch)
        self.assertFalse(self.call("DELETE", {"id": batch})["removed"])
