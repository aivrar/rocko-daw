"""Optional sub-pack registry for rocko-daw. Companion apps are never imported."""
import json
from pathlib import Path

import instrument_packs

CATALOG = Path(__file__).resolve().parent.parent / "rocko-packs.json"
STATUSES = ("unknown", "missing", "installed", "disabled", "update_available", "failed")
ACTIVE = ("installed", "update_available")
SQL = ("CREATE TABLE IF NOT EXISTS daw_packs (pack_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, "
       "status TEXT NOT NULL DEFAULT 'unknown', installed_version TEXT, available_version TEXT, checked_at TEXT)")


def _err(code, message):
    return {"ok": False, "error": {"code": code, "message": message}}


def _catalog():
    return {p["pack_id"]: p for p in json.loads(CATALOG.read_text("utf-8"))["packs"]}


def _state(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daw_packs'").fetchone():
        return {}
    q = "SELECT pack_id, enabled, status, installed_version, available_version, checked_at FROM daw_packs"
    return {r[0]: r for r in con.execute(q)}


def _view(p, r):
    r = r or (p["pack_id"], int(p["default_enabled"]), "unknown", None, None, None)
    view = {"pack_id": p["pack_id"], "app_id": p["app_id"], "name": p["name"], "license": p["license"],
            "license_review": p["license_review"], "enabled": bool(r[1]), "status": r[2],
            "summary": p["summary"]}
    if r[3] is not None:
        view["installed_version"] = r[3]
    if r[4] is not None:
        view["available_version"] = r[4]
    if r[5] is not None:
        view["checked_at"] = r[5]
    return view


def _plan(p):
    new_id = p["app_id"] + "-next"
    return {"ok": True, "pack_id": p["pack_id"], "steps": [
        "Publish the new release of %s as a separate app with a version-suffixed app_id such as %s." % (p["app_id"], new_id),
        "Review its licence and manifest, then install it from the host Apps panel.",
        "Check it in the Apps panel and record the result with pack_set (status, installed_version).",
        "Switch the DAW preference to the new app once the check passes.",
        "Keep the previous app installed and disabled so you can roll back by switching the preference."],
        "data_note": "Projects live only in rocko-daw. A pack holds no project data, so a side-by-side release leaves projects untouched.",
        "permission_note": "The host has no in-place update. Installing, enabling and disabling happen in the Apps panel and need your approval; this tool changes nothing there."}


def handle(tool, arguments, context, con):
    cat = _catalog()
    args = arguments or {}
    ctx = context or {}
    folder = Path(ctx.get("app_dir") or (Path(ctx["db_path"]).parent.parent if ctx.get("db_path") else CATALOG.parent))
    if tool == "pack_list":
        st = _state(con)
        companions = [_view(p, st.get(i)) for i, p in cat.items()]
        if args.get("category") or args.get("commercial_only"):
            companions = []  # Old companion manifests have no commercial-use classification.
        if args.get("installed_only"):
            companions = [p for p in companions if p["status"] in ACTIVE]
        modular = instrument_packs.list_packs(folder, category=args.get("category"),
                                             commercial_only=args.get("commercial_only", False),
                                             installed_only=args.get("installed_only", False))
        for pack in modular:
            pack.update(enabled=pack["installed"], app_id="rocko-daw", license_review="pending")
            if not pack["installed"] and not ctx:
                pack["status"] = "unknown"
        if ctx.get("db_path"):
            # The host's legacy pack_list schema is closed. The instrument
            # catalog carries the full typed metadata for the pack manager.
            fields = ("pack_id", "app_id", "name", "license", "license_review", "enabled", "status", "summary")
            modular = [{key: pack[key] for key in fields} for pack in modular]
        return {"ok": True, "packs": companions + modular}
    pid = args.get("pack_id")
    if tool in ("pack_set", "pack_update_plan"):
        if tool == "pack_update_plan" and pid in instrument_packs.PACK_CATALOG:
            pack = instrument_packs.PACK_CATALOG[pid]
            use = "Commercial-safe catalog" if pack["commercial_safe"] else "Personal/research only"
            return {"ok": True, "pack_id": pid, "steps": [
                f"Review {pack['name']} ({pack['license']}). {use}.",
                f"Allow {pack['size_mb']} MB plus staging space and check the {pack['vram_gb']:g} GB VRAM requirement.",
                f"Use instrument_action install_pack with pack_id={pid} and accept_license=true.",
                "Check installed status in the instrument catalog before rendering."],
                "data_note": "Pack assets are staged separately from project data.",
                "permission_note": "Only an explicit license acceptance starts installation."}
        if pid not in cat:
            return _err("pack.unknown", "Unknown pack_id: %r" % (pid,))
        if tool == "pack_update_plan":
            return _plan(cat[pid])
        return _set(cat[pid], arguments, con)
    return _err("pack.unknown_tool", "Unknown tool: %r" % (tool,))


def _set(p, a, con):
    cur = _view(p, _state(con).get(p["pack_id"]))
    new = dict(cur)
    for k in ("enabled", "status", "installed_version", "available_version", "checked_at"):
        if k in a:
            new[k] = a[k]
    if not isinstance(new["enabled"], bool):
        return _err("pack.bad_value", "enabled must be true or false.")
    if new["status"] not in STATUSES:
        return _err("pack.bad_status", "status must be one of: " + ", ".join(STATUSES))
    for k in ("installed_version", "available_version", "checked_at"):
        if new.get(k) is not None and not isinstance(new[k], str):
            return _err("pack.bad_value", k + " must be a string or null.")
    if new["enabled"] and new["status"] not in ACTIVE:
        if a.get("enabled") is True:
            return _err("pack.not_installed", "Install %s from the Apps panel and record its status first." % p["app_id"])
        new["enabled"] = False
    con.execute(SQL)
    con.execute("INSERT OR REPLACE INTO daw_packs VALUES (?,?,?,?,?,?)",
                (p["pack_id"], int(new["enabled"]), new["status"], new.get("installed_version"),
                 new.get("available_version"), new.get("checked_at")))
    pack_out = {k: v for k, v in new.items() if v is not None}
    return {"ok": True, "pack": pack_out}
