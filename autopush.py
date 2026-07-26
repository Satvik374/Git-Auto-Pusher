#!/usr/bin/env python3
"""
autopush - Auto All-Folders pusher for GitHub.

Run it inside a directory. For every sub-folder it will:

  1. create a GitHub repository named after the folder (if it does not exist),
  2. initialise git / stage / commit the folder,
  3. push it to that repository,
  4. and when the push fails, diagnose the error, repair it, and push again.

Only the Python standard library is required.

Usage
-----
    ./autopush.py                 # push every folder in the current directory
    ./autopush.py --public        # create public repos instead of private ones
    ./autopush.py --dry-run       # show what would happen, change nothing

See README.md for the full option list.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

VERSION = "1.0.0"

DEFAULT_API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

# Files at or above this size cannot be pushed to github.com (hard limit is
# 100 MB); anything this big is excluded before the first commit is made.
LARGE_FILE_BYTES = 95 * 1024 * 1024

HIDDEN_GIT_DIR = ".git.autopush-hidden"

GITIGNORE_BEGIN = "# >>> autopush managed block >>>"
GITIGNORE_END = "# <<< autopush managed block <<<"

DEFAULT_GITIGNORE = """\
# Created by autopush because this folder had no .gitignore.
.DS_Store
Thumbs.db
*.log
*.tmp
*.swp

# Python
__pycache__/
*.py[cod]
.venv/
venv/
env/
.mypy_cache/
.pytest_cache/

# Node
node_modules/
npm-debug.log*
yarn-error.log*

# Build output
dist/
build/
target/
out/

