# Design write-up: Self-Healing CI/CD Agent (D6)

Capstone: *Self-Healing CI/CD Operations* (TomTom session, problem statement v1.0)
Participant: Nanasaheb Magar | Repository: https://github.com/nanasahebmagar-maker/selfheal-demo | Model: OpenAI `gpt-5.5`

## 1. Architecture

```
               +----------------------- detectors (heal/detect.py) ----------------------+
               | deploy probe + Argo CD  ->  GitHub Actions  ->  Jenkins  ->  Airflow 3   |   ordered: causes first
               +-------------------------------------+-----------------------------------+
                                                     | Incident(key, source, ref, evidence, facts)
                                                     v
 memory (SQLite) --recall--> investigate: LLM + READ-ONLY tools (heal/agent.py, heal/tools.py)
                                 | redacted, tail-trimmed logs; logs = untrusted data
                                 v
                            submit_rca: ONE action from the runbook, or "escalate"  (strict JSON schema)
                                 |
                                 v
                 GUARD (heal/policy.py + heal/runbook.yaml)   <-- deterministic code decides
                 allow-list -> param format -> attempt limit -> LIVE preconditions -> risk/mode
                     | deny              | approval (medium)                  | auto (low)
                     |                   v                                    |
                     |            human: terminal / AUTO_APPROVE              |
                     |             (default NO)                               |
                     v                   | yes                                v
                 escalate  <--- no ------+-------------------------> execute (one REST call, heal/actions.py)
                 (GitHub issue,                                               |
                  assigned to the                                             v
                  commit author)    <--- still failing / limit reached --- validate (poll the REAL system)
                     |                                                        | green
                     v                                                        v
                 learn: memory.history + processed + audit.jsonl  <-------  learn
```

Adapters (`heal/adapters/`) talk to the live REST APIs: GitHub Actions, Jenkins, Argo CD, Airflow 3 (API v2)
and an HTTP smoke probe of `traffic-api`. Every adapter implements a port in `heal/ports.py`
(`CIProvider`, `BuildServer`, `Deployer`, `Orchestrator`), so the guard and the workflow never see a vendor API.

| Module | Responsibility |
|---|---|
| `detect.py` | Turns failures into incidents with stable keys (`github:<run>:<attempt>`, `deploy:<app>:<rev>`...); skips processed keys (idempotency) |
| `agent.py` | Tool-use loop with the OpenAI Responses API (or Anthropic / Chat Completions). No model configured = the agent stops; no scripted fallback |
| `tools.py` | Read-only investigation tools; every result is redacted and size-capped |
| `policy.py` + `runbook.yaml` | The guard. The runbook is validated at import; a broken runbook = the agent refuses to start |
| `approval.py` | Human approval for medium risk; default answer is **no**; the approver is audited |
| `actions.py` | One API call per action + a real validation (poll GitHub/Jenkins/Airflow, Argo CD + live probe) |
| `workflow.py` | decide -> approve -> execute -> validate -> escalate -> learn loop |
| `memory.py` | SQLite memory (history, attempts, processed) + append-only `audit.jsonl` |
| `report.py` | Computes the capstone section 9 measures from the audit trail |

## 2. Guardrail decisions

