#!/usr/bin/env python3
"""forge_tracker.py — issues, lifecycle labels, CI and PR/MR reads on GitHub or GitLab.

The forge comes from the `origin` remote (`hs_run_review_pr.detect_forge`, the same rule
hs:review-pr uses) and is driven only through its own CLI: `gh` or `glab`. This script never
speaks HTTP and never reads a token; the CLI owns authentication. Everything it prints goes
through `secret_patterns.redact` first, because a CLI error or a remote URL can carry one.

  detect                                   forge, cli, redacted remote
  find  --title T                          issues in ANY state whose title matches
  file  --title T --body B [--label L]... [--out-of-scope]
                                           dedup first: an existing title (case and spacing
                                           ignored, any state) is returned, nothing created
  move  --issue N --to STAGE --evidence E  one step forward on the lifecycle; the evidence
                                           comment is posted BEFORE the label changes
  ci    [--limit N]                        recent CI runs (read-only)
  pr    --number N                         one PR/MR's status (read-only)

Exit: 0 ok · 2 broken (unknown forge, CLI missing or failing) · 3 refused (a move that skips,
goes back, or carries no evidence). Output: one JSON object on stdout.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import process_group  # noqa: E402
import secret_patterns  # noqa: E402
from hs_run_review_pr import detect_forge  # noqa: E402

LIFECYCLE = ("in-progress", "in-review", "done", "shipped")
LABELS = {s: "status:%s" % s for s in LIFECYCLE}
OUT_OF_SCOPE = "out-of-scope"
_COLORS = {"in-progress": "fbca04", "in-review": "1d76db", "done": "0e8a16",
           "shipped": "5319e7", OUT_OF_SCOPE: "cccccc"}
_TIMEOUT = 60
EXIT_OK, EXIT_BROKEN, EXIT_REFUSED = 0, 2, 3


class Broken(Exception):
    def __init__(self, state, detail):
        super().__init__(detail)
        self.state = state


class Refused(Exception):
    pass


def _clean(text) -> str:
    return secret_patterns.redact(str(text or ""))


def _norm(title: str) -> str:
    return re.sub(r"\s+", " ", title or "").strip().casefold()


class Forge:
    def __init__(self, root: Path):
        info = detect_forge(root)
        self.root, self.kind, self.cli = root, info["forge"], info["cli"]
        self.remote = _clean(info["remote_url"])
        if self.cli is None:
            raise Broken("unknown_forge", "origin remote %r is neither GitHub nor GitLab"
                         % self.remote)
        if shutil.which(self.cli) is None:
            raise Broken("cli_missing", "%s is not on PATH — install it and log in" % self.cli)

    @property
    def gh(self) -> bool:
        return self.cli == "gh"

    def call(self, *args, stdin=None, ok_fail=False) -> str:
        try:
            r = process_group.run([self.cli, *args], cwd=str(self.root), input=stdin,
                                  capture_output=True, text=True, timeout=_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 — reported, never raised raw
            raise Broken("cli_failed", "%s %s: %s" % (self.cli, args[0], _clean(exc)))
        if r.returncode and not ok_fail:
            raise Broken("cli_failed", "%s %s exited %d: %s" % (
                self.cli, " ".join(args[:2]), r.returncode, _clean(r.stderr or r.stdout)))
        return r.stdout

    def json(self, *args):
        out = self.call(*args)
        try:
            return json.loads(out or "null")
        except ValueError:
            raise Broken("cli_failed", "%s %s returned non-JSON" % (self.cli, args[0]))

    # -- issues ------------------------------------------------------------------
    def _issue(self, raw: dict) -> dict:
        labels = raw.get("labels") or []
        return {"issue": raw.get("number", raw.get("iid")), "title": raw.get("title"),
                "state": str(raw.get("state", "")).lower(),
                "labels": [l["name"] if isinstance(l, dict) else l for l in labels],
                "url": raw.get("url") or raw.get("web_url")}

    def find(self, title: str) -> list:
        if self.gh:
            raw = self.json("issue", "list", "--state", "all", "--search",
                            "%s in:title" % title, "--json",
                            "number,title,state,labels,url", "--limit", "50")
        else:
            raw = self.json("issue", "list", "--all", "--search", title, "--in", "title",
                            "--output", "json", "--per-page", "50")
        return [self._issue(x) for x in raw or []]

    def view(self, number: int) -> dict:
        if self.gh:
            return self._issue(self.json("issue", "view", str(number), "--json",
                                         "number,title,state,labels,url"))
        return self._issue(self.json("issue", "view", str(number), "--output", "json"))

    def ensure_label(self, name: str, key: str) -> None:
        color = _COLORS.get(key, "cccccc")
        if self.gh:
            self.call("label", "create", name, "--color", color, "--force")
        else:  # glab has no upsert; an existing label is the answer we wanted
            self.call("label", "create", "--name", name, "--color", "#" + color,
                      ok_fail=True)

    def create(self, title: str, body: str, labels: list) -> str:
        if self.gh:
            args = ["issue", "create", "--title", title, "--body", body]
            for l in labels:
                args += ["--label", l]
        else:
            args = ["issue", "create", "--title", title, "--description", body, "--yes"]
            if labels:
                args += ["--label", ",".join(labels)]
        return self.call(*args).strip()

    def comment(self, number: int, body: str) -> None:
        if self.gh:
            self.call("issue", "comment", str(number), "--body-file", "-", stdin=body)
        else:
            self.call("issue", "note", str(number), "--message", body)

    def relabel(self, number: int, add: str, remove: list) -> None:
        if self.gh:
            args = ["issue", "edit", str(number), "--add-label", add]
            for l in remove:
                args += ["--remove-label", l]
        else:
            args = ["issue", "update", str(number), "--label", add]
            if remove:
                args += ["--unlabel", ",".join(remove)]
        self.call(*args)

    # -- reads -------------------------------------------------------------------
    def ci(self, limit: int):
        if self.gh:
            return self.json("run", "list", "--limit", str(limit), "--json",
                             "databaseId,status,conclusion,workflowName,headBranch,url,"
                             "createdAt")
        return self.json("ci", "list", "--output", "json", "--per-page", str(limit))

    def pr(self, number: int):
        if self.gh:
            return self.json("pr", "view", str(number), "--json",
                             "number,state,title,url,isDraft,reviewDecision,mergeable")
        return self.json("mr", "view", str(number), "--output", "json")


def _stage(labels) -> int:
    """Index of the furthest lifecycle label the issue carries, -1 for none."""
    found = [i for i, s in enumerate(LIFECYCLE) if LABELS[s] in labels]
    return max(found) if found else -1


def cmd_find(f: Forge, ns) -> dict:
    hits = f.find(ns.title)
    return {"state": "found" if hits else "none", "matches": hits}


def cmd_file(f: Forge, ns) -> dict:
    want = _norm(ns.title)
    for hit in f.find(ns.title):
        if _norm(hit["title"]) == want:
            return {"state": "exists", "issue": hit["issue"], "url": hit["url"],
                    "issue_state": hit["state"]}
    labels = list(ns.label or [])
    if ns.out_of_scope and OUT_OF_SCOPE not in labels:
        labels.append(OUT_OF_SCOPE)
    if ns.out_of_scope:
        f.ensure_label(OUT_OF_SCOPE, OUT_OF_SCOPE)
    url = f.create(ns.title, ns.body, labels)
    return {"state": "created", "url": url, "labels": labels}


def cmd_move(f: Forge, ns) -> dict:
    evidence = (ns.evidence or "").strip()
    if not evidence:
        raise Refused("a move carries evidence — what was checked and its result")
    issue = f.view(ns.issue)
    cur, want = _stage(issue["labels"]), LIFECYCLE.index(ns.to)
    if want == cur:
        return {"state": "already", "issue": ns.issue, "to": ns.to}
    if want != cur + 1:
        raise Refused("issue %s is at %s; the next stage is %s — the lifecycle moves one "
                      "step forward (in-progress → in-review → done → shipped), no skip "
                      "and no going back" % (
                          ns.issue, LIFECYCLE[cur] if cur >= 0 else "no stage",
                          LIFECYCLE[cur + 1] if cur + 1 < len(LIFECYCLE) else "none"))
    f.ensure_label(LABELS[ns.to], ns.to)
    f.comment(ns.issue, evidence)
    stale = [LABELS[s] for s in LIFECYCLE if LABELS[s] in issue["labels"]]
    f.relabel(ns.issue, LABELS[ns.to], stale)
    return {"state": "moved", "issue": ns.issue, "from": LIFECYCLE[cur] if cur >= 0 else None,
            "to": ns.to}


def cmd_detect(f: Forge, ns) -> dict:
    return {"state": "detected", "forge": f.kind, "cli": f.cli, "remote": f.remote}


def cmd_ci(f: Forge, ns) -> dict:
    return {"state": "read", "data": f.ci(ns.limit)}


def cmd_pr(f: Forge, ns) -> dict:
    return {"state": "read", "data": f.pr(ns.number)}


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="forge_tracker.py", description=__doc__.split("\n")[0])
    p.add_argument("--root", default=".")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("detect").set_defaults(fn=cmd_detect)
    s = sub.add_parser("find")
    s.add_argument("--title", required=True)
    s.set_defaults(fn=cmd_find)
    s = sub.add_parser("file")
    s.add_argument("--title", required=True)
    s.add_argument("--body", required=True)
    s.add_argument("--label", action="append")
    s.add_argument("--out-of-scope", action="store_true")
    s.set_defaults(fn=cmd_file)
    s = sub.add_parser("move")
    s.add_argument("--issue", type=int, required=True)
    s.add_argument("--to", choices=LIFECYCLE, required=True)
    s.add_argument("--evidence", required=True)
    s.set_defaults(fn=cmd_move)
    s = sub.add_parser("ci")
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(fn=cmd_ci)
    s = sub.add_parser("pr")
    s.add_argument("--number", type=int, required=True)
    s.set_defaults(fn=cmd_pr)
    return p


def _emit(obj: dict) -> None:
    sys.stdout.write(_clean(json.dumps(obj, ensure_ascii=False)) + "\n")


def main(argv=None) -> int:
    ns = _parser().parse_args(argv)
    try:
        if ns.cmd == "move" and not (ns.evidence or "").strip():
            raise Refused("a move carries evidence — what was checked and its result")
        f = Forge(Path(ns.root).resolve())
        _emit(ns.fn(f, ns))
        return EXIT_OK
    except Refused as exc:
        _emit({"state": "refused", "why": str(exc)})
        return EXIT_REFUSED
    except Broken as exc:
        _emit({"state": exc.state, "why": str(exc)})
        return EXIT_BROKEN


if __name__ == "__main__":
    raise SystemExit(main())
