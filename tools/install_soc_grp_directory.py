"""Install the SOC-GRP lookup and policy in the existing local RAG and Hermes runtimes."""

import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import NamedTemporaryFile

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE / "server"))
import soc_grp_directory as directory


RAG = Path("D:/project/socomec-rag")
RAG_SERVER = RAG / "socomec_rag/server.py"
RAG_CONNECTORS = RAG / "socomec_rag/connectors"
RAG_FIXTURES = RAG / "fixtures/it"
LEGACY_RUNBOOK = "soc_grp_directory_lookups.md"
RUNBOOK_NAME = f"imported/{LEGACY_RUNBOOK}"
RAG_CHAT_ANCHOR = "        from .security.access import user_groups as _ug\n"
RAG_CHAT_ROUTING = """        from .connectors import soc_grp_directory
        if directory_request := soc_grp_directory.directory_request(question):
            operator = self.db.one("SELECT role FROM users WHERE id=? AND active=1", (uid,))
            answer = soc_grp_directory.answer(
                directory_request, authorized=bool(operator and operator["role"] == "admin")
            )
            events.put({"type": "token", "text": answer})
            events.put({"type": "done", "answer": answer, "engine": "active_directory",
                        "citations": [], "epoch": get_global_epoch(self.db),
                        "took_ms": int((time.time() - started) * 1000)})
            return
"""
POLICY_START = "<!-- BEGIN SOC-GRP DIRECTORY POLICY -->"
POLICY_END = "<!-- END SOC-GRP DIRECTORY POLICY -->"
RELATED_PROFILES = ("dispatcher", "helpdesk", "identity-access", "endpoint", "m365",
                    "itsm-reporting", "research", "network-ops", "security-compliance", "servers-virt")


def write_if_changed(path, data):
    if path.exists() and path.read_bytes() == data:
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary.write(data)
    staged = Path(temporary.name)
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def rendered_rag_server():
    source = RAG_SERVER.read_text(encoding="utf-8")
    if RAG_CHAT_ROUTING not in source:
        if source.count(RAG_CHAT_ANCHOR) != 1 or "soc_grp_directory" in source:
            raise RuntimeError("Ask Sean chat route changed; inspect it before installing.")
        source = source.replace(RAG_CHAT_ANCHOR, RAG_CHAT_ROUTING + RAG_CHAT_ANCHOR, 1)
    compile(source, str(RAG_SERVER), "exec")
    return source


def rendered_profile(path):
    text = path.read_text(encoding="utf-8-sig")
    section = f"{POLICY_START}\n{directory.POLICY}\n{POLICY_END}"
    if POLICY_START not in text and POLICY_END not in text:
        return text.rstrip() + "\n\n" + section + "\n"
    start, end = text.find(POLICY_START), text.find(POLICY_END)
    if start < 0 or end < start or text.count(POLICY_START) != 1 or text.count(POLICY_END) != 1:
        raise RuntimeError("Invalid managed policy markers in " + str(path))
    return text[:start] + section + text[end + len(POLICY_END):]


def main():
    if not directory.CONTROLLERS:
        raise RuntimeError("Configure approved directory controllers in server/soc_grp_directory.local.json first.")
    source = rendered_rag_server()
    acl_path = RAG_FIXTURES / "acl.json"
    acl = json.loads(acl_path.read_text(encoding="utf-8-sig"))
    acl[RUNBOOK_NAME] = {
        "title": "SOC-GRP Active Directory account lookups",
        "public": False,
        "grants": [
            {"grantee_type": "group", "grantee_id": group, "effect": "allow"}
            for group in ("g_it_priv", "g_it_leads")
        ],
    }
    acl[LEGACY_RUNBOOK] = acl[RUNBOOK_NAME]
    sys.path.insert(0, str(RAG))
    from socomec_rag.config import load_config, resolve_db_path

    # This runs with Ask Sean stopped so a worker with a stale ACL cannot
    # re-index the original copy while it is being retired.
    with sqlite3.connect(resolve_db_path(load_config())) as db:
        retired = db.execute(
            "SELECT id FROM documents WHERE external_id = ? AND (status != 'deleted' OR public != 0)",
            (LEGACY_RUNBOOK,),
        ).fetchall()
        for (doc_id,) in retired:
            db.execute("UPDATE documents SET public=0, status='deleted' WHERE id=?", (doc_id,))
            db.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
            db.execute("DELETE FROM doc_grants WHERE doc_id=?", (doc_id,))
        if retired:
            db.execute("UPDATE epoch SET value=value+1 WHERE key='global'")
    hermes = Path(os.environ.get("HERMES_HOME") or (Path(os.environ["LOCALAPPDATA"]) / "hermes"))
    profiles = [hermes / "SOUL.md", *(hermes / "profiles" / profile / "SOUL.md" for profile in RELATED_PROFILES)]
    policies = [(path, rendered_profile(path)) for path in profiles if path.is_file()]
    for suffix in (".py", ".ps1"):
        name = "soc_grp_directory" + suffix
        write_if_changed(RAG_CONNECTORS / name, (WORKSPACE / "server" / name).read_bytes())
    write_if_changed(RAG_CONNECTORS / directory.CONTROLLER_CONFIG.name,
                     directory.CONTROLLER_CONFIG.read_bytes())
    # Install the restricted ACL before the document exists for the ingestion worker.
    write_if_changed(acl_path, (json.dumps(acl, ensure_ascii=False, indent=2) + "\n").encode())
    (RAG_FIXTURES / RUNBOOK_NAME).parent.mkdir(exist_ok=True)
    write_if_changed(RAG_FIXTURES / RUNBOOK_NAME, directory.runbook().encode())
    (RAG_FIXTURES / LEGACY_RUNBOOK).unlink(missing_ok=True)
    write_if_changed(RAG_SERVER, source.encode())
    for path, policy in policies:
        write_if_changed(path, policy.encode())
    print(f"Installed Ask Sean lookup, restricted runbook, and {len(policies)} Hermes profile policies.")


if __name__ == "__main__":
    main()
