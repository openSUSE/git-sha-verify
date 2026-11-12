#!/usr/bin/env python3
# Copyright SUSE LLC

"""check_last_signed_commit checks out a verified git commit to be used mainly in CI pipelines.

check_last_signed_commit is written to be used mainly in GitLab CI Pipeline,
it is used to check out a verified git commit to be later used in deploy stage.
This script is meant to verify git commits coming from external VCS provider
such as GitHub, bitbucket etc. At present, it can only check out and verify
commits from only those SUSE employees whose public GPG keys are uploaded in
GitLab and can be fetched using GET request on GitLab user API endpoint
https://gitlab.suse.de/api/v4/users/$uid/gpg_keys.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote

import git
import gnupg
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

GITLAB_USER_API_DEFAULT = "https://gitlab.suse.de/api/v4/users/"
INITIAL_GIT_FETCH_DEPTH = 2

# Depth 2147483647 (0x7fffffff, max signed 32-bit int) means infinite depth: https://git-scm.com/docs/shallow
GIT_FETCH_DEPTH_LIMIT = 0x7FFFFFFF
FETCH_NO_NEW_COMMITS_REGEX = "remote:.*Total 0 .*"


def fatal_error(msg: str) -> NoReturn:
    logger.error(msg)
    sys.exit(1)


class GPG(gnupg.GPG):
    def clear_public_keys(self) -> None:
        private_fingerprints = {key["fingerprint"] for key in self.list_keys(secret=True)}

        for key in self.list_keys():
            fingerprint = key["fingerprint"]
            if fingerprint not in private_fingerprints:
                self.delete_keys(fingerprint)


class GitLabUsers:
    """Fetch user_ids and a user's GPG/SSH public keys from GitLab.

    A failed API query is collected in `lookup_failures` under its cause, so a lookup which never
    completed is not reported as a committer address that has no account.

    Parameters
    ----------
        user_api_url:  URL to API endpoint for fetching user information.
        private_token: Token for API authentication.

    """

    def __init__(self, private_token: str | None = None, user_api_url: str = GITLAB_USER_API_DEFAULT) -> None:
        self.private_token = private_token
        self.user_api_url = user_api_url
        self.lookup_failures: dict[str, set[str]] = {}

    def get_pubkeys(self, user_id: int, key_type: str = "ssh") -> list[str]:
        """Fetch the public keys for a given GitLab user ID."""
        api_suffix = f"{user_id}/{'gpg_' if key_type == 'gpg' else ''}keys"
        request = f"users/{api_suffix}"
        try:
            res = self._api_request(api_suffix)
        except requests.exceptions.RequestException as exc:
            self._record_failure(request, exc)
            return []
        return [key for entry in self._json_list(res, request) if (key := entry.get("key"))]

    def get_user_ids(self, email: str) -> set[int]:
        """Return a set of user IDs matching a given email or at least parts of the name.

        Without a token only exact usernames derived from the address are tried, see
        _get_user_ids_by_username.
        """
        logger.debug("Looking up user ID by email: %s", email)
        if not self.private_token:
            return self._get_user_ids_by_username(email)
        user_ids = self._search_user_ids(email)
        if not user_ids:
            # For emails like john.doe@suse.com try to get the first name here
            first_name = email.split("@", maxsplit=1)[0].split(".", maxsplit=1)[0]
            user_ids = self._search_user_ids(first_name)
            logger.debug("user IDs by derived name %s: %s", first_name, user_ids)
        if not user_ids:
            # For emails like jdoe@suse.de try to get the last name here
            last_name = email.split("@", maxsplit=1)[0][1:]
            user_ids = self._search_user_ids(last_name)
            logger.debug("user IDs by derived name %s: %s", last_name, user_ids)
        return user_ids

    def _get_user_ids_by_username(self, email: str) -> set[int]:
        """Resolve user IDs of an email address through exact username lookups.

        Without a token the default instance gitlab.suse.de refuses the search filter with
        403 but answers the exact username filter, so only usernames derived from the address are
        tried, as `jane.q.doe@suse.com` -> `jane.q.doe` then `janeqdoe`; the first query that
        returns an account ends the search. The binding trusts the username alone: `public_email`
        is not compared, so a retired address is satisfied by whichever account now holds its
        username.
        """
        local_part = email.split("@", maxsplit=1)[0]
        usernames = (local_part, re.sub(r"[._+-]", "", local_part))
        for username in filter(None, dict.fromkeys(usernames)):
            if user_ids := self._user_ids_by_query("username", username):
                return user_ids
        return set()

    def _search_user_ids(self, term: str) -> set[int]:
        """Search GitLab users by name, username, or public email and return a set of user IDs."""
        if not term:
            return set()
        return self._user_ids_by_query("search", term)

    def _user_ids_by_query(self, filter_name: str, value: str) -> set[int]:
        """Return the user IDs of one users API query and record a failure instead of hiding it."""
        query = f"?{filter_name}={quote(value, safe='')}"
        try:
            res = self._api_request(query)
        except requests.exceptions.RequestException as exc:
            self._record_failure(query, exc)
            return set()
        user_ids = {user_id for entry in self._json_list(res, query) if (user_id := entry.get("id"))}
        logger.debug("user IDs by %s: %s", query, user_ids)
        return user_ids

    def _record_failure(self, request: str, exc: Exception) -> None:
        """Log and record the cause of a failed API query with the requests that hit it."""
        response = getattr(exc, "response", None)
        raw = f"HTTP {response.status_code} {response.text}" if response is not None else str(exc)
        detail = " ".join(raw.split())[:200]
        cause = detail or type(exc).__name__
        logger.error("GitLab API query %s failed: %s", request, cause)
        self.lookup_failures.setdefault(cause, set()).add(request)

    def lookup_failure_summary(self) -> str:
        """Return the recorded API failures as one line, empty when none were recorded."""
        return "; ".join(
            f"{cause} for {', '.join(sorted(requests))}" for cause, requests in sorted(self.lookup_failures.items())
        )

    def _json_list(self, res: requests.Response, request: str) -> list[dict[str, Any]]:
        """Return the parsed JSON list of objects of an API response, recording an unexpected body."""
        try:
            body = res.json()
        except ValueError as exc:
            self._record_failure(request, exc)
            return []
        if not isinstance(body, list) or not all(isinstance(entry, dict) for entry in body):
            self._record_failure(request, ValueError(f"unexpected body: {body!r}"))
            return []
        return body

    def _api_request(self, url_suffix: str, timeout: int = 10) -> requests.Response:
        headers = {"PRIVATE-TOKEN": self.private_token} if self.private_token else None
        res = requests.get(url=f"{self.user_api_url}{url_suffix}", timeout=timeout, headers=headers)
        if res.status_code in {401, 403} and not self.private_token:
            fatal_error(
                f"GitLab API refused the anonymous request {url_suffix!r} with {res.status_code}: "
                "set PRIVATE_TOKEN to a token with read_api scope, or run with -n to skip the key sync"
            )
        res.raise_for_status()
        return res


class GitRepo:
    """Perform actions on a git repo.

    Parameters
    ----------
        checkout_dir: Target directory where to clone or check out the repository.
        repo_url:     Git Repository URL.
        branch:       Remote branch to use (defaults to remote default branch)

    """

    def __init__(
        self,
        checkout_dir: str,
        repo_url: str | None = None,
        branch: str | None = None,
    ) -> None:
        self.checkout_dir = Path(checkout_dir)
        git_dir = self.checkout_dir / ".git"
        self.allowed_signers_file = git_dir / "allowed_signers_file"
        self.repo_url = repo_url

        # ensure that checkout dir exists with correct permissions
        self.checkout_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        if not (git_dir.exists() and git_dir.is_dir()):
            if self.repo_url is None:
                fatal_error(f"No previous git checkout at {self.checkout_dir} and no URL provided")

            logger.info("Initializing repo...")
            self.repo = git.Repo.init(self.checkout_dir, initial_branch="main")
            self.repo.create_remote("origin", url=self.repo_url, tags=False)
            self.repo.config_writer().set_value(
                'gpg "ssh"', "allowedSignersFile", str(self.allowed_signers_file)
            ).release()
        else:
            logger.info("Using existing repo at path: %s", git_dir)
            self.repo = git.Repo(git_dir)
            if repo_url and repo_url != self.repo.remote("origin").url:
                fatal_error(f"Repo already present with different remote url: {self.repo.remote('origin').url}")
        self.allowed_signers_file.touch(mode=0o644, exist_ok=True)

        self.ref = f"origin/{branch or self._get_remote_default_branch()}"
        logger.info("Using ref: %s", self.ref)

    def clear_allowed_signers_file(self) -> None:
        self.allowed_signers_file.write_text("", encoding="utf-8")

    def fetch(self, depth: int = INITIAL_GIT_FETCH_DEPTH) -> bool:
        """Fetch commits from remote repo with a specific depth. Return True if something was fetched."""
        cpus = os.cpu_count() or 1
        fetch_jobs = max(1, cpus - 1)
        fetcher_info = self.repo.git.fetch(
            "origin",
            "--no-tags",
            "--no-show-forced-updates",
            with_extended_output=True,
            progress=True,
            jobs=fetch_jobs,
            depth=min(GIT_FETCH_DEPTH_LIMIT, depth),
        )
        logger.debug("Status: %s", fetcher_info[0])
        logger.debug("stdout %s", fetcher_info[1])
        logger.debug("stderr: %s", fetcher_info[2])
        return not bool(re.search(FETCH_NO_NEW_COMMITS_REGEX, fetcher_info[2]))

    def get_committer_email_addrs(self) -> set[str]:
        """Return set of committer email addresses, filtered by 'suse' committer."""
        return {
            commit.committer.email
            for commit in self.repo.iter_commits(self.ref, committer="suse")
            if commit.committer.email
        }

    def checkout_latest_signed_commit(self, key_types: set[str] | frozenset = frozenset(("gpg", "ssh"))) -> str | None:
        """Search the git log for the most recent commit with a Good (G) or Unknown (U) signature.

        If a commit is found, checkout the commit and return the SHA, else return None.
        """
        commit_sha = None
        for commit in self.repo.git.log(self.ref, '--pretty="%H %G? %GK"').replace('"', "").split("\n"):
            sha, signature_status, signature_key = commit.split(" ")
            if ":" in signature_key and "ssh" in key_types:
                if signature_status == "G":
                    # valid SSH signatures must have status G
                    commit_sha = sha
                    break
            elif signature_status in {"G", "U"} and "gpg" in key_types:
                # valid GPG signatures can be G or U
                commit_sha = sha
                break
        if commit_sha:
            self.repo.git.checkout(commit_sha)
        return commit_sha

    def import_ssh_keys(self, email_addr: str, ssh_keys: list[str]) -> None:
        allowed_signers = ""
        with self.allowed_signers_file.open(encoding="utf-8") as allowed_signers_file:
            allowed_signers = allowed_signers_file.read()
        with self.allowed_signers_file.open("a", encoding="utf-8") as allowed_signers_file:
            for ssh_key in ssh_keys:
                if ssh_key.startswith("ssh-dss"):
                    logger.info("Ignoring deprecated ssh-dss key for %s", email_addr)
                line = f'{email_addr} namespaces="git" {ssh_key}\n'
                if line not in allowed_signers:
                    allowed_signers_file.write(line)

    def _get_remote_default_branch(self) -> str:
        """Determine the default branch name from the remote 'origin'."""
        default_branch = None
        head_branch = self.repo.git.remote("show", "origin")
        matches = re.search(r"\s*HEAD branch:\s*(.*)", head_branch)
        if matches:
            default_branch = matches.group(1)
            logger.debug("Def Branch: %s", default_branch)
            return default_branch
        fatal_error("Unable to determine remote default branch")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check out the latest signed commit from a git repository",
    )
    parser.add_argument(
        "-t",
        "--target_dir",
        required=True,
        help="Path to existing git dir or new checkout dir",
    )
    parser.add_argument(
        "-u",
        "--url",
        help="Remote URL of git repository. Defaults to URL of existing checkout if possible.",
    )
    parser.add_argument(
        "-b",
        "--branch",
        help="Check out the specified branch instead of the remote default branch.",
    )
    parser.add_argument(
        "-k",
        "--key-types",
        nargs="+",
        choices=["ssh", "gpg"],
        default=["ssh", "gpg"],
        help="Key type to use. Both can be specified in parallel. Defaults to ssh and gpg.",
    )
    parser.add_argument(
        "-c",
        "--clean-gpg-keystore",
        action="store_true",
        help="Start with a clean GPG key store.",
    )
    parser.add_argument(
        "-p",
        "--persist-ssh-keystore",
        action="store_true",
        help="Don't empty SSH allowed_signers file on startup.",
    )
    parser.add_argument(
        "-n",
        "--no-key-sync",
        action="store_true",
        help="Don't sync GPG or SSH keys from GitLab. Implies -p and conflicts with -c.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose logging.",
    )
    return parser.parse_args(argv)


class Main:
    def __init__(self, argv: list[str] | None = None) -> None:
        self.processed_email_addrs = set()
        self.processed_user_ids = set()
        self.args = parse_args(argv)
        if self.args.verbose:
            logger.setLevel(logging.DEBUG)
        self.git_repo = GitRepo(self.args.target_dir, self.args.url, self.args.branch)
        if "ssh" in self.args.key_types and not (self.args.persist_ssh_keystore or self.args.no_key_sync):
            self.git_repo.clear_allowed_signers_file()
        private_token = os.environ.get("PRIVATE_TOKEN")
        if not self.args.no_key_sync and not private_token:
            logger.info("PRIVATE_TOKEN is not set, resolving committer addresses through exact usernames only")
        self.gitlab_users = GitLabUsers(private_token=private_token)
        self.gpg = GPG()

        if "gpg" in self.args.key_types and self.args.clean_gpg_keystore:
            if self.args.no_key_sync:
                fatal_error("Conflicting arguments -c and -n")
            self.gpg.clear_public_keys()

    def _sync_gpg_keys(self, user_id: int) -> bool:
        if "gpg" in self.args.key_types and (gpg_keys := self.gitlab_users.get_pubkeys(user_id, key_type="gpg")):
            if self.gpg.import_keys("\n".join(gpg_keys)).count:
                return True
            logger.error("Could not import GPG key for user_id: %i", user_id)
        return False

    def _sync_ssh_keys(self, user_id: int, email_addr: str) -> bool:
        if "ssh" in self.args.key_types and (ssh_keys := self.gitlab_users.get_pubkeys(user_id, key_type="ssh")):
            self.git_repo.import_ssh_keys(email_addr, ssh_keys)
            return True
        return False

    def run(self) -> None:
        git_fetch_depth = INITIAL_GIT_FETCH_DEPTH
        fetched_depth = git_fetch_depth
        while git_fetch_depth < GIT_FETCH_DEPTH_LIMIT:
            # Fetch commits
            commits_fetched = self.git_repo.fetch(git_fetch_depth)
            if commits_fetched:
                fetched_depth = git_fetch_depth
            if not commits_fetched:
                # Only exit in first iteration if there is a valid checkout
                if git_fetch_depth == INITIAL_GIT_FETCH_DEPTH and self.git_repo.repo.head.is_valid():
                    logger.info("No new commits found on server")
                    return
                if git_fetch_depth > INITIAL_GIT_FETCH_DEPTH:
                    break

            # Import keys
            imported_new_keys = False
            if not self.args.no_key_sync:
                new_email_addrs = self.git_repo.get_committer_email_addrs() - self.processed_email_addrs
                for email_addr in new_email_addrs:
                    new_user_ids = self.gitlab_users.get_user_ids(email_addr) - self.processed_user_ids
                    for user_id in new_user_ids:
                        imported_new_keys |= self._sync_gpg_keys(user_id)
                        imported_new_keys |= self._sync_ssh_keys(user_id, email_addr)
                    self.processed_user_ids |= new_user_ids
                self.processed_email_addrs |= new_email_addrs

            # Check out commit
            if (self.args.no_key_sync or imported_new_keys) and (
                sha := self.git_repo.checkout_latest_signed_commit(self.args.key_types)
            ):
                logger.info("Checked out signed commit SHA: %s", sha)
                return

            # Let's try again with more commits
            git_fetch_depth = min(git_fetch_depth * 2, GIT_FETCH_DEPTH_LIMIT)
        self._fatal_nothing_found(fetched_depth)

    def _fatal_nothing_found(self, fetched_depth: int) -> NoReturn:
        if self.args.no_key_sync:
            fatal_error(f"Cannot find a signed commit in last {fetched_depth} commits")
        addresses = ", ".join(sorted(self.processed_email_addrs)) or "none found"
        no_signature = (
            f"Cannot find a signed commit in last {fetched_depth} commits for the committer addresses: {addresses}"
        )
        if failures := self.gitlab_users.lookup_failure_summary():
            fatal_error(f"{no_signature}; the GitLab API queries failed: {failures}")
        if not self.processed_user_ids:
            fatal_error(
                f"No GitLab user matched the committer addresses in the last {fetched_depth} commits: {addresses}"
            )
        fatal_error(no_signature)


if __name__ == "__main__":
    main = Main()
    main.run()
