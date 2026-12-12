#!/usr/bin/env python3
"""Construit le catalogue (index.json) lu par l'application Android.

Pour chaque fiche apps/<id>.json :
  1. valide la fiche contre schema/app.schema.json ;
  2. interroge l'API GitHub du dépôt d'origine (étoiles, licence, dernière release) ;
  3. sélectionne les APK de la release (motif apkPattern) ;
  4. inspecte chaque APK (paquet, versionCode, ABI, certificat de signature, SHA-256)
     avec aapt2/apksigner du SDK Android, en réutilisant les résultats de l'index
     précédemment publié quand le fichier n'a pas changé ;
  5. écrit public/index.json (+ une page index.html et le schéma).

Utilisation :
  python scripts/build_index.py --check-only                 # valide les fiches, sans réseau
  python scripts/build_index.py --out public                 # construit tout le catalogue
  python scripts/build_index.py --only org.exemple.app --strict --out /tmp/out   # mode Pull Request
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol

ROOT = Path(__file__).resolve().parent.parent
FORMAT_VERSION = 1
CATALOG_NAME = os.environ.get("CATALOG_NAME", "C-Cure Store")
DEFAULT_APK_PATTERN = r"\.apk$"
MAX_APKS_PER_APP = 8          # évite de télécharger des dizaines d'APK pour un seul projet
MAX_CONFIG_BYTES = 5 * 1024 * 1024   # fichier de configuration proposé par le store
MAX_WALLPAPER_BYTES = 20 * 1024 * 1024
WALLPAPER_PREVIEW_WIDTH = 540        # aperçu affiché dans le store (l'image complète n'est téléchargée qu'à l'application)
MAX_APK_BYTES = 400 * 1024 * 1024
MAX_NOTES_CHARS = 5000
RELEASES_PER_PAGE = 15
ICON_CANDIDATES = (
    "fastlane/metadata/android/en-US/images/icon.png",
    "fastlane/metadata/android/fr-FR/images/icon.png",
    "metadata/en-US/images/icon.png",
    "app/src/main/ic_launcher-playstore.png",   # icône 512 px générée par Android Studio
)


# --------------------------------------------------------------------------- #
# Rapport
# --------------------------------------------------------------------------- #
@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rows: list[tuple[str, str, str, str]] = field(default_factory=list)

    def error(self, msg: str) -> None:
        self.errors.append(msg)
        print(f"::error::{msg}" if _in_ci() else f"ERREUR  {msg}", file=sys.stderr)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        print(f"::warning::{msg}" if _in_ci() else f"ALERTE  {msg}", file=sys.stderr)

    def write_step_summary(self) -> None:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not path:
            return
        lines = ["## Catalogue", "", "| Application | Version | APK | Statut |", "|---|---|---|---|"]
        lines += [f"| {a} | {v} | {n} | {s} |" for a, v, n, s in self.rows]
        if self.errors:
            lines += ["", "### Erreurs", *[f"- {e}" for e in self.errors]]
        if self.warnings:
            lines += ["", "### Alertes", *[f"- {w}" for w in self.warnings]]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def _in_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


# --------------------------------------------------------------------------- #
# Fiches
# --------------------------------------------------------------------------- #
def load_entries(apps_dir: Path, schema_path: Path, report: Report) -> list[dict[str, Any]]:
    from jsonschema import Draft202012Validator, FormatChecker

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    entries: list[dict[str, Any]] = []
    seen: dict[str, str] = {}

    for path in sorted(apps_dir.glob("*")):
        if path.name.startswith(".") or path.name == "README.md":
            continue
        if path.suffix != ".json":
            report.error(f"{path.name} : seuls des fichiers .json sont attendus dans apps/")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            report.error(f"{path.name} : JSON invalide ({exc})")
            continue
        problems = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
        for problem in problems:
            where = "/".join(str(p) for p in problem.path) or "(racine)"
            report.error(f"{path.name} : {where} : {problem.message}")
        if problems:
            continue
        app_id = data["id"]
        if path.stem != app_id:
            report.error(f"{path.name} : le fichier doit s'appeler {app_id}.json")
            continue
        if app_id.lower() in seen:
            report.error(f"{path.name} : identifiant déjà utilisé par {seen[app_id.lower()]}")
            continue
        seen[app_id.lower()] = path.name
        try:
            re.compile(data.get("apkPattern", DEFAULT_APK_PATTERN))
        except re.error as exc:
            report.error(f"{path.name} : apkPattern invalide ({exc})")
            continue
        entries.append(data)
    return entries


# --------------------------------------------------------------------------- #
# GitHub
# --------------------------------------------------------------------------- #
class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, token: str | None) -> None:
        import requests

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"{CATALOG_NAME.replace(' ', '-')}-catalog",
        })
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def _get(self, path: str, **params: Any) -> Any | None:
        resp = self.session.get(f"https://api.github.com{path}", params=params, timeout=30)
        if resp.status_code == 404:
            return None
        if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
            raise GitHubError("limite de requêtes GitHub atteinte (définissez GITHUB_TOKEN)")
        if not resp.ok:
            raise GitHubError(f"GET {path} → HTTP {resp.status_code}")
        return resp.json()

    def repo(self, full_name: str) -> dict[str, Any] | None:
        return self._get(f"/repos/{full_name}")

    def releases(self, full_name: str) -> list[dict[str, Any]]:
        return self._get(f"/repos/{full_name}/releases", per_page=RELEASES_PER_PAGE) or []

    def probe(self, url: str) -> tuple[int, str, str]:
        """(code HTTP, type de contenu, début du contenu s'il s'agit de texte)."""
        try:
            with self.session.get(url, timeout=15, stream=True) as resp:
                ctype = resp.headers.get("Content-Type", "")
                text = ""
                if resp.status_code == 200 and ctype.startswith("text/"):
                    text = resp.raw.read(300, decode_content=True).decode("utf-8", "replace")
                return resp.status_code, ctype, text
        except Exception:  # noqa: BLE001 - une icône manquante n'est jamais bloquante
            return 0, "", ""

    def download(self, url: str, dest: Path) -> str:
        """Télécharge url dans dest et renvoie le SHA-256 du fichier."""
        digest = hashlib.sha256()
        total = 0
        # Pas d'en-tête Authorization vers le stockage GitHub : requests le retire
        # automatiquement lors de la redirection vers un autre domaine.
        with self.session.get(url, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    total += len(chunk)
                    if total > MAX_APK_BYTES:
                        raise GitHubError(f"APK trop volumineux (> {MAX_APK_BYTES // 2**20} Mo)")
                    digest.update(chunk)
                    fh.write(chunk)
        return digest.hexdigest()


class Source(Protocol):
    def repo(self, full_name: str) -> dict[str, Any] | None: ...
    def releases(self, full_name: str) -> list[dict[str, Any]]: ...
    def probe(self, url: str) -> tuple[int, str, str]: ...
    def download(self, url: str, dest: Path) -> str: ...


# --------------------------------------------------------------------------- #
# Inspection des APK (aapt2 + apksigner du SDK Android)
# --------------------------------------------------------------------------- #
class Inspector(Protocol):
    available: bool
    def inspect(self, apk: Path) -> dict[str, Any]: ...


class SdkInspector:
    def __init__(self) -> None:
        self.aapt2 = self._find("aapt2")
        self.apksigner = self._find("apksigner")
        self.available = bool(self.aapt2 and self.apksigner)

    @staticmethod
    def _find(tool: str) -> str | None:
        for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            sdk = os.environ.get(env)
            if not sdk:
                continue
            build_tools = Path(sdk) / "build-tools"
            if build_tools.is_dir():
                versions = sorted(
                    (p for p in build_tools.iterdir() if (p / tool).exists()),
                    key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", p.name)],
                )
                if versions:
                    return str(versions[-1] / tool)
        return shutil.which(tool)

    def inspect(self, apk: Path) -> dict[str, Any]:
        badging = subprocess.run(
            [self.aapt2, "dump", "badging", str(apk)], capture_output=True, text=True, timeout=120
        )
        if badging.returncode != 0:
            raise ValueError(f"aapt2 n'a pas pu lire l'APK : {badging.stderr.strip()[:200]}")
        info = parse_badging(badging.stdout)
        certs = subprocess.run(
            [self.apksigner, "verify", "--print-certs", str(apk)],
            capture_output=True, text=True, timeout=120,
        )
        signers = parse_signers(certs.stdout) if certs.returncode == 0 else []
        info["signer"] = signers[0] if signers else None
        info["signers"] = signers
        info["signatureValid"] = bool(signers)
        if not info["signatureValid"]:
            output = (certs.stderr.strip() or certs.stdout.strip()).splitlines()
            info["signatureError"] = f"apksigner code {certs.returncode} : " + " | ".join(output[-3:])[:300]
        return info


class NoInspector:
    available = False

    def inspect(self, apk: Path) -> dict[str, Any]:  # pragma: no cover - jamais appelé
        raise RuntimeError("inspection indisponible")


_PACKAGE_RE = re.compile(r"^package: name='([^']+)' versionCode='(\d*)' versionName='([^']*)'", re.M)
_MINSDK_RE = re.compile(r"^(?:minSdkVersion|sdkVersion):'(\d+)'", re.M)
_NATIVE_RE = re.compile(r"^native-code:(.*)$", re.M)
# Formats de sortie selon la version d'apksigner :
#   « Signer #1 certificate SHA-256 digest: … »
#   « V2 Signer: certificate SHA-256 digest: … », « V3.0 Signer: … », « V3.1 Signer: … » (rotation de clé)
_SIGNER_RE = re.compile(r"^(?:V[0-9.]+ )?Signer\b[^\n]*?certificate SHA-256 digest: ([0-9a-fA-F]{64})", re.M)


def parse_badging(text: str) -> dict[str, Any]:
    pkg = _PACKAGE_RE.search(text)
    if not pkg:
        raise ValueError("sortie aapt2 inattendue (ligne package absente)")
    min_sdk = _MINSDK_RE.search(text)
    native = _NATIVE_RE.search(text)
    return {
        "packageName": pkg.group(1),
        "versionCode": int(pkg.group(2)) if pkg.group(2) else None,
        "versionName": pkg.group(3) or None,
        "minSdk": int(min_sdk.group(1)) if min_sdk else None,
        "abis": re.findall(r"'([^']+)'", native.group(1)) if native else [],
    }


def parse_signers(text: str) -> list[str]:
    """Empreintes distinctes, dans l'ordre d'apparition (la première est la clé d'origine)."""
    seen: list[str] = []
    for digest in _SIGNER_RE.findall(text):
        if digest.lower() not in seen:
            seen.append(digest.lower())
    return seen


def parse_signer(text: str) -> str | None:
    signers = parse_signers(text)
    return signers[0] if signers else None


# --------------------------------------------------------------------------- #
# Construction
# --------------------------------------------------------------------------- #
INSPECTION_KEYS = ("sha256", "packageName", "versionCode", "versionName", "minSdk", "abis", "signer", "signers")


def pick_release(releases: Iterable[dict[str, Any]], entry: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Première release publiée (pas brouillon, pas bêta sauf demande) contenant au moins un APK."""
    pattern = re.compile(entry.get("apkPattern", DEFAULT_APK_PATTERN))
    allow_pre = entry.get("includePrereleases", False)
    for rel in releases:
        if rel.get("draft") or (rel.get("prerelease") and not allow_pre):
            continue
        assets = [
            a for a in rel.get("assets", [])
            if a.get("name", "").lower().endswith(".apk") and pattern.search(a["name"])
            and a.get("state", "uploaded") == "uploaded"
        ]
        if assets:
            return rel, assets[:MAX_APKS_PER_APP]
    return None, []


def previous_assets(previous: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    cache: dict[int, dict[str, Any]] = {}
    for app in (previous or {}).get("apps", []):
        for asset in ((app.get("release") or {}).get("assets") or []):
            if isinstance(asset.get("assetId"), int):
                cache[asset["assetId"]] = asset
    return cache


def build_asset(raw: dict[str, Any], entry: dict[str, Any], src: Source, inspector: Inspector,
                cache: dict[int, dict[str, Any]], report: Report, workdir: Path) -> dict[str, Any] | None:
    app_id = entry["id"]
    asset: dict[str, Any] = {
        "name": raw["name"],
        "url": raw["browser_download_url"],
        "size": raw.get("size", 0),
        "assetId": raw.get("id"),
        "updatedAt": raw.get("updated_at"),
        **{k: None for k in INSPECTION_KEYS},
        "abis": [],
        "signers": [],
    }
    gh_digest = raw.get("digest") or ""
    if gh_digest.startswith("sha256:"):
        asset["sha256"] = gh_digest.split(":", 1)[1].lower()

    old = cache.get(asset["assetId"]) if asset["assetId"] is not None else None
    if old and old.get("updatedAt") == asset["updatedAt"] and old.get("size") == asset["size"] \
            and (old.get("packageName") or not inspector.available):
        for key in INSPECTION_KEYS:
            asset[key] = old.get(key, asset[key])
    elif inspector.available:
        tmp = workdir / f"{app_id}-{asset['assetId']}.apk"
        try:
            sha = src.download(asset["url"], tmp)
            if asset["sha256"] and asset["sha256"] != sha:
                report.error(f"{app_id} : {asset['name']} ne correspond pas à l'empreinte annoncée par GitHub")
                return None
            asset["sha256"] = sha
            info = inspector.inspect(tmp)
        except Exception as exc:  # noqa: BLE001
            report.warn(f"{app_id} : {asset['name']} ignoré ({exc})")
            return None
        finally:
            tmp.unlink(missing_ok=True)
        detail = info.pop("signatureError", None)
        if not info.pop("signatureValid", False):
            report.error(f"{app_id} : {asset['name']} a une signature absente ou invalide, ignoré"
                         + (f" ({detail})" if detail else ""))
            return None
        asset.update(info)

    if asset["packageName"] and asset["packageName"] != app_id:
        report.warn(f"{app_id} : {asset['name']} contient le paquet {asset['packageName']}, ignoré "
                    "(affinez apkPattern)")
        return None
    pinned = entry.get("signingCertSha256")
    known = asset.get("signers") or ([asset["signer"]] if asset["signer"] else [])
    if pinned and known and not set(known) & set(pinned):
        report.error(f"{app_id} : {asset['name']} est signé par une clé inattendue ({asset['signer']}), ignoré")
        return None
    return asset


def find_icon(entry: dict[str, Any], repo: dict[str, Any], src: Source) -> str | None:
    if entry.get("icon"):
        return entry["icon"]
    branch = repo.get("default_branch", "main")
    base = f"https://raw.githubusercontent.com/{repo['full_name']}/{branch}/"
    for candidate in ICON_CANDIDATES:
        path = candidate
        for _ in range(2):  # le fichier lui-même, puis la cible d'un éventuel lien symbolique
            status, ctype, text = src.probe(base + path)
            if status != 200:
                break
            if ctype.startswith("image/"):
                return base + path
            # Un lien symbolique git est servi comme du texte contenant le chemin de sa cible.
            target = text.strip()
            if not target or "\n" in target or len(target) > 200 or target.startswith(("version ", "http")):
                break
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
            if resolved.startswith("..") or resolved.startswith("/"):
                break
            path = resolved
    avatar = (repo.get("owner") or {}).get("avatar_url")
    return f"{avatar}{'&' if '?' in avatar else '?'}s=256" if avatar else None


def build_config(entry: dict[str, Any], root: Path, report: Report) -> dict[str, Any] | None:
    """Fichier de configuration (configs/<id>/<fichier>) publié avec le catalogue et vérifié par le store."""
    cfg = entry.get("config")
    if not cfg:
        return None
    rel = cfg["file"]
    app_id = entry["id"]
    folder = f"configs/{app_id}/"
    path = (root / rel).resolve()
    if not rel.startswith(folder) or not path.is_relative_to((root / folder).resolve()):
        report.error(f"{app_id} : le fichier de configuration doit être dans {folder}")
        return None
    if not path.is_file():
        report.error(f"{app_id} : fichier de configuration introuvable ({rel})")
        return None
    data = path.read_bytes()
    if not data or len(data) > MAX_CONFIG_BYTES:
        report.error(f"{app_id} : fichier de configuration vide ou trop gros ({len(data)} octets)")
        return None
    return {
        "path": rel,
        "fileName": path.name,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "title": cfg.get("title"),
        "description": cfg.get("description"),
        "steps": cfg["steps"],
    }


def build_app(entry: dict[str, Any], src: Source, inspector: Inspector, cache: dict[int, dict[str, Any]],
              report: Report, workdir: Path, root: Path = ROOT) -> dict[str, Any] | None:
    app_id = entry["id"]
    repo = src.repo(entry["repo"])
    if repo is None:
        report.error(f"{app_id} : dépôt GitHub introuvable ({entry['repo']})")
        return None
    if repo.get("archived"):
        report.warn(f"{app_id} : le dépôt {entry['repo']} est archivé")

    license_id = ((repo.get("license") or {}).get("spdx_id") or "")
    record: dict[str, Any] = {
        "id": app_id,
        "name": entry["name"],
        "summary": entry.get("summary") or (repo.get("description") or "").strip(),
        "description": entry.get("description", ""),
        "categories": entry.get("categories", []),
        "license": entry.get("license") or (license_id if license_id not in ("", "NOASSERTION") else None),
        "author": entry.get("author") or (repo.get("owner") or {}).get("login"),
        "repo": repo["full_name"],
        "repoUrl": repo["html_url"],
        "website": entry.get("website") or (repo.get("homepage") or None),
        "iconUrl": find_icon(entry, repo, src),
        "stars": repo.get("stargazers_count"),
        "archived": bool(repo.get("archived")),
        "antiFeatures": entry.get("antiFeatures", []),
        "signingCertSha256": entry.get("signingCertSha256", []),
        "addedAt": entry.get("addedAt"),
        "config": build_config(entry, root, report),
        "release": None,
    }

    release, raw_assets = pick_release(src.releases(entry["repo"]), entry)
    if release is None:
        report.warn(f"{app_id} : aucune release avec un APK correspondant à "
                    f"« {entry.get('apkPattern', DEFAULT_APK_PATTERN)} »")
        return record

    assets = [a for raw in raw_assets
              if (a := build_asset(raw, entry, src, inspector, cache, report, workdir)) is not None]
    if not assets:
        report.warn(f"{app_id} : aucun APK utilisable dans {release.get('tag_name')}")
    notes = (release.get("body") or "").replace("\r\n", "\n").strip()
    if len(notes) > MAX_NOTES_CHARS:
        notes = notes[:MAX_NOTES_CHARS].rstrip() + "…"
    record["release"] = {
        "tag": release.get("tag_name"),
        "name": release.get("name") or release.get("tag_name"),
        "publishedAt": release.get("published_at"),
        "url": release.get("html_url"),
        "prerelease": bool(release.get("prerelease")),
        "notes": notes,
        "assets": assets,
    }
    return record


def build_index(entries: list[dict[str, Any]], src: Source, inspector: Inspector,
                previous: dict[str, Any] | None, report: Report, only: set[str] | None = None,
                strict: bool = False, root: Path = ROOT) -> dict[str, Any]:
    cache = previous_assets(previous)
    previous_by_id = {a["id"]: a for a in (previous or {}).get("apps", []) if "id" in a}
    if not inspector.available:
        report.warn("aapt2/apksigner introuvables : APK non inspectés (versionCode, ABI et signature absents)")

    apps: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="catalog-") as tmp:
        for entry in entries:
            if only is not None and entry["id"] not in only:
                continue
            errors_before, warnings_before = len(report.errors), len(report.warnings)
            try:
                record = build_app(entry, src, inspector, cache, report, Path(tmp), root)
            except GitHubError as exc:
                old = previous_by_id.get(entry["id"])
                if old and not strict:
                    report.warn(f"{entry['id']} : GitHub indisponible ({exc}), données précédentes conservées")
                    record = dict(old, config=build_config(entry, root, report))
                else:
                    report.error(f"{entry['id']} : {exc}")
                    record = None
            if strict and len(report.warnings) > warnings_before:
                # En revue de Pull Request, toute alerte sur une fiche modifiée bloque la fusion.
                for msg in report.warnings[warnings_before:]:
                    report.errors.append(msg)
            if record is not None:
                apps.append(record)
                rel = record.get("release") or {}
                assets = rel.get("assets") or []
                version = next((a["versionName"] for a in assets if a.get("versionName")), rel.get("tag") or "—")
                status = "erreur" if len(report.errors) > errors_before else (
                    "alerte" if len(report.warnings) > warnings_before else "ok")
                report.rows.append((record["name"], str(version), str(len(assets)), status))

    apps.sort(key=lambda a: a["name"].casefold())
    return {
        "formatVersion": FORMAT_VERSION,
        "name": CATALOG_NAME,
        "generatedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "apps": apps,
    }


# --------------------------------------------------------------------------- #
# Fonds d'écran
# --------------------------------------------------------------------------- #
def load_wallpapers(wall_dir: Path, schema_path: Path, report: Report) -> list[dict[str, Any]]:
    """Fiches wallpapers/<id>.json (les images sont à côté)."""
    from jsonschema import Draft202012Validator, FormatChecker

    if not wall_dir.is_dir():
        return []
    validator = Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8")),
                                     format_checker=FormatChecker())
    entries: list[dict[str, Any]] = []
    for path in sorted(wall_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            report.error(f"wallpapers/{path.name} : JSON invalide ({exc})")
            continue
        problems = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
        for problem in problems:
            where = "/".join(str(p) for p in problem.path) or "(racine)"
            report.error(f"wallpapers/{path.name} : {where} : {problem.message}")
        if problems:
            continue
        if path.stem != data["id"]:
            report.error(f"wallpapers/{path.name} : le fichier doit s'appeler {data['id']}.json")
            continue
        entries.append(data)
    return entries


def build_wallpaper(entry: dict[str, Any], root: Path, report: Report) -> dict[str, Any] | None:
    from PIL import Image

    rel = entry["file"]
    path = (root / rel).resolve()
    if not path.is_relative_to((root / "wallpapers").resolve()) or not path.is_file():
        report.error(f"fond d'écran {entry['id']} : image introuvable ({rel})")
        return None
    data = path.read_bytes()
    if len(data) > MAX_WALLPAPER_BYTES:
        report.error(f"fond d'écran {entry['id']} : image trop lourde ({len(data) // 1_000_000} Mo, 20 Mo maximum)")
        return None
    try:
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            width, height = img.size
    except Exception as exc:  # image illisible ou corrompue
        report.error(f"fond d'écran {entry['id']} : image illisible ({exc})")
        return None
    if height < width:
        report.warn(f"fond d'écran {entry['id']} : image en paysage ({width}×{height}), elle sera recadrée sur un téléphone")
    elif height < 1920:
        report.warn(f"fond d'écran {entry['id']} : définition faible ({width}×{height}), floue sur les écrans récents")
    return {
        "id": entry["id"],
        "title": entry["title"],
        "description": entry.get("description"),
        "path": rel,
        "fileName": path.name,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": width,
        "height": height,
        # Nom lié au contenu : un nouvel aperçu n'est jamais masqué par le cache des téléphones.
        "preview": f"wallpapers/{entry['id']}.{hashlib.sha256(data).hexdigest()[:12]}.preview.jpg",
        "addedAt": entry.get("addedAt"),
    }


def build_wallpapers(root: Path, report: Report) -> list[dict[str, Any]]:
    entries = load_wallpapers(root / "wallpapers", root / "schema" / "wallpaper.schema.json", report)
    records = [r for e in entries if (r := build_wallpaper(e, root, report)) is not None]
    return sorted(records, key=lambda r: r["title"].casefold())


def write_wallpapers(index: dict[str, Any], out: Path, root: Path = ROOT) -> None:
    """Copie les images et génère leurs aperçus (JPEG de WALLPAPER_PREVIEW_WIDTH px de large)."""
    from PIL import Image, ImageOps

    for wp in index.get("wallpapers", []):
        dest = out / wp["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / wp["path"], dest)
        with Image.open(root / wp["path"]) as img:
            preview = ImageOps.exif_transpose(img).convert("RGB")
            ratio = WALLPAPER_PREVIEW_WIDTH / preview.width
            if ratio < 1:
                preview = preview.resize((WALLPAPER_PREVIEW_WIDTH, round(preview.height * ratio)), Image.LANCZOS)
            preview.save(out / wp["preview"], "JPEG", quality=82, optimize=True, progressive=True)


# --------------------------------------------------------------------------- #
# Sorties
# --------------------------------------------------------------------------- #
def write_outputs(index: dict[str, Any], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    shutil.copytree(ROOT / "schema", out / "schema", dirs_exist_ok=True)
    write_wallpapers(index, out)
    if (ROOT / "configs").is_dir():   # fichiers de configuration proposés par le store
        shutil.copytree(ROOT / "configs", out / "configs", dirs_exist_ok=True)
    if (ROOT / "site").is_dir():   # pages statiques (page d'installation…)
        shutil.copytree(ROOT / "site", out, dirs_exist_ok=True)
    write_install_qr(out)
    (out / ".nojekyll").write_text("", encoding="utf-8")
    (out / "index.html").write_text(render_html(index), encoding="utf-8")


def write_install_qr(out: Path) -> None:
    """QR code vers la page d'installation (SITE_URL fourni par le workflow)."""
    site = os.environ.get("SITE_URL")
    if not site or not (out / "installer").is_dir():
        return
    try:
        import segno
    except ImportError:
        print("segno absent : QR code non généré", file=sys.stderr)
        return
    url = site.rstrip("/").lower() + "/installer/"
    segno.make(url, error="m").save(str(out / "installer" / "qr.svg"), scale=6, border=2,
                                    dark="#15191A", light="#ffffff")


def render_html(index: dict[str, Any]) -> str:
    esc = html.escape
    items = []
    for app in index["apps"]:
        rel = app.get("release") or {}
        version = next((a["versionName"] for a in rel.get("assets", []) if a.get("versionName")), rel.get("tag"))
        icon = f'<img src="{esc(app["iconUrl"])}" alt="" loading="lazy">' if app.get("iconUrl") else "<span></span>"
        items.append(
            f'<li>{icon}<div><a href="{esc(app["repoUrl"])}"><strong>{esc(app["name"])}</strong></a>'
            f'<small>{esc(version or "pas de release")}</small><p>{esc(app.get("summary") or "")}</p></div></li>')
    return f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(index['name'])} — catalogue</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;color:#1b1b1f}}
ul{{list-style:none;padding:0}}li{{display:flex;gap:1rem;padding:.8rem 0;border-bottom:1px solid #e4e4e8}}
img,li>span{{width:48px;height:48px;border-radius:12px;flex:none;background:#eee}}
small{{margin-left:.5rem;color:#666}}p{{margin:.2rem 0 0}}a{{color:inherit}}
code{{background:#f2f2f5;padding:.1rem .3rem;border-radius:4px}}
</style></head><body>
<h1>{esc(index['name'])}</h1>
<p>{len(index['apps'])} applications · mis à jour le {esc(index['generatedAt'])} ·
données brutes : <a href="index.json"><code>index.json</code></a></p>
<ul>{''.join(items)}</ul>
</body></html>
"""


def print_details(index: dict[str, Any]) -> None:
    """Détail des APK retenus, dans le journal du workflow (diagnostic)."""
    for app in index["apps"]:
        rel = app.get("release") or {}
        print(f"- {app['id']} ({app['name']}) : release {rel.get('tag', '—')} du {rel.get('publishedAt', '—')}")
        print(f"    icône : {app.get('iconUrl')}")
        if cfg := app.get("config"):
            print(f"    configuration : {cfg['path']} | {cfg['size']} octets | sha256={cfg['sha256']}")
        for a in rel.get("assets", []):
            print(f"    {a['name']} | {a['size'] // 1_000_000} Mo | paquet={a.get('packageName')} "
                  f"versionCode={a.get('versionCode')} versionName={a.get('versionName')} minSdk={a.get('minSdk')} "
                  f"abis={','.join(a.get('abis') or []) or 'universel'} signataire={a.get('signer')}")


def fetch_previous(url: str | None, report: Report) -> dict[str, Any] | None:
    if not url:
        return None
    try:
        import requests

        resp = requests.get(url, timeout=30)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("formatVersion") == FORMAT_VERSION:
                return data
    except Exception as exc:  # noqa: BLE001
        report.warn(f"index précédent illisible ({exc}) : tous les APK seront ré-inspectés")
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apps", type=Path, default=ROOT / "apps")
    parser.add_argument("--schema", type=Path, default=ROOT / "schema" / "app.schema.json")
    parser.add_argument("--out", type=Path, default=ROOT / "public")
    parser.add_argument("--previous", help="URL de l'index.json déjà publié (réutilise les inspections)")
    parser.add_argument("--only", help="identifiants à traiter, séparés par des virgules")
    parser.add_argument("--strict", action="store_true", help="toute alerte devient une erreur")
    parser.add_argument("--check-only", action="store_true", help="valider les fiches sans accès réseau")
    parser.add_argument("--no-inspect", action="store_true", help="ne pas télécharger les APK")
    args = parser.parse_args(argv)

    report = Report()
    entries = load_entries(args.apps, args.schema, report)
    print(f"{len(entries)} fiche(s) valide(s)")
    if args.check_only:
        print(f"{len(build_wallpapers(ROOT, report))} fond(s) d'écran valide(s)")
    if args.check_only or report.errors:
        report.write_step_summary()
        return 1 if report.errors else 0

    only = {x.strip() for x in args.only.split(",") if x.strip()} if args.only else None
    if only:
        unknown = only - {e["id"] for e in entries}
        for app_id in sorted(unknown):
            report.error(f"{app_id} : fiche introuvable ou invalide")
    src = GitHubClient(os.environ.get("GITHUB_TOKEN"))
    inspector: Inspector = NoInspector() if args.no_inspect else SdkInspector()
    previous = fetch_previous(args.previous, report)
    index = build_index(entries, src, inspector, previous, report, only=only, strict=args.strict)
    index["wallpapers"] = build_wallpapers(ROOT, report)
    write_outputs(index, args.out)
    print(f"{len(index['apps'])} application(s) écrite(s) dans {args.out / 'index.json'}")
    for wp in index["wallpapers"]:
        print(f"fond d'écran {wp['id']} : {wp['path']} | {wp['width']}×{wp['height']} | {wp['size']} octets | sha256={wp['sha256']}")
    print_details(index)
    report.write_step_summary()
    # En publication, un projet en erreur (dépôt supprimé, APK mal signé…) est écarté
    # mais ne bloque pas la mise à jour du reste du catalogue.
    return 1 if (args.strict or only) and report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
