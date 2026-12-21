"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any


from .tool_registration import ToolRegistration, READ_ONLY, WRITE_IDEMPOTENT, WRITE, DESTRUCTIVE, OPEN_WORLD_WRITE, OPEN_WORLD_DESTRUCTIVE


def register_git_status(context: ToolRegistration) -> None:
    call = context.call
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description="Return concise local Git status for a repository inside the workspace.",
        annotations=READ_ONLY,
    )
    def git_status(repo: str = ".") -> dict[str, Any]:
        return call("git_status", repo, lambda: service.git_status(repo))


    @mcp.tool(
        description="Return a bounded unstaged or staged local Git diff.",
        annotations=READ_ONLY,
    )
    def git_diff(
        repo: str = ".",
        staged: bool = False,
        path: str | None = None,
        max_bytes: int = 524288,
    ) -> dict[str, Any]:
        return call(
            "git_diff", repo, lambda: service.git_diff(repo, staged, path, max_bytes)
        )


    @mcp.tool(
        description="Return recent local commits (maximum 100) without contacting remotes.",
        annotations=READ_ONLY,
    )
    def git_log(repo: str = ".", limit: int = 20) -> dict[str, Any]:
        return call("git_log", repo, lambda: service.git_log(repo, limit))


    @mcp.tool(
        description="Initialize a standalone local Git repository inside the workspace.",
        annotations=WRITE,
    )
    def git_init(path: str = ".", idempotency_key: str | None = None) -> dict[str, Any]:
        return call_label(
            "git_init", path, lambda: service.git_init(path),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("git_init", [path]),
        )


    @mcp.tool(
        description="Stage one or more repository-relative paths; no remote operations.",
        annotations=WRITE_IDEMPOTENT,
    )
    def git_add(
        paths: list[str], repo: str = ".", idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return call_label(
            "git_add", repo, lambda: service.git_add(paths, repo),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("git_add", [paths, repo]),
        )


    @mcp.tool(
        description=(
            "Create a local commit with optional explicit identity. By default it uses the "
            "repository/global Git identity and falls back to a non-personal local identity."
        ),
        annotations=WRITE,
    )
    def git_commit(
        message: str,
        repo: str = ".",
        author_name: str | None = None,
        author_email: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "git_commit",
            repo,
            lambda: service.git_commit(message, repo, author_name, author_email),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_commit", [message, repo, author_name, author_email]
            ),
        )


def register_git_remote_list(context: ToolRegistration) -> None:
    call = context.call
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description="List configured Git remotes without exposing embedded credentials.",
        annotations=READ_ONLY,
    )
    def git_remote_list(repo: str = ".") -> dict[str, Any]:
        return call("git_remote_list", repo, lambda: service.git_remote_list(repo))


    @mcp.tool(
        description="Add a Git remote using HTTPS/SSH/Git or a workspace-local path.",
        annotations=WRITE,
    )
    def git_remote_add(
        name: str, url: str, repo: str = ".", idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return call_label(
            "git_remote_add", repo, lambda: service.git_remote_add(name, url, repo),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_remote_add", [name, url, repo]
            ),
        )


    @mcp.tool(
        description="Change a Git remote URL; embedded credentials are refused.",
        annotations=WRITE,
    )
    def git_remote_set_url(
        name: str, url: str, repo: str = ".", idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return call_label(
            "git_remote_set_url", repo, lambda: service.git_remote_set_url(name, url, repo),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_remote_set_url", [name, url, repo]
            ),
        )


    @mcp.tool(
        description="Remove a local Git remote configuration without contacting the remote.",
        annotations=DESTRUCTIVE,
    )
    def git_remote_remove(
        name: str, repo: str = ".", idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return call_label(
            "git_remote_remove", repo, lambda: service.git_remote_remove(name, repo),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_remote_remove", [name, repo]
            ),
        )


    @mcp.tool(
        description="Clone a Git repository into a new workspace-relative directory.",
        annotations=OPEN_WORLD_WRITE,
    )
    def git_clone(
        url: str, destination: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return call_label(
            "git_clone", destination, lambda: service.git_clone(url, destination),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_clone", [url, destination]
            ),
        )


def register_git_fetch(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description="Fetch remote refs using the user's existing global Git/GCM identity.",
        annotations=OPEN_WORLD_WRITE,
    )
    def git_fetch(
        repo: str = ".",
        remote: str = "origin",
        prune: bool = True,
        tags: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "git_fetch", repo, lambda: service.git_fetch(repo, remote, prune, tags),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_fetch", [repo, remote, prune, tags]
            ),
        )


    @mcp.tool(
        description="Pull from a remote with explicit ff-only, rebase, or merge strategy.",
        annotations=OPEN_WORLD_DESTRUCTIVE,
    )
    def git_pull(
        repo: str = ".",
        remote: str = "origin",
        branch: str | None = None,
        strategy: str = "ff-only",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "git_pull",
            repo,
            lambda: service.git_pull(repo, remote, branch, strategy),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_pull", [repo, remote, branch, strategy]
            ),
        )


    @mcp.tool(
        description=(
            "Push commits/tags using global Git Credential Manager. Plain --force and "
            "remote deletion are unavailable; force_with_lease is explicit."
        ),
        annotations=OPEN_WORLD_DESTRUCTIVE,
    )
    def git_push(
        repo: str = ".",
        remote: str = "origin",
        branch: str | None = None,
        set_upstream: bool = False,
        force_with_lease: bool = False,
        tags: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "git_push",
            repo,
            lambda: service.git_push(
                repo, remote, branch, set_upstream, force_with_lease, tags
            ),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "git_push", [repo, remote, branch, set_upstream, force_with_lease, tags]
            ),
        )
