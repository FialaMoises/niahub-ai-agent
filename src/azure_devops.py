"""Cliente Azure DevOps (Services ou Server on-premises): busca o PR e monta o diff."""
from __future__ import annotations

import base64
import difflib
import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

import httpx

# Aceita Azure DevOps Services (dev.azure.com/org), o formato legado
# (org.visualstudio.com) e servidores on-premises com collection, ex.:
# https://azure-devops.tjmt.jus.br/NucleoIA/Inteligência%20Artificial/_git/niahub/pullrequest/1188
_PR_URL_RE = re.compile(
    r"(?P<base>https://[^/\s?#]+(?:/[^/\s?#]+)*?)"
    r"/(?P<project>[^/\s?#]+)/_git/(?P<repo>[^/\s?#]+)/pullrequest/(?P<id>\d+)",
    re.IGNORECASE,
)


class PrUrlError(ValueError):
    """URL de PR inválida ou não reconhecida."""


@dataclass(frozen=True)
class PrRef:
    base_url: str  # ex.: https://dev.azure.com/org ou https://servidor/Colecao
    project: str  # decodificado (pode ter espaço/acento)
    repo: str
    pr_id: int

    @property
    def api_base(self) -> str:
        return (
            f"{self.base_url}/{quote(self.project)}"
            f"/_apis/git/repositories/{quote(self.repo)}"
        )

    @property
    def web_url(self) -> str:
        return (
            f"{self.base_url}/{quote(self.project)}"
            f"/_git/{quote(self.repo)}/pullrequest/{self.pr_id}"
        )


@dataclass
class FileDiff:
    path: str
    change_type: str
    diff: str
    new_text: str = ""  # conteúdo completo do arquivo após a mudança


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
    total_changed_files: int = 0
    iteration_id: int = 0
    # Quando preenchido, files/diff cobrem só o que mudou desde esta iteration
    delta_from_iteration: int | None = None

    @property
    def diff_text(self) -> str:
        return "\n".join(f.diff for f in self.files)


def parse_pr_url(url: str) -> PrRef:
    match = _PR_URL_RE.search(url.strip())
    if not match:
        raise PrUrlError(
            "Não reconheci essa URL. Esperado algo como "
            "`https://<servidor>/<colecao>/<projeto>/_git/<repo>/pullrequest/123`."
        )
    return PrRef(
        base_url=match["base"].rstrip("/"),
        project=unquote(match["project"]),
        repo=unquote(match["repo"]),
        pr_id=int(match["id"]),
    )


class AzureDevOpsClient:
    def __init__(
        self,
        pat: str,
        api_version: str = "7.1",
        verify_ssl: bool = True,
        timeout: float = 30.0,
    ):
        token = base64.b64encode(f":{pat}".encode()).decode()
        self._api_version = api_version
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Basic {token}"},
            timeout=timeout,
            follow_redirects=True,
            verify=verify_ssl,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get_json(self, url: str, **params) -> dict:
        params.setdefault("api-version", self._api_version)
        resp = await self._client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    async def _get_file_content(self, ref: PrRef, path: str, commit: str) -> str | None:
        """Conteúdo de um arquivo em um commit. None se não existir ou for binário."""
        resp = await self._client.get(
            f"{ref.api_base}/items",
            params={
                "path": path,
                "versionDescriptor.versionType": "commit",
                "versionDescriptor.version": commit,
                "api-version": self._api_version,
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
        self, ref: PrRef, since_iteration: int | None = None
    ) -> PrDiff:
        """Monta o diff do PR.

        Sem `since_iteration`: diff completo (branch do PR vs base).
        Com `since_iteration`: apenas o que mudou desde aquela iteration
        (re-revisão incremental). Se a iteration não existir mais, cai no
        diff completo.
        """
        base = ref.api_base

        pr = await self._get_json(f"{base}/pullRequests/{ref.pr_id}")

        iterations = (await self._get_json(f"{base}/pullRequests/{ref.pr_id}/iterations"))[
            "value"
        ]
        if not iterations:
            raise RuntimeError("PR sem iterations — nada para revisar.")
        last = max(iterations, key=lambda it: it["id"])

        new_commit = (last.get("sourceRefCommit") or pr["lastMergeSourceCommit"])["commitId"]

        delta_from: int | None = None
        previous = None
        if since_iteration is not None and since_iteration < last["id"]:
            previous = next(
                (it for it in iterations if it["id"] == since_iteration), None
            )
        if previous and previous.get("sourceRefCommit"):
            # Delta: compara a branch do PR de agora com a da revisão anterior.
            old_commit = previous["sourceRefCommit"]["commitId"]
            delta_from = since_iteration
            changes_url = (
                f"{base}/pullRequests/{ref.pr_id}/iterations/{last['id']}/changes"
            )
            changes = (
                await self._get_json(changes_url, **{"$compareTo": since_iteration})
            ).get("changeEntries", [])
        else:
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
            url=ref.web_url,
            iteration_id=int(last["id"]),
            delta_from_iteration=delta_from,
        )

        file_changes = [
            ce
            for ce in changes
            if not (ce.get("item") or {}).get("isFolder")
            and (ce.get("item") or {}).get("path")
        ]
        result.total_changed_files = len(file_changes)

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

            result.files.append(
                FileDiff(
                    path=path,
                    change_type=change_type,
                    diff=diff,
                    new_text=new_text,
                )
            )

        return result
