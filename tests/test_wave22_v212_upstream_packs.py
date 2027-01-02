"""Tests for direct upstream pack installers, VST3 pipe isolation, and Audiobox pylib loading."""
from __future__ import annotations

import io
from pathlib import Path
import sys
import tarfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import critic  # noqa: E402
import instrument_packs as ip  # noqa: E402


def _make_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


class Wave22UpstreamPacksTests(unittest.TestCase):
    def test_unzip_skips_macos_appledouble_entries(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            arc = root / "ir.zip"
            arc.write_bytes(_make_zip_bytes([
                ("EchoThief/Hall.wav", b"RIFF1234"),
                ("__MACOSX/EchoThief/._Hall.wav", b"junk"),
                ("EchoThief/._Hidden.wav", b"junk2"),
            ]))
            dest = root / "out"
            dest.mkdir()
            ip._unzip(arc, dest, 1024 * 1024, samples_only=True)
            files = [p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()]
            self.assertEqual(files, ["EchoThief/Hall.wav"])

    def test_release_prefers_stable_over_nightly(self):
        sha_n = "a" * 64
        sha_s = "b" * 64
        fake_releases = [
            {
                "tag_name": "Nightly",
                "draft": False,
                "prerelease": False,
                "assets": [{"name": "Dexed-1.1.1-NIGHTLY-lnx.zip", "digest": f"sha256:{sha_n}",
                            "browser_download_url": "https://example.org/nightly.zip"}],
            },
            {
                "tag_name": "v1.1.1",
                "draft": False,
                "prerelease": False,
                "assets": [{"name": "Dexed-1.1.1-lnx.zip", "digest": f"sha256:{sha_s}",
                            "browser_download_url": "https://example.org/stable.zip"}],
            },
        ]
        orig = ip._metadata
        try:
            ip._metadata = lambda url, timeout: fake_releases
            pin = ip._release("asb2m10/dexed", ["Dexed-*-lnx.zip"], 10)
            self.assertEqual(pin["sha256"], sha_s)
            self.assertEqual(pin["url"], "https://example.org/stable.zip")
        finally:
            ip._metadata = orig

    def test_upstream_ir_and_sfz_band_pro_fallback(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / "app"
            app.mkdir()
            models = root / "models"
            models.mkdir()
            ir_zip = _make_zip_bytes([
                ("EchoThief/Chamber.wav", b"wavdata"),
                ("__MACOSX/EchoThief/._Chamber.wav", b"junk"),
            ])
            sfz_zips = [
                _make_zip_bytes([("repo/emily_guitar.sfz", b"<region>"), ("repo/g.wav", b"1")]),
                _make_zip_bytes([("repo/electric_guitar.sfz", b"<region>"), ("repo/eg.wav", b"1")]),
                _make_zip_bytes([("repo/blue_bass.sfz", b"<region>"), ("repo/b.wav", b"1")]),
                _make_zip_bytes([("repo/double_bass.sfz", b"<region>"), ("repo/db.wav", b"1")]),
                _make_zip_bytes([("repo/bear_sax.sfz", b"<region>"), ("repo/s.wav", b"1")]),
                _make_zip_bytes([("repo/synth_choir.sfz", b"<region>"), ("repo/c.wav", b"1")]),
            ]
            url_map = {ip._ECHOTHIEF_IR_ZIP: ir_zip}
            for u, blob in zip(ip._SFZ_BAND_PRO_ZIPS, sfz_zips, strict=True):
                url_map[u] = blob

            orig_root = ip.pack_storage_root
            orig_meta = ip._metadata
            orig_open = ip._open
            try:
                ip.pack_storage_root = lambda _app: models / "daw"
                ip._metadata = lambda url, timeout: []
                ip._open = lambda url, timeout: io.BytesIO(url_map[url])

                res_ir = ip.install_pack(app, "ir-convolution-pack", accept_license=True)
                self.assertTrue(res_ir["installed"])
                self.assertTrue((models / "daw/ir-convolution-pack/EchoThief/Chamber.wav").is_file())

                res_band = ip.install_pack(app, "sfz-band-pro", accept_license=True)
                self.assertTrue(res_band["installed"])
                self.assertGreaterEqual(res_band["files"], 12)
            finally:
                ip.pack_storage_root = orig_root
                ip._metadata = orig_meta
                ip._open = orig_open

    def test_vst3_rel_path_normalizes_bundle_prefix(self):
        self.assertEqual(
            ip._vst3_rel_path("lsp-plugins-1.2.38/VST3/lsp-plugins.vst3/Contents/x86_64-linux/lsp-plugins.so").as_posix(),
            "lsp-plugins.vst3/Contents/x86_64-linux/lsp-plugins.so",
        )
        self.assertIsNone(ip._vst3_rel_path("lsp-plugins-1.2.38/LV2/lsp.so"))

    def test_extract_vst3_from_tar_preserves_bundle(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            arc = root / "namix.tar.gz"
            with tarfile.open(arc, "w:gz") as tar:
                info = tarfile.TarInfo("NAMix-0.10.0/NAMix.vst3/Contents/x86_64-linux/NAMix.so")
                info.size = 4
                tar.addfile(info, io.BytesIO(b"\x7fELF"))
            plugins = root / "plugins"
            plugins.mkdir()
            ip._extract_vst3_from_tar(arc, plugins, 1024 * 1024, "r:gz")
            self.assertTrue((plugins / "NAMix.vst3/Contents/x86_64-linux/NAMix.so").is_file())

    def test_critic_aesthetics_adds_pack_pylib_to_sys_path(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td)
            pylib = ckpt / "pylib"
            pkg = pylib / "audiobox_aesthetics"
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "infer.py").write_text("def initialize_predictor(w): return {'loaded': w}\n", encoding="utf-8")
            (ckpt / "audiobox").mkdir()
            (ckpt / "audiobox/checkpoint.pt").write_bytes(b"pt")
            old_path = list(sys.path)
            old_cache = dict(critic._MODEL_CACHE)
            old_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k.startswith("audiobox_aesthetics")}
            try:
                pred = critic._aesthetics(ckpt)
                self.assertIn("checkpoint.pt", pred["loaded"])
            finally:
                critic._MODEL_CACHE.clear()
                critic._MODEL_CACHE.update(old_cache)
                for k in list(sys.modules):
                    if k.startswith("audiobox_aesthetics"):
                        sys.modules.pop(k, None)
                sys.modules.update(old_mods)
                sys.path[:] = old_path


if __name__ == "__main__":
    unittest.main()