| Requirement (brief section 8) | Decision / implementation |
|---|---|
| Allow-list only | `runbook.yaml` is the only source of actions. Unknown action = `deny` (live check #2 in `B3`) |
| Parameters | **Added:** each runbook param has a regex the value must fully match (`run_id: ^[1-9][0-9]{0,18}$`). A shell-injected `run_id` is denied before any API call (live check #3). Booleans are rejected even though `True` is an int in Python |
| Runbook as safe configuration | **Added:** `validate_runbook()` at start-up: required keys, unique ids, `medium/high` risk **must** use `mode: approval`, `max_attempts` 1..3, every precondition must exist in code, regexes must compile, at least one live precondition per action |
| Live preconditions | Read from the system, never the model: GitHub `run_attempt`, files changed by the commit, Jenkins `TRIGGERED_BY`, live probe, Argo CD history, Airflow run state |
| Fail closed | Any exception while checking a precondition = `deny` (live check #6: Jenkins unreachable) |
| Human in the loop | Medium risk (rollback) always needs approval; the unattended default is no. A "no" ends the incident in escalation and is never worked around: the victims' rebuild/clear stay denied because `service_healthy` is false (`C5`, `C6`) |
| Dry run by default | Nothing is executed, no issue opened, no memory written without `--execute` |
| Data protection | Logs are tail-trimmed and redacted before the model sees them. **Fixed:** the original key pattern `sk-[A-Za-z0-9]{20,}` did not match modern OpenAI keys (`sk-proj-...`, which contain `-`/`_`); added these and Slack tokens. The system prompt treats logs as untrusted data |
| Attempt limit | Per incident from durable memory **and** the platform's own counter (GitHub attempt 2 can't be re-run again, live check #5) |
| Idempotent and auditable | Processed incident keys are skipped (`D1`); every detect/analyze/decide/approval/remediate/validate/escalate/learn step is in `audit.jsonl`. **Added:** escalations and approver identity are audited |
| Escalate to the right owner | **Added:** issues are assigned to the commit author's GitHub login, read from the GitHub commit API (not from the model's text). Jenkins/Airflow victims have no commit of their own, so they stay unassigned |

## 3. Cross-system root cause first

Detectors run in the order deploy -> GitHub -> Jenkins -> Airflow. In the bad-deploy cascade the deploy incident is
handled first (rollback, validated by the live probe). When the guard then evaluates the Jenkins rebuild and the
Airflow clear, its `service_healthy` precondition reads the probe **live**, so the victims are only re-run once their
dependency is actually fixed. If the human declines the rollback, the same precondition denies the victims. The model
also sees the agent's recent actions (`memory.recent()`), which is how it labelled Jenkins #11 and the Airflow task as
*victims* of the deploy regression in `C2`.

## 4. Trade-offs

| Choice | Why | Cost |
|---|---|---|
| Model proposes, code decides | The model is good at reading logs, not at being trusted | Some correct fixes are refused (e.g. a re-run on a code commit before memory has proven the flake twice) |
| One action per incident, max 1 attempt | Bounded blast radius; failure becomes an escalation quickly | A second, different fix needs a human |
| Polling validation (up to `HEAL_WAIT_TIMEOUT`) | Only a real green result counts | A scan blocks while it waits; `watch` mode handles incidents sequentially |
| Approval via terminal / `AUTO_APPROVE` | Simple, auditable; `approval.ask()` is one function to swap for Slack/Teams | The lab used `AUTO_APPROVE=yes/no` for unattended evidence (audited as such) |
| Memory recall by keyword overlap | No embeddings / extra infra | Fuzzy; the guard only trusts memory for the "proven flake" exception (needs 2 resolved re-runs) |
| Regex parameter formats in YAML | Platform teams can tighten them without code changes | Regexes must be kept in sync with platform id formats (Airflow run ids include `:`, `+`, `.`) |

## 5. Adding a new tool (example: GitLab CI)

1. **Adapter** `heal/adapters/gitlab_ci.py` implementing `CIProvider` from `heal/ports.py`:
   `failed_runs` -> `GET /projects/:id/pipelines?status=failed`, `failed_jobs` -> `/pipelines/:id/jobs?scope=failed`,
   `job_log` -> `/jobs/:id/trace`, `commit` -> `/repository/commits/:sha` + `/diff`,
   `rerun_failed_jobs` -> `POST /pipelines/:id/retry`, `wait_for_run` -> poll `/pipelines/:id`.
2. **Settings + context**: `GITLAB_URL`, `GITLAB_TOKEN`, `GITLAB_PROJECT` in `heal/config.py`; build it in `heal/context.py`
   only when the settings are present.
3. **Detector + tools**: `detect_gitlab` in `heal/detect.py` (key `gitlab:<pipeline>:<attempt>`), read-only tools in `heal/tools.py`.
4. **Runbook entry** (configuration only):
   ```yaml
   gitlab_retry_pipeline:
     id: RB-GL-01
     system: gitlab
     risk: low
     mode: auto
     max_attempts: 1
     params: {pipeline_id: '^[1-9][0-9]{0,18}$'}
     when: A GitLab pipeline failed for a transient reason and the commit changed no code.
     preconditions:
       - check: gitlab_first_attempt
       - check: gitlab_commit_safe_or_known_flaky
   ```
5. **Preconditions** registered with `@check("gitlab_first_attempt")` in `heal/policy.py` (the runbook validator refuses
   unknown checks, so step 4 cannot ship without step 5), plus execute/validate branches in `heal/actions.py`.
6. **Tests**: a `FakeGitLab` in `tests/` that implements the same port; the existing guard-test pattern applies unchanged.

## 6. Known limitations

- Recall before investigation matches on the incident *title*; the precise failure signature is only known after the RCA.
  The model compensates by calling `search_memory` with the signature itself (visible in the demo logs).
- Validation waits synchronously; a production service would hand validation to a queue/worker.
- Rolling back leaves git `main` at the bad commit (Argo CD `OutOfSync`); by design a follow-up issue asks for a revert,
  because automatic source-control reverts are out of scope.
