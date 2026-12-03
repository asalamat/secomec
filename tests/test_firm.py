"""Tests for the case-file API (path safety, history, conflicts, attribution) and the email approval flow.
Everything runs in a temp dir with the mail server and Telegram stubbed out. Run: python3 -m unittest tests/test_firm.py"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
import cases  # noqa: E402
import firmail  # noqa: E402
import mailbrowse as mailbox  # noqa: E402
import ops  # noqa: E402


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class FakeStore:
    def __init__(self):
        self.audits = []

    def audit(self, who, action, detail=None):
        self.audits.append((who, action, detail))

    def query(self, sql, args=()):
        return []


class CasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "NEXORA"
        (root / "Matters").mkdir(parents=True)
        cases.MATTERS, cases.NOTES, cases.store = root / "Matters", root, FakeStore()
        cases._AUTH["at"] = 0
        self.routes = {}
        cases.register(lambda m, p: (lambda f: self.routes.setdefault((m, p), f)), ApiError)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, method, path, query=None, body=None):
        return self.routes[(method, path)](None, query or {}, body or {})

    def test_create_and_duplicate(self):
        self.call("POST", "/api/cases/create", body={"matter": "SMITH-1", "title": "R v Smith", "client": "J Smith"})
        self.assertIn("J Smith", (cases.MATTERS / "SMITH-1" / "CASE.md").read_text())
        with self.assertRaises(ApiError) as e:
            self.call("POST", "/api/cases/create", body={"matter": "SMITH-1"})
        self.assertEqual(e.exception.status, 409)

    def test_bad_matter_names(self):
        for bad in ("", "a", "../x", "a/b", "x" * 41, ".hid"):
            with self.assertRaises(ApiError):
                self.call("POST", "/api/cases/create", body={"matter": bad})

    def test_path_safety(self):
        self.call("POST", "/api/cases/create", body={"matter": "M-1"})
        for bad in ("../x.md", "a/../../b.md", ".history/a.md", "x.exe", "", "a/b/c/d/e.md", "n\x00.md"):
            with self.assertRaises(ApiError, msg=bad):
                self.call("POST", "/api/cases/save", body={"matter": "M-1", "path": bad, "text": "x"})
        self.assertEqual(sorted(p.name for p in cases.MATTERS.iterdir()), ["M-1"])
        # an absolute path is read as relative to the case folder: it can never reach the real file
        self.call("POST", "/api/cases/save", body={"matter": "M-1", "path": "/etc/passwd.md", "text": "x"})
        self.assertTrue((cases.MATTERS / "M-1" / "etc" / "passwd.md").is_file())

    def test_save_keeps_history_and_detects_conflict(self):
        self.call("POST", "/api/cases/create", body={"matter": "M-1"})
        r = self.call("GET", "/api/cases/file", {"matter": "M-1", "path": "CASE.md"})
        old = r["text"]
        self.call("POST", "/api/cases/save", body={"matter": "M-1", "path": "CASE.md", "text": "v2", "expect_mtime": r["mtime"]})
        hist = list((cases.MATTERS / "M-1" / ".history").iterdir())
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0].read_text(), old)
        os.utime(cases.MATTERS / "M-1" / "CASE.md", (1, 1))  # someone else changed it
        with self.assertRaises(ApiError) as e:
            self.call("POST", "/api/cases/save", body={"matter": "M-1", "path": "CASE.md", "text": "v3", "expect_mtime": r["mtime"]})
        self.assertEqual(e.exception.status, 409)
        self.assertEqual((cases.MATTERS / "M-1" / "CASE.md").read_text(), "v2")

    def test_new_file_never_overwrites(self):
        self.call("POST", "/api/cases/create", body={"matter": "M-1"})
        self.call("POST", "/api/cases/save", body={"matter": "M-1", "path": "notes/a.md", "text": "one", "new": True})
        with self.assertRaises(ApiError):
            self.call("POST", "/api/cases/save", body={"matter": "M-1", "path": "notes/a.md", "text": "two", "new": True})
        self.assertEqual((cases.MATTERS / "M-1" / "notes" / "a.md").read_text(), "one")

    def test_all_files_newest_first_and_evidence_hidden(self):
        self.call("POST", "/api/cases/create", body={"matter": "M-1"})
        (cases.NOTES / "Evidence" / "M-1").mkdir(parents=True)
        (cases.NOTES / "Evidence" / "M-1" / "E-0001.pdf").write_text("x")
        (cases.NOTES / "Missions").mkdir()
        (cases.NOTES / "Missions" / "NX-1.md").write_text("report")
        os.utime(cases.NOTES / "Missions" / "NX-1.md", (time.time() + 100,) * 2)
        r = self.call("GET", "/api/cases/files", {"limit": "10"})
        self.assertEqual(r["items"][0]["rel"], "Missions/NX-1.md")
        self.assertFalse(any("Evidence" in e["rel"] for e in r["items"]))
        with self.assertRaises(ApiError):
            self.call("GET", "/api/cases/note", {"rel": "Evidence/M-1/E-0001.pdf"})
        with self.assertRaises(ApiError):
            self.call("GET", "/api/cases/note", {"rel": "../secret.md"})

    def test_attribution_parsing(self):
        root = str(cases.MATTERS)
        wf = json.dumps([{"function": {"name": "write_file", "arguments": json.dumps({"path": root + "/M-1/A.md", "content": "x"})}}])
        sh = json.dumps([{"function": {"name": "terminal", "arguments": json.dumps({"command": "cd %s/M-1 && cat > B.md <<'EOF'\nhi\nEOF" % root})}},
                         {"function": {"name": "terminal", "arguments": json.dumps({"command": "cat %s/M-1/C.md" % root})}},
                         {"function": {"name": "terminal", "arguments": json.dumps({"command": "echo hi >> %s/M-1/D.md" % root})}}])
        self.assertEqual(cases._writes(wf, root), ["M-1/A.md"])
        self.assertEqual(sorted(cases._writes(sh, root)), ["M-1/B.md", "M-1/D.md"])  # a read is not a write


class MailboxImportTest(unittest.TestCase):
    RAW = (b"From: A <a@x.com>\r\nTo: b@y.com\r\nSubject: Re: Bail / hearing?\r\nDate: Fri, 30 Oct 2026 10:00:00 +0000\r\nMessage-ID: <m1@x>\r\n"
           b"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\nContent-Type: text/html\r\n\r\n<p>Hello<br>there</p><script>x()</script>\r\n"
           b"--B\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=\"../../evil name.pdf\"\r\n\r\nPDFDATA\r\n--B--\r\n")

    def test_folder_names_decode_and_quote(self):
        self.assertEqual(mailbox.decode_name("Caf&AOk- &- Co"), "Caf\u00e9 & Co")
        self.assertEqual(mailbox._quote('a "b"'), '"a \\"b\\""')

    def test_save_is_safe_and_not_repeated(self):
        with tempfile.TemporaryDirectory() as t:
            dest, index = Path(t), {}
            self.assertEqual(mailbox._save_one(self.RAW, "Inbox", 7, dest, index), "saved")
            self.assertEqual(mailbox._save_one(self.RAW, "Inbox", 7, dest, index), "skipped")
            md = next(dest.glob("*.md")).read_text()
            self.assertIn("Hello", md)
            self.assertNotIn("x()", md)
            atts = list((dest / "attachments").iterdir())
            self.assertEqual(len(atts), 1)
            self.assertEqual(atts[0].parent, dest / "attachments")   # a hostile file name cannot leave the folder
            self.assertEqual(atts[0].read_bytes().strip(), b"PDFDATA")
            self.assertEqual(len(list((dest / "eml").iterdir())), 1)


class ReadParserTest(unittest.TestCase):
    def test_read_uses_the_modern_parser(self):
        """The legacy email parser has no get_body: reading an email failed with "'Message' object has no attribute 'get_body'"."""
        class FakeImap:
            def select(self, *a, **k): return "OK", [b"1"]
            def fetch(self, mid, what): return "OK", [(b"1 (BODY[] {10}", b"From: a@x.com\r\nSubject: Hi\r\n\r\nHello body\r\n"), b")"]
            def logout(self): pass
        old, firmail._imap = firmail._imap, lambda: FakeImap()
        try:
            out = firmail.read(1)
        finally:
            firmail._imap = old
        self.assertIn("Hello body", out)
        self.assertIn("Subject: Hi", out)


class OpsParseTest(unittest.TestCase):
    def test_tool_errors_and_slow_tools_are_recognised(self):
        e = ops.LINE.match("2026-10-31 10:26:09,707 WARNING [20261030_175648_341f08] agent.tool_executor: Tool mcp__firm_mail__mail_read returned error (2.34s): {\"error\": \"x\"}")
        self.assertEqual(e.group(2), "WARNING")
        t = ops.TOOL_ERR.match(e.group(4))
        self.assertEqual((t.group(1), t.group(2)), ("mcp__firm_mail__mail_read", "2.34"))
        d = ops.LINE.match("2026-10-31 10:26:04,139 INFO [s] agent.tool_executor: tool mcp__firm_mail__mail_inbox completed (23.28s, 6346 chars)")
        self.assertEqual(float(ops.TOOL_DONE.match(d.group(4)).group(2)), 23.28)

    def test_the_same_error_has_one_fingerprint_and_noise_is_ignored(self):
        self.assertEqual(ops._norm("Card t_0243 pid 245337 failed after 12s"), ops._norm("Card t_9999 pid 1 failed after 3s"))
        self.assertTrue(ops.NOISE.search("[Telegram] Connecting to Telegram (attempt 1/8)"))
        self.assertFalse(ops.NOISE.search("Tool search_files returned error"))


class MailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        firmail.DRAFTS, firmail.LOG = t / "drafts.json", t / "log.md"
        self.sent, self.tg = [], []
        firmail._telegram = lambda text: self.tg.append(text)
        firmail._send = lambda *a: self.sent.append(a) or "SENT"

    def tearDown(self):
        self.tmp.cleanup()

    def code(self):
        return self.tg[-1].split("code ")[1].split()[0]

    def test_code_goes_only_to_telegram(self):
        out = firmail.draft("a@b.com", "Subject", "Body", "M-1")
        self.assertNotIn(self.code(), out)
        self.assertNotIn(self.code(), firmail.DRAFTS.read_text())
        self.assertEqual(oct(firmail.DRAFTS.stat().st_mode & 0o777), "0o600")

    def test_right_code_sends_once(self):
        firmail.draft("a@b.com", "Subject", "Body")
        firmail.send("D1", self.code())
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][3], "operator (Telegram code)")
        with self.assertRaises(ValueError):
            firmail.send("D1", self.code())

    def test_dashboard_approval_sends_edited_text_and_keeps_failed_drafts(self):
        firmail.draft("a@b.com", "Subject", "Body", "M-1")
        self.assertEqual(firmail.pending()[0]["body"], "Body")
        firmail._send = lambda *a: (_ for _ in ()).throw(OSError("smtp down"))
        with self.assertRaises(OSError):
            firmail.approve("D1")
        self.assertEqual(len(firmail.pending()), 1)   # a failed send is not lost
        firmail._send = lambda *a: self.sent.append(a) or "SENT"
        firmail.approve("d1", subject="Fixed", body="New body")
        self.assertEqual(self.sent[-1][1:3], ("Fixed", "New body"))
        self.assertEqual(firmail.pending(), [])
        with self.assertRaises(ValueError):
            firmail.approve("D1")

    def test_wrong_codes_lock_the_draft(self):
        firmail.draft("a@b.com", "Subject", "Body")
        good = self.code()
        for _ in range(3):
            with self.assertRaises(ValueError):
                firmail.send("D1", "000000" if good != "000000" else "111111")
        with self.assertRaises(ValueError):
            firmail.send("D1", good)
        self.assertEqual(self.sent, [])

    def test_pending_list_hides_secrets_and_cancel_works(self):
        firmail.draft("a@b.com", "Subject", "Body", "M-1")
        p = firmail.pending()
        self.assertEqual([(x["id"], x["to"], x["matter"]) for x in p], [("D1", "a@b.com", "M-1")])
        self.assertNotIn(self.code(), json.dumps(p))
        self.assertFalse(any("code" in k for k in p[0]))
        firmail.cancel("d1")
        self.assertEqual(firmail.pending(), [])
        with self.assertRaises(ValueError):
            firmail.send("D1", self.code())
        with self.assertRaises(ValueError):
            firmail.cancel("D1")

    def test_expiry_and_validation(self):
        firmail.draft("a@b.com", "Subject", "Body")
        d = json.loads(firmail.DRAFTS.read_text())
        d["D1"]["at"] = time.time() - firmail.EXPIRES - 5
        firmail.DRAFTS.write_text(json.dumps(d))
        with self.assertRaises(ValueError):
            firmail.send("D1", self.code())
        for to in ("", "nobody", "a@b.com, c@d.com", "a@b"):
            with self.assertRaises(ValueError, msg=to):
                firmail.draft(to, "S", "B")
        with self.assertRaises(ValueError):
            firmail.draft("a@b.com", "", "B")


class AttachmentIndexTest(unittest.TestCase):
    def test_zip_unpacked_and_listed(self):
        import io, pathlib, tempfile, zipfile
        import attachments
        with tempfile.TemporaryDirectory() as d:
            a = pathlib.Path(d) / "attachments"
            a.mkdir()
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("notes.txt", "x" * 300)
                z.writestr("../evil.txt", "no")
                z.writestr("__MACOSX/._notes.txt", "junk")
            (a / "5-ab12-Archive.zip").write_bytes(buf.getvalue())
            (a / "5-ab12-logo.png").write_bytes(b"x" * 100)
            r = attachments.index(d)
            self.assertEqual(r["text"], 1)
            self.assertFalse((pathlib.Path(d).parent / "evil.txt").exists())
            md = (pathlib.Path(d) / "ATTACHMENTS.md").read_text()
            self.assertIn("notes.txt", md)
            self.assertNotIn("__MACOSX", md)


class ProviderCheckTest(unittest.TestCase):
    def test_classify_out_of_credit_and_other_states(self):
        import providers
        self.assertEqual(providers.classify("anthropic", 400, '{"error":{"message":"Your credit balance is too low to access the Anthropic API"}}')[0], "no_credit")
        self.assertEqual(providers.classify("openai", 429, '{"error":{"code":"insufficient_quota"}}')[0], "no_credit")
        self.assertEqual(providers.classify("openai", 402, "")[0], "no_credit")
        self.assertEqual(providers.classify("openai", 429, "slow down")[0], "rate_limited")
        self.assertEqual(providers.classify("openai", 401, "bad key")[0], "bad_key")
        self.assertEqual(providers.classify("anthropic", 529, "")[0], "down")
        self.assertEqual(providers.classify("anthropic", 200, "{}")[0], "ok")

    def test_probe_reports_each_state_without_leaking_the_key(self):
        import io, urllib.error, providers
        providers._key = lambda p: "sk-ant-usr-SECRETKEY"
        seen = {}

        def opener(req, timeout=0):
            seen["headers"] = {k.lower(): v for k, v in req.header_items()}
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(b'{"error":{"message":"Your credit balance is too low"}}'))
        r = providers.probe("anthropic", opener=opener)
        self.assertEqual(r["state"], "no_credit")
        self.assertNotIn("SECRETKEY", json.dumps(r))
        self.assertIn("authorization", seen["headers"])          # a login-style key goes the way Hermes sends it
        self.assertIn("claude-code", seen["headers"]["anthropic-beta"])

        def down(req, timeout=0):
            raise OSError("no route")
        self.assertEqual(providers.probe("openai", opener=down)["state"], "unreachable")
        providers._key = lambda p: ""
        self.assertEqual(providers.probe("openai")["state"], "no_key")

    def test_failover_coverage_reads_profile_configs(self):
        import pathlib, tempfile, providers, roster
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "config.yaml").write_text("model:\n  default: claude-opus-5-5\n  provider: anthropic\nfallback_model:\n  - provider: custom\n    model: gpt-5.2\n    base_url: https://api.openai.com/v1\n")
            (d / "profiles" / "alone").mkdir(parents=True)
            (d / "profiles" / "alone" / "config.yaml").write_text("model:\n  default: gpt-5.2\n  provider: custom\n  base_url: https://api.openai.com/v1\n")
            (d / "profiles" / "local").mkdir()
            (d / "profiles" / "local" / "config.yaml").write_text("model:\n  default: qwen\n  provider: custom\n  base_url: http://localhost:11434/v1\n")
            old_seats, old_home = roster.seats, roster._home
            roster.seats = lambda: ["default", "alone", "local"]
            roster._home = lambda p: d if p == "default" else d / "profiles" / p
            try:
                rows = {r["agent"]: r for r in providers.coverage()}
            finally:
                roster.seats, roster._home = old_seats, old_home
        self.assertTrue(rows["lead"]["protected"])
        self.assertEqual(rows["lead"]["fallback"][0]["provider"], "openai")
        self.assertFalse(rows["alone"]["protected"])      # a cloud agent with no fallback is flagged
        self.assertTrue(rows["local"]["protected"])       # a local agent does not depend on credit


class UsageTest(unittest.TestCase):
    def test_used_cached_and_local_are_kept_apart(self):
        import pathlib, sqlite3, tempfile, time, roster, usage
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            c = sqlite3.connect(d / "state.db")
            c.execute("CREATE TABLE sessions(model TEXT, billing_base_url TEXT, input_tokens INT, output_tokens INT, cache_read_tokens INT, actual_cost_usd REAL, estimated_cost_usd REAL, started_at REAL)")
            now = time.time()
            c.execute("INSERT INTO sessions VALUES('claude-sonnet-5-5','https://api.anthropic.com',100,50,900,0.5,NULL,?)", (now - 60,))
            c.execute("INSERT INTO sessions VALUES('qwen3.5-9b-64k','http://localhost:11434/v1',200,20,0,NULL,NULL,?)", (now - 60,))
            c.execute("INSERT INTO sessions VALUES('claude-sonnet-5-5','https://api.anthropic.com',999,1,0,9,NULL,?)", (now - 40 * 86400,))   # too old
            c.commit()
            c.close()
            old_seats, old_home = roster.seats, roster._home
            roster.seats, roster._home = (lambda: ["default"]), (lambda p: d)
            try:
                w = usage.summary()["windows"][0]
            finally:
                roster.seats, roster._home = old_seats, old_home
        self.assertEqual(w["sessions"], 2)
        self.assertEqual(w["fresh"], 370)
        self.assertEqual(w["cached"], 900)
        self.assertEqual(w["local"], 220)
        self.assertEqual(w["cloud_cache_pct"], 90.0)
        self.assertEqual(w["cost_usd"], 0.5)


if __name__ == "__main__":
    unittest.main()


class HealthFixTest(unittest.TestCase):
    def test_local_context_fix_ignores_the_fallback_block(self):
        """A cloud agent names Ollama only in fallback_model: its primary model must stay as it is."""
        import tempfile, pathlib, roster, healthctl
        d = pathlib.Path(tempfile.mkdtemp())
        f = d / "config.yaml"
        f.write_text('model:\n  default: "claude-opus-5-5"\n  provider: "anthropic"\nfallback_model:\n  - provider: custom\n    model: qwen3.5-unc-64k\n    base_url: http://localhost:11434/v1\n')
        old = healthctl._configs
        healthctl._configs = lambda: [("x", f)]
        try:
            self.assertEqual(healthctl.fix_local_context(), [])
        finally:
            healthctl._configs = old
        self.assertIn("claude-opus-5-5", f.read_text())


class LeadsNoteTest(unittest.TestCase):
    NOTE = ("# Leads\n\nProspects for X.\n\n## List A - Customers\n\n1. Oasis LLP (CPA firm) - Markham / Richmond Hill office\n   - Does: audit and tax.\n"
            "   - Why it likely needs IT: about 13 named staff.\n   - Evidence: https://oasisllp.ca/team/\n   - Published contact: 905-000-0000.\n\n"
            "## List B - Partners\n\n1. Logics Technology - Richmond Hill. Size unknown. Managed IT. Source: https://logics.example/\n")

    def test_rows_read_back_from_the_note(self):
        import leads
        rows, _ = leads.parse(self.NOTE)
        a, b = rows
        self.assertEqual((a["kind"], a["name"], a["town"], a["industry"], a["size"]), ("customer", "Oasis LLP", "Markham", "Accounting", "13"))
        self.assertEqual(a["links"], ["https://oasisllp.ca/team/"])
        self.assertEqual((b["kind"], b["name"], b["town"]), ("partner", "Logics Technology", "Richmond Hill"))


class CompanyMailTest(unittest.TestCase):
    def test_other_company_has_its_own_account_and_never_the_law_firms(self):
        import json, pathlib, tempfile, company, firmail
        root = pathlib.Path(tempfile.mkdtemp())
        old, company.ROOT = company.ROOT, root
        try:
            with company.use("acme"):
                with self.assertRaises(RuntimeError):
                    firmail._acct()                      # no mail.json: no mailbox, and not the law firm's
                (root / "acme").mkdir()
                (root / "acme" / "mail.json").write_text(json.dumps({"user": "a@gmail.com", "pass_file": str(root / "p")}))
                a = firmail._acct()
                self.assertEqual((a["user"], a["smtp"], a["append_sent"]), ("a@gmail.com", "smtp.gmail.com", False))
                self.assertEqual(a["drafts"], root / "acme" / "mail-drafts.json")
                self.assertTrue(firmail.draft("x@example.com", "Hi", "Body").startswith("Draft D1 is waiting for the operator"))   # no Telegram: dashboard approval
        finally:
            company.ROOT = old
