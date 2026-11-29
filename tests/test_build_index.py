"""Tests hors ligne du script de construction du catalogue.

Lancer : python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_index as bi  # noqa: E402

# Les messages volontairement invalides des tests ne doivent pas devenir des annotations GitHub.
os.environ.pop("GITHUB_ACTIONS", None)

SIGNER_OK = "a" * 64
SIGNER_BAD = "b" * 64

BADGING = """package: name='org.fossify.gallery' versionCode='52' versionName='1.14.3' platformBuildVersionName='16' compileSdkVersion='36'
minSdkVersion:'26'
targetSdkVersion:'36'
application-label:'Gallery'
native-code: 'arm64-v8a'
"""

APKSIGNER = """Signer #1 certificate DN: CN=Fossify
Signer #1 certificate SHA-256 digest: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
Signer #1 certificate SHA-1 digest: 0000000000000000000000000000000000000000
"""


def asset(asset_id: int, name: str, updated: str = "2026-11-21T17:10:55Z", size: int = 1000) -> dict:
    return {
        "id": asset_id, "name": name, "size": size, "updated_at": updated, "state": "uploaded",
        "browser_download_url": f"https://github.com/o/r/releases/download/v1/{name}",
    }


class FakeSource:
    def __init__(self, repo: dict | None, releases: list[dict]) -> None:
        self._repo, self._releases = repo, releases
        self.downloads: list[str] = []

    def repo(self, full_name):
        return self._repo

    def releases(self, full_name):
        return self._releases

    def probe(self, url):
        if url.endswith("fastlane/metadata/android/en-US/images/icon.png"):
            return 200, "image/png", ""
        return 404, "", ""

    def download(self, url, dest: Path) -> str:
        self.downloads.append(url)
        dest.write_bytes(b"apk")
        return "c" * 64


class FakeInspector:
    available = True

    def __init__(self, by_name: dict[str, dict]) -> None:
        self.by_name = by_name

    def inspect(self, apk: Path) -> dict:
        for name, info in self.by_name.items():
            if apk.name.endswith(f"-{info['_id']}.apk"):
                return {k: v for k, v in info.items() if k != "_id"} | {"signatureValid": True}
        raise AssertionError(f"APK inattendu {apk}")


REPO = {
    "full_name": "FossifyOrg/Gallery", "html_url": "https://github.com/FossifyOrg/Gallery",
    "description": "A gallery app", "stargazers_count": 1200, "archived": False,
    "default_branch": "main", "homepage": "", "license": {"spdx_id": "GPL-3.0"},
    "owner": {"login": "FossifyOrg", "avatar_url": "https://avatars.githubusercontent.com/u/1?v=4"},
}


def info(asset_id, pkg="org.fossify.gallery", code=52, abis=("arm64-v8a",), signer=SIGNER_OK):
    return {"_id": asset_id, "packageName": pkg, "versionCode": code, "versionName": "1.14.3",
            "minSdk": 26, "abis": list(abis), "signer": signer}


class ParsingTests(unittest.TestCase):
    def test_parse_badging(self):
        parsed = bi.parse_badging(BADGING)
        self.assertEqual(parsed["packageName"], "org.fossify.gallery")
        self.assertEqual(parsed["versionCode"], 52)
        self.assertEqual(parsed["minSdk"], 26)
        self.assertEqual(parsed["abis"], ["arm64-v8a"])

    def test_parse_badging_old_aapt_format(self):
        parsed = bi.parse_badging("package: name='a.b' versionCode='3' versionName='1'\nsdkVersion:'21'\n")
        self.assertEqual(parsed["minSdk"], 21)
        self.assertEqual(parsed["abis"], [])

    def test_parse_signer_lowercases(self):
        self.assertEqual(bi.parse_signer(APKSIGNER), "a" * 64)

    def test_parse_signers_recent_apksigner_format(self):
        text = ("V2 Signer: certificate DN: CN=x\n"
                "V2 Signer: certificate SHA-256 digest: " + "C" * 64 + "\n"
                "V3.0 Signer: certificate SHA-256 digest: " + "c" * 64 + "\n"
                "V3.1 Signer: certificate SHA-256 digest: " + "d" * 64 + "\n")
        self.assertEqual(bi.parse_signers(text), ["c" * 64, "d" * 64])
        self.assertEqual(bi.parse_signer(text), "c" * 64)

    def test_parse_signer_with_key_rotation(self):
        text = "Signer (minSdkVersion=33, maxSdkVersion=2147483647) certificate SHA-256 digest: " + "B" * 64
        self.assertEqual(bi.parse_signer(text), "b" * 64)


class ReleaseSelectionTests(unittest.TestCase):
    def test_skips_prerelease_and_drafts_and_non_apk(self):
        releases = [
            {"tag_name": "v3-beta", "prerelease": True, "assets": [asset(1, "app.apk")]},
            {"tag_name": "v2", "draft": True, "assets": [asset(2, "app.apk")]},
            {"tag_name": "v1", "assets": [asset(3, "app.apk.idsig"), asset(4, "app-release.apk")]},
        ]
        rel, assets = bi.pick_release(releases, {"id": "a.b"})
        self.assertEqual(rel["tag_name"], "v1")
        self.assertEqual([a["id"] for a in assets], [4])

    def test_pattern_with_lookahead(self):
        releases = [{"tag_name": "v1", "assets": [
            asset(1, "app-arm64-v8a-fdroid-release.apk"), asset(2, "app-arm64-v8a-release.apk"),
            asset(3, "app-release.apk")]}]
        _, assets = bi.pick_release(releases, {"id": "a.b", "apkPattern": r"^app-(?!.*fdroid).*release\.apk$"})
        self.assertEqual([a["id"] for a in assets], [2, 3])

    def test_prerelease_allowed_when_requested(self):
        releases = [{"tag_name": "v3-beta", "prerelease": True, "assets": [asset(1, "app.apk")]}]
        rel, _ = bi.pick_release(releases, {"id": "a.b", "includePrereleases": True})
        self.assertEqual(rel["tag_name"], "v3-beta")


class BuildTests(unittest.TestCase):
    entry = {"id": "org.fossify.gallery", "name": "Fossify Gallery", "repo": "FossifyOrg/Gallery",
             "categories": ["Photo"]}

    def releases(self):
        return [{"tag_name": "1.14.3", "name": "1.14.3", "published_at": "2026-11-21T17:10:55Z",
                 "html_url": "https://github.com/FossifyOrg/Gallery/releases/tag/1.14.3",
                 "body": "Notes\r\nde version",
                 "assets": [asset(52, "gallery-52-foss-arm64-v8a-release.apk"),
                            asset(99, "other-app.apk")]}]

    def run_build(self, entry=None, inspector=None, previous=None, strict=False):
        report = bi.Report()
        src = FakeSource(REPO, self.releases())
        inspector = inspector or FakeInspector({"a": info(52), "b": info(99, pkg="com.other")})
        index = bi.build_index([entry or self.entry], src, inspector, previous, report, strict=strict)
        return index, report, src

    def test_full_record(self):
        index, report, _ = self.run_build()
        self.assertEqual(report.errors, [])
        app = index["apps"][0]
        self.assertEqual(app["summary"], "A gallery app")       # repli sur la description GitHub
        self.assertEqual(app["license"], "GPL-3.0")
        self.assertTrue(app["iconUrl"].endswith("en-US/images/icon.png"))
        self.assertEqual(app["release"]["notes"], "Notes\nde version")
        assets = app["release"]["assets"]
        self.assertEqual(len(assets), 1, "l'APK d'un autre paquet doit être écarté")
        self.assertEqual(assets[0]["versionCode"], 52)
        self.assertEqual(assets[0]["abis"], ["arm64-v8a"])
        self.assertEqual(assets[0]["sha256"], "c" * 64)
        self.assertTrue(any("com.other" in w for w in report.warnings))

    def test_strict_mode_turns_warnings_into_errors(self):
        _, report, _ = self.run_build(strict=True)
        self.assertTrue(any("com.other" in e for e in report.errors))

    def test_pinned_signer_mismatch_is_rejected(self):
        entry = dict(self.entry, signingCertSha256=[SIGNER_BAD])
        index, report, _ = self.run_build(entry=entry)
        self.assertEqual(index["apps"][0]["release"]["assets"], [])
        self.assertTrue(any("clé inattendue" in e for e in report.errors))

    def test_previous_index_avoids_new_download(self):
        first, _, _ = self.run_build()
        _, report, src = self.run_build(previous=first)
        self.assertEqual(src.downloads, [f"https://github.com/o/r/releases/download/v1/other-app.apk"],
                         "seul l'APK non mis en cache (écarté la première fois) est retéléchargé")
        self.assertEqual(report.errors, [])

    def test_missing_repo_is_an_error(self):
        report = bi.Report()
        index = bi.build_index([self.entry], FakeSource(None, []), bi.NoInspector(), None, report)
        self.assertEqual(index["apps"], [])
        self.assertTrue(report.errors)

    def test_icon_behind_git_symlink_is_followed(self):
        class SymlinkSource(FakeSource):
            def probe(self, url):
                if url.endswith("fastlane/metadata/android/en-US/images/icon.png"):
                    return 200, "text/plain; charset=utf-8", "../../../../../assets/icon.png"
                if url.endswith("/main/assets/icon.png"):
                    return 200, "image/png", ""
                return 404, "", ""
        icon = bi.find_icon(self.entry, REPO, SymlinkSource(REPO, []))
        self.assertEqual(icon, "https://raw.githubusercontent.com/FossifyOrg/Gallery/main/assets/icon.png")

    def test_text_file_is_not_used_as_icon(self):
        class TextSource(FakeSource):
            def probe(self, url):
                return 200, "text/plain", "version https://git-lfs.github.com/spec/v1\noid sha256:abc"
        icon = bi.find_icon(self.entry, REPO, TextSource(REPO, []))
        self.assertTrue(icon.startswith("https://avatars.githubusercontent.com/"))

    def test_no_release_keeps_app_with_github_link(self):
        report = bi.Report()
        index = bi.build_index([self.entry], FakeSource(REPO, []), bi.NoInspector(), None, report)
        self.assertIsNone(index["apps"][0]["release"])
        self.assertEqual(index["apps"][0]["repoUrl"], "https://github.com/FossifyOrg/Gallery")


class ConfigTests(unittest.TestCase):
    entry = dict(BuildTests.entry, config={
        "file": "configs/org.fossify.gallery/reglages.gz", "title": "Réglages THE PHONE",
        "steps": ["Ouvrez l'application", "Importez le fichier"]})

    def build(self, entry, files):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, data in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(data)
            report = bi.Report()
            index = bi.build_index([entry], FakeSource(REPO, []), bi.NoInspector(), None, report, root=root)
            return index["apps"][0], report

    def test_config_is_hashed_and_published(self):
        import hashlib
        app, report = self.build(self.entry, {"configs/org.fossify.gallery/reglages.gz": b"abc"})
        self.assertEqual(report.errors, [])
        self.assertEqual(app["config"], {
            "path": "configs/org.fossify.gallery/reglages.gz", "fileName": "reglages.gz", "size": 3,
            "sha256": hashlib.sha256(b"abc").hexdigest(), "title": "Réglages THE PHONE",
            "description": None, "steps": ["Ouvrez l'application", "Importez le fichier"]})

    def test_missing_config_file_is_an_error_but_app_is_kept(self):
        app, report = self.build(self.entry, {})
        self.assertIsNone(app["config"])
        self.assertTrue(any("introuvable" in e for e in report.errors))

    def test_config_of_another_app_folder_is_refused(self):
        entry = dict(self.entry, config=dict(self.entry["config"], file="configs/autre.app/reglages.gz"))
        app, report = self.build(entry, {"configs/autre.app/reglages.gz": b"abc"})
        self.assertIsNone(app["config"])
        self.assertTrue(any("doit être dans configs/org.fossify.gallery/" in e for e in report.errors))

    def test_app_without_config(self):
        app, report = self.build(BuildTests.entry, {})
        self.assertIsNone(app["config"])
        self.assertEqual(report.errors, [])


class EntriesTests(unittest.TestCase):
    def test_repository_entries_are_valid(self):
        report = bi.Report()
        entries = bi.load_entries(ROOT / "apps", ROOT / "schema" / "app.schema.json", report)
        self.assertEqual(report.errors, [])
        self.assertGreater(len(entries), 0)

    def test_invalid_entries_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "a.b.json").write_text(json.dumps({"id": "a.c", "name": "X", "repo": "o/r"}))
            (d / "bad.json").write_text("{")
            (d / "c.d.json").write_text(json.dumps({"id": "c.d", "name": "X", "repo": "o/r", "categories": ["Inconnue"]}))
            report = bi.Report()
            entries = bi.load_entries(d, ROOT / "schema" / "app.schema.json", report)
            self.assertEqual(entries, [])
            self.assertEqual(len(report.errors), 3)


if __name__ == "__main__":
    unittest.main()
