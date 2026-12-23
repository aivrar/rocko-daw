# Optional packs

Optional features are separate companion apps. Each has its own repository, licence, venv and release. rocko-daw never nests or imports them. The app manifest has no pack, licence or update field, so the catalog lives in `rocko-packs.json`.

All packs are off by default and `license_review` is pending. GPLv3 engines (pedalboard, Surge XT, Vital, LSP, Calf, Cardinal, SuperCollider) exist only in companion apps. HeartMuLa has its own Python 3.12 app.

## Tools (packs.py, table `daw_packs`)
- `pack_list`: read-only. With no table it returns catalog defaults with status `unknown`.
- `pack_set`: records enabled, status, versions and checked_at. The DAW cannot inspect other apps, so you report status after checking the Apps panel. `enabled` is only the DAW's preference. Enabling a pack that is not installed fails with `pack.not_installed`.
- `pack_update_plan`: returns steps, `data_note` and `permission_note`.

The caller owns the sqlite connection and commits.

## Updating
The host has no in-place update. Install a reviewed release under a version-suffixed app_id, check it, switch the preference, and keep the old app for rollback. Projects live only in rocko-daw.

Release `commit` and `repository` stay null until a pack is released.
