#!/usr/bin/env python3
"""
Send stacked PRs using sapling bookmarks as stable branch names.
Usage: python3 send-stack-prs.py [-c]
  -c / --create  Create new PRs for unpaired slots (default: push-only)
"""

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

BEGIN_STACK = "<!--- BEGIN PR STACK DESCRIPTION SECTION --->"
END_STACK = "<!---  END PR STACK DESCRIPTION SECTION --->"

DEFAULT_BRANCH = "main"

# Auto-created bookmarks — only become slots when they also have a linked PR
_AUTO_BM_RE = re.compile(r"^book-[0-9a-f]{8}$")

# ── terminal colors ──────────────────────────────────────────────────────────
_TTY = sys.stdout.isatty()


def _esc(*codes: int) -> str:
    return f"\033[{';'.join(map(str, codes))}m" if _TTY else ""


RESET = _esc(0)
BOLD = _esc(1)
DIM = _esc(2)
GREEN = _esc(32)
YELLOW = _esc(33)
CYAN = _esc(36)
BOLD_GREEN = _esc(1, 32)


def _g(t: str) -> str:
    return f"{GREEN}{t}{RESET}"


def _y(t: str) -> str:
    return f"{YELLOW}{t}{RESET}"


def _c(t: str) -> str:
    return f"{CYAN}{t}{RESET}"


def _b(t: str) -> str:
    return f"{BOLD}{t}{RESET}"


def _d(t: str) -> str:
    return f"{DIM}{t}{RESET}"


def _ok(t: str) -> str:
    return f"{BOLD_GREEN}✓{RESET} {t}"


def _link(url: str, text: str) -> str:
    if not _TTY:
        return text
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


def _section(title: str) -> None:
    print(f"{_b('▸')} {_b(title)}")


# ── subprocess helpers ───────────────────────────────────────────────────────


def cmd(args: list[str]) -> str:
    return subprocess.check_output(args).decode("utf-8").strip()


def run(args: list[str], *, stderr=None) -> None:
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=stderr)


# ── data model ───────────────────────────────────────────────────────────────


@dataclass
class StackEntry:
    hash: str       # identity commit for this slot (where bookmark / pr link lives)
    push_hash: str  # tip pushed to branch (last commit before next slot, or HEAD)
    bookmark: str   # sapling local bookmark (may be empty after rebase)
    pr_number: Optional[str]
    pr_linked: bool  # True when pr_number was read from sl pr link on this commit
    desc: str
    branch: str = field(default="")  # resolved git branch name


# ── stack building ───────────────────────────────────────────────────────────


def get_all_stack_commits() -> list[tuple[str, str, str, str]]:
    """Return ALL commits bottom→top as (hash, pr_number, bookmarks_raw, desc)."""
    raw = cmd(
        [
            "sl",
            "log",
            "-r",
            "bottom()::.",
            "-y",
            "-T",
            "{node},{github_pull_request_number},{bookmarks},{desc|firstline}\n",
        ]
    )
    result = []
    for line in raw.splitlines():
        if not line:
            continue
        parts = line.split(",", maxsplit=3)
        if len(parts) == 4:
            result.append(tuple(parts))
    return result


def build_stack(all_commits: list[tuple]) -> list[StackEntry]:
    """Build PR slots from commits.

    A slot is a commit that:
    - has a linked PR (via sl pr link), OR
    - has a user-defined bookmark (auto-created book-{hash8} are excluded
      unless they also carry a linked PR)

    push_hash = last commit before the next slot, so all intermediate commits
    are included in this slot's branch push range.
    """
    slot_indices = [
        i
        for i, (h, pr, bm, d) in enumerate(all_commits)
        if pr.strip()
        or (bm.strip() and not _AUTO_BM_RE.match(bm.strip().split()[0]))
    ]

    entries = []
    for j, idx in enumerate(slot_indices):
        h, pr_raw, bm_raw, desc = all_commits[idx]
        bookmark = bm_raw.strip().split()[0] if bm_raw.strip() else ""
        pr = pr_raw.strip() if pr_raw.strip() else None

        if j + 1 < len(slot_indices):
            push_hash = all_commits[slot_indices[j + 1] - 1][0]
        else:
            push_hash = all_commits[-1][0]

        entries.append(
            StackEntry(
                hash=h,
                push_hash=push_hash,
                bookmark=bookmark,
                pr_number=pr,
                pr_linked=bool(pr),
                desc=desc,
            )
        )

    return entries


