"""Native GitHub REST/git wrapper — active when GH_CLI=false.

Uses only Python stdlib (urllib) so no runtime deps are added.
`set_secret` lazily imports pynacl (optional extra: `build-q[native]`).
"""
from __future__ import annotations

import json
import os
import subprocess
from base64 import b64encode
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .config import get_github_credentials, load_config


class GitHubAPIError(RuntimeError):
    """Raised when a native GitHub API call fails.

    `status` berisi HTTP status bila error berasal dari response API (mis. 401).
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def is_auth_failure(exc: GitHubAPIError) -> bool:
    """Token ditolak (401/403) atau tidak ada → layak dicoba lewat SSH."""
    return exc.status in (401, 403) or "GITHUB_TOKEN" in str(exc)


# Token per-konteks (thread/request) — dipakai `bq --serve` agar tiap request
# memakai GITHUB_TOKEN milik user dari PocketBase, bukan env proses server.
# None = perilaku CLI biasa; "" = user tidak punya token (tanpa fallback).
_TOKEN_OVERRIDE: ContextVar[Optional[str]] = ContextVar("github_token_override", default=None)


@contextmanager
def use_token(token: str) -> Iterator[None]:
    """Pakai `token` untuk semua request GitHub di konteks ini (tanpa fallback env)."""
    reset = _TOKEN_OVERRIDE.set(token or "")
    try:
        yield
    finally:
        _TOKEN_OVERRIDE.reset(reset)


def _token() -> str:
    override = _TOKEN_OVERRIDE.get()
    if override is not None:
        if not override:
            raise GitHubAPIError("GITHUB_TOKEN tidak ada di credential PocketBase Anda")
        return override
    tok = get_github_credentials()["token"] or os.getenv("GITHUB_TOKEN", "")
    if not tok:
        raise GitHubAPIError(
            "GH_CLI=false but GITHUB_TOKEN is empty. "
            "Set GITHUB_TOKEN in ~/.build-q/.env or export it."
        )
    return tok


def _api_base() -> str:
    if _TOKEN_OVERRIDE.get() is not None:
        # Mode credential per-user: jangan load_config() (hydrate env/cache PB server).
        return os.getenv("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
    return load_config()["github"]["api_base"].rstrip("/")


def _request(
    method: str,
    path: str,
    *,
    accept: str = "application/vnd.github+json",
    body: Optional[bytes] = None,
    raw: bool = False,
) -> Any:
    url = f"{_api_base()}/{path.lstrip('/')}"
    req = Request(url, method=method, data=body)
    req.add_header("Authorization", f"Bearer {_token()}")
    req.add_header("Accept", accept)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "build-q")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urlopen(req) as resp:
            data = resp.read()
    except HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise GitHubAPIError(
            f"GitHub API {method} {path} → HTTP {e.code}: {detail}", status=e.code,
        ) from e
    except URLError as e:
        raise GitHubAPIError(f"GitHub API {method} {path} failed: {e.reason}") from e
    if raw:
        return data
    if not data:
        return None
    return json.loads(data.decode("utf-8"))


def get_user_login() -> str:
    """Return the authenticated user's login. Falls back to GITHUB_USER env."""
    cached = get_github_credentials()["user"]
    if cached:
        return cached
    data = _request("GET", "/user")
    return data["login"]


def _ssh_url(repo: str) -> str:
    return f"git@github.com:{normalize_repo(repo)}.git"


def _ssh_fetch(repo: str, ref: str) -> str:
    """Shallow-fetch `ref` lewat SSH ke direktori sementara; return path-nya.

    Caller bertanggung jawab menghapus direktori. Memakai SSH key/agent user,
    jadi tidak membutuhkan GITHUB_TOKEN.
    """
    import tempfile

    tmp = tempfile.mkdtemp(prefix="bq-ssh-")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        subprocess.run(["git", "init", "-q", tmp], check=True, capture_output=True, text=True)
        subprocess.run(
            ["git", "-C", tmp, "fetch", "-q", "--depth", "1", _ssh_url(repo), ref],
            check=True, capture_output=True, text=True, env=env,
        )
    except subprocess.CalledProcessError as e:
        _ssh_cleanup(tmp)
        detail = (e.stderr or e.stdout or "").strip()[-300:]
        raise GitHubAPIError(f"SSH fetch {repo}@{ref} gagal: {detail}") from e
    except FileNotFoundError as e:
        _ssh_cleanup(tmp)
        raise GitHubAPIError("`git` tidak ditemukan di PATH") from e
    return tmp


