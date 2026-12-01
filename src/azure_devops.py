"""Cliente Azure DevOps: busca o PR e monta o diff unificado."""
from __future__ import annotations

import base64
import difflib
import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

import httpx

API_VERSION = "7.1"

_PR_URL_PATTERNS = [
    # https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{id}
    re.compile(
        r"https://dev\.azure\.com/(?P<org>[^/]+)/(?P<project>[^/]+)"
        r"/_git/(?P<repo>[^/]+)/pullrequest/(?P<id>\d+)",
        re.IGNORECASE,
    ),
    # Legado: https://{org}.visualstudio.com/{project}/_git/{repo}/pullrequest/{id}
    re.compile(
        r"https://(?P<org>[^.]+)\.visualstudio\.com/(?P<project>[^/]+)"
        r"/_git/(?P<repo>[^/]+)/pullrequest/(?P<id>\d+)",
        re.IGNORECASE,
    ),
]


class PrUrlError(ValueError):
    """URL de PR inválida ou não reconhecida."""


@dataclass(frozen=True)
class PrRef:
    org: str
    project: str
    repo: str
    pr_id: int


@dataclass
class FileDiff:
    path: str
    change_type: str
    diff: str


@dataclass
class PrDiff:
    ref: PrRef
    title: str
    description: str
    author: str
    source_branch: str
    target_branch: str
    url: str
    files: list[FileDiff] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    over_limit: bool = False
    total_changed_files: int = 0

    @property
    def diff_text(self) -> str:
        return "\n".join(f.diff for f in self.files)


def parse_pr_url(url: str) -> PrRef:
    for pattern in _PR_URL_PATTERNS:
        match = pattern.search(url.strip())
        if match:
            return PrRef(
                org=match["org"],
                project=unquote(match["project"]),
                repo=unquote(match["repo"]),
                pr_id=int(match["id"]),
            )
    raise PrUrlError(
        "Não reconheci essa URL. Esperado algo como "
        "`https://dev.azure.com/org/projeto/_git/repo/pullrequest/123`."
    )


class AzureDevOpsClient:
    def __init__(self, pat: str, timeout: float = 30.0):
        token = base64.b64encode(f":{pat}".encode()).decode()
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Basic {token}"},
            timeout=timeout,
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _repo_base(ref: PrRef) -> str:
        return (
            f"https://dev.azure.com/{quote(ref.org)}/{quote(ref.project)}"
            f"/_apis/git/repositories/{quote(ref.repo)}"
        )

    async def _get_json(self, url: str, **params) -> dict:
        params.setdefault("api-version", API_VERSION)
        resp = await self._client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    async def _get_file_content(self, ref: PrRef, path: str, commit: str) -> str | None:
        """Conteúdo de um arquivo em um commit. None se não existir ou for binário."""
        url = f"{self._repo_base(ref)}/items"
        resp = await self._client.get(
            url,
            params={
                "path": path,
                "versionDescriptor.versionType": "commit",
                "versionDescriptor.version": commit,
                "api-version": API_VERSION,
            },
            headers={"Accept": "text/plain"},
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        if b"\x00" in resp.content[:8192]:
            return None  # binário
        try:
            return resp.content.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return resp.content.decode("latin-1")
            except UnicodeDecodeError:
                return None

    async def fetch_pr_diff(
        self, ref: PrRef, max_files: int, max_diff_chars: int
    ) -> PrDiff:
        base = self._repo_base(ref)

        pr = await self._get_json(f"{base}/pullRequests/{ref.pr_id}")

        iterations = (await self._get_json(f"{base}/pullRequests/{ref.pr_id}/iterations"))[
            "value"
        ]
        if not iterations:
            raise RuntimeError("PR sem iterations — nada para revisar.")
        last = max(iterations, key=lambda it: it["id"])

        new_commit = (last.get("sourceRefCommit") or pr["lastMergeSourceCommit"])["commitId"]
        old_commit = (
            last.get("commonRefCommit")
            or last.get("targetRefCommit")
            or pr["lastMergeTargetCommit"]
        )["commitId"]

        changes = (
            await self._get_json(
                f"{base}/pullRequests/{ref.pr_id}/iterations/{last['id']}/changes"
            )
        ).get("changeEntries", [])

        result = PrDiff(
            ref=ref,
            title=pr.get("title", ""),
            description=pr.get("description", "") or "",
            author=(pr.get("createdBy") or {}).get("displayName", "desconhecido"),
            source_branch=pr.get("sourceRefName", "").removeprefix("refs/heads/"),
            target_branch=pr.get("targetRefName", "").removeprefix("refs/heads/"),
            url=(
                f"https://dev.azure.com/{quote(ref.org)}/{quote(ref.project)}"
                f"/_git/{quote(ref.repo)}/pullrequest/{ref.pr_id}"
            ),
        )

        file_changes = [
            ce
            for ce in changes
            if not (ce.get("item") or {}).get("isFolder")
            and (ce.get("item") or {}).get("path")
        ]
        result.total_changed_files = len(file_changes)

        if len(file_changes) > max_files:
            result.over_limit = True
            return result

        total_chars = 0
        for ce in file_changes:
            path = ce["item"]["path"]
            change_type = ce.get("changeType", "edit")

            old_text = ""
            new_text = ""
            if "delete" not in change_type:
                new_text = await self._get_file_content(ref, path, new_commit) or ""
            if "add" not in change_type:
                old_text = await self._get_file_content(ref, path, old_commit) or ""

            if not old_text and not new_text:
                result.skipped.append(f"{path} (binário ou vazio)")
                continue

            diff_lines = difflib.unified_diff(
                old_text.splitlines(),
                new_text.splitlines(),
                fromfile=f"a{path}",
                tofile=f"b{path}",
                lineterm="",
            )
            diff = "\n".join(diff_lines)
            if not diff:
                continue

            total_chars += len(diff)
            if total_chars > max_diff_chars:
                result.over_limit = True
                return result

            result.files.append(
                FileDiff(path=path, change_type=change_type, diff=diff)
            )

        return result