def resolve_branches(stack: list[StackEntry], prs_by_number: dict[str, dict]) -> None:
    """Resolve each entry's effective git branch name.

    Priority:
    1. Sapling bookmark (stable local name)
    2. Existing PR's headRefName (fallback when no local bookmark after rebase)
    """
    for entry in stack:
        if entry.bookmark:
            entry.branch = entry.bookmark
        elif entry.pr_number and entry.pr_number in prs_by_number:
            entry.branch = prs_by_number[entry.pr_number]["headRefName"]
            url = prs_by_number[entry.pr_number].get("url", "")
            pr_link = _link(url, f"#{entry.pr_number}") if url else f"#{entry.pr_number}"
            print(
                f"  {_d(entry.hash[:10])}  no bookmark → using {_c(entry.branch)} from PR {_y(pr_link)}"
            )
        else:
            entry.branch = ""  # unresolvable without -c


def ensure_head_is_pr_slot(
    all_commits: list[tuple], stack: list[StackEntry], create_mode: bool
) -> list[StackEntry]:
    """If HEAD is not covered by any slot, handle it.

    - HEAD already a slot: no-op.
    - HEAD has explicit identity (bookmark/linked PR): rebuild stack to pick it up.
    - Existing bookmarks define boundaries: fold HEAD into last slot (no new slot).
    - No bookmarks anywhere + create_mode: create a new bookmark at HEAD.
    - No bookmarks anywhere + not create_mode: return [] so main() can error.
    """
    head_hash = all_commits[-1][0] if all_commits else ""
    if any(e.hash == head_hash for e in stack):
        return stack

    head_pr = cmd(["sl", "log", "-r", ".", "-T", "{github_pull_request_number}"]).strip()
    head_bm = cmd(["sl", "log", "-r", ".", "-T", "{bookmarks}"]).strip()

    if head_pr or head_bm:
        return build_stack(all_commits)

    if any(e.bookmark for e in stack):
        # Bookmarks define slot boundaries — HEAD belongs to last slot's range
        return stack

    if not create_mode:
        return []

    new_bookmark = f"book-{head_hash[:8]}"
    print(f"  HEAD has no bookmark — creating {_c(new_bookmark)}")
    run(["sl", "bookmark", new_bookmark])
    return build_stack(get_all_stack_commits())


# ── PR sync ──────────────────────────────────────────────────────────────────


def fetch_existing_prs(repo: str) -> tuple[dict[str, dict], dict[str, dict]]:
    """Returns (by_branch, by_number) for all open PRs."""
    data = json.loads(
        cmd(
            [
                "sl",
                "pr",
                "list",
                "-y",
                "--json",
                "number,body,headRefName,baseRefName,url",
            ]
        )
    )
    by_branch = {pr["headRefName"]: pr for pr in data}
    by_number = {str(pr["number"]): pr for pr in data}
    return by_branch, by_number


def parse_pr_number_from_url(url: str) -> str:
    match = re.search(r"/pull/(\d+)", url)
    if not match:
        raise ValueError(f"Could not parse PR number from: {url}")
    return match.group(1)