def _ssh_cleanup(path: str) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def ssh_get_commit(repo: str, ref: str) -> Dict[str, Any]:
    """Bentuk seperti response REST `/commits/{ref}`, diambil lewat SSH."""
    tmp = _ssh_fetch(repo, ref)
    try:
        fmt = "%H%x00%s%x00%an%x00%aI"
        out = subprocess.run(
            ["git", "-C", tmp, "log", "-1", f"--format={fmt}", "FETCH_HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    finally:
        _ssh_cleanup(tmp)
    sha, msg, name, date = (out.split("\x00") + ["", "", "", ""])[:4]
    return {"sha": sha, "commit": {"message": msg, "author": {"name": name, "date": date}}}


def ssh_get_file(repo: str, ref: str, path: str) -> bytes:
    """Baca satu file pada `ref` lewat SSH (shallow fetch)."""
    tmp = _ssh_fetch(repo, ref)
    try:
        res = subprocess.run(
            ["git", "-C", tmp, "show", f"FETCH_HEAD:{path}"],
            capture_output=True,
        )
        if res.returncode != 0:
            raise GitHubAPIError(f"{path} tidak ada di {repo}@{ref}")
        return res.stdout
    finally:
        _ssh_cleanup(tmp)


def get_commit(repo: str, ref: str) -> Dict[str, Any]:
    """Commit `ref`. REST dulu; bila token ditolak/kosong, fallback ke SSH."""
    try:
        return _request("GET", f"/repos/{repo}/commits/{quote(ref)}")
    except GitHubAPIError as e:
        if not is_auth_failure(e):
            raise
        return ssh_get_commit(repo, ref)


def get_contents_raw(repo: str, path: str, ref: str) -> bytes:
    """Fetch a repo file's raw bytes at `ref`. REST dulu; fallback SSH bila auth gagal."""
    api_path = f"/repos/{repo}/contents/{quote(path)}?ref={quote(ref)}"
    try:
        return _request("GET", api_path, accept="application/vnd.github.v3.raw", raw=True)
    except GitHubAPIError as e:
        if not is_auth_failure(e):
            raise
        return ssh_get_file(repo, ref, path)


def get_commit_sha(repo: str, ref: str) -> str:
    """Resolve `ref` (branch/tag/SHA) to a full commit SHA."""
    return get_commit(repo, ref)["sha"]


def clone(repo: str, ref: str, *, single_branch: bool = True) -> None:
    """Native `git clone` using the token for HTTPS auth.

    `repo` may be `owner/name`, `owner/name.git`, or a full URL.
    """
    api_repo = normalize_repo(repo)
    token = _token()
    url = f"https://x-access-token:{token}@github.com/{api_repo}.git"
    cmd = ["git", "clone"]
    if single_branch:
        cmd += ["--branch", ref, "--single-branch"]
    cmd += [url]
    # Directory name defaults to the repo's short name (git's default behaviour).
    subprocess.run(cmd, check=True)


def normalize_repo(repo: str) -> str:
    """Reduce any of the input forms to `owner/name` (no .git suffix)."""
    r = repo.strip()
    if r.endswith(".git"):
        r = r[:-4]
    if r.startswith("git@github.com:"):
        r = r.split("git@github.com:", 1)[1]
    if "github.com/" in r:
        r = r.split("github.com/", 1)[1]
    return r


def set_secret(repo: str, name: str, value: str) -> None:
    """Create/update a GitHub Actions repo secret via native REST + libsodium.

    Requires the optional extra `pynacl`:
        pip install 'build-q[native]'
    """
    try:
        from nacl import encoding, public
    except ImportError as e:
        raise GitHubAPIError(
            "Setting secrets natively requires the 'pynacl' package.\n"
            "Install it with: pip install pynacl\n"
            "Or fall back to the gh CLI by setting GH_CLI=true."
        ) from e

    pubkey = _request("GET", f"/repos/{repo}/actions/secrets/public-key")
    box = public.SealedBox(public.PublicKey(pubkey["key"].encode(), encoding.Base64Encoder()))
    encrypted = b64encode(box.encrypt(value.encode("utf-8"))).decode("utf-8")

    body = json.dumps({"encrypted_value": encrypted, "key_id": pubkey["key_id"]}).encode("utf-8")
    _request("PUT", f"/repos/{repo}/actions/secrets/{name}", body=body)


def get_auth_token() -> str:
    """Public accessor mirroring `gh auth token` semantics."""
    return _token()


def list_open_prs(repo: str, head: str) -> list:
    """Return list of open PRs where head branch matches `head` (short name or `owner:branch`).

    GitHub hanya menerapkan filter `head` dalam format `<owner>:<branch>`; bila
    hanya nama branch, filter DIABAIKAN dan semua PR terbuka dikembalikan.
    Karena itu owner ditambahkan otomatis dan hasilnya disaring lagi per `head.ref`.
    """
    owner, branch = (head.split(":", 1) if ":" in head else (repo.split("/", 1)[0], head))
    data = _request("GET", f"/repos/{repo}/pulls?state=open&head={quote(f'{owner}:{branch}')}")
    return [pr for pr in (data or []) if (pr.get("head") or {}).get("ref") == branch]


def get_commit(repo: str, sha: str) -> dict:
    """GET /repos/{repo}/commits/{sha} — sha penuh, parents, files[], commit.message."""
    return _request("GET", f"/repos/{repo}/commits/{quote(sha)}")


def compare(repo: str, base: str, head: str) -> dict:
    """GET /repos/{repo}/compare/{base}...{head} — status ahead|behind|identical|diverged + files[]."""
    return _request("GET", f"/repos/{repo}/compare/{quote(base)}...{quote(head)}")


def create_pull_request(repo: str, *, base: str, head: str, title: str, body: str) -> dict:
    """Open a PR from `head` → `base` on `repo`. Returns the API response dict."""
    payload = json.dumps({
        "title": title,
        "body": body,
        "head": head,
        "base": base,
    }).encode("utf-8")
    return _request("POST", f"/repos/{repo}/pulls", body=payload)
