from collections import deque
from pathlib import Path
import sys
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import device_reports


class LegacyHPReportTests(unittest.TestCase):
    def test_legacy_hp_terminal_reuses_a_single_channel(self):
        channel = MagicMock()
        transport = MagicMock()
        transport.open_session.return_value.__enter__.return_value = channel
        client = SimpleNamespace(get_transport=lambda: transport)
        with patch.object(device_reports.ssh, "_read_cli_prompt",
                          side_effect=[b"Switch#", b"version output\nSwitch#", b"port output\nSwitch#"]):
            with device_reports.ssh.legacy_hp_cli(client) as read:
                self.assertIn("version output", read("show version"))
                self.assertIn("port output", read("show interfaces brief"))
        transport.open_session.assert_called_once_with(timeout=8)
        self.assertEqual([call.args[0] for call in channel.sendall.call_args_list],
                         [b"show version\r", b"show interfaces brief\r"])

    def test_report_uses_one_session_and_exposes_only_safe_failure_categories(self):
        model = "JL255A 2930F-24G-PoE+-4SFP+ Switch"
        responses = {
            "show version": "Aruba " + model + "\nSoftware revision WC.16.07.0003",
            "show system": "",
            "no page": "",
            "show interfaces brief": "Access denied: example-private-context",
            "show vlans": "Invalid input",
            "show running-config": "",
        }
        commands = []

        def read(command, *, max_bytes):
            commands.append(command)
            return responses[command]

        with self.assertRaisesRegex(device_reports.ssh.SwitchError, "show interfaces brief \\(permission denied\\)") as error:
            device_reports._legacy_hp_report(object(), inventory_model=model, session=read)
        self.assertEqual(commands, list(responses))
        self.assertIn("show vlans (command rejected)", str(error.exception))
        self.assertIn("show running-config (no output)", str(error.exception))
        self.assertNotIn("example-private-context", str(error.exception))

    def test_collection_with_no_model_uses_one_shell_for_crystal_lake_signature(self):
        response = {
            "show version": (
                "USCRY_SWITCH_1# show version\n\nImage stamp:\n /example/firmware/build(info)\n"
                "  Jun 22 2018 12:13:38\n  YA.16.06.0006\n  473\nBoot Image: Primary\n"
                "Boot ROM Version: YA.15.20\nUSCRY_SWITCH_1#"
            ),
            "show system": "System Name : USCRY_SWITCH_1",
            "no page": "",
            "show interfaces brief": "1 100/1000T | No Yes Up 1000FDx Auto off 0",
            "show vlans": "",
            "show running-config": "",
        }
        client = SimpleNamespace(get_transport=lambda: SimpleNamespace(get_banner=lambda: None))
        with patch("credential_prompt_windows.open_credentials", return_value=nullcontext(("example", "sample"))), \
                patch.object(device_reports.ssh, "connect", return_value=nullcontext(client)), \
                patch.object(device_reports.ssh, "legacy_hp_cli", return_value=nullcontext(
                    lambda command, **_: response[command])) as shell:
            report = device_reports._collect("192.168.1.10", bytearray(), "legacy-hp")
        shell.assert_called_once_with(client)
        self.assertEqual(report["version"], "YA.16.06.0006")
        self.assertEqual(report["hostname"], "USCRY_SWITCH_1")
        self.assertEqual(report["ports"][0]["port"], "1")

    def test_authenticated_banner_can_supply_firmware(self):
        banner = "Aruba JL255A 2930F-24G-PoE+-4SFP+ Switch\nSoftware revision WC.16.07.0003"
        with patch.object(device_reports, "_legacy_hp_output", side_effect=lambda _client, cmd, **_:
                          "1 100/1000T | No Yes Up 1000FDx Auto off 0" if cmd == "show interfaces brief" else ""):
            report = device_reports._legacy_hp_report(object(), ssh_banner=banner)
        self.assertEqual(report["version"], "WC.16.07.0003")
        self.assertEqual(report["ports"][0]["port"], "1")

    def test_inventory_model_allows_a_report_from_recognizable_legacy_data(self):
        model = "JL255A 2930F-24G-PoE+-4SFP+ Switch"
        sample = {
            "show interfaces brief": "1 100/1000T | No Yes Up 1000FDx Auto off 0",
            "show running-config": "; JL255A Configuration Editor; Created on release #WC.16.07.0003\nhostname Test",
        }
        with patch.object(device_reports, "_legacy_hp_output", side_effect=lambda _client, cmd, **_: sample.get(cmd, "")):
            with self.assertRaisesRegex(device_reports.ssh.SwitchError, "no supported HP firmware signature"):
                device_reports._legacy_hp_report(object())
            report = device_reports._legacy_hp_report(object(), inventory_model=model)
        self.assertEqual(report["platform"], "Legacy HP switch")
        self.assertEqual(report["version"], "WC.16.07.0003")
        self.assertEqual(report["model"], model)

    def test_legacy_port_reader_retries_a_command_banner_in_the_shell(self):
        sample = "1 100/1000T | No Yes Up 1000FDx Auto off 0"
        with patch.object(device_reports.ssh, "command_output", side_effect=["Switch ready", sample]) as reader:
            output = device_reports._legacy_hp_output(object(), "show interfaces brief",
                                                      expected=device_reports.LEGACY_HP_PORT_ROW)
        self.assertEqual(output, sample)
        self.assertTrue(reader.call_args.kwargs["shell"])

    def test_aruba_2930f_banner_without_colon_identifies_model_and_firmware(self):
        response = {
            "show version": "Aruba JL255A 2930F-24G-PoE+-4SFP+ Switch\nSoftware revision WC.16.07.0003",
            "show interfaces brief": "1 100/1000T | No Yes Up 1000FDx Auto off 0",
        }
        with patch.object(device_reports, "_legacy_hp_output", side_effect=lambda _client, cmd, **_: response.get(cmd, "")):
            report = device_reports._legacy_hp_report(object())
        self.assertEqual(report["platform"], "Legacy HP switch")
        self.assertEqual(report["version"], "WC.16.07.0003")
        self.assertEqual(report["vendor"], "Aruba")
        self.assertEqual(report["model"], "JL255A 2930F-24G-PoE+-4SFP+ Switch")

    def test_reads_legacy_platform_and_redacts_configuration(self):
        output = {
            "show version": "Image stamp: /example/build\n  Jan 3 2022 10:20:30\n  YA.16.10.0012\n"
                            "  742\nBoot Image: Primary\nBoot ROM Version: YA.15.17\n",
            "show interfaces brief": "A2 100/1000T | No Yes Up 1000FDx Auto off 0\n"
                                     "2/10     SFP | No No Down Auto Auto off 0\n"
                                     "Trk1        | No Yes Up 1000FDx Auto off 0",
            "show vlans": "10 Factory Floor | Port-based Yes No",
            "show running-config": 'hostname "test-switch"\npassword manager plaintext test-secret-value\n',
            "show system": "System Name : test-switch\n",
        }
        with patch.object(device_reports.ssh, "command_output", side_effect=lambda _client, cmd, **_: output[cmd]):
            report = device_reports._legacy_hp_report(object())

        self.assertEqual(report["platform"], "Legacy HP switch")
        self.assertEqual(report["version"], "YA.16.10.0012")
        self.assertEqual(report["hostname"], "test-switch")
        self.assertEqual([(port["port"], port["enabled"], port["link"]) for port in report["ports"]],
                         [("A2", "yes", "up"), ("2/10", "no", "down")])
        self.assertTrue(all(port["vlan"] == "--" for port in report["ports"]))
        self.assertEqual(report["vlans"][0]["name"], "Factory Floor")
        self.assertNotIn("test-secret-value", report["configuration"])

    def test_switch_platform_guard_rejects_aos_cx(self):
        with patch.object(device_reports.ssh, "command_output", return_value="ArubaOS-CX\nVersion: FL.10.13"):
            with self.assertRaisesRegex(device_reports.ssh.SwitchError, "Detected Aruba AOS-CX"):
                device_reports._legacy_hp_report(object())

    def test_legacy_cli_fallback_uses_session_paging_and_removes_prompt_echo(self):
        client = object()
        with patch.object(device_reports.ssh, "command_output", side_effect=[
            device_reports.ssh.SwitchError("Exec unsupported"),
            "SW#\r\nSW# no page\r\nSW# show system\r\nSystem Name : Switch\r\nSW#",
        ]) as command_output:
            result = device_reports._legacy_hp_output(client, "show system")
        self.assertEqual(result, "System Name : Switch")
        command_output.assert_called_with(client, "show system", shell=True, max_bytes=100_000, legacy_hp_welcome=True)

    def test_version_banner_retries_in_shell_and_uses_software_revision(self):
        def output(_client, command, *, shell=False, **_):
            if command == "show version" and not shell:
                return "Press any key to continue"
            if command == "show version":
                return "Switch# show version\nSwitch#"
            if command == "show system":
                return ("Status and Counters - General System Information\n"
                        "System Name : Test-Switch\n"
                        "Software revision : YA.16.11.0001 Base MAC Addr : 000000-000000")
            if command == "show interfaces brief":
                return "A1 100/1000T | No Yes Up 1000FDx Auto off 0"
            return ""

        client = object()
        with patch.object(device_reports.ssh, "command_output", side_effect=output) as reader:
            report = device_reports._legacy_hp_report(client)
        reader.assert_any_call(client, "show version", shell=True, max_bytes=100_000, legacy_hp_welcome=True)
        self.assertEqual(report["version"], "YA.16.11.0001")
        self.assertEqual(report["ports"][0]["port"], "A1")

    def test_comware_has_a_specific_error_without_storing_raw_identity_output(self):
        def output(_client, command, **_):
            return "HPE Comware Software, Version 7.1.045, Release 3111P02" if command == "display version" else "Welcome"

        with patch.object(device_reports.ssh, "command_output", side_effect=output):
            with self.assertRaisesRegex(device_reports.ssh.SwitchError, "Detected HPE Comware") as error:
                device_reports._legacy_hp_report(object())
        self.assertNotIn("3111P02", str(error.exception))

    def test_shell_acknowledges_only_the_hp_welcome_before_sending_read_command(self):
        class Channel:
            def __init__(self):
                self.received = deque([b"\x1b[2JPress any key to continue\r\n"])
                self.sent = []

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def settimeout(self, *_):
                pass

            def set_combine_stderr(self, *_):
                pass

            def get_pty(self, **_):
                pass

            def invoke_shell(self):
                pass

            def recv_ready(self):
                return bool(self.received)

            def recv(self, _):
                return self.received.popleft()

            def sendall(self, data):
                self.sent.append(data)
                self.received.append(b"Switch#" if data == b"\n" else b"Legacy version response\r\nSwitch#")

        channel = Channel()
        client = SimpleNamespace(get_transport=lambda: SimpleNamespace(open_session=lambda **_: channel))
        output = device_reports.ssh.command_output(client, "show version", shell=True, legacy_hp_welcome=True)
        self.assertEqual(channel.sent, [b"\n", b"show version\n"])
        self.assertIn("Legacy version response", output)
