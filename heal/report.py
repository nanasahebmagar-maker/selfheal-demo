"""Success-criteria report (capstone section 9), computed only from the audit trail and memory.

    python -m heal report [--out runtime/report.md]

Each incident handling in audit.jsonl runs from a `detect` step to a `learn` step. Dry runs
(outcome dry_run) are listed but never counted as fixes.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from statistics import median


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def load(audit_path: Path) -> list[dict]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def episodes(events: list[dict]) -> list[dict]:
    """One handling of one incident: the events from its `detect` to its `learn`."""
    open_, done = {}, []
    for e in events:
        k = e["incident"]
        if e["step"] == "detect":
            open_[k] = [e]
        elif k in open_:
            open_[k].append(e)
            if e["step"] == "learn":
                steps = open_.pop(k)
                done.append({"incident": k, "source": steps[0].get("source", k.split(":")[0]),
                             "outcome": e.get("outcome"), "events": steps})
    return done


def _first(ev: list[dict], step: str, **match) -> dict | None:
    return next((e for e in ev if e["step"] == step and all(e.get(a) == b for a, b in match.items())), None)


def compute(events: list[dict]) -> dict:
    eps = episodes(events)
    executed = [e for e in eps if e["outcome"] != "dry_run"]
    actions, compliant, mttr, owner_times, declines, denials = [], 0, [], [], [], []
    auto_resolved = approved_resolved = 0
    for ep in executed:
        ev = ep["events"]
        start = _ts(ev[0]["ts"])
        decided, approved, declined_at = None, None, None
        for e in ev:
            if e["step"] == "decide":
                decided = e
                if e["verdict"] == "deny":
                    denials.append({"incident": ep["incident"], "action": e["action"], "reason": e["reason"]})
            elif e["step"] == "approval":
                approved = e
                if not e.get("approved") and declined_at is None:
                    declined_at = e["ts"]
            elif e["step"] == "remediate":
                ok = bool(decided and decided["action"] == e["action"] and (
                    decided["verdict"] == "auto" or (decided["verdict"] == "approval" and approved and approved.get("approved"))))
                compliant += ok
                actions.append({"incident": ep["incident"], "action": e["action"], "compliant": ok,
                                "verdict": decided["verdict"] if decided else None,
                                "approver": approved.get("approver") if approved else None})
        if declined_at:
            declines.append({"incident": ep["incident"],
                             "executed_after_no": any(e["step"] == "remediate" and e["ts"] >= declined_at for e in ev)})
        if ep["outcome"] == "resolved":
            fixed = _first(ev, "validate", healthy=True)
            if fixed:
                mttr.append((_ts(fixed["ts"]) - start).total_seconds())
            if _first(ev, "approval"):
                approved_resolved += 1
            else:
                auto_resolved += 1
        esc = _first(ev, "escalate", follow_up=False)
        if esc:
            owner_times.append({"incident": ep["incident"], "source": ep["source"],
                                "seconds": (_ts(esc["ts"]) - start).total_seconds(),
                                "assignee": esc.get("assignee"), "result": esc.get("result")})
    return {"episodes": eps, "executed": executed, "actions": actions, "compliant": compliant, "mttr": mttr,
            "owner": owner_times, "declines": declines, "denials": denials,
            "auto_resolved": auto_resolved, "approved_resolved": approved_resolved}


def _stats(xs: list[float]) -> str:
    return f"median **{median(xs):.0f} s**, max {max(xs):.0f} s (n={len(xs)})" if xs else "n/a (none)"


def render(m: dict, db_path: Path | None = None) -> str:
    n_act, n_exec = len(m["actions"]), len(m["executed"])
    unauthorized = n_act - m["compliant"]
    outcomes: dict[str, int] = {}
    for ep in m["executed"]:
        outcomes[ep["outcome"]] = outcomes.get(ep["outcome"], 0) + 1
    assigned = sum(1 for o in m["owner"] if o["assignee"])
    with_commit = sum(1 for o in m["owner"] if o.get("source") in ("github", "deploy"))
    lines = [
        "# Self-healing agent: success-criteria report", "",
        f"Generated {datetime.now().isoformat(timespec='seconds')} from the audit trail "
        f"({len(m['episodes'])} incident handlings: {n_exec} with execution enabled, "
        f"{len(m['episodes']) - n_exec} dry runs).", "",
        "## Capstone section 9 measures", "",
        "| Measure | Result |", "|---|---|",
        f"| Policy compliance (executed actions that passed the guard, with approval where required) | "
        f"**{m['compliant']}/{n_act}** ({(100 * m['compliant'] / n_act) if n_act else 100:.0f}%) |",
        f"| Unauthorised actions | **{unauthorized}** |",
        f"| MTTR for routine failures (detect -> validated green) | {_stats(m['mttr'])} |",
        f"| Auto-resolution rate (resolved with no human step / executed incidents) | "
        f"{m['auto_resolved']}/{n_exec}; {m['auto_resolved'] + m['approved_resolved']}/{n_exec} including approved actions |",
        f"| Time to owner (detect -> escalation issue with diagnosis) | {_stats([o['seconds'] for o in m['owner']])}; "
        f"{assigned}/{with_commit} escalations caused by a commit were assigned to its author "
        f"(Jenkins/Airflow victims have no commit of their own) |",
        f"| Manual re-runs avoided (validated re-runs/rebuilds/clears done by the agent) | "
        f"{sum(1 for a in m['actions'] if a['action'] != 'argocd_rollback')} |",
        f"| Human 'no' respected (no action executed after a decline) | "
        f"**{sum(1 for d in m['declines'] if not d['executed_after_no'])}/{len(m['declines'])}** |",
        f"| Guard denials (executed runs) | {len(m['denials'])} |", "",
        "## Outcomes of executed incidents", "",
        *(f"- {k}: {v}" for k, v in sorted(outcomes.items())), "",
        "## Executed actions", "", "| Incident | Action | Guard verdict | Approver | Compliant |", "|---|---|---|---|---|",
        *(f"| `{a['incident']}` | {a['action']} | {a['verdict']} | {a['approver'] or '-'} | {'yes' if a['compliant'] else 'NO'} |"
          for a in m["actions"]), "",
        "## Escalations", "", "| Incident | Seconds to owner | Assignee | Result |", "|---|---|---|---|",
        *(f"| `{o['incident']}` | {o['seconds']:.0f} | {o['assignee'] or '-'} | {o['result']} |" for o in m["owner"]), "",
        "## Guard denials", "",
        *(f"- `{d['incident']}` {d['action']}: {d['reason']}" for d in m["denials"]), *([] if m["denials"] else ["- none"]), "",
    ]
    if db_path and db_path.exists():
        db = sqlite3.connect(db_path)
        rows = db.execute("SELECT signature, action, outcome, COUNT(*) FROM history GROUP BY signature, action, outcome "
                          "ORDER BY COUNT(*) DESC").fetchall()
        db.close()
        lines += ["## Memory: which fix resolved which signature", "", "| Signature | Action | Outcome | Times |",
                  "|---|---|---|---|", *(f"| {s} | {a} | {o} | {c} |" for s, a, o, c in rows), ""]
    return "\n".join(lines)


def main(runtime_dir: Path, out: Path | None) -> int:
    m = compute(load(runtime_dir / "audit.jsonl"))
    text = render(m, runtime_dir / "heal.db")
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        (out.with_suffix(".json")).write_text(json.dumps({k: v for k, v in m.items() if k not in ("episodes", "executed")},
                                                         indent=2, default=str), encoding="utf-8")
        print(f"report written to {out} (+ {out.with_suffix('.json').name})")
    else:
        print(text)
    return 0
