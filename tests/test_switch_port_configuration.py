import json
import sys
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import switch_descriptions
import device_reports
import changes
from types import SimpleNamespace


class PortConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.before = {"vlan": "10", "mode": "access", "enabled": "yes", "link": "up",
                       "description": "Workstation", "configuration": "interface 1/1/1\n vlan access 10\n"}
        self.after = {**self.before, "vlan": "20", "enabled": "no", "description": "Printer"}
        self.baseline = {"ports": {"1/1/1": self.before},
                         "vlans": [{"id": "10"}, {"id": "20"}]}
        self.change = {"port": "1/1/1", "vlan": "20", "enabled": False,
                       "description": "Printer", "save_startup": True}

    def test_applies_only_approved_port_then_verifies_and_saves(self):
        with patch.object(switch_descriptions, "read_port_configuration",
                          side_effect=[self.baseline, {"ports": {"1/1/1": self.after}}]), \
                patch.object(switch_descriptions, "command_output", side_effect=["", "Configuration saved."]) as command:
            before, after = switch_descriptions.apply_port_configuration(object(), self.change, self.baseline)
        self.assertEqual(before, self.before)
        self.assertEqual(after, self.after)
        self.assertEqual(command.call_args_list, [
            call(unittest.mock.ANY, "configure terminal\ninterface 1/1/1\nvlan access 20\nshutdown\ndescription Printer\nend\n", shell=True),
            call(unittest.mock.ANY, "write memory", shell=True),
        ])

    def test_stale_port_baseline_sends_no_commands(self):
        changed = {**self.before, "description": "Externally changed"}
        with patch.object(switch_descriptions, "read_port_configuration",
                          return_value={"ports": {"1/1/1": changed}}), \
                patch.object(switch_descriptions, "command_output") as command:
            with self.assertRaisesRegex(switch_descriptions.SwitchError, "changed since approval"):
                switch_descriptions.apply_port_configuration(object(), self.change, self.baseline)
        command.assert_not_called()

    def test_missing_approved_vlan_sends_no_commands(self):
        baseline = {**self.baseline, "vlans": [{"id": "10"}]}
        with patch.object(switch_descriptions, "command_output") as command:
            with self.assertRaisesRegex(switch_descriptions.SwitchError, "no longer present"):
                switch_descriptions.apply_port_configuration(object(), self.change, baseline)
        command.assert_not_called()

    def test_reader_uses_one_running_config_read_and_returns_no_raw_config(self):
        output = [
            "AOS-CX\nVersion : ML.10.15.1040",
            "Hostname : TEST-SW\nProduct Name : Aruba CX",
            "Port Native VLAN Mode Type Enabled Status Reason Description\n"
            "1/1/1 10 access 1GbT yes up -- Workstation",
            "1 DEFAULT_VLAN up",
            "interface 1/1/1\n no shutdown\n vlan access 10\n description Workstation\n!",
        ]
        with patch.object(switch_descriptions, "command_output", side_effect=output) as command:
            report = switch_descriptions.read_port_configuration(object())
        self.assertEqual(report["ports"]["1/1/1"]["description"], "Workstation")
        self.assertEqual(report["ports"]["1/1/1"]["vlan"], "10")
        self.assertNotIn("configuration", report["ports"]["1/1/1"])
        self.assertIn("configuration_digest", report["ports"]["1/1/1"])
        self.assertEqual(command.call_count, 5)
        self.assertEqual(command.call_args_list[-1].args[1], "show running-config")

    def test_interactive_command_returns_after_output_settles_without_exit_status(self):
        class Channel:
            def __init__(self): self.data = b"TEMP-MASTER-SW#"
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def settimeout(self, value): pass
            def set_combine_stderr(self, value): pass
            def get_pty(self, **kwargs): pass
            def invoke_shell(self): pass
            def sendall(self, value):
                self.command = value
                self.data = b"write memory\r\nConfiguration saved.\r\nTEMP-MASTER-SW#"
            def recv_ready(self): return bool(self.data)
            def recv(self, size):
                value, self.data = self.data, b""
                return value
            def exit_status_ready(self): return False
            def shutdown_write(self): raise AssertionError("Interactive shells must remain open while the CLI responds.")
        class Transport:
            def open_session(self, **kwargs): return Channel()
        class Client:
            def get_transport(self): return Transport()

        clock = [0.0]
        def monotonic():
            clock[0] += 0.2
            return clock[0]
        def sleep(seconds):
            clock[0] += 2
        with patch.object(switch_descriptions.time, "monotonic", side_effect=monotonic), \
                patch.object(switch_descriptions.time, "sleep", side_effect=sleep):
            output = switch_descriptions.command_output(Client(), "write memory", shell=True)
        self.assertIn("Configuration saved", output)

    def test_interactive_commands_wait_for_each_switch_prompt(self):
        class Channel:
            def __init__(self): self.data = b"TEMP-MASTER-SW#"
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def settimeout(self, value): pass
            def set_combine_stderr(self, value): pass
            def get_pty(self, **kwargs): pass
            def invoke_shell(self): pass
            def sendall(self, value):
                self.sent.append(value)
                self.data = b"ok\r\nTEMP-MASTER-SW(config)#"
            def recv_ready(self): return bool(self.data)
            def recv(self, size):
                value, self.data = self.data, b""
                return value
            def exit_status_ready(self): return False
            sent = []
        channel = Channel()
        class Transport:
            def open_session(self, **kwargs): return channel
        class Client:
            def get_transport(self): return Transport()

        switch_descriptions.command_output(Client(), "configure terminal\ninterface 1/1/4\nend\n", shell=True)
        self.assertEqual(channel.sent, [b"configure terminal\n", b"interface 1/1/4\n", b"end\n"])

    def test_local_read_allows_missing_origin_but_writes_require_same_origin(self):
        class ApiError(Exception):
            def __init__(self, status, message):
                self.status = status
                super().__init__(message)

        server = SimpleNamespace(server_port=8800)
        read = SimpleNamespace(headers={"Host": "127.0.0.1:8800"}, server=server, command="GET")
        device_reports._require_local_dashboard(read, ApiError)
        write_without_origin = SimpleNamespace(headers={"Host": "127.0.0.1:8800"}, server=server, command="POST")
        with self.assertRaises(ApiError):
            device_reports._require_local_dashboard(write_without_origin, ApiError)
        write_same_origin = SimpleNamespace(headers={"Host": "127.0.0.1:8800", "Origin": "http://127.0.0.1:8800"},
                                            server=server, command="POST")
        device_reports._require_local_dashboard(write_same_origin, ApiError)

    def test_live_and_approved_admin_state_compare_equally(self):
        saved = {"vlan": "40", "mode": "access", "enabled": True, "description": "TMP-DELL"}
        live = {"vlan": "40", "mode": "access", "enabled": "yes", "description": "TMP-DELL"}
        self.assertEqual(changes._port_state(saved), changes._port_state(live))
        approved = {**saved, "save_startup": True}
        self.assertEqual(changes._port_state(approved), changes._port_state(live))

    def test_editor_snapshot_normalizes_yes_no_admin_state(self):
        enabled = {"vlan": "40", "mode": "access", "enabled": "yes", "description": "TMP-DELL"}
        disabled = {**enabled, "enabled": "no"}
        self.assertTrue(changes._editor_baseline(enabled)["enabled"])
        self.assertFalse(changes._editor_baseline(disabled)["enabled"])
        self.assertEqual(changes._editor_baseline({**enabled, "enabled": True})["enabled"], True)

    def test_approved_port_can_run_now_and_scheduled_port_waits_until_due(self):
        self.assertTrue(changes._scheduled_port_ready("approved", False))
        self.assertFalse(changes._scheduled_port_ready("scheduled", False))
        self.assertTrue(changes._scheduled_port_ready("scheduled", True))

    def test_retry_is_limited_to_socomec_started_port_changes(self):
        note = "SOCOMEC started the approved single-port change after verifying the captured baseline."
        self.assertTrue(changes._retryable_port_execution("implementing", note))
        self.assertFalse(changes._retryable_port_execution("verified", note))
        self.assertFalse(changes._retryable_port_execution("implementing", "Operator started manual implementation."))

    def test_retry_after_failed_write_requires_captured_original_state(self):
        note = "SOCOM could not verify the complete approved operation. Details: The port configuration write could not be verified."
        before = json.dumps({"vlan": "40", "mode": "access", "enabled": True, "description": "TMP-DELL"})
        self.assertTrue(changes._retryable_port_noop("rollback_requested", note, before, before))
        changed = json.dumps({"vlan": "40", "mode": "access", "enabled": True, "description": "Ali-salamat110"})
        self.assertFalse(changes._retryable_port_noop("rollback_requested", note, before, changed))

    def test_shell_prompt_detector_requires_a_prompt_at_the_end(self):
        import switch_descriptions
        self.assertTrue(switch_descriptions._has_cli_prompt(b"configure terminal\r\nTEMP-MASTER-SW(config)#"))
        self.assertTrue(switch_descriptions._has_cli_prompt(b"\x1b[32mTEMP-MASTER-SW#\x1b[0m"))
        self.assertFalse(switch_descriptions._has_cli_prompt(b"TEMP-MASTER-SW(config)#\r\nApplying configuration"))

    def test_execution_settings_include_port_and_resolve_keep_current_vlan(self):
        result = changes._execution_port_settings(
            "1/1/3", {"vlan": "", "description": "Ali-salamat", "enabled": True}, {"vlan": "40"})
        self.assertEqual(result, {"port": "1/1/3", "vlan": "40", "description": "Ali-salamat", "enabled": True})

    def test_recovery_only_matches_exact_approved_port_result(self):
        before = {"vlan": "40", "mode": "access", "enabled": True, "description": "TMP-DELL",
                  "save_startup": True}
        desired = {"vlan": "", "description": "Ali-salamat", "enabled": True, "save_startup": True}
        expected = changes._desired_port_state(before, desired)
        observed = {"vlan": "40", "mode": "access", "enabled": "yes", "description": "Ali-salamat"}
        self.assertEqual(changes._port_state(observed), expected)
        self.assertNotEqual(changes._port_state({**observed, "vlan": "41"}), expected)


if __name__ == "__main__":
    unittest.main()
