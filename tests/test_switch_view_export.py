import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from export_switch_view import read_snapshot, write_snapshot


class SwitchViewExportTests(unittest.TestCase):
    def test_html_embeds_the_snapshot_without_letting_text_close_the_script(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "switch-inventory.html"
            write_snapshot(output, {"version": 1, "switches": [{"name": "</script><img>"}]})
            body = output.read_text(encoding="utf-8")
            self.assertEqual(body.count("</script>"), 1)
            self.assertIn(r"\u003c/script>\u003cimg>", body)

    def test_exports_latest_physical_ports_for_the_current_switch_address(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "nexora.db"
            db = sqlite3.connect(database)
            with db:
                db.executescript("""
                    CREATE TABLE network_switches (id INTEGER, name TEXT, ip TEXT, model TEXT, site TEXT);
                    INSERT INTO network_switches VALUES (1, 'Inventory name', '192.0.2.1', '6300', ' Toronto ');
                    INSERT INTO network_switches VALUES (2, 'Server', '192.0.2.2', 'Windows', '');
                    INSERT INTO network_switches VALUES (3, 'Legacy', '192.0.2.3', 'ProCurve', 'Crystal Lake');
                    CREATE TABLE device_read_runs
                        (change_ref TEXT, device_id INTEGER, ip TEXT, report TEXT, finished_at REAL);
                """)
                report = {
                    "platform": "Aruba AOS-CX",
                    "hostname": "switch-a",
                    "ports": [
                        {"port": "1/1/10", "link": "up", "enabled": "no", "mode": "access", "vlan": "10"},
                        {"port": "1/1/1", "link": "down", "enabled": "yes", "vlan": "--"},
                    ],
                    "configuration": "\n".join([
                        "hostname switch-a",
                        "interface 1/1/2",
                        " description Printer",
                        "",
                        " vlan access 20",
                        "interface 1/1/10",
                        " password hide-this-value",
                        "interface vlan 20",
                        " ip address 192.0.2.20/24",
                    ]),
                }
                db.executemany("INSERT INTO device_read_runs VALUES (?,?,?,?,?)", [
                    ("latest", 1, "192.0.2.1", json.dumps(report), 20),
                    ("older", 1, "192.0.2.1", json.dumps(dict(report, hostname="old")), 10),
                    ("old-ip", 1, "192.0.2.10", json.dumps(dict(report, hostname="wrong")), 30),
                    ("failed", 1, "192.0.2.1", None, 40),
                    ("server", 2, "192.0.2.2", json.dumps({"platform": "Windows"}), 20),
                    ("legacy", 3, "192.0.2.3", json.dumps({
                        "platform": "Legacy HP switch",
                        "ports": [
                            {"port": "A10", "link": "up", "enabled": "yes", "vlan": "--"},
                            {"port": "A2", "link": "down", "enabled": "no"},
                            {"port": "Trk1", "link": "up", "enabled": "yes"},
                        ],
                        "configuration": "interface a2\n name Printer\n exit",
                    }), 30),
                ])
            db.close()

            output = Path(directory) / "switch-inventory.json"
            snapshot = read_snapshot(database)
            self.assertTrue(write_snapshot(output, snapshot))
            self.assertFalse(write_snapshot(output, snapshot))
            data = output.read_text(encoding="utf-8")
            device_by_ip = {device["ip"]: device for device in json.loads(data)["switches"]}
            self.assertEqual(set(device_by_ip), {"192.0.2.1", "192.0.2.3"})
            switch = device_by_ip["192.0.2.1"]
            self.assertEqual((switch["name"], switch["ip"], switch["model"], switch["collectedAt"]),
                             ("switch-a", "192.0.2.1", "6300", 20))
            self.assertEqual(switch["site"], "Toronto")
            self.assertEqual([port["name"] for port in switch["ports"]], ["1/1/1", "1/1/2", "1/1/10"])
            self.assertEqual([port["state"] for port in switch["ports"]], ["down", "unknown", "disabled"])
            self.assertEqual(switch["ports"][1]["configuration"], "interface 1/1/2\n description Printer\n vlan access 20")
            self.assertNotIn("hide-this-value", data)
            self.assertNotIn("interface vlan", data)
            legacy_ports = device_by_ip["192.0.2.3"]["ports"]
            self.assertEqual([port["name"] for port in legacy_ports], ["A2", "A10"])
            self.assertEqual(legacy_ports[0]["state"], "disabled")
            self.assertIn("name Printer", legacy_ports[0]["configuration"])
            self.assertEqual(legacy_ports[1]["vlan"], "")
