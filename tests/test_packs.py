import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import packs  # noqa: E402

FIELDS = {"pack_id", "app_id", "group", "name", "license", "license_review", "repository", "commit",
          "protocol_version", "python_minor", "default_enabled", "capabilities", "summary"}


def call(con, tool, **a):
    return packs.handle(tool, a, {}, con)


class PackTests(unittest.TestCase):
    def setUp(self):
        self.con = self.enterContext(closing(sqlite3.connect(":memory:")))

    def test_catalog_fields(self):
        cat = json.loads((ROOT / "rocko-packs.json").read_text("utf-8"))
        assert {p["pack_id"] for p in cat["packs"]} == {
            "analysis", "essentia", "fx", "synths", "heart", "ace-flash-gguf", "ace-flash-studio", "deformer",
        }
        for p in cat["packs"]:
            assert set(p) == FIELDS and p["commit"] is None and p["repository"] is None
            assert p["license_review"] == "pending"
        by_id = {p["pack_id"]: p for p in cat["packs"]}
        assert by_id["heart"]["python_minor"] == 12
        assert by_id["ace-flash-gguf"]["license"] == "Apache-2.0"
        assert by_id["ace-flash-studio"]["license"] == "Apache-2.0"


    def test_gpl_off_by_default(self):
        cat = json.loads((ROOT / "rocko-packs.json").read_text("utf-8"))
        assert all(p["default_enabled"] is False for p in cat["packs"])
        assert {p["pack_id"] for p in cat["packs"] if p["license"] == "GPL-3.0"} == {"fx", "synths"}


    def test_defaults_without_table_and_no_write(self):
        con = self.con
        r = call(con, "pack_list")
        assert r["ok"] and all(p["status"] == "unknown" and not p["enabled"] for p in r["packs"])
        assert con.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


    def test_enable_refused_until_installed(self):
        con = self.con
        r = call(con, "pack_set", pack_id="fx", enabled=True)
        assert not r["ok"] and r["error"]["code"] == "pack.not_installed"
        assert call(con, "pack_set", pack_id="fx", status="installed", installed_version="0.1.0")["ok"]
        r = call(con, "pack_set", pack_id="fx", enabled=True)
        assert r["ok"] and r["pack"]["enabled"] is True
        r = call(con, "pack_set", pack_id="fx", status="missing")
        assert r["pack"]["enabled"] is False


    def test_bad_inputs(self):
        con = self.con
        assert call(con, "pack_set", pack_id="nope")["error"]["code"] == "pack.unknown"
        assert call(con, "pack_set", pack_id="fx", status="x")["error"]["code"] == "pack.bad_status"


    def test_update_plan_never_removes(self):
        for pid in ("fx", "heart", "ace-flash-gguf", "ace-flash-studio", "synths"):
            r = call(self.con, "pack_update_plan", pack_id=pid)
            assert r["ok"] and r["steps"] and r["data_note"] and r["permission_note"]
            assert "remove" not in json.dumps(r).lower()
