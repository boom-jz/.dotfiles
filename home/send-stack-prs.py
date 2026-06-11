#!/usr/bin/env python3
"""Send stacked PRs using sapling bookmarks as stable branch names."""

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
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
    hash: str        # bookmark/PR-linked commit (identity for this slot)
    push_hash: str   # tip to push to (= last commit before next slot, or HEAD for last slot)
    bookmark: str    # sapling local bookmark (may be empty after rebase)
    pr_number: Optional[str]
    desc: str
    branch: str = field(default="")  # resolved git branch name


def get_all_stack_commits() -> list[tuple[str, str, str, str]]:
    """Return ALL commits in stack bottom→top as (hash, pr_number, bookmarks_raw, desc)."""
    raw = cmd(["sl", "log", "-r", "bottom()::.", "-y", "-T", "{node},{github_pull_request_number},{bookmarks},{desc}\n"])
    result = []
    for line in raw.splitlines():
        if not line:
            continue
        parts = line.split(",", maxsplit=3)
        if len(parts) == 4:
            result.append(tuple(parts))
    return result


def build_stack(all_commits: list[tuple]) -> list[StackEntry]:
    """Build PR slots from all commits.

    A slot is any commit with a bookmark or linked PR. Its push_hash is the
    commit just before the next slot (so intermediate commits get included in
    the lower PR's branch), or the last commit in the stack for the final slot.
    """
    slot_indices = [
        i for i, (h, pr, bm, d) in enumerate(all_commits)
        if bm.strip() or pr.strip()
    ]

    entries = []
    for j, idx in enumerate(slot_indices):
        h, pr_raw, bm_raw, desc = all_commits[idx]
        bookmark = bm_raw.strip().split()[0] if bm_raw.strip() else ""
        pr = pr_raw.strip() if pr_raw.strip() else None

        # push up to the commit just before the next slot; last slot pushes to HEAD
        if j + 1 < len(slot_indices):
            push_hash = all_commits[slot_indices[j + 1] - 1][0]
        else:
            push_hash = all_commits[-1][0]

        entries.append(StackEntry(hash=h, push_hash=push_hash, bookmark=bookmark, pr_number=pr, desc=desc))

    return entries


def resolve_branches(stack: list[StackEntry], prs_by_number: dict[str, dict]) -> None:
    """Resolve each entry's effective git branch name.

    Priority:
    1. Sapling bookmark (stable local name)
    2. Existing PR's headRefName (after rebase, bookmark may be on obsolete commit)
    3. Auto-create book-{hash8} bookmark (new commit, no PR yet)
    """
    for entry in stack:
        if entry.bookmark:
            entry.branch = entry.bookmark
        elif entry.pr_number and entry.pr_number in prs_by_number:
            entry.branch = prs_by_number[entry.pr_number]["headRefName"]
            print(f"  {entry.hash[:10]}: no local bookmark, using PR #{entry.pr_number} branch {entry.branch!r}")
        else:
            entry.branch = f"book-{entry.hash[:8]}"
            print(f"  {entry.hash[:10]}: no bookmark or PR, creating bookmark {entry.branch!r}")
            run(["sl", "bookmark", entry.branch])


def ensure_head_is_pr_slot(all_commits: list[tuple], stack: list[StackEntry]) -> list[StackEntry]:
    """If HEAD is not covered by any slot, add it (creating a bookmark if needed)."""
    head_hash = all_commits[-1][0] if all_commits else ""
    if any(e.push_hash == head_hash for e in stack):
        return stack

    head_pr = cmd(["sl", "log", "-r", ".", "-T", "{github_pull_request_number}"]).strip()
    head_bm = cmd(["sl", "log", "-r", ".", "-T", "{bookmarks}"]).strip()

    if head_pr or head_bm:
        # HEAD already has identity info — rebuild stack to pick it up
        return build_stack(all_commits)

    new_bookmark = f"book-{head_hash[:8]}"
    print(f"HEAD has no bookmark — creating {new_bookmark}")
    run(["sl", "bookmark", new_bookmark])
    return build_stack(get_all_stack_commits())