def push_and_sync_prs(
    stack: list[StackEntry],
    repo: str,
    pr_template: str,
    prs_by_branch: dict,
    create_mode: bool,
) -> None:
    n = len(stack)
    idx_w = len(f"[{n}/{n}]")
    pr_w = max((len(f"#{e.pr_number}") if e.pr_number else len("(new)")) for e in stack)
    br_w = max(len(e.branch) for e in stack)
    push_w = len("no changes")

    for i, entry in reversed(list(enumerate(stack))):
        idx_tag = _d(f"[{i + 1}/{n}]".ljust(idx_w))
        pr_label = f"#{entry.pr_number}" if entry.pr_number else "(new)"
        pr_data = prs_by_branch.get(entry.branch) or {}
        url = pr_data.get("url", "")
        pr_link = _link(url, pr_label) if url else pr_label
        pr_pad = " " * (pr_w - len(pr_label))
        print(
            f"  {idx_tag} {_y(pr_link)}{pr_pad}  {_c(entry.branch.ljust(br_w))}  {_d('→')} {_d(entry.push_hash[:10])}",
            end="  ",
            flush=True,
        )

        result = subprocess.run(
            ["sl", "push", "-r", entry.push_hash, "--to", entry.branch, "-f"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        push_err = result.stderr.decode().lower()
        pushed = not any(
            p in push_err
            for p in (
                "no changes",
                "nothing to push",
                "no new changes",
                "everything up-to-date",
            )
        )
        push_label = "pushed" if pushed else "no changes"
        push_col = _g(push_label) if pushed else _d(push_label)
        print(f"{push_col}{' ' * (push_w - len(push_label))}", end="  ", flush=True)

        if entry.pr_number is not None or entry.branch in prs_by_branch:
            if entry.pr_number is None:
                entry.pr_number = str(prs_by_branch[entry.branch]["number"])
            # sl pr link is source of truth: ensure exactly one commit linked per PR.
            # If the link wasn't on this commit (found via branch fallback), update it.
            if not entry.pr_linked:
                run(["sl", "pr", "link", "-r", entry.hash, entry.pr_number])
                entry.pr_linked = True
            print(_d("exists"))
            continue

        # Only reachable when create_mode=True (validated upfront otherwise)
        base = stack[i - 1].branch if i > 0 else DEFAULT_BRANCH
        title = (entry.desc or "untitled").split("\n")[0]
        pr_url = cmd(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                repo,
                "--head",
                entry.branch,
                "--base",
                base,
                "--title",
                title,
                "--body",
                pr_template,
                "--draft",
            ]
        )
        pr_number = parse_pr_number_from_url(pr_url)
        print(_ok(f"created {_y(_link(pr_url, '#' + pr_number))}"))
        run(["sl", "pr", "link", "-r", entry.hash, pr_number])
        entry.pr_number = pr_number
        entry.pr_linked = True


def fix_base_branches(stack: list[StackEntry], repo: str, prs_by_number: dict) -> None:
    slots = list(range(1, len(stack)))
    n = len(slots)
    if not n:
        return
    idx_w = len(f"[{n}/{n}]")
    pr_w = max(len(f"#{stack[i].pr_number}") for i in slots)
    br_w = max(len(stack[i].branch) for i in slots)

    for j, i in enumerate(slots, 1):
        entry = stack[i]
        expected_base = stack[i - 1].branch
        idx_tag = _d(f"[{j}/{n}]".ljust(idx_w))
        pr_label = f"#{entry.pr_number}"
        url = (prs_by_number.get(entry.pr_number) or {}).get("url", "")
        pr_link = _link(url, pr_label) if url else pr_label
        pr_pad = " " * (pr_w - len(pr_label))
        print(
            f"  {idx_tag} {_y(pr_link)}{pr_pad}  {_c(entry.branch.ljust(br_w))}",
            end="  ",
            flush=True,
        )
        current_base = json.loads(
            cmd(
                [
                    "gh",
                    "pr",
                    "view",
                    entry.pr_number,
                    "--json",
                    "baseRefName",
                    "--repo",
                    repo,
                ]
            )
        )["baseRefName"]
        if current_base != expected_base:
            print(f"{_d(current_base)} → {_c(expected_base)}", end="  ", flush=True)
            run(
                [
                    "gh",
                    "pr",
                    "edit",
                    entry.pr_number,
                    "--base",
                    expected_base,
                    "--repo",
                    repo,
                ]
            )
            print(_ok("updated"))
        else:
            print(_d("ok"))


def update_stack_descriptions(
    stack: list[StackEntry], repo: str, prs_by_branch: dict, prs_by_number: dict
) -> None:
    pr_numbers = [e.pr_number for e in stack]
    n = len(stack)
    idx_w = len(f"[{n}/{n}]")
    pr_w = max(len(f"#{e.pr_number}") for e in stack)
    br_w = max(len(e.branch) for e in stack)

    for j, entry in enumerate(stack, 1):
        idx_tag = _d(f"[{j}/{n}]".ljust(idx_w))
        pr_label = f"#{entry.pr_number}"
        url = (
            prs_by_branch.get(entry.branch) or prs_by_number.get(entry.pr_number) or {}
        ).get("url", "")
        pr_link = _link(url, pr_label) if url else pr_label
        pr_pad = " " * (pr_w - len(pr_label))
        print(
            f"  {idx_tag} {_y(pr_link)}{pr_pad}  {_c(entry.branch.ljust(br_w))}",
            end="  ",
            flush=True,
        )
        existing = prs_by_branch.get(entry.branch) or prs_by_number.get(entry.pr_number)
        body = existing["body"] if existing else ""

        begin = body.find(BEGIN_STACK)
        end = body.rfind(END_STACK)
        if begin != -1 and end != -1:
            before = body[:begin].rstrip("\n")
            after = body[end + len(END_STACK) :].lstrip("\n")
            body = (before + "\n\n" if before else "") + after

        stack_section = ""
        if len(stack) > 1:
            stack_section += f"{BEGIN_STACK}\n## Stacked Pull Requests\n\n"
            for pr in reversed(pr_numbers):
                if pr == entry.pr_number:
                    stack_section += f"* __This PR →__ #{pr}\n"
                else:
                    stack_section += f"* #{pr}\n"
            stack_section += f"\n---\n\n{END_STACK}\n\n"

        run(
            [
                "gh",
                "pr",
                "edit",
                entry.pr_number,
                "--body",
                stack_section + body,
                "--repo",
                repo,
            ]
        )
        print(_ok("updated"))


# ── main ─────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-c",
        "--create",
        action="store_true",
        help="Create new PRs for slots without one (default: push-only, error if slot lacks PR)",
    )
    args = parser.parse_args()
    create_mode: bool = args.create

    repo = cmd(["sl", "config", "paths.default"])

    pr_template = ""
    home = Path.home()
    search = Path.cwd()
    while True:
        candidate = search / "pull_request_template.md"
        if candidate.exists():
            pr_template = candidate.read_text()
            break
        if search == home or search.parent == search:
            break
        search = search.parent

    prs_by_branch, prs_by_number = fetch_existing_prs(repo)

    all_commits = get_all_stack_commits()
    stack = build_stack(all_commits)

    _section("Resolving branches")
    stack = ensure_head_is_pr_slot(all_commits, stack, create_mode)

    if not stack:
        if not create_mode:
            print(
                f"  {_y('No PRs found in stack.')} Run with {_b('-c')} / {_b('--create')} to create."
            )
        else:
            print("  No commits in stack. Nothing to do.")
        sys.exit(0)

    resolve_branches(stack, prs_by_number)

    # Without -c every slot must already have a linked PR
    if not create_mode:
        missing = [e for e in stack if not e.pr_number]
        if missing:
            for e in missing:
                label = _c(e.branch) if e.branch else _d(e.hash[:10])
                print(
                    f"  {_y('error')}: {label} has no linked PR."
                    f" Run with {_b('-c')} / {_b('--create')} to create."
                )
            sys.exit(1)

    # Stack table
    idx_w = len(str(len(stack)))
    br_w = max(len(e.branch) for e in stack)
    pr_w = max(len(f"#{e.pr_number}") if e.pr_number else len("(new)") for e in stack)
    rule = _d("─" * (idx_w + 2 + 10 + 2 + br_w + 2 + pr_w))
    print(
        f"  {_b('Stack')}  {_d(str(len(stack)) + ' PR' + ('s' if len(stack) != 1 else ''))}"
    )
    print(f"  {rule}")
    for i, e in enumerate(stack):
        pr_raw = f"#{e.pr_number}" if e.pr_number else "(new)"
        tip_raw = f"→{e.push_hash[:8]}" if e.push_hash != e.hash else ""
        idx = _d(str(i + 1).rjust(idx_w))
        url = (prs_by_number.get(e.pr_number) or {}).get("url", "") if e.pr_number else ""
        pr_link = _link(url, pr_raw) if url else pr_raw
        pr_col = _y(pr_link) if e.pr_number else _d(pr_raw)
        pr_pad = " " * (pr_w - len(pr_raw))
        tip_pad = " " * (9 - len(tip_raw))
        print(
            f"  {idx}  {_d(e.hash[:10])} {_d(tip_raw)}{tip_pad}  {_c(e.branch.ljust(br_w))}  {pr_col}{pr_pad}"
        )
    print(f"  {rule}")
    _section("Pushing")
    push_and_sync_prs(stack, repo, pr_template, prs_by_branch, create_mode)
    _section("Fixing base branches")
    prs_by_branch, prs_by_number = fetch_existing_prs(repo)
    fix_base_branches(stack, repo, prs_by_number)
    _section("Updating descriptions")
    update_stack_descriptions(stack, repo, prs_by_branch, prs_by_number)
    print(
        _ok(
            _b("Done")
            + "  "
            + _d(str(len(stack)) + " PR" + ("s" if len(stack) != 1 else "") + " synced")
        )
    )


if __name__ == "__main__":
    main()