# Local secrets - never commit these
.env
.env.*
*.pem
*.key
"""

# Folders that are never pushed as projects of their own.
SKIP_FOLDERS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
    ".terraform",
    ".gradle",
    ".mypy_cache",
    ".pytest_cache",
}


# --------------------------------------------------------------------------
# output helpers
# --------------------------------------------------------------------------

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(t: str) -> str:
    return _c("1", t)


def dim(t: str) -> str:
    return _c("2", t)


def green(t: str) -> str:
    return _c("32", t)


def yellow(t: str) -> str:
    return _c("33", t)


def red(t: str) -> str:
    return _c("31", t)


def cyan(t: str) -> str:
    return _c("36", t)


class Scrubber:
    """Keeps secrets out of everything we print."""

    def __init__(self) -> None:
        self._secrets: List[str] = []

    def add(self, secret: Optional[str]) -> None:
        if secret and len(secret) >= 8 and secret not in self._secrets:
            self._secrets.append(secret)

    def clean(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, "***")
        return text


SCRUB = Scrubber()

_VERBOSE = False


def log(msg: str = "") -> None:
    print(SCRUB.clean(msg), flush=True)


def step(msg: str) -> None:
    log(f"  {cyan('->')} {msg}")


def ok(msg: str) -> None:
    log(f"  {green('OK')} {msg}")


def warn(msg: str) -> None:
    log(f"  {yellow('!!')} {msg}")


def fail(msg: str) -> None:
    log(f"  {red('XX')} {msg}")


def fixnote(msg: str) -> None:
    log(f"  {yellow('~~')} self-heal: {msg}")


def debug(msg: str) -> None:
    if _VERBOSE:
        log(dim(f"     {msg}"))


# --------------------------------------------------------------------------
# process helpers
# --------------------------------------------------------------------------


@dataclass
class Result:
    rc: int
    out: str
    err: str

    @property
    def okay(self) -> bool:
        return self.rc == 0

    @property
    def text(self) -> str:
        return f"{self.out}\n{self.err}"


def run(
    args: Sequence[str],
    cwd: Optional[Path] = None,
    env: Optional[dict] = None,
    timeout: int = 900,
) -> Result:
    """Run a command, never raising, always capturing output."""
    debug(f"$ {' '.join(args)}")
    try:
        proc = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        return Result(127, "", str(exc))
    except subprocess.TimeoutExpired:
        return Result(124, "", f"command timed out after {timeout}s")
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    if _VERBOSE and (out.strip() or err.strip()):
        for line in (out + err).splitlines()[:40]:
            debug(f"| {line}")
    return Result(proc.returncode, out, err)


# --------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------


class GitHubError(Exception):
    def __init__(self, status: int, message: str, body: Optional[dict] = None):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status
        self.message = message
        self.body = body or {}


class GitHub:
    def __init__(self, token: str, api: str = DEFAULT_API):
        self.token = token
        self.api = api.rstrip("/")

    def request(
        self, method: str, path: str, data: Optional[dict] = None, retries: int = 4
    ) -> Tuple[int, dict]:
        url = path if path.startswith("http") else f"{self.api}{path}"
        payload = json.dumps(data).encode() if data is not None else None
        delay = 2.0
        last_exc: Optional[Exception] = None

        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=payload, method=method)
            req.add_header("Authorization", f"Bearer {self.token}")
            req.add_header("Accept", "application/vnd.github+json")
            req.add_header("X-GitHub-Api-Version", "2022-11-28")
            req.add_header("User-Agent", f"autopush/{VERSION}")
            if payload is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    return resp.status, (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    body = {"message": raw[:400]}
                # Transient server-side problems and secondary rate limits are
                # worth another try; everything else is a real answer.
                transient = exc.code in (429, 500, 502, 503, 504) or (
                    exc.code == 403
                    and "rate limit" in str(body.get("message", "")).lower()
                )
                if transient and attempt < retries:
                    wait = self._retry_after(exc, delay)
                    warn(f"GitHub API {exc.code}, retrying in {wait:.0f}s")
                    time.sleep(wait)
                    delay *= 2
                    continue
                return exc.code, body
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < retries:
                    warn(f"network error talking to GitHub ({exc}); retry in {delay:.0f}s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise GitHubError(0, f"network failure: {exc}") from exc
        raise GitHubError(0, f"network failure: {last_exc}")

    @staticmethod
    def _retry_after(exc: urllib.error.HTTPError, fallback: float) -> float:
        for header in ("Retry-After", "retry-after"):
            value = exc.headers.get(header) if exc.headers else None
            if value and value.isdigit():
                return min(float(value), 60.0)
        return fallback

    # -- convenience wrappers ------------------------------------------------

    def viewer(self) -> dict:
        status, body = self.request("GET", "/user")
        if status != 200:
            raise GitHubError(status, str(body.get("message", "cannot read /user")), body)
        return body

    def get_repo(self, owner: str, name: str) -> Optional[dict]:
        status, body = self.request("GET", f"/repos/{owner}/{name}")
        if status == 200:
            return body
        if status == 404:
            return None
        raise GitHubError(status, str(body.get("message", "")), body)

    def create_repo(
        self,
        name: str,
        private: bool,
        org: Optional[str] = None,
        description: str = "",
    ) -> dict:
        path = f"/orgs/{org}/repos" if org else "/user/repos"
        payload = {"name": name, "private": private, "auto_init": False}
        if description:
            payload["description"] = description
        status, body = self.request("POST", path, payload)
        if status in (200, 201):
            return body
        raise GitHubError(status, str(body.get("message", "")), body)


# --------------------------------------------------------------------------
# token discovery
# --------------------------------------------------------------------------


def discover_token(explicit: Optional[str]) -> Optional[str]:
    if explicit:
        return explicit.strip()
    for var in ("AUTOPUSH_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(var)
        if value and value.strip():
            debug(f"token taken from ${var}")
            return value.strip()
    token_file = os.environ.get("GITHUB_TOKEN_FILE")
    if token_file and Path(token_file).is_file():
        return Path(token_file).read_text(encoding="utf-8").strip()
    config = Path.home() / ".config" / "autopush" / "config.json"
    if config.is_file():
        try:
            value = json.loads(config.read_text(encoding="utf-8")).get("token")
            if value:
                debug(f"token taken from {config}")
                return str(value).strip()
        except (json.JSONDecodeError, OSError):
            pass
    if shutil.which("gh"):
        res = run(["gh", "auth", "token"])
        if res.okay and res.out.strip():
            debug("token taken from `gh auth token`")
            return res.out.strip()
    return None


# --------------------------------------------------------------------------
# names and paths
# --------------------------------------------------------------------------


def sanitize_repo_name(folder_name: str) -> str:
    """Turn a folder name into a name GitHub will accept."""
    name = folder_name.strip()
    name = re.sub(r"\s+", "-", name)
    name = re.sub(r"[^A-Za-z0-9._-]", "-", name)
    name = re.sub(r"-{2,}", "-", name)
    name = name.strip("-._")
    if name in ("", ".", ".."):
        name = "repo"
    return name[:100]


def dir_size_and_large_files(root: Path) -> Tuple[int, List[Path]]:
    total = 0
    large: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for filename in filenames:
            path = Path(dirpath) / filename
            try:
                if path.is_symlink():
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            total += size
            if size >= LARGE_FILE_BYTES:
                large.append(path)
    return total, large


def find_nested_git_dirs(root: Path) -> List[Path]:
    """.git directories below the root (i.e. embedded repositories)."""
    found: List[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        here = Path(dirpath)
        if here != root and ".git" in dirnames:
            found.append(here / ".git")
            dirnames.remove(".git")
    return found


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


@dataclass
class Config:
    root: Path
    token: Optional[str]
    api: str
    owner: Optional[str]
    org: Optional[str]
    private: bool
    branch: str
    message: str
    include_hidden: bool
    only: List[str]
    exclude: List[str]
    max_attempts: int
    dry_run: bool
    create_repos: bool
    force_new_repo: bool
    rewrite_history: bool
    nested: str
    description: str
    askpass: Optional[Path] = None
    git_env: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# per-folder worker
# --------------------------------------------------------------------------


@dataclass
class Outcome:
    folder: str
    repo: str = ""
    url: str = ""
    status: str = "pending"  # pushed | skipped | failed | dry-run
    detail: str = ""
    fixes: List[str] = field(default_factory=list)


class FolderPusher:
    """Pushes one folder, healing whatever goes wrong along the way."""

    def __init__(self, cfg: Config, gh: Optional[GitHub], folder: Path):
        self.cfg = cfg
        self.gh = gh
        self.folder = folder
        self.repo_name = sanitize_repo_name(folder.name)
        self.owner = cfg.org or cfg.owner or ""
        self.branch = cfg.branch
        self.remote_url = ""
        self.html_url = ""
        self.we_created_the_git_repo = False
        self.applied: List[str] = []
        self._fix_uses: dict = {}
        self.outcome = Outcome(folder=folder.name, repo=self.repo_name)

    # -- small helpers -------------------------------------------------------

    def git(self, *args: str, timeout: int = 900) -> Result:
        return run(
            ["git", *args], cwd=self.folder, env=self.cfg.git_env or None, timeout=timeout
        )

    def _record_fix(self, name: str) -> None:
        self.applied.append(name)
        self.outcome.fixes.append(name)

    def _uses(self, name: str) -> int:
        return self._fix_uses.get(name, 0)

    # -- pipeline ------------------------------------------------------------

    def run_all(self) -> Outcome:
        log("")
        log(bold(f"[{self.folder.name}] -> {self.owner or '?'}/{self.repo_name}"))

        if self.cfg.dry_run:
            self.outcome.status = "dry-run"
            self.outcome.detail = "no changes made"
            step(f"would create/reuse {self.owner or '<owner>'}/{self.repo_name} and push")
            return self.outcome

        try:
            self.ensure_safe_directory()
            self.ensure_git_repo()
            self.ensure_identity()
            self.ensure_gitignore()
            self.stage_and_commit()
            self.ensure_remote()
            self.push_with_healing()
        except Exception as exc:  # noqa: BLE001 - one bad folder must not stop the rest
            self.outcome.status = "failed"
            self.outcome.detail = str(exc)
            fail(str(exc))
        return self.outcome

    def ensure_safe_directory(self) -> None:
        res = self.git("rev-parse", "--is-inside-work-tree")
        if "dubious ownership" in res.text:
            run(
                [
                    "git",
                    "config",
                    "--global",
                    "--add",
                    "safe.directory",
                    str(self.folder),
                ]
            )
            fixnote(f"marked {self.folder} as a safe.directory")
            self._record_fix("safe-directory")

    def ensure_git_repo(self) -> None:
        git_dir = self.folder / ".git"
        if git_dir.exists():
            res = self.git("rev-parse", "--git-dir")
            if res.okay:
                step("existing git repository detected")
                self._adopt_current_branch()
                return
            warn("`.git` exists but is unreadable; reinitialising")
        res = self.git("init", "-b", self.branch)
        if not res.okay:
            # git < 2.28 has no -b
            res = self.git("init")
            if not res.okay:
                raise RuntimeError(f"git init failed: {res.text.strip()}")
            self.git("symbolic-ref", "HEAD", f"refs/heads/{self.branch}")
        self.we_created_the_git_repo = True
        step(f"initialised git repository on branch {self.branch}")

    def _adopt_current_branch(self) -> None:
        res = self.git("symbolic-ref", "--short", "HEAD")
        current = res.out.strip()
        if not current:
            return
        if current != self.branch:
            # Respect what the repository already uses instead of forcing main.
            step(f"using existing branch {current}")
            self.branch = current

    def ensure_identity(self) -> None:
        name = self.git("config", "user.name").out.strip()
        email = self.git("config", "user.email").out.strip()
        if name and email:
            return
        fallback_name = os.environ.get("GIT_AUTHOR_NAME") or "autopush"
        fallback_email = os.environ.get("GIT_AUTHOR_EMAIL") or "autopush@users.noreply.github.com"
        if not name:
            self.git("config", "user.name", fallback_name)
        if not email:
            self.git("config", "user.email", fallback_email)
        step("configured a local git identity for this repository")

    # -- .gitignore ----------------------------------------------------------

    def ensure_gitignore(self) -> None:
        gitignore = self.folder / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(DEFAULT_GITIGNORE, encoding="utf-8")
            step("wrote a starter .gitignore")

        _, large = dir_size_and_large_files(self.folder)
        if large:
            rels = [str(p.relative_to(self.folder)) for p in large]
            self.add_gitignore_entries(rels)
            warn(
                f"excluded {len(rels)} file(s) over "
                f"{LARGE_FILE_BYTES // (1024 * 1024)} MB that GitHub would reject: "
                + ", ".join(rels[:5])
                + (" ..." if len(rels) > 5 else "")
            )

    def add_gitignore_entries(self, entries: Iterable[str]) -> None:
        gitignore = self.folder / ".gitignore"
        current = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
        existing = {line.strip() for line in current.splitlines()}
        new = [e.replace(os.sep, "/") for e in entries]
        new = [e for e in dict.fromkeys(new) if e and e not in existing]
        if not new:
            return
        if GITIGNORE_BEGIN in current:
            head, rest = current.split(GITIGNORE_BEGIN, 1)
            block, tail = rest.split(GITIGNORE_END, 1)
            block = block.rstrip("\n") + "\n" + "\n".join(new) + "\n"
            current = f"{head}{GITIGNORE_BEGIN}{block}{GITIGNORE_END}{tail}"
        else:
            if current and not current.endswith("\n"):
                current += "\n"
            current += f"\n{GITIGNORE_BEGIN}\n" + "\n".join(new) + f"\n{GITIGNORE_END}\n"
        gitignore.write_text(current, encoding="utf-8")

    # -- staging / commits ---------------------------------------------------

    def stage_and_commit(self, allow_empty_placeholder: bool = True) -> None:
        self._recover_hidden_git_dirs()
        if allow_empty_placeholder:
            self._ensure_not_empty()

        hidden = self._hide_nested_git_dirs()
        try:
            res = self.git("add", "-A", ".")
            if not res.okay and "index.lock" in res.text:
                self.fix_index_lock(res.text)
                res = self.git("add", "-A", ".")
            if not res.okay:
                raise RuntimeError(f"git add failed: {res.text.strip()}")
        finally:
            self._restore_nested_git_dirs(hidden)

        staged = self.git("diff", "--cached", "--name-only").out.strip()
        head_exists = self.git("rev-parse", "--verify", "HEAD").okay
        if not staged and head_exists:
            step("nothing new to commit")
            return

        res = self.git("commit", "-m", self.cfg.message)
        if not res.okay:
            if "nothing to commit" in res.text:
                step("nothing new to commit")
                return
            if "Please tell me who you are" in res.text or "empty ident" in res.text:
                self.ensure_identity()
                res = self.git("commit", "-m", self.cfg.message)
        if not res.okay:
            raise RuntimeError(f"git commit failed: {res.text.strip()}")
        count = self.git("rev-list", "--count", "HEAD").out.strip() or "?"
        step(f"committed (repository now has {count} commit(s))")

    def _ensure_not_empty(self) -> None:
        visible = [
            p
            for p in self.folder.iterdir()
            if p.name not in (".git", ".gitignore")
        ]
        if visible:
            return
        readme = self.folder / "README.md"
        if not readme.exists():
            readme.write_text(
                f"# {self.folder.name}\n\nCreated by autopush.\n", encoding="utf-8"
            )
            fixnote("folder was empty; added a README.md so it can be pushed")
            self._record_fix("empty-folder-readme")

    def _recover_hidden_git_dirs(self) -> None:
        """Undo a rename left behind by a previous run that was killed."""
        for dirpath, dirnames, _ in os.walk(self.folder):
            if HIDDEN_GIT_DIR not in dirnames:
                continue
            dirnames.remove(HIDDEN_GIT_DIR)
            hidden = Path(dirpath) / HIDDEN_GIT_DIR
            original = hidden.with_name(".git")
            if original.exists():
                continue
            try:
                hidden.rename(original)
                fixnote(f"restored {original} left hidden by an interrupted run")
            except OSError as exc:
                warn(f"could not restore {original}: {exc}")

    def _hide_nested_git_dirs(self) -> List[Tuple[Path, Path]]:
        """Embedded repos become broken gitlinks; hide their .git while staging."""
        nested = find_nested_git_dirs(self.folder)
        if not nested:
            return []
        if self.cfg.nested == "skip":
            rels = [str(p.parent.relative_to(self.folder)) + "/" for p in nested]
            self.add_gitignore_entries(rels)
            warn(f"skipping {len(rels)} nested git repo(s): " + ", ".join(rels[:5]))
            return []
        # The renamed directory is no longer special to git, so it would be
        # staged like ordinary content. Exclude it locally (info/exclude is not
        # committed, unlike .gitignore) before anything is added.
        self._exclude_locally(HIDDEN_GIT_DIR + "/")
        moved: List[Tuple[Path, Path]] = []
        for git_dir in nested:
            hidden = git_dir.with_name(HIDDEN_GIT_DIR)
            try:
                git_dir.rename(hidden)
                moved.append((hidden, git_dir))
            except OSError as exc:
                warn(f"could not temporarily hide {git_dir}: {exc}")
        if moved:
            fixnote(
                f"flattened {len(moved)} nested git repo(s) so their files are "
                "committed instead of becoming empty submodules"
            )
            self._record_fix("flatten-nested-repos")
        return moved

    def _exclude_locally(self, pattern: str) -> None:
        """Add an ignore rule that stays out of the pushed .gitignore."""
        exclude = self.folder / ".git" / "info" / "exclude"
        try:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if pattern in current.splitlines():
                return
            if current and not current.endswith("\n"):
                current += "\n"
            exclude.write_text(f"{current}{pattern}\n", encoding="utf-8")
        except OSError as exc:
            warn(f"could not update .git/info/exclude: {exc}")

    @staticmethod
    def _restore_nested_git_dirs(moved: List[Tuple[Path, Path]]) -> None:
        for hidden, original in moved:
            try:
                hidden.rename(original)
            except OSError as exc:
                fail(f"could not restore {original}: {exc} (it is at {hidden})")

    # -- remote --------------------------------------------------------------

    def existing_remote(self) -> str:
        return self.git("remote", "get-url", "origin").out.strip()

    def ensure_remote(self) -> None:
        current = self.existing_remote()
        if current and not self.cfg.force_new_repo:
            self.remote_url = current
            self.html_url = self._html_from_remote(current)
            owner_repo = self._owner_repo_from_url(current)
            if owner_repo:
                self.owner, self.repo_name = owner_repo
                self.outcome.repo = self.repo_name
            step(f"reusing existing remote: {self._display_url(current)}")
            return

        if not self.cfg.create_repos:
            raise RuntimeError(
                "no 'origin' remote and --no-create was given; nothing to push to"
            )

        repo = self.ensure_github_repo()
        self.remote_url = repo["clone_url"]
        self.html_url = repo.get("html_url", "")
        if current:
            self.git("remote", "set-url", "origin", self.remote_url)
        else:
            res = self.git("remote", "add", "origin", self.remote_url)
            if not res.okay and "already exists" in res.text:
                self.git("remote", "set-url", "origin", self.remote_url)
        step(f"origin -> {self._display_url(self.remote_url)}")

    def ensure_github_repo(self) -> dict:
        assert self.gh is not None
        owner = self.cfg.org or self.cfg.owner
        assert owner
        existing = self.gh.get_repo(owner, self.repo_name)
        if existing:
            self.owner = existing["owner"]["login"]
            step(f"repository {self.owner}/{self.repo_name} already exists; reusing it")
            self.outcome.detail = "reused existing repository"
            return existing

        description = self.cfg.description or f"{self.folder.name} - pushed by autopush"
        try:
            repo = self.gh.create_repo(
                self.repo_name, self.cfg.private, self.cfg.org, description
            )
        except GitHubError as exc:
            repo = self._recover_from_create_error(exc, description)
        self.owner = repo["owner"]["login"]
        self.outcome.repo = repo["name"]
        self.repo_name = repo["name"]
        visibility = "private" if repo.get("private") else "public"
        ok(f"created {visibility} repository {self.owner}/{self.repo_name}")
        return repo

    def _recover_from_create_error(self, exc: GitHubError, description: str) -> dict:
        assert self.gh is not None
        message = f"{exc.message} {json.dumps(exc.body.get('errors', []))}".lower()
        owner = self.cfg.org or self.cfg.owner or ""

        if "already exists" in message:
            existing = self.gh.get_repo(owner, self.repo_name)
            if existing:
                fixnote("name already taken by you; reusing that repository")
                self._record_fix("reuse-existing-repo")
                return existing
            candidate = f"{self.repo_name}-{self.folder.parent.name}"[:100]
            fixnote(f"name unavailable; retrying as {candidate}")
            self._record_fix("rename-repo")
            self.repo_name = sanitize_repo_name(candidate)
            return self.gh.create_repo(
                self.repo_name, self.cfg.private, self.cfg.org, description
            )

        if "name is invalid" in message or "name" in message and exc.status == 422:
            candidate = sanitize_repo_name(f"repo-{self.repo_name}")
            fixnote(f"GitHub rejected the name; retrying as {candidate}")
            self._record_fix("rename-repo")
            self.repo_name = candidate
            return self.gh.create_repo(
                self.repo_name, self.cfg.private, self.cfg.org, description
            )

        if exc.status == 403 and "visibility" in message:
            fixnote("this account/org cannot create public repos; creating a private one")
            self._record_fix("force-private")
            return self.gh.create_repo(self.repo_name, True, self.cfg.org, description)

        raise exc

    @staticmethod
    def _owner_repo_from_url(url: str) -> Optional[Tuple[str, str]]:
        match = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url.strip())
        if not match:
            return None
        return match.group(1), match.group(2)

    @staticmethod
    def _html_from_remote(url: str) -> str:
        match = FolderPusher._owner_repo_from_url(url)
        if not match or "github.com" not in url:
            return ""
        return f"https://github.com/{match[0]}/{match[1]}"

    @staticmethod
    def _display_url(url: str) -> str:
        return re.sub(r"//[^@/]+@", "//", url)

    # -- push loop -----------------------------------------------------------

    def push_with_healing(self) -> None:
        attempts = self.cfg.max_attempts
        last: Optional[Result] = None

        for attempt in range(1, attempts + 1):
            step(f"pushing to {self.branch} (attempt {attempt}/{attempts})")
            res = self.git("push", "-u", "origin", self.branch)
            last = res
            if res.okay:
                self.outcome.status = "pushed"
                self.outcome.url = self.html_url or self._html_from_remote(self.remote_url)
                ok(f"pushed {self.folder.name} -> {self.outcome.url or self.repo_name}")
                return

            message = SCRUB.clean(res.text.strip())
            first_line = next(
                (
                    line
                    for line in message.splitlines()
                    if line.strip() and not line.startswith("To ")
                ),
                "push failed",
            )
            warn(f"push failed: {first_line.strip()}")

            if attempt == attempts:
                break  # no point repairing anything we will not retry

            healed = self.diagnose_and_fix(res)
            if not healed:
                self.outcome.status = "failed"
                self.outcome.detail = first_line.strip()
                fail("no automatic fix available for this error")
                log(dim(indent(message, "     ")))
                return

        self.outcome.status = "failed"
        self.outcome.detail = f"still failing after {attempts} attempts"
        fail(self.outcome.detail)
        if last:
            log(dim(indent(SCRUB.clean(last.text.strip()), "     ")))

    def diagnose_and_fix(self, res: Result) -> bool:
        text = res.text
        for name, pattern, handler, limit in self.fixers():
            if not re.search(pattern, text, re.IGNORECASE | re.MULTILINE):
                continue
            if self._uses(name) >= limit:
                debug(f"fix '{name}' already used {limit}x, not retrying")
                continue
            self._fix_uses[name] = self._uses(name) + 1
            try:
                if handler(text):
                    self._record_fix(name)
                    return True
            except Exception as exc:  # noqa: BLE001
                fail(f"fix '{name}' raised: {exc}")
        return False

    def fixers(self) -> List[Tuple[str, str, Callable[[str], bool], int]]:
        return [
            ("index-lock", r"index\.lock.*(File exists|Unable to create)|Unable to create .*index\.lock", self.fix_index_lock, 2),
            ("safe-directory", r"detected dubious ownership", self.fix_dubious_ownership, 1),
            ("identity", r"Please tell me who you are|empty ident name|unable to auto-detect email", self.fix_identity_error, 1),
            ("large-files", r"GH001|exceeds GitHub's file size limit|Large files detected|this exceeds .*file size limit", self.fix_large_files, 2),
            ("secret-scanning", r"GH013|Push cannot contain secrets|secret scanning|repository rule violations.*secret", self.fix_secrets, 2),
            ("create-missing-repo", r"Repository not found|remote: Not Found|does not appear to be a git repository|repository '.*' not found", self.fix_missing_repo, 2),
            ("empty-commit", r"src refspec .* does not match any|matches more than one|error: src refspec", self.fix_missing_commit, 2),
            ("integrate-remote", r"non-fast-forward|Updates were rejected|fetch first|refusing to merge unrelated histories|behind its remote counterpart|cannot lock ref", self.fix_integrate_remote, 2),
            ("unshallow", r"shallow update not allowed", self.fix_unshallow, 1),
            ("protected-branch", r"protected branch|refusing to allow (a|an) .* to (create|update)|GH006", self.fix_protected_branch, 1),
            ("auth", r"Authentication failed|could not read Username|Invalid username or password|remote: Permission to .* denied|403 [Ff]orbidden|requested URL returned error: 40[13]|Write access to repository not granted|Support for password authentication was removed", self.fix_auth, 2),
            ("transport", r"RPC failed|early EOF|The remote end hung up|unexpected disconnect|HTTP 408|HTTP 500|pack exceeds maximum allowed size|fetch-pack|send-pack", self.fix_transport, 2),
            ("network", r"Could not resolve host|Connection timed out|Connection reset|Failed to connect|Operation timed out|SSL|TLS|gnutls|Network is unreachable|Recv failure|Send failure|Empty reply from server|CONNECT tunnel failed|Proxy CONNECT|requested URL returned error: 5\d\d|502 Bad Gateway|503|unable to access", self.fix_network, 4),
        ]

    # -- individual fixes ----------------------------------------------------

    def fix_index_lock(self, _text: str) -> bool:
        lock = self.folder / ".git" / "index.lock"
        if lock.exists():
            lock.unlink()
            fixnote("removed a stale .git/index.lock")
            return True
        return False

    def fix_dubious_ownership(self, _text: str) -> bool:
        run(["git", "config", "--global", "--add", "safe.directory", str(self.folder)])
        fixnote("registered the folder as a safe.directory")
        return True

    def fix_identity_error(self, _text: str) -> bool:
        self.ensure_identity()
        self.stage_and_commit()
        fixnote("set a git identity and re-committed")
        return True

    def fix_missing_commit(self, _text: str) -> bool:
        """Nothing on the branch we are pushing: create it, then commit."""
        current = self.git("symbolic-ref", "--short", "HEAD").out.strip()
        if current and current != self.branch:
            fixnote(f"local branch is '{current}', pushing that instead of '{self.branch}'")
            self.branch = current
            return True
        if not self.git("rev-parse", "--verify", "HEAD").okay:
            self.stage_and_commit()
            fixnote("branch had no commit; created the first one")
            return True
        res = self.git("checkout", "-B", self.branch)
        if res.okay:
            fixnote(f"(re)created branch {self.branch} at HEAD")
            return True
        return False

    def fix_missing_repo(self, _text: str) -> bool:
        if not self.cfg.create_repos or self.gh is None:
            return False
        repo = self.ensure_github_repo()
        self.remote_url = repo["clone_url"]
        self.html_url = repo.get("html_url", "")
        self.git("remote", "set-url", "origin", self.remote_url)
        fixnote("remote repository was missing; created it and re-pointed origin")
        return True

    def fix_integrate_remote(self, _text: str) -> bool:
        """The remote already has commits - merge them in, keeping local files."""
        fetched = self.git("fetch", "origin", self.branch)
        if not fetched.okay:
            # Maybe the remote's default branch has another name.
            self.git("fetch", "origin")
        remote_ref = f"origin/{self.branch}"
        if not self.git("rev-parse", "--verify", remote_ref).okay:
            head = self.git("symbolic-ref", "refs/remotes/origin/HEAD").out.strip()
            remote_ref = head.replace("refs/remotes/", "") if head else remote_ref
        if not self.git("rev-parse", "--verify", remote_ref).okay:
            return False

        res = self.git(
            "merge",
            "--allow-unrelated-histories",
            "--no-edit",
            "-X",
            "ours",
            remote_ref,
        )
        if res.okay:
            fixnote(
                f"merged {remote_ref} into the local branch "
                "(local files win on conflicts)"
            )
            return True

        # Merge left conflicts behind: resolve them in favour of the folder.
        conflicted = self.git("diff", "--name-only", "--diff-filter=U").out.split()
        if conflicted:
            for path in conflicted:
                self.git("checkout", "--ours", "--", path)
                self.git("add", "--", path)
            done = self.git("commit", "--no-edit")
            if done.okay:
                fixnote(
                    f"resolved {len(conflicted)} merge conflict(s) using the local copy"
                )
                return True
        self.git("merge", "--abort")
        return False

    def fix_unshallow(self, _text: str) -> bool:
        res = self.git("fetch", "--unshallow")
        if res.okay:
            fixnote("converted the shallow clone into a full one")
            return True
        return False

    def fix_protected_branch(self, _text: str) -> bool:
        alt = f"autopush/{self.branch}"
        res = self.git("checkout", "-B", alt)
        if not res.okay:
            return False
        self.branch = alt
        fixnote(
            f"target branch is protected; pushing to '{alt}' instead "
            "(open a pull request from there)"
        )
        return True

    def fix_large_files(self, text: str) -> bool:
        paths = re.findall(r"File\s+(.+?)\s+is\s+[\d.]+\s*(?:MB|GB)", text)
        paths = [p.strip() for p in paths]
        if not paths:
            _, large = dir_size_and_large_files(self.folder)
            paths = [str(p.relative_to(self.folder)) for p in large]
        if not paths:
            return False
        warn(
            "GitHub rejected file(s) over its 100 MB limit: " + ", ".join(paths[:5])
        )
        if self.purge_paths(paths):
            fixnote(
                "removed the oversized file(s) from git history and ignored them "
                "(use Git LFS if you need them tracked)"
            )
            return True
        return False

    def fix_secrets(self, text: str) -> bool:
        paths = re.findall(r"path:\s*(.+?):\d+", text)
        paths += re.findall(r"blob id: \S+ .*?path: (\S+)", text)
        paths = [p.strip() for p in dict.fromkeys(paths)]
        if not paths:
            return False
        warn(
            "GitHub secret scanning blocked the push; the following file(s) contain "
            "credentials: " + ", ".join(paths)
        )
        if self.purge_paths(paths):
            fixnote(
                "removed the secret-bearing file(s) from git history and added them "
                "to .gitignore"
            )
            log(
                red(
                    "     IMPORTANT: rotate/revoke those credentials - they were "
                    "written to your local git history."
                )
            )
            return True
        return False

    def purge_paths(self, paths: List[str]) -> bool:
        """Stop tracking paths, and scrub them from history when we may."""
        self.add_gitignore_entries(paths)
        for path in paths:
            self.git("rm", "-r", "--cached", "--ignore-unmatch", "--", path)
        self.git("add", "-A", ".gitignore")

        commits = self.git("rev-list", "--count", "HEAD").out.strip()
        single_commit = commits == "1"
        pushed_before = self.git(
            "rev-parse", "--verify", f"origin/{self.branch}"
        ).okay

        if single_commit and self.we_created_the_git_repo and not pushed_before:
            res = self.git("commit", "--amend", "--no-edit")
            if res.okay:
                return True

        res = self.git("commit", "-m", f"Remove files rejected by GitHub\n\n{self.cfg.message}")
        committed = res.okay or "nothing to commit" in res.text

        still_in_history = any(
            self.git("log", "--all", "--oneline", "--", path).out.strip()
            for path in paths
        )
        if not still_in_history:
            return committed

        if not (self.cfg.rewrite_history or self.we_created_the_git_repo):
            fail(
                "the file(s) are still in earlier commits; rerun with "
                "--rewrite-history to strip them from history"
            )
            return False

        env = dict(os.environ, FILTER_BRANCH_SQUELCH_WARNING="1")
        env.update(self.cfg.git_env)
        rm_cmd = " ".join(
            f'git rm -r --cached --ignore-unmatch -- "{p}";' for p in paths
        )
        res = run(
            [
                "git",
                "filter-branch",
                "--force",
                "--index-filter",
                rm_cmd,
                "--prune-empty",
                "--",
                "--all",
            ],
            cwd=self.folder,
            env=env,
        )
        if res.okay:
            fixnote("rewrote git history to drop the rejected file(s)")
            return True
        fail(f"could not rewrite history: {res.text.strip().splitlines()[-1:]}")
        return False

    def fix_auth(self, text: str) -> bool:
        if self.gh is None or not self.cfg.token:
            fail(
                "GitHub refused the credentials. Set GITHUB_TOKEN to a token with "
                "'repo' scope (classic) or Contents: read+write (fine-grained)."
            )
            return False

        # Make sure the URL is https (ssh keys may be missing) and that the
        # askpass helper is in place for this push.
        if self.remote_url.startswith("git@") or self.remote_url.startswith("ssh://"):
            owner_repo = self._owner_repo_from_url(self.remote_url)
            if owner_repo:
                https = f"https://github.com/{owner_repo[0]}/{owner_repo[1]}.git"
                self.git("remote", "set-url", "origin", https)
                self.remote_url = https
                fixnote("switched origin from SSH to HTTPS + token authentication")
                return True

        if "denied to" in text.lower() or "not granted" in text.lower():
            owner_repo = self._owner_repo_from_url(self.remote_url)
            if (
                owner_repo
                and self.cfg.owner
                and owner_repo[0].lower() != self.cfg.owner.lower()
                and self.cfg.create_repos
            ):
                fixnote(
                    f"token cannot write to {owner_repo[0]}; creating the repository "
                    f"under {self.cfg.owner} instead"
                )
                self.cfg.org = None
                repo = self.ensure_github_repo()
                self.remote_url = repo["clone_url"]
                self.html_url = repo.get("html_url", "")
                self.git("remote", "set-url", "origin", self.remote_url)
                return True

        fail(
            "authentication failed and the token cannot be repaired automatically; "
            "check that it has write access to this repository"
        )
        return False

    def fix_transport(self, _text: str) -> bool:
        self.git("config", "http.postBuffer", "524288000")
        self.git("config", "http.version", "HTTP/1.1")
        self.git("config", "http.lowSpeedLimit", "0")
        self.git("config", "http.lowSpeedTime", "999999")
        fixnote("tuned git HTTP settings for a large/slow push and retrying")
        time.sleep(2)
        return True

    def fix_network(self, _text: str) -> bool:
        attempt = self._uses("network")
        wait = 2 ** attempt  # 2s, 4s, 8s, 16s
        fixnote(f"network problem; waiting {wait}s before retrying")
        time.sleep(wait)
        return True


def indent(text: str, prefix: str) -> str:
    return "\n".join(prefix + line for line in text.splitlines())


# --------------------------------------------------------------------------
# folder discovery
# --------------------------------------------------------------------------


def discover_folders(cfg: Config) -> List[Path]:
    folders: List[Path] = []
    for entry in sorted(cfg.root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        if entry.is_symlink():
            debug(f"skipping symlink {entry.name}")
            continue
        name = entry.name
        if name in SKIP_FOLDERS:
            continue
        if name.startswith(".") and not cfg.include_hidden:
            continue
        if cfg.only and not any(fnmatch.fnmatch(name, pat) for pat in cfg.only):
            continue
        if any(fnmatch.fnmatch(name, pat) for pat in cfg.exclude):
            debug(f"excluded by --exclude: {name}")
            continue
        folders.append(entry)
    return folders


# --------------------------------------------------------------------------
# credentials plumbing for git
# --------------------------------------------------------------------------


def setup_git_credentials(cfg: Config, tmpdir: Path) -> None:
    """Feed the token to git without writing it into any repo's config."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ADVICE"] = "0"
    if cfg.token:
        token_file = tmpdir / "token"
        token_file.write_text(cfg.token, encoding="utf-8")
        token_file.chmod(0o600)
        askpass = tmpdir / "askpass.sh"
        askpass.write_text(
            '#!/bin/sh\ncase "$1" in\n'
            '  *Username*) printf \'%s\\n\' "x-access-token" ;;\n'
            '  *) cat "$AUTOPUSH_TOKEN_FILE" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        askpass.chmod(0o700)
        env["GIT_ASKPASS"] = str(askpass)
        env["AUTOPUSH_TOKEN_FILE"] = str(token_file)
        cfg.askpass = askpass
    cfg.git_env = env


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="autopush",
        description=(
            "Create a GitHub repository for every folder in a directory and push "
            "each folder to it, repairing failures automatically."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  autopush                       push every folder here (private repos)\n"
            "  autopush --public              make the repositories public\n"
            "  autopush --only 'proj-*'       only folders matching a pattern\n"
            "  autopush --exclude archive     skip a folder\n"
            "  autopush --dry-run             show the plan without touching anything\n"
        ),
    )
    parser.add_argument("directory", nargs="?", default=".", help="directory to scan (default: .)")
    parser.add_argument("--token", help="GitHub token (else $GITHUB_TOKEN/$GH_TOKEN/gh CLI)")
    parser.add_argument("--api", default=DEFAULT_API, help="GitHub API base URL")
    parser.add_argument("--org", help="create the repositories inside this organisation")
    visibility = parser.add_mutually_exclusive_group()
    visibility.add_argument("--private", action="store_true", default=True, help="create private repos (default)")
    visibility.add_argument("--public", dest="private", action="store_false", help="create public repos")
    parser.add_argument("--branch", default="main", help="branch to push (default: main)")
    parser.add_argument("-m", "--message", default="Initial commit (autopush)", help="commit message")
    parser.add_argument("--description", default="", help="repository description")
    parser.add_argument("--only", action="append", default=[], metavar="GLOB", help="only push folders matching GLOB (repeatable)")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="skip folders matching GLOB (repeatable)")
    parser.add_argument("--include-hidden", action="store_true", help="also push folders starting with a dot")
    parser.add_argument("--max-attempts", type=int, default=6, help="push attempts per folder (default: 6)")
    parser.add_argument("--no-create", dest="create_repos", action="store_false", help="never call the GitHub API; push to existing remotes only")
    parser.add_argument("--force-new-repo", action="store_true", help="ignore an existing 'origin' and use a repo named after the folder")
    parser.add_argument("--rewrite-history", action="store_true", help="allow rewriting existing history to strip rejected files")
    parser.add_argument("--nested", choices=["flatten", "skip"], default="flatten", help="how to treat nested git repos (default: flatten)")
    parser.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")
    parser.add_argument("--dry-run", action="store_true", help="show what would be done")
    parser.add_argument("--verbose", "-v", action="store_true", help="print every git command")
    parser.add_argument("--version", action="version", version=f"autopush {VERSION}")
    return parser.parse_args(argv)


def confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return True
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def print_summary(outcomes: List[Outcome]) -> int:
    log("")
    log(bold("Summary"))
    log(dim("-" * 60))
    pushed = failed = skipped = 0
    for item in outcomes:
        if item.status == "pushed":
            pushed += 1
            tag = green("pushed ")
            extra = item.url
        elif item.status == "failed":
            failed += 1
            tag = red("failed ")
            extra = item.detail
        elif item.status == "dry-run":
            tag = cyan("dry-run")
            extra = item.detail
        else:
            skipped += 1
            tag = yellow("skipped")
            extra = item.detail
        log(f"  {tag}  {item.folder:<28} {dim(extra)}")
        if item.fixes:
            counted = []
            for name in dict.fromkeys(item.fixes):
                times = item.fixes.count(name)
                counted.append(name if times == 1 else f"{name} x{times}")
            log(dim(f"           self-healed: {', '.join(counted)}"))
    log(dim("-" * 60))
    log(f"  {pushed} pushed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    global _VERBOSE
    args = parse_args(argv)
    _VERBOSE = args.verbose

    root = Path(args.directory).expanduser().resolve()
    if not root.is_dir():
        fail(f"{root} is not a directory")
        return 2

    if not shutil.which("git"):
        fail("git is not installed or not on PATH")
        return 2

    token = discover_token(args.token)
    SCRUB.add(token)

    gh: Optional[GitHub] = None
    owner: Optional[str] = None
    if args.create_repos:
        if not token:
            fail("no GitHub token found.")
            log(
                "  Set one with:  export GITHUB_TOKEN=ghp_xxx    "
                "(needs 'repo' scope, or Contents+Administration read/write)"
            )
            log("  Or run with --no-create to push to remotes that already exist.")
            return 2
        gh = GitHub(token, args.api)
        try:
            viewer = gh.viewer()
        except GitHubError as exc:
            fail(f"could not authenticate to GitHub: {exc}")
            return 2
        owner = viewer.get("login")
        log(bold(f"autopush {VERSION}") + dim(f"  (authenticated as {owner})"))
    else:
        log(bold(f"autopush {VERSION}") + dim("  (--no-create: GitHub API disabled)"))

    cfg = Config(
        root=root,
        token=token,
        api=args.api,
        owner=owner,
        org=args.org,
        private=args.private,
        branch=args.branch,
        message=args.message,
        include_hidden=args.include_hidden,
        only=args.only,
        exclude=args.exclude,
        max_attempts=max(1, args.max_attempts),
        dry_run=args.dry_run,
        create_repos=args.create_repos,
        force_new_repo=args.force_new_repo,
        rewrite_history=args.rewrite_history,
        nested=args.nested,
        description=args.description,
    )

    folders = discover_folders(cfg)
    log(f"Scanning {cyan(str(root))}")
    if not folders:
        warn("no folders to push here")
        return 0

    target = args.org or owner or "<remote>"
    visibility = "private" if cfg.private else "public"
    log(
        f"Found {bold(str(len(folders)))} folder(s); they will become "
        f"{visibility} repositories under {bold(target)}:"
    )
    for folder in folders:
        log(f"    {folder.name}  ->  {target}/{sanitize_repo_name(folder.name)}")

    if not args.yes and not args.dry_run:
        if not confirm("Proceed?"):
            log("aborted")
            return 1

    outcomes: List[Outcome] = []
    with tempfile.TemporaryDirectory(prefix="autopush-") as tmp:
        setup_git_credentials(cfg, Path(tmp))
        for folder in folders:
            try:
                outcomes.append(FolderPusher(cfg, gh, folder).run_all())
            except KeyboardInterrupt:
                log("")
                warn("interrupted by user")
                break

    return print_summary(outcomes)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        sys.exit(130)