def fetch_existing_prs(repo: str) -> tuple[dict[str, dict], dict[str, dict]]:
    """Returns (by_branch, by_number) for all open PRs."""
    data = json.loads(cmd(["sl", "pr", "list", "-y", "--json", "number,body,headRefName,baseRefName"]))
    by_branch = {pr["headRefName"]: pr for pr in data}
    by_number = {str(pr["number"]): pr for pr in data}
    return by_branch, by_number


def parse_pr_number_from_url(url: str) -> str:
    match = re.search(r"/pull/(\d+)", url)
    if not match:
        raise ValueError(f"Could not parse PR number from: {url}")
    return match.group(1)


def push_and_sync_prs(stack: list[StackEntry], repo: str, pr_template: str, prs_by_branch: dict) -> None:
    for i, entry in enumerate(stack):
        print(f"Pushing {entry.branch} → {entry.push_hash[:10]} ({entry.hash[:10]})...")
        run(["sl", "push", "-r", entry.push_hash, "--to", entry.branch, "-f"])

        if entry.pr_number is not None or entry.branch in prs_by_branch:
            if entry.pr_number is None:
                entry.pr_number = str(prs_by_branch[entry.branch]["number"])
            print(f"  PR #{entry.pr_number} already exists.")
            continue

        base = stack[i - 1].branch if i > 0 else DEFAULT_BRANCH
        title = (entry.desc or "untitled").split("\n")[0]
        print(f"  Creating PR: {title!r} (base={base})")
        pr_url = cmd([
            "gh", "pr", "create",
            "--repo", repo,
            "--head", entry.branch,
            "--base", base,
            "--title", title,
            "--body", pr_template,
            "--draft",
        ])
        pr_number = parse_pr_number_from_url(pr_url)
        print(f"  Created PR #{pr_number}: {pr_url}")
        run(["sl", "pr", "link", "-r", entry.hash, pr_number])
        entry.pr_number = pr_number


def fix_base_branches(stack: list[StackEntry], repo: str) -> None:
    print("Fixing base branches...")
    for i in range(1, len(stack)):
        entry = stack[i]
        expected_base = stack[i - 1].branch
        current_base = json.loads(
            cmd(["gh", "pr", "view", entry.pr_number, "--json", "baseRefName", "--repo", repo])
        )["baseRefName"]
        if current_base != expected_base:
            print(f"  PR #{entry.pr_number}: base {current_base!r} → {expected_base!r}")
            run(["gh", "pr", "edit", entry.pr_number, "--base", expected_base, "--repo", repo])


def update_stack_descriptions(stack: list[StackEntry], repo: str, prs_by_branch: dict, prs_by_number: dict) -> None:
    print("Updating PR descriptions...")
    pr_numbers = [e.pr_number for e in stack]

    for entry in stack:
        existing = prs_by_branch.get(entry.branch) or prs_by_number.get(entry.pr_number)
        body = existing["body"] if existing else ""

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

    # Pre-fetch PR metadata before any pushes (preserves existing bodies)
    prs_by_branch, prs_by_number = fetch_existing_prs(repo)

    all_commits = get_all_stack_commits()
    stack = build_stack(all_commits)
    stack = ensure_head_is_pr_slot(all_commits, stack)

    if not stack:
        print("No PR slots in stack. Nothing to do.")
        sys.exit(0)

    print("Resolving branches...")
    resolve_branches(stack, prs_by_number)

    print(f"\nStack ({len(stack)} PR slot(s)):")
    for e in stack:
        tip = f" tip={e.push_hash[:10]}" if e.push_hash != e.hash else ""
        print(f"  {e.hash[:10]}{tip}  [{e.branch}]  PR#{e.pr_number or '(new)'}  {e.desc.split(chr(10))[0][:60]}")

    push_and_sync_prs(stack, repo, pr_template, prs_by_branch)
    fix_base_branches(stack, repo)
    update_stack_descriptions(stack, repo, prs_by_branch, prs_by_number)

    print(f"\nDone. {len(stack)} PR(s) synced.")


if __name__ == "__main__":
    main()
