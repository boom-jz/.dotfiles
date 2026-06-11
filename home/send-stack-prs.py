#!/usr/bin/env python3
"""Send stacked PRs using sapling bookmarks as stable branch names."""

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

BEGIN_STACK = "<!--- BEGIN PR STACK DESCRIPTION SECTION --->"
END_STACK = "<!---  END PR STACK DESCRIPTION SECTION --->"

DEFAULT_BRANCH = "main"


def cmd(args: list[str]) -> str:
    return subprocess.check_output(args).decode("utf-8").strip()


def run(args: list[str]) -> None:
    subprocess.run(args, check=True)


@dataclass
class StackEntry:
    hash: str
    bookmark: str
    pr_number: Optional[str]
    desc: str


def get_stack() -> list[StackEntry]:
    raw = cmd(["sl", "log", "-r", "bottom()::.", "-y", "-T", "{node},{github_pull_request_number},{bookmarks},{desc}\n"])
    entries = []
    for line in raw.splitlines():
        if not line:
            continue
        parts = line.split(",", maxsplit=3)
        if len(parts) < 4:
            continue
        commit_hash, pr_number, bookmarks_raw, desc = parts
        bookmark = bookmarks_raw.strip().split()[0] if bookmarks_raw.strip() else ""
        pr = pr_number.strip() if pr_number.strip() else None
        if bookmark:
            entries.append(StackEntry(hash=commit_hash, bookmark=bookmark, pr_number=pr, desc=desc))
    return entries


def ensure_head_bookmarked() -> None:
    head_hash = cmd(["sl", "log", "-r", ".", "-T", "{node}"])
    head_bookmark = cmd(["sl", "log", "-r", ".", "-T", "{bookmarks}"])
    if not head_bookmark.strip():
        new_bookmark = f"book-{head_hash[:8]}"
        print(f"HEAD has no bookmark — creating {new_bookmark}")
        run(["sl", "bookmark", new_bookmark])


def fetch_existing_prs(repo: str) -> dict[str, dict]:
    """Returns dict keyed by headRefName (= bookmark/branch name)."""
    data = json.loads(cmd(["sl", "pr", "list", "-y", "--json", "number,body,headRefName,baseRefName"]))
    return {pr["headRefName"]: pr for pr in data}


def parse_pr_number_from_url(url: str) -> str:
    match = re.search(r"/pull/(\d+)", url)
    if not match:
        raise ValueError(f"Could not parse PR number from: {url}")
    return match.group(1)


def push_and_sync_prs(stack: list[StackEntry], repo: str, pr_template: str, existing_prs: dict) -> None:
    for i, entry in enumerate(stack):
        print(f"Pushing {entry.bookmark} ({entry.hash[:10]})...")
        run(["sl", "push", "-r", entry.hash, "--to", entry.bookmark, "-f"])

        if entry.pr_number is not None or entry.bookmark in existing_prs:
            if entry.pr_number is None:
                entry.pr_number = str(existing_prs[entry.bookmark]["number"])
            print(f"  PR #{entry.pr_number} already exists.")
            continue

        base = stack[i - 1].bookmark if i > 0 else DEFAULT_BRANCH
        title = (entry.desc or "untitled").split("\n")[0]
        print(f"  Creating PR: {title!r} (base={base})")
        pr_url = cmd([
            "gh", "pr", "create",
            "--repo", repo,
            "--head", entry.bookmark,
            "--base", base,
            "--title", title,
            "--body", pr_template,
        ])
        pr_number = parse_pr_number_from_url(pr_url)
        print(f"  Created PR #{pr_number}: {pr_url}")
        run(["sl", "pr", "link", "-r", entry.hash, pr_number])
        entry.pr_number = pr_number


def fix_base_branches(stack: list[StackEntry], repo: str) -> None:
    print("Fixing base branches...")
    for i in range(1, len(stack)):
        entry = stack[i]
        expected_base = stack[i - 1].bookmark
        current_base = json.loads(
            cmd(["gh", "pr", "view", entry.pr_number, "--json", "baseRefName", "--repo", repo])
        )["baseRefName"]
        if current_base != expected_base:
            print(f"  PR #{entry.pr_number}: base {current_base!r} → {expected_base!r}")
            run(["gh", "pr", "edit", entry.pr_number, "--base", expected_base, "--repo", repo])


def update_stack_descriptions(stack: list[StackEntry], repo: str, existing_prs: dict) -> None:
    print("Updating PR descriptions...")
    pr_numbers = [e.pr_number for e in stack]

    for entry in stack:
        existing = existing_prs.get(entry.bookmark)
        body = existing["body"] if existing else ""

        # Strip old stack section
        begin = body.find(BEGIN_STACK)
        end = body.rfind(END_STACK)
        if begin != -1 and end != -1:
            body = body[:begin] + body[end + len(END_STACK):]

        stack_section = ""
        if len(stack) > 1:
            stack_section += f"{BEGIN_STACK}\n## Stacked Pull Requests\n\n"
            for pr in reversed(pr_numbers):
                if pr == entry.pr_number:
                    stack_section += f"* __This PR →__ #{pr}\n"
                else:
                    stack_section += f"* #{pr}\n"
            stack_section += f"\n---\n\n{END_STACK}\n\n"

        run(["gh", "pr", "edit", entry.pr_number, "--body", stack_section + body, "--repo", repo])


def main() -> None:
    repo = cmd(["sl", "config", "paths.default"])

    with open("pull_request_template.md") as f:
        pr_template = f.read()

    ensure_head_bookmarked()

    stack = get_stack()
    if not stack:
        print("No bookmarked commits in stack. Nothing to do.")
        sys.exit(0)

    print(f"Stack ({len(stack)} PR slot(s)):")
    for e in stack:
        print(f"  {e.hash[:10]}  [{e.bookmark}]  PR#{e.pr_number or '(new)'}  {e.desc.split(chr(10))[0][:60]}")

    existing_prs = fetch_existing_prs(repo)

    push_and_sync_prs(stack, repo, pr_template, existing_prs)
    fix_base_branches(stack, repo)
    update_stack_descriptions(stack, repo, existing_prs)

    print(f"\nDone. {len(stack)} PR(s) synced.")


if __name__ == "__main__":
    main()
