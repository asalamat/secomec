import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import soc_grp_directory as directory


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.servers = ("controller-1.soc-grp.net", "controller-2.soc-grp.net")
        patched = patch.object(directory, "SERVER_NAMES", self.servers)
        patched.start()
        self.addCleanup(patched.stop)

    def test_exact_requests_route_to_live_lookup(self):
        for question, identifier in (
            ("/ad alex.smith", "alex.smith"),
            ("Is alex.smith locked out?", "alex.smith"),
            ("Check AD account alex.smith", "alex.smith"),
            ("What is the status of domain account alex@soc-grp.net?", "alex@soc-grp.net"),
        ):
            with self.subTest(question=question):
                self.assertEqual(directory.directory_request(question), ("lookup", identifier))

    def test_does_not_query_with_an_ambiguous_or_unapproved_request(self):
        reader = Mock()
        self.assertIsNone(directory.directory_request("How do I reset a domain account?"))
        self.assertEqual(directory.directory_request("Disable domain account jsmith"), ("write", None))
        self.assertEqual(directory.directory_request("/ad *)()"), ("lookup", None))
        directory.answer(("lookup", "jsmith"), authorized=False, read_user=reader)
        directory.answer(("lookup", None), authorized=True, read_user=reader)
        directory.answer(("write", None), authorized=True, read_user=reader)
        reader.assert_not_called()

    def test_lookup_passes_only_the_approved_controllers_and_rejects_other_sources(self):
        run = Mock(return_value=Mock(returncode=0, stdout='{"status":"not_found","server":"unknown.soc-grp.net"}'))
        self.assertEqual(directory.lookup("jsmith", runner=run), {"status": "unavailable"})
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload["identifier"], "jsmith")
        self.assertEqual(tuple(payload["servers"]), self.servers)
        self.assertNotIn("jsmith", run.call_args.args[0])

    def test_unavailable_controller_never_becomes_user_not_found(self):
        read = Mock(return_value={"status": "unavailable"})
        output = directory.answer(("lookup", "jsmith"), authorized=True, read_user=read)
        self.assertIn("unverified", output)
        self.assertNotIn("No exact user match", output)

    def test_named_email_reads_the_directory_mail_field(self):
        request = directory.directory_request("find Alex Smith email address from domain controller")
        self.assertEqual(request, ("email", "Alex Smith"))
        self.assertEqual(directory.directory_request("find Alex Smith's email from Active Directory"), request)
        self.assertEqual(directory.directory_request("/ad email Alex Smith"), request)
        self.assertEqual(directory.directory_request("/ad Alex Smith"), request)
        read = Mock(return_value={
            "status": "found", "server": self.servers[0],
            "user": {"email": "test@example.com", "upn": "login@example.com"},
        })
        output = directory.answer(request, authorized=True, read_user=read)
        read.assert_called_once_with("Alex Smith", by_display_name=True)
        self.assertIn("test@example.com", output)
        self.assertNotIn("login@example.com", output)

    def test_authentication_failure_is_distinct_from_an_account_match(self):
        run = Mock(return_value=Mock(returncode=0, stdout='{"status":"unavailable","ldap_errors":{"49":17}}'))
        result = directory.lookup("jsmith", runner=run)
        self.assertEqual(result, {"status": "authentication_failed"})
        output = directory.answer(("lookup", "jsmith"), authorized=True, read_user=lambda _: result)
        self.assertIn("Kerberos authentication", output)

    def test_read_only_result_preserves_unknown_status(self):
        read = Mock(return_value={
            "status": "found", "server": self.servers[0],
            "user": {"username": "jsmith", "upn": "jsmith@soc-grp.net", "enabled": False, "locked": None},
        })
        output = directory.answer(("lookup", "jsmith"), authorized=True, read_user=read)
        self.assertIn("Account: Disabled", output)
        self.assertIn("Lockout: Unavailable", output)
