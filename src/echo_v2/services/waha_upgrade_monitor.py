"""Hourly, read-only external compatibility observations (no upgrade actions)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import datetime
from typing import Any

import httpx

_logger = logging.getLogger(__name__)
WA_WEB_URL = "https://web.whatsapp.com/sw.js"
GITHUB_API = "https://api.github.com"
WATCH_REPOS = (
    "devlikeapro/waha",
    "devlikeapro/gows-plus",
    "devlikeapro/whatsmeow",
    "tulir/whatsmeow",
    "WhiskeySockets/Baileys",
)
_REVISION = re.compile(r'["\']?client_revision["\']?\s*[:=]\s*["\']?(\d{6,15})\b')
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_REGISTRY_VERSION = re.compile(r"2\.3000\.\d{6,15}(?:-(?:alpha|beta))?")


def whatsapp_revision(body: str) -> str | None:
    revisions = set(_REVISION.findall(body))
    return f"2.3000.{revisions.pop()}" if len(revisions) == 1 else None


def version_tuple(value: object) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def compare_release(deployed: object, latest: object) -> str:
    current, offered = version_tuple(deployed), version_tuple(latest)
    if current is None or offered is None:
        return "unknown"
    if current < offered:
        return "newer_available"
    return "current" if current == offered else "deployed_ahead"


class WahaUpgradeProbe:
    def __init__(self, client: httpx.AsyncClient, github_token: str = "") -> None:
        self._client = client
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if github_token:
            self._headers["Authorization"] = f"Bearer {github_token}"

    async def _github(self, path: str, params: dict[str, str] | None = None) -> Any:
        response = await self._client.get(
            GITHUB_API + path,
            headers=self._headers,
            params=params,
            follow_redirects=False,
        )
        response.raise_for_status()
        return response.json()

    async def whatsapp(self) -> dict[str, Any]:
        try:
            response = await self._client.get(
                WA_WEB_URL,
                headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"},
                follow_redirects=False,
            )
            response.raise_for_status()
            version = whatsapp_revision(response.text)
            return {
                "version": version,
                "error": None if version else "revision_unknown",
            }
        except (httpx.HTTPError, ValueError) as exc:
            return {"version": None, "error": type(exc).__name__}

    async def wppconnect(self) -> dict[str, Any]:
        """Independent third-party registry; never substitute for the live revision."""
        try:
            data = await self._github(
                "/repos/wppconnect-team/wa-version/contents/versions.json",
                {"ref": "main"},
            )
            if not isinstance(data, dict) or data.get("encoding") != "base64":
                raise ValueError("invalid registry file")
            registry = json.loads(base64.b64decode(data["content"]))
            version = registry["currentVersion"]
            if not isinstance(version, str) or not _REGISTRY_VERSION.fullmatch(version):
                raise ValueError("invalid registry version")
            entries = registry["versions"]
            if not isinstance(entries, list):
                raise TypeError("invalid registry history")
            released_at = next(
                (
                    row.get("released")
                    for row in entries
                    if isinstance(row, dict) and row.get("version") == version
                ),
                None,
            )
            # The pointer can advance before its matching history entry appears.
            if not isinstance(released_at, str):
                released_at = None
            return {"version": version, "released_at": released_at, "error": None}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            return {"version": None, "released_at": None, "error": type(exc).__name__}

    async def release(self) -> dict[str, Any]:
        try:
            data = await self._github("/repos/devlikeapro/waha/releases/latest")
            if (
                not isinstance(data, dict)
                or version_tuple(data.get("tag_name")) is None
            ):
                raise ValueError("invalid stable release")
            return {
                "version": data["tag_name"],
                "published_at": data.get("published_at"),
                "compatibility_notes": [
                    line.strip()[:350]
                    for line in str(data.get("body") or "").splitlines()
                    if re.search(
                        r"gows|whatsmeow|client.outdated|client version|\b405\b|protocol version",
                        line,
                        re.IGNORECASE,
                    )
                ][:12],
                "error": None,
            }
        except (httpx.HTTPError, ValueError) as exc:
            return {"version": None, "error": type(exc).__name__}

    async def repository(self, repo: str, since: datetime) -> dict[str, Any]:
        try:
            data = await self._github(
                f"/repos/{repo}/commits",
                {"since": since.isoformat(), "per_page": "30"},
            )
            if not isinstance(data, list):
                raise TypeError("invalid commits")
            commits = []
            for item in data:
                sha = item.get("sha")
                if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
                    raise ValueError("invalid commit")
                commit = item.get("commit") or {}
                commits.append(
                    {
                        "sha": sha,
                        "title": str(commit.get("message", "")).split("\n", 1)[0][:200],
                        "at": (commit.get("committer") or {}).get("date"),
                    }
                )
            return {
                "repo": repo,
                "commits": commits,
                "possibly_truncated": len(data) == 30,
                "error": None,
            }
        except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
            return {"repo": repo, "commits": None, "error": type(exc).__name__}

    async def fork_branches(self) -> dict[str, Any]:
        try:
            data = await self._github(
                "/repos/devlikeapro/whatsmeow/branches", {"per_page": "100"}
            )
            if not isinstance(data, list):
                raise TypeError("invalid branches")
            branches = {
                item["name"]: item["commit"]["sha"]
                for item in data
                if item["name"].startswith("fork-")
            }
            return {
                "heads": branches,
                "possibly_truncated": len(data) == 100,
                "error": None,
            }
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            return {"heads": None, "error": type(exc).__name__}

    async def collect(
        self, since: datetime, repo_since: dict[str, datetime] | None = None
    ) -> dict[str, Any]:
        whatsapp, registry, release, branches, *repos = await asyncio.gather(
            self.whatsapp(),
            self.wppconnect(),
            self.release(),
            self.fork_branches(),
            *(
                self.repository(repo, (repo_since or {}).get(repo, since))
                for repo in WATCH_REPOS
            ),
        )
        return {
            "whatsapp": whatsapp,
            "wppconnect": registry,
            "waha_release": release,
            "fork_branches": branches,
            "repositories": repos,
        }


def annotate_observation(
    observation: dict[str, Any],
    workers: list[dict[str, Any]],
    last_whatsapp: str | None,
    last_branches: dict[str, str] | None,
    last_release: str | None,
    last_wppconnect: str | None = None,
) -> dict[str, Any]:
    current = observation["whatsapp"]["version"]
    observation["whatsapp"]["previous_version"] = last_whatsapp
    observation["whatsapp"]["changed"] = (
        current != last_whatsapp
        if current is not None and last_whatsapp is not None
        else None
    )
    registry = observation.get("wppconnect")
    if registry is not None:
        registry_version = registry.get("version")
        registry["previous_version"] = last_wppconnect
        registry["changed"] = (
            registry_version != last_wppconnect
            if registry_version is not None and last_wppconnect is not None
            else None
        )
    heads = observation["fork_branches"]["heads"]
    observation["fork_branches"]["changed"] = (
        sorted(name for name, sha in heads.items() if last_branches.get(name) != sha)
        if heads is not None and last_branches is not None
        else None
    )
    latest = observation["waha_release"]["version"]
    observation["waha_release"]["previous_version"] = last_release
    observation["waha_release"]["changed"] = (
        latest != last_release
        if latest is not None and last_release is not None
        else None
    )
    observation["workers"] = [
        {
            **worker,
            "release_status": compare_release(worker["version"], latest)
            if worker["fresh"]
            else "unknown",
        }
        for worker in workers
    ]
    observation["waha_update_available"] = (
        any(
            worker["release_status"] == "newer_available"
            for worker in observation["workers"]
        )
        if latest is not None
        and any(
            worker["release_status"] != "unknown" for worker in observation["workers"]
        )
        else None
    )
    return observation
