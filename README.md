# autopush — Auto All-Folders GitHub Pusher

Run it in a directory. For **every folder inside it**, autopush will:

1. **create a GitHub repository named after the folder** (skipped if it already exists),
2. initialise git, stage everything and commit,
3. push the folder to that repository,
4. and when the push fails, **diagnose the error, fix it, and push again** — automatically.

Pure Python 3.8+, standard library only. No pip install, no dependencies.

```
$ cd ~/projects
$ autopush
autopush 1.0.0  (authenticated as octocat)
Scanning /home/octocat/projects
Found 3 folder(s); they will become private repositories under octocat:
    game-engine   ->  octocat/game-engine
    my notes      ->  octocat/my-notes
    scraper       ->  octocat/scraper
Proceed? [y/N] y

[game-engine] -> octocat/game-engine
  -> initialised git repository on branch main
  -> committed (repository now has 1 commit(s))
  OK created private repository octocat/game-engine
  -> pushing to main (attempt 1/6)
  !! push failed: remote: error: GH001: Large files detected.
  !! GitHub rejected file(s) over its 100 MB limit: assets/world.pak
  ~~ self-heal: removed the oversized file(s) from git history and ignored them
  -> pushing to main (attempt 2/6)
  OK pushed game-engine -> https://github.com/octocat/game-engine
```

## Install

```bash
git clone https://github.com/Satvik374/Git-Auto-Pusher.git
cd Git-Auto-Pusher
chmod +x autopush.py

# optional: put it on your PATH
sudo ln -s "$PWD/autopush.py" /usr/local/bin/autopush
```

## Authentication

autopush needs a GitHub token that may create repositories and push. It looks, in order, at:

1. `--token …`
2. `$AUTOPUSH_TOKEN`, `$GITHUB_TOKEN`, `$GH_TOKEN`
3. `$GITHUB_TOKEN_FILE` (a file containing the token)
4. `~/.config/autopush/config.json` → `{"token": "ghp_…"}`
5. `gh auth token`, if the GitHub CLI is installed and logged in

```bash
export GITHUB_TOKEN=ghp_your_token_here
```

Required scopes: **classic token** → `repo`. **Fine-grained token** → Repository permissions
*Contents: read & write* + *Administration: read & write* (Administration is what allows creating
repositories), and it must be able to create repositories on the target account.

The token is never written into any repository's `.git/config`. It is handed to git through a
temporary `GIT_ASKPASS` helper that is deleted when the run ends, and it is masked in all output.

## Usage

```
autopush [directory] [options]
```

| Option | What it does |
| --- | --- |
| `--dry-run` | Show exactly what would happen; change nothing |
| `--public` | Create public repositories (**default is private**) |
| `--org NAME` | Create the repositories inside an organisation |
| `--branch NAME` | Branch to push (default `main`; existing repos keep their branch) |
| `-m, --message` | Commit message (default `Initial commit (autopush)`) |
| `--description` | Repository description |
| `--only GLOB` | Only folders matching the pattern (repeatable) |
| `--exclude GLOB` | Skip folders matching the pattern (repeatable) |
| `--include-hidden` | Also push folders whose name starts with `.` |
| `--no-create` | Never touch the GitHub API; push to remotes that already exist |
| `--force-new-repo` | Ignore an existing `origin` and use a repo named after the folder |
| `--rewrite-history` | Allow rewriting pre-existing history to strip rejected files |
| `--nested flatten\|skip` | How to treat nested git repos (default `flatten`) |
| `--max-attempts N` | Push attempts per folder (default 6) |
| `-y, --yes` | Don't ask for confirmation |
| `-v, --verbose` | Print every git command it runs |

Examples:

```bash
autopush                          # every folder here -> private repos
autopush ~/code --public -y       # every folder in ~/code -> public repos, no prompt
autopush --only 'ml-*' --org acme # only ml-* folders, into the acme organisation
autopush --dry-run                # rehearsal
```

Folders always skipped: `.git`, `node_modules`, `__pycache__`, `.venv`, `venv`, `.idea`,
`.vscode`, `.terraform`, `.gradle`, `.mypy_cache`, `.pytest_cache`, symlinks, and dot-folders
(unless `--include-hidden`).

## What it repairs by itself

Every push runs in a heal-and-retry loop: the error text is matched against the table below, the
repair is applied, and the push is retried (up to `--max-attempts`). Each repair is capped so the
tool can never loop forever, and everything it did is listed in the final summary.

| Problem | Automatic repair |
| --- | --- |
| Folder is empty | Writes a `README.md` so there is something to commit |
| No `.gitignore` | Writes a sensible starter one |
| File ≥ 95 MB | Excluded **before** the first commit, so GitHub never rejects it |
| `GH001: Large files detected` | Removes the file from history + `.gitignore`s it, then re-pushes |
| `GH013: Push cannot contain secrets` | Removes the offending file from history + `.gitignore`s it, re-pushes, and tells you to rotate the credential |
| Remote already has commits (`non-fast-forward`, `fetch first`) | Fetches and merges the remote, **keeping your local files** on conflicts, then re-pushes |
| `refusing to merge unrelated histories` | Merges with `--allow-unrelated-histories` |
| Repository missing on GitHub / deleted | Creates it and re-points `origin` |
| Repository name already taken | Reuses it if it's yours, otherwise picks a free variant |
| Name rejected by GitHub | Sanitises it (`My Project` → `My-Project`) and retries |
| No git identity configured | Sets a local `user.name` / `user.email` and re-commits |
| `detected dubious ownership` | Registers the folder as a `safe.directory` |
| Stale `.git/index.lock` | Removes it |
| `src refspec … does not match any` | Creates the missing commit or pushes the branch that really exists |
| Protected branch rejection | Pushes to `autopush/<branch>` instead and tells you |
| `shallow update not allowed` | `git fetch --unshallow` |
| `RPC failed` / broken pipe on big pushes | Raises `http.postBuffer`, forces HTTP/1.1, retries |
| DNS / timeout / TLS / 5xx / proxy failures | Retries with exponential backoff (2s, 4s, 8s, 16s) |
| SSH remote with no usable key | Switches `origin` to HTTPS + token |
| Org denies write access | Falls back to creating the repo under your own account |
| Nested git repositories inside a folder | Temporarily hides the inner `.git` so the *files* get committed instead of a broken empty submodule, then restores it |

Anything it cannot repair is reported with the raw git output and the run continues with the next
folder; the exit code is `1` if any folder failed.

## Safety notes

- **Private by default.** Use `--public` deliberately.
- **Your existing remote wins.** If a folder is already a git repo with an `origin`, autopush pushes
  there instead of hijacking it. Use `--force-new-repo` to override.
- **Conflicts resolve in favour of your folder** (`-X ours`) — the local folder is treated as the
  source of truth. Remote-only files are kept.
- **History rewriting** (used to strip files GitHub rejected) happens automatically only in
  repositories autopush itself created. For repositories that already had history, it stops and asks
  you to pass `--rewrite-history`.
- **Files removed from a commit are never deleted from your disk** — they are only untracked and
  added to `.gitignore`.
- If a secret was blocked by GitHub, **rotate it**. It was still written to your local git history.

## Exit codes

`0` all good · `1` at least one folder failed (or aborted at the prompt) · `2` bad usage / no token / not a directory
