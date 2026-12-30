"""
GitHub Service for the Self-Healing Software System v2.0

Handles all GitHub/GitLab repository operations:
- Cloning repositories with read-only access
- Periodic git pull to keep repos up-to-date
- Fetching PR diffs using three-dot diff method
- Extracting file contents for analysis
"""

import os
import base64
import hashlib
import inspect
import re
import tempfile
import subprocess
import asyncio
import uuid
from typing import Optional, List, Dict, Any, Tuple
from pathlib import Path
from datetime import datetime, timezone
import aiohttp

from utils.models import RepositoryInfo, PRInfo, UserRegistration
from utils.logger import setup_colored_logger


logger = setup_colored_logger("github_service")


class PublicationCheckpointError(RuntimeError):
    """Raised when persisting the expected publication commit state fails."""


def _git_env(token: str = '') -> dict:
    """Supply authentication for this operation without editing the remote URL."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_LITERAL_PATHSPECS='1')
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY'):
        env.pop(name, None)
    if token:
        value = base64.b64encode(f'x-access-token:{token}'.encode()).decode()
        env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.extraHeader',
                   GIT_CONFIG_VALUE_0=f'Authorization: Basic {value}')
    return env


def _run_git(*args: str, data: Optional[bytes] = None, env=None, **options) -> subprocess.CompletedProcess:
    # A Windows launcher may already be reading the server's stdin pipe. Even
    # read-only Git commands can block on that pipe if they inherit its handle.
    return subprocess.run(['git', *args], env=env if env is not None else _git_env(),
                          stdin=subprocess.DEVNULL if data is None else None, input=data,
                          capture_output=True, **options)


async def _origin_matches(path, registered_url: str, *, push: bool = False) -> bool:
    """Require one registered destination, including any separate push URL."""
    options = ['--push'] if push else []
    result = await asyncio.to_thread(_run_git, 'remote', 'get-url', '--all', *options, 'origin',
                                     cwd=path, text=True, timeout=15)
    return result.returncode == 0 and result.stdout.splitlines() == [registered_url]


def _edit_source(source: bytes, fixes: list[dict]) -> bytes:
    """Map every proposal onto the same original file before changing any line."""
    text = source.decode('utf-8-sig')
    lines = re.findall(r'[^\r\n]*(?:\r\n?|\n|\Z)', text)[:-1]
    edits = []
    for fix in fixes:
        old = fix['original_code'].splitlines()
        new = fix['suggested_code'].splitlines()
        if not old or not new or old == new or not old[0].strip():
            raise ValueError('Empty or unchanged proposal')
        number = fix.get('line_number')
        if number is not None and (type(number) is not int or number < 1):
            raise ValueError('Invalid proposal location')
        locations = []
        for i in range(len(lines) - len(old) + 1):
            if number is not None and number != i + 1:
                continue
            indent = lines[i][:len(lines[i]) - len(lines[i].lstrip(' \t'))] if old[0] == old[0].lstrip() else ''
            if all(lines[i + j].rstrip('\r\n') == (indent + line if line else '') for j, line in enumerate(old)):
                locations.append((i, indent))
        if len(locations) != 1:
            raise ValueError('Proposal must match exactly one complete source span')
        start, indent = locations[0]
        end = start + len(old)
        newline = lines[start][len(lines[start].rstrip('\r\n')):] or '\n'
        last = lines[end - 1]
        ending = last[len(last.rstrip('\r\n')):]
        replacement = newline.join(indent + line if line else '' for line in new) + ending
        edits.append((start, end, replacement))
    boundary = len(lines)
    for start, end, replacement in sorted(edits, reverse=True):
        if end > boundary:
            raise ValueError('Overlapping proposals')
        lines[start:end] = [replacement]
        boundary = start
    updated = ''.join(lines).encode('utf-8-sig' if source.startswith(b'\xef\xbb\xbf') else 'utf-8')
    if updated == source:
        raise ValueError('Proposals produced no changes')
    return updated


class GitHubService:
    """
    Service for interacting with GitHub/GitLab repositories.
    
    Features:
    - Clone repositories using HTTPS with token auth
    - Git pull on schedule
    - Fetch PR diffs using GitHub API
    - List files and read contents
    """
    
    def __init__(self, repos_base_path: Path, default_token: Optional[str] = None):
        """
        Initialize the GitHub service.
        
        Args:
            repos_base_path: Base directory for cloned repositories
            default_token: Default GitHub token for API calls
        """
        self.repos_base_path = repos_base_path
        self.default_token = default_token
        
        # Ensure base path exists
        self.repos_base_path.mkdir(parents=True, exist_ok=True)
        
        # Track cloned repos
        self.repos: Dict[str, RepositoryInfo] = {}

    def _detect_language(self, file_path: str) -> Optional[str]:
        """Detect programming language from file extension."""
        ext_map = {
            ".py": "python",
            ".js": "javascript",
            ".jsx": "javascript",
            ".ts": "typescript",
            ".tsx": "tsx",
            ".java": "java",
            ".c": "c",
            ".cpp": "cpp",
            ".cc": "cpp",
            ".cxx": "cpp",
            ".go": "go",
            ".rs": "rust",
            ".cs": "c_sharp",
        }
        ext = Path(file_path).suffix.lower()
        return ext_map.get(ext)
        
    def _get_repo_path(self, user_id: str, repo_name: str) -> Path:
        """Get the local path for a user's repository."""
        # Sanitize repo name
        safe_name = repo_name.replace("/", "_").replace("\\", "_")
        if not re.fullmatch(r'[\w-][\w.-]*', user_id):
            raise ValueError('Invalid service identifier')
        root = self.repos_base_path.resolve()
        path = root / user_id / safe_name
        if path.resolve() != path or not path.is_relative_to(root):
            raise ValueError('Invalid repository directory')
        return path
    
    def _parse_repo_url(self, repo_url: str) -> Tuple[str, str, str]:
        """
        Parse repository URL to extract host, owner, and repo name.
        
        Returns: (host, owner, repo_name)
        """
        # Handle HTTPS URLs
        # https://github.com/owner/repo.git
        # https://gitlab.com/owner/repo.git
        
        url = repo_url.rstrip("/")
        if url.endswith(".git"):
            url = url[:-4]
        
        if "github.com" in url:
            parts = url.split("github.com/")[-1].split("/")
            return "github.com", parts[0], parts[1] if len(parts) > 1 else ""
        elif "gitlab.com" in url:
            parts = url.split("gitlab.com/")[-1].split("/")
            return "gitlab.com", parts[0], parts[1] if len(parts) > 1 else ""
        else:
            # Generic parsing
            parts = url.split("/")
            return parts[-3] if len(parts) > 2 else "", parts[-2] if len(parts) > 1 else "", parts[-1]
    
    async def clone_repository(self, user: UserRegistration) -> Optional[RepositoryInfo]:
        """Prepare and attach a checkout for a standalone service caller."""
        info = await self.prepare_checkout(user)
        if info:
            self.repos[user.user_id] = info
        return info

    async def prepare_checkout(self, user: UserRegistration) -> Optional[RepositoryInfo]:
        """Clone or inspect an existing checkout without changing the active mapping."""
        _, owner, repo_name = self._parse_repo_url(user.repo_url)
        local_path = self._get_repo_path(user.user_id, f"{owner}_{repo_name}")
        
        # Check if already cloned
        if local_path.exists():
            if not (local_path / '.git').is_dir():
                return None
            logger.info(f"Repository already exists: {local_path}")
            return await self._inspect_checkout(user, local_path)
        
        # Create parent directory
        local_path.parent.mkdir(parents=True, exist_ok=True)
        
        try:
            # Clone the repository
            logger.info(f"Cloning repository: {user.repo_url} -> {local_path}")
            
            try:
                proc = await asyncio.to_thread(
                    _run_git, 'clone', '--depth', '1', '-b', user.base_branch, '--', user.repo_url, str(local_path),
                    env=_git_env(user.repo_token or self.default_token), text=True, timeout=120,
                )
                if proc.returncode != 0:
                    logger.error(f"Git clone failed: {proc.stderr}")
                    return None
            except subprocess.TimeoutExpired:
                logger.error("Git clone timed out after 120s")
                return None
            
            logger.info(f"✓ Repository cloned successfully: {local_path}")
            
            return await self._inspect_checkout(user, local_path)
            
        except Exception as e:
            logger.error(f"Error cloning repository: {e}")
            return None
    
    async def _inspect_checkout(self, user: UserRegistration, path: Path) -> Optional[RepositoryInfo]:
        if not await _origin_matches(path, user.repo_url):
            logger.warning('Existing repository does not match registration for %s', user.user_id)
            return None
        info = await self.get_repo_info(user.user_id, path)
        if not info:
            return None
        if not info.current_branch or info.current_branch != user.base_branch:
            logger.warning('Expected branch %s for %s, found %s. Leaving the checkout alone.',
                           user.base_branch, user.user_id, info.current_branch or 'detached HEAD')
            return None
        info.repo_url = user.repo_url
        info.base_branch = user.base_branch
        return info

    async def pull_repository(self, user_id: str, token: str = "") -> bool:
        """
        Pull latest changes for a user's repository.
        
        Args:
            token: Optional PAT token for authenticated pull (private repos).
        
        Returns True if successful, False otherwise.
        """
        repo_info = self.repos.get(user_id)
        if not repo_info:
            logger.warning(f"No repository found for user: {user_id}")
            return False
        
        try:
            cwd = str(repo_info.local_path)
            env = _git_env(token or self.default_token)
            status = await asyncio.to_thread(_run_git, 'status', '--porcelain', cwd=cwd,
                                             timeout=15, env=env, check=True)
            if status.stdout:
                logger.warning('Skipping sync because the checkout contains local changes')
                return False
            branch = await asyncio.to_thread(_run_git, 'branch', '--show-current', cwd=cwd,
                                             timeout=15, env=env, check=True, text=True)
            if not repo_info.base_branch or branch.stdout.strip() != repo_info.base_branch:
                return False
            if not await _origin_matches(cwd, repo_info.repo_url) or self.repos.get(user_id) is not repo_info:
                return False
            await asyncio.to_thread(_run_git, 'pull', '--ff-only', '--', repo_info.repo_url, f'refs/heads/{repo_info.base_branch}',
                                    cwd=cwd, timeout=60, env=env, check=True)
            # Update repo info
            from .repo_tools import invalidate_repo_index
            invalidate_repo_index(cwd)
            repo_info.last_pulled = datetime.now(timezone.utc)
            repo_info.latest_commit = await asyncio.to_thread(self._get_latest_commit_sync, Path(repo_info.local_path))
            
            logger.info(f"✓ Repository pulled: {repo_info.local_path}")
            return True
            
        except Exception as e:
            logger.error(f"Error pulling repository: {e}")
            return False

    async def get_repo_info(self, user_id: str, local_path: Path) -> Optional[RepositoryInfo]:
        """Get information about a cloned repository."""
        
        if not local_path.exists():
            return None
        
        try:
            # Get current branch
            branch_proc = await asyncio.to_thread(_run_git, 'branch', '--show-current',
                                                  cwd=local_path, text=True, timeout=15)
            if branch_proc.returncode:
                return None
            current_branch = branch_proc.stdout.strip()
            
            # Get latest commit
            latest_commit = await asyncio.to_thread(self._get_latest_commit_sync, local_path)
            if latest_commit == 'unknown':
                return None
            
            return RepositoryInfo(
                user_id=user_id,
                local_path=str(local_path),
                current_branch=current_branch,
                latest_commit=latest_commit,
                last_pulled=datetime.now(timezone.utc),
            )
            
        except Exception as e:
            logger.error(f"Error getting repo info: {e}", exc_info=True)
            return None
    
    def _get_latest_commit_sync(self, local_path: Path) -> str:
        """Get the latest commit hash (sync for Windows compatibility)."""
        try:
            proc = _run_git('rev-parse', 'HEAD', cwd=local_path, text=True, timeout=15)
            return proc.stdout.strip() if proc.returncode == 0 else "unknown"
        except Exception:
            return "unknown"
    
    async def get_pr_diff(
        self, user: UserRegistration, pr_number: int
    ) -> Optional[Dict[str, Any]]:
        """
        Get the diff for a pull request using the three-dot diff method.
        
        The three-dot diff shows changes in the PR branch since it diverged
        from the base branch, which is more useful for code review.
        """
        host, owner, repo_name = self._parse_repo_url(user.repo_url)
        token = user.access_token or user.repo_token or self.default_token
        
        if not token:
            logger.error("No token available for API calls")
            return None
        
        if "github.com" in host:
            return await self._get_github_pr_diff(owner, repo_name, pr_number, token)
        else:
            logger.warning(f"PR diff not implemented for: {host}")
            return None
    
    async def _get_github_pr_diff(
        self, owner: str, repo: str, pr_number: int, token: str
    ) -> Optional[Dict[str, Any]]:
        """Get PR diff from GitHub API."""
        
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3.diff",
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                # Get PR info first
                pr_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}"
                
                async with session.get(pr_url, headers={
                    "Authorization": f"token {token}",
                    "Accept": "application/vnd.github.v3+json",
                }) as response:
                    if response.status != 200:
                        logger.error(f"Failed to get PR info: {response.status}")
                        return None
                    pr_data = await response.json()
                
                # Get the diff
                async with session.get(pr_url, headers=headers) as response:
                    if response.status != 200:
                        logger.error(f"Failed to get PR diff: {response.status}")
                        return None
                    diff_text = await response.text()
                
                # Get files changed
                files_url = f"{pr_url}/files"
                async with session.get(files_url, headers={
                    "Authorization": f"token {token}",
                    "Accept": "application/vnd.github.v3+json",
                }) as response:
                    if response.status != 200:
                        files_data = []
                    else:
                        files_data = await response.json()
                
                return {
                    "pr_number": pr_number,
                    "title": pr_data.get("title", ""),
                    "description": pr_data.get("body", ""),
                    "base_branch": pr_data.get("base", {}).get("ref", ""),
                    "head_branch": pr_data.get("head", {}).get("ref", ""),
                    "author": pr_data.get("user", {}).get("login", ""),
                    "diff": diff_text,
                    "files": [
                        {
                            "filename": f.get("filename", ""),
                            "status": f.get("status", ""),
                            "additions": f.get("additions", 0),
                            "deletions": f.get("deletions", 0),
                            "patch": f.get("patch", ""),
                        }
                        for f in files_data
                    ],
                    "additions": sum(f.get("additions", 0) for f in files_data),
                    "deletions": sum(f.get("deletions", 0) for f in files_data),
                    "changed_files": len(files_data),
                }
                
        except Exception as e:
            logger.error(f"Error getting PR diff: {e}")
            return None
    
    async def get_commit_diff(
        self, owner: str, repo_name: str, commit_sha: str, token: str
    ) -> Optional[Dict[str, Any]]:
        """Get diff information for a specific commit from GitHub API."""
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
        try:
            async with aiohttp.ClientSession() as session:
                url = f"https://api.github.com/repos/{owner}/{repo_name}/commits/{commit_sha}"
                async with session.get(url, headers=headers) as response:
                    if response.status != 200:
                        logger.error(f"Failed to get commit info: {response.status}")
                        return None
                    commit_data = await response.json()

                files_data = commit_data.get("files", [])
                return {
                    "sha": commit_sha,
                    "message": commit_data.get("commit", {}).get("message", ""),
                    "author": commit_data.get("commit", {}).get("author", {}).get("name", ""),
                    "date": commit_data.get("commit", {}).get("author", {}).get("date", ""),
                    "files": [
                        {
                            "filename": f.get("filename", ""),
                            "status": f.get("status", ""),
                            "additions": f.get("additions", 0),
                            "deletions": f.get("deletions", 0),
                            "patch": f.get("patch", ""),
                        }
                        for f in files_data
                    ],
                    "additions": commit_data.get("stats", {}).get("additions", 0),
                    "deletions": commit_data.get("stats", {}).get("deletions", 0),
                    "changed_files": len(files_data),
                }
        except Exception as e:
            logger.error(f"Error getting commit diff: {e}")
            return None

    async def get_latest_commits(
        self, owner: str, repo_name: str, token: str, count: int = 1
    ) -> List[Dict[str, Any]]:
        """Get the latest N commits from a GitHub repo."""
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
        try:
            async with aiohttp.ClientSession() as session:
                url = f"https://api.github.com/repos/{owner}/{repo_name}/commits?per_page={count}"
                async with session.get(url, headers=headers) as response:
                    if response.status != 200:
                        logger.error(f"Failed to get commits: {response.status}")
                        return []
                    commits = await response.json()
                    return [
                        {
                            "sha": c.get("sha", ""),
                            "message": c.get("commit", {}).get("message", ""),
                            "author": c.get("commit", {}).get("author", {}).get("name", ""),
                            "date": c.get("commit", {}).get("author", {}).get("date", ""),
                        }
                        for c in commits
                    ]
        except Exception as e:
            logger.error(f"Error getting latest commits: {e}")
            return []

    async def read_file(
        self, user_id: str, file_path: str
    ) -> Optional[str]:
        """Read a file from the user's repository."""
        
        repo_info = self.repos.get(user_id)
        if not repo_info:
            return None
        
        root = Path(repo_info.local_path).resolve()
        full_path = (root / file_path).resolve()
        if not full_path.is_relative_to(root) or not full_path.is_file():
            return None
        
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as e:
            logger.error(f"Error reading file: {e}")
            return None
    
    def _review_commit(self, cwd: str, base: str, fixes: list[dict], message: str) -> str:
        """Build an all-or-nothing commit without switching or staging in the shared checkout."""
        with tempfile.TemporaryDirectory(prefix='autocure-index-') as temp:
            env = dict(_git_env(), GIT_INDEX_FILE=str(Path(temp) / 'index'),
                       GIT_AUTHOR_NAME='AutoCure Bot', GIT_AUTHOR_EMAIL='autocure@selfhealer.ai',
                       GIT_COMMITTER_NAME='AutoCure Bot', GIT_COMMITTER_EMAIL='autocure@selfhealer.ai')

            def git(*args, data=None):
                return _run_git(*args, cwd=cwd, data=data, env=env, timeout=30, check=True).stdout

            git('read-tree', base)
            groups = {}
            for fix in fixes:
                name = fix['target_file'].replace('\\', '/')
                if (not self._detect_language(name) or ':' in name or '\x00' in name
                        or any(p in ('', '.', '..', '.git') for p in name.split('/'))):
                    raise ValueError('Expected a repository-relative source file')
                groups.setdefault(name, []).append(fix)
            if not groups:
                raise ValueError('No changes requested')
            for name, proposals in groups.items():
                entry = git('ls-tree', '-z', base, '--', name)
                fields, _, filename = entry.partition(b'\t')
                if filename != name.encode() + b'\0' or not fields.startswith((b'100644 ', b'100755 ')):
                    raise ValueError('Expected a tracked regular source file')
                mode, _, blob = fields.decode().split()
                source = git('cat-file', 'blob', blob)
                updated = _edit_source(source, proposals)
                language = self._detect_language(name)
                if language == 'python':
                    compile(updated, name, 'exec', dont_inherit=True)
                else:
                    try:
                        from tree_sitter_languages import get_parser
                        root = get_parser(language).parse(updated).root_node
                    except (ImportError, OSError, AttributeError, TypeError) as exc:
                        raise ValueError(f'No parser available for {language}') from exc
                    if root.has_error:
                        raise ValueError('Invalid proposed source')
                sha = git('hash-object', '-w', '--stdin', data=updated).decode().strip()
                git('update-index', '--cacheinfo', mode, sha, name)
            tree = git('write-tree').decode().strip()
            return git('commit-tree', tree, '-p', base, '-F', '-', data=message.encode()).decode().strip()

    async def publish_fixes(self, user_id: str, base_branch: str, branch: str, fixes: list[dict],
                            message: str, token: str, *,
                            replay_state: Optional[dict] = None,
                            on_expected=None) -> Optional[str]:
        """Publish only to a new review ref after every requested change validates."""
        repo = self.repos.get(user_id)
        if not repo or not branch or branch == base_branch or base_branch != repo.base_branch:
            return None
        cwd = repo.local_path

        async def git(*args):
            result = await asyncio.to_thread(_run_git, *args, cwd=cwd, env=_git_env(token), timeout=120, check=True)
            return result.stdout.decode().strip()

        async def git_raw(*args):
            result = await asyncio.to_thread(_run_git, *args, cwd=cwd, env=_git_env(token), timeout=120, check=True)
            return result.stdout

        ref = f'refs/heads/{branch}'
        sha: Optional[str] = None
        push_attempted = False

        def valid_state(value) -> Optional[dict]:
            if not isinstance(value, dict):
                return None
            tree = value.get('tree')
            parent = value.get('parent')
            digest = value.get('message_sha256')
            if (isinstance(tree, str) and tree and isinstance(parent, str) and parent
                    and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)):
                return {'tree': tree, 'parent': parent, 'message_sha256': digest}
            return None

        def candidate_states(state) -> list:
            if not isinstance(state, dict):
                return []
            raw = []
            if isinstance(state.get('states'), list):
                raw = state['states']
            elif 'tree' in state:
                raw = [state]
            result = []
            for item in raw:
                parsed = valid_state(item)
                if parsed is not None and parsed not in result:
                    result.append(parsed)
            return result

        async def state_for(commit_sha: str) -> dict:
            tree = await git('rev-parse', '--verify', f'{commit_sha}^{{tree}}')
            parent = await git('rev-parse', '--verify', f'{commit_sha}^')
            raw = await git_raw('log', '-1', '--format=%B', commit_sha)
            return {'tree': tree, 'parent': parent,
                    'message_sha256': hashlib.sha256(raw).hexdigest()}

        async def remote_branch_sha() -> Optional[str]:
            output = await git('ls-remote', '--heads', '--', repo.repo_url, ref)
            matches = []
            for line in output.splitlines():
                parts = line.split('\t')
                if (len(parts) == 2 and re.fullmatch(r'[0-9a-fA-F]{40,64}', parts[0])
                        and parts[1].strip() == ref):
                    matches.append(parts[0].lower())
            if not matches:
                return None
            if len(matches) != 1:
                raise ValueError('Ambiguous remote review branch')
            return matches[0]

        async def fetch_commit(remote_sha: str) -> Optional[str]:
            try:
                await git('fetch', '--no-tags', '--no-write-fetch-head', '--',
                          repo.repo_url, remote_sha)
                return await git('rev-parse', '--verify', f'{remote_sha}^{{commit}}')
            except (OSError, subprocess.SubprocessError, SyntaxError, ValueError):
                temp_ref = f'refs/autocure-verify/{uuid.uuid4().hex}'
                try:
                    await git('fetch', '--no-tags', '--no-write-fetch-head', '--',
                              repo.repo_url, f'{ref}:{temp_ref}')
                    return await git('rev-parse', '--verify', f'{temp_ref}^{{commit}}')
                finally:
                    try:
                        await git('update-ref', '-d', temp_ref)
                    except Exception:
                        pass

        async def replay_matches(remote_sha: str, states: list) -> Optional[str]:
            if not states:
                return None
            try:
                fetched = await fetch_commit(remote_sha)
                if not fetched:
                    return None
                remote_state = await state_for(fetched)
            except (OSError, subprocess.SubprocessError, SyntaxError, ValueError):
                return None
            return fetched if any(candidate == remote_state for candidate in states) else None

        try:
            await git('check-ref-format', ref)
            await git('check-ref-format', f'refs/heads/{base_branch}')
            if not await _origin_matches(cwd, repo.repo_url):
                return None
            existing = await remote_branch_sha()
            if existing is not None:
                matched = await replay_matches(existing, candidate_states(replay_state))
                if not matched:
                    return None
                if (not await _origin_matches(cwd, repo.repo_url, push=True)
                        or self.repos.get(user_id) is not repo):
                    return None
                return matched
            remote_base = f'refs/remotes/origin/{base_branch}'
            await git('fetch', '--no-tags', '--no-write-fetch-head', '--', repo.repo_url,
                      f'refs/heads/{base_branch}:{remote_base}')
            base = await git('rev-parse', '--verify', f'{remote_base}^{{commit}}')
            sha = await asyncio.to_thread(self._review_commit, cwd, base, fixes, message)
            new_state = await state_for(sha)
            candidates = candidate_states(replay_state)
            if new_state not in candidates:
                candidates.append(new_state)
            if on_expected is not None:
                try:
                    checkpoint = on_expected(new_state)
                    if inspect.isawaitable(checkpoint):
                        checkpoint = await checkpoint
                except PublicationCheckpointError:
                    raise
                except Exception as exc:
                    raise PublicationCheckpointError('Publication checkpoint failed') from exc
                if checkpoint is False:
                    raise PublicationCheckpointError('Publication checkpoint failed')
            if not await _origin_matches(cwd, repo.repo_url, push=True) or self.repos.get(user_id) is not repo:
                return None
            push_attempted = True
            result = await git('push', '--porcelain', '--no-follow-tags', f'--force-with-lease={ref}:',
                               '--', repo.repo_url, f'{sha}:{ref}')
            # Git also exits zero for an existing, identical ref. Only '*' means created.
            if any(line.startswith('*\t') and line.split('\t')[1].endswith(f':{ref}')
                   for line in result.splitlines()):
                return sha
            logger.warning('Git did not create the requested review branch for %s', user_id)
            # A cancelled/completed concurrent push may have created the same
            # expected commit; reconcile against all known candidate states.
            latest = await remote_branch_sha()
            if latest is not None:
                reconciled = await replay_matches(latest, candidates)
                if reconciled and await _origin_matches(cwd, repo.repo_url, push=True) and self.repos.get(user_id) is repo:
                    return reconciled
            return None
        except PublicationCheckpointError:
            raise
        except (OSError, subprocess.SubprocessError, SyntaxError, ValueError) as exc:
            if push_attempted and sha is not None:
                try:
                    latest = await remote_branch_sha()
                    if latest is not None:
                        candidates = candidate_states(replay_state)
                        new_state = await state_for(sha)
                        if new_state not in candidates:
                            candidates.append(new_state)
                        reconciled = await replay_matches(latest, candidates)
                        if (reconciled and await _origin_matches(cwd, repo.repo_url, push=True)
                                and self.repos.get(user_id) is repo):
                            return reconciled
                except Exception:
                    pass
            logger.error('Could not publish review branch for %s: %s', user_id, exc)
            return None

    async def list_remote_branches(self, user_id: str, token: str = "") -> List[str]:
        """List remote branches for the user's repo via GitHub API."""
        repo_info = self.repos.get(user_id)
        if not repo_info:
            return []

        # Try to get owner/repo from remote URL
        try:
            remote_proc = await asyncio.to_thread(_run_git, 'remote', 'get-url', 'origin',
                                                  cwd=repo_info.local_path, text=True, timeout=15)
            remote_url = remote_proc.stdout.strip()
            host, owner, repo_name = self._parse_repo_url(remote_url)
        except Exception:
            return []

        if not token:
            token = self.default_token or ""
        if not token:
            return []

        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
        try:
            async with aiohttp.ClientSession() as session:
                url = f"https://api.github.com/repos/{owner}/{repo_name}/branches?per_page=100"
                async with session.get(url, headers=headers) as response:
                    if response.status != 200:
                        return []
                    branches = await response.json()
                    return [b["name"] for b in branches]
        except Exception as e:
            logger.error(f"Error listing branches: {e}")
            return []

    async def get_branch_diff(
        self, owner: str, repo_name: str, branch: str, base_branch: str, token: str
    ) -> Optional[Dict[str, Any]]:
        """Get diff between a branch and the base branch via GitHub API."""
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
        try:
            async with aiohttp.ClientSession() as session:
                url = f"https://api.github.com/repos/{owner}/{repo_name}/compare/{base_branch}...{branch}"
                async with session.get(url, headers=headers) as response:
                    if response.status != 200:
                        logger.error(f"Failed to get branch diff: {response.status}")
                        return None
                    data = await response.json()

                files_data = data.get("files", [])
                commits = data.get("commits", [])
                return {
                    "branch": branch,
                    "base_branch": base_branch,
                    "ahead_by": data.get("ahead_by", 0),
                    "behind_by": data.get("behind_by", 0),
                    "total_commits": len(commits),
                    "message": commits[-1]["commit"]["message"] if commits else "",
                    "author": commits[-1]["commit"]["author"]["name"] if commits else "",
                    "files": [
                        {
                            "filename": f.get("filename", ""),
                            "status": f.get("status", ""),
                            "additions": f.get("additions", 0),
                            "deletions": f.get("deletions", 0),
                            "patch": f.get("patch", ""),
                        }
                        for f in files_data
                    ],
                    "additions": sum(f.get("additions", 0) for f in files_data),
                    "deletions": sum(f.get("deletions", 0) for f in files_data),
                    "changed_files": len(files_data),
                }
        except Exception as e:
            logger.error(f"Error getting branch diff: {e}")
            return None

    async def post_pr_comment(
        self,
        owner: str,
        repo_name: str,
        pr_number: int,
        token: str,
        body: str,
        dedupe_marker: str = "",
    ) -> Dict[str, Any]:
        """Post a markdown comment on a PR (issue comment endpoint)."""
        if not token:
            return {"ok": False, "url": "", "duplicate": False}
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
        }
        payload = {"body": body}
        url = f"https://api.github.com/repos/{owner}/{repo_name}/issues/{pr_number}/comments"
        try:
            async with aiohttp.ClientSession() as session:
                if dedupe_marker:
                    async with session.get(url, headers=headers) as existing_response:
                        if existing_response.status == 200:
                            comments = await existing_response.json()
                            for comment in comments:
                                existing_body = comment.get("body", "")
                                if dedupe_marker in existing_body:
                                    existing_url = comment.get("html_url", "")
                                    logger.info(
                                        f"↷ Skipping duplicate PR comment on #{pr_number}"
                                    )
                                    return {
                                        "ok": True,
                                        "url": existing_url,
                                        "duplicate": True,
                                    }
                async with session.post(url, headers=headers, json=payload) as response:
                    if response.status in (200, 201):
                        data = await response.json()
                        comment_url = data.get("html_url", "")
                        logger.info(f"✓ Posted PR comment on #{pr_number}")
                        return {"ok": True, "url": comment_url, "duplicate": False}
                    txt = await response.text()
                    logger.error(f"Failed to post PR comment ({response.status}): {txt[:300]}")
                    return {"ok": False, "url": "", "duplicate": False}
        except Exception as e:
            logger.error(f"Error posting PR comment: {e}")
            return {"ok": False, "url": "", "duplicate": False}

    async def post_commit_comment(
        self,
        owner: str,
        repo_name: str,
        commit_sha: str,
        token: str,
        body: str,
        dedupe_marker: str = "",
    ) -> Dict[str, Any]:
        """Post a markdown comment on a commit."""
        if not token:
            return {"ok": False, "url": "", "duplicate": False}
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
        }
        payload = {"body": body}
        url = f"https://api.github.com/repos/{owner}/{repo_name}/commits/{commit_sha}/comments"
        try:
            async with aiohttp.ClientSession() as session:
                if dedupe_marker:
                    async with session.get(url, headers=headers) as existing_response:
                        if existing_response.status == 200:
                            comments = await existing_response.json()
                            for comment in comments:
                                existing_body = comment.get("body", "")
                                if dedupe_marker in existing_body:
                                    existing_url = comment.get("html_url", "")
                                    logger.info(
                                        f"↷ Skipping duplicate commit comment on {commit_sha[:8]}"
                                    )
                                    return {
                                        "ok": True,
                                        "url": existing_url,
                                        "duplicate": True,
                                    }
                async with session.post(url, headers=headers, json=payload) as response:
                    if response.status in (200, 201):
                        data = await response.json()
                        comment_url = data.get("html_url", "")
                        logger.info(f"✓ Posted commit comment on {commit_sha[:8]}")
                        return {"ok": True, "url": comment_url, "duplicate": False}
                    txt = await response.text()
                    logger.error(f"Failed to post commit comment ({response.status}): {txt[:300]}")
                    return {"ok": False, "url": "", "duplicate": False}
        except Exception as e:
            logger.error(f"Error posting commit comment: {e}")
            return {"ok": False, "url": "", "duplicate": False}

    async def list_files(
        self, user_id: str, directory: str = "", extensions: Optional[List[str]] = None
    ) -> List[str]:
        """List files in the user's repository."""
        
        repo_info = self.repos.get(user_id)
        if not repo_info:
            return []
        
        base_path = Path(repo_info.local_path) / directory
        
        if not base_path.exists():
            return []
        
        files = []
        
        for root, dirs, filenames in os.walk(base_path):
            # Skip hidden directories and common non-source directories
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in [
                "node_modules", "__pycache__", "venv", "env", ".git",
                "dist", "build", "target", ".next", ".cache"
            ]]
            
            for filename in filenames:
                if extensions:
                    if not any(filename.endswith(ext) for ext in extensions):
                        continue
                
                rel_path = os.path.relpath(
                    os.path.join(root, filename), 
                    repo_info.local_path
                )
                files.append(rel_path)
        
        return files


# Singleton instance
_github_service: Optional[GitHubService] = None


def get_github_service(repos_base_path: Optional[Path] = None) -> GitHubService:
    """Get or create the GitHub service singleton."""
    global _github_service
    if _github_service is None:
        from config import get_config
        config = get_config().github
        _github_service = GitHubService(repos_base_path or config.repos_base_path, default_token=config.default_token)
    return _github_service
