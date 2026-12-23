"""Supervisor + worker for the agentkit rebuild slice 1.

Process model
-------------
`run start` (CLI) creates the run dir + isolated git worktree under the runs
dir, then spawns a detached **worker** (this module, `--worker`) and a detached
**guardian** (`--guardian`).  The worker runs vendored mini's DefaultAgent with a
tiny subclass that only records step count/status/events.  The guardian enforces
the wall limit and detects a dead worker; status/result reads also self-heal a
run whose pid is gone so a run is never left "running".

The worker has no brakes beyond mini's own step limit: no zero-edit stall
detection, no inner acceptance, no retry.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import store as st
from .store import (
    EnvError,
    RunStore,
    UsageError,
    append_event_raw,
    atomic_write_json,
    kill_tree,
    pid_alive,
    read_json,
    run_lock,
)

DEFAULT_STEP_LIMIT = 250
DEFAULT_WALL_MINUTES = 60.0
DEFAULT_MODEL_CLIENT = "auto"

SUBMIT_MARKER = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now() -> float:
    return time.time()


def retry_command(repo: str, run_dir: Path, extra: str = "") -> str:
    """A directly executable shell command that re-runs the same task."""
    brief = shlex.quote(str(Path(run_dir) / "brief.json"))
    task_expr = f'"$(jq -r .task {brief})"'
    cmd = f"agentkit run start --repo {shlex.quote(str(repo))} --task {task_expr}"
    if extra:
        cmd += " " + extra
    return cmd


def next_for(store: RunStore, run_id: str, status: dict) -> str:
    state = status.get("state")
    if state == "running":
        return f"agentkit run status {run_id}"
    if state == "done":
        return f"agentkit run result {run_id}"
    # failed: result prints the reason + actionable retry command
    return f"agentkit run result {run_id}"


def status_view(store: RunStore, run_id: str, status: dict) -> dict:
    started = float(status.get("started_at") or now())
    finished = status.get("finished_at")
    if status.get("state") == "running" or not finished:
        elapsed = int(max(0.0, now() - started))
    else:
        elapsed = int(max(0.0, float(finished) - started))
    view = {
        "run_id": run_id,
        "state": status.get("state", "running"),
        "step": int(status.get("step", 0) or 0),
        "elapsed_s": elapsed,
        "wall_limit_s": int(status.get("wall_limit_s", 0) or 0),
        "reason": status.get("reason"),
        "next": next_for(store, run_id, status),
    }
    return view


def one_line(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# status/events updates (locking)
# ---------------------------------------------------------------------------

def _update_running(store: RunStore, run_id: str, **fields) -> dict | None:
    run_dir = store.run_dir(run_id)
    with run_lock(run_dir):
        status = read_json(run_dir / "status.json")
        if not status or status.get("state") != "running":
            return None
        status.update(fields)
        atomic_write_json(run_dir / "status.json", status)
        return status


def _record_step(store: RunStore, run_id: str, step: int, started_at: float) -> None:
    run_dir = store.run_dir(run_id)
    t = now()
    with run_lock(run_dir):
        status = read_json(run_dir / "status.json")
        if status and status.get("state") == "running":
            status["step"] = int(step)
            status["last_step_at"] = t
            status["elapsed_s"] = int(max(0.0, t - started_at))
            atomic_write_json(run_dir / "status.json", status)
            append_event_raw(run_dir, "step", None)


def _finalize(
    store: RunStore,
    run_id: str,
    state: str,
    reason: str | None,
    event_kind: str,
    event_reason: str | None = None,
    **fields,
) -> bool:
    """Write a terminal status under lock unless one is already present."""
    run_dir = store.run_dir(run_id)
    with run_lock(run_dir):
        status = read_json(run_dir / "status.json") or {"run_id": run_id}
        if status.get("state") in ("done", "failed"):
            return False
        t = now()
        started = float(status.get("started_at") or t)
        status.update(fields)
        status["state"] = state
        status["reason"] = reason
        status["finished_at"] = t
        status["elapsed_s"] = int(max(0.0, t - started))
        atomic_write_json(run_dir / "status.json", status)
        append_event_raw(run_dir, event_kind, event_reason)
        return True


def _fail(store: RunStore, run_id: str, reason: str, detail: str = "", **fields) -> bool:
    if detail:
        fields.setdefault("detail", detail[:2000])
    return _finalize(store, run_id, "failed", reason, "failed", reason, **fields)


# ---------------------------------------------------------------------------
# git / patch extraction
# ---------------------------------------------------------------------------

def _git(args: list[str], cwd: Path, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EnvError(f"git {' '.join(args[:2])} failed: {e}") from e
    if check and res.returncode != 0:
        raise EnvError(
            f"git {' '.join(args[:2])} failed (rc={res.returncode}): {(res.stderr or res.stdout).strip()[:500]}"
        )
    return res


def resolve_repo(repo: str | Path) -> tuple[Path, str]:
    """Validate repo path and resolve base HEAD; returns (repo_root, head_sha)."""
    p = Path(repo).expanduser()
    if not p.exists():
        raise EnvError(f"repository not found: {repo}")
    if not p.is_dir():
        raise EnvError(f"repository path is not a directory: {repo}")
    p = p.resolve()
    try:
        res = _git(["rev-parse", "--is-inside-work-tree"], p, check=False)
    except EnvError as e:
        raise EnvError(f"not a git repository: {repo}") from e
    if res.returncode != 0 or res.stdout.strip() != "true":
        raise EnvError(f"not a git repository: {repo}")
    root = Path(_git(["rev-parse", "--show-toplevel"], p).stdout.strip())
    head = _git(["rev-parse", "HEAD"], root, check=False)
    if head.returncode != 0:
        raise EnvError(f"repository has no commits: {repo}")
    return root, head.stdout.strip()


def resolve_base(repo_root: Path, base: str | None) -> str:
    ref = base or "HEAD"
    res = _git(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo_root, check=False)
    if res.returncode != 0:
        raise EnvError(f"cannot resolve base commit {ref!r}")
    return res.stdout.strip()


def create_worktree(repo_root: Path, worktree: Path, base_sha: str) -> None:
    if worktree.exists():
        raise EnvError(f"worktree path already exists: {worktree}")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    res = _git(["worktree", "add", "--detach", str(worktree), base_sha], repo_root, check=False)
    if res.returncode != 0:
        # prune stale metadata once and retry
        _git(["worktree", "prune"], repo_root, check=False)
        res = _git(["worktree", "add", "--detach", str(worktree), base_sha], repo_root, check=False)
    if res.returncode != 0:
        raise EnvError(f"git worktree add failed: {(res.stderr or res.stdout).strip()[:500]}")
    # verify worktree actually checked out the base
    head = _git(["rev-parse", "HEAD"], worktree, check=False)
    if head.returncode != 0 or head.stdout.strip() != base_sha:
        raise EnvError("worktree checkout does not match base commit")


def extract_patch(worktree: Path, base_sha: str) -> dict:
    """Extract the git diff of the worktree vs base, excluding the marker file.

    Returns {"patch": str, "files": [str], "diffstat": str}.
    Raises EnvError on git failure (caller turns that into failed/crash).
    """
    pathspec = [".", ":(exclude)" + st.MARKER]
    _git(["add", "-A", "--", *pathspec], worktree)
    diff = _git(["diff", "--cached", "--binary", base_sha, "--", *pathspec], worktree)
    files_res = _git(["diff", "--cached", "--name-only", base_sha, "--", *pathspec], worktree)
    stat_res = _git(["diff", "--cached", "--stat", base_sha, "--", *pathspec], worktree)
    files = [line.strip() for line in files_res.stdout.splitlines() if line.strip()]
    diffstat = stat_res.stdout.strip()
    return {"patch": diff.stdout, "files": files, "diffstat": diffstat}


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------

class ModelError(Exception):
    """Model endpoint/configuration failure -> reason model_error."""


def _load_stub_outputs(path: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ModelError(f"cannot read stub transcript {path}: {e}") from e
    if isinstance(data, dict) and "outputs" in data:
        data = data["outputs"]
    if not isinstance(data, list):
        raise ModelError("stub transcript must be a list of mini output messages or {'outputs': [...]}")
    outputs = []
    for item in data:
        if isinstance(item, str):
            item = {"role": "assistant", "content": "", "extra": {"actions": [{"command": item}], "cost": 0.0}}
        if not isinstance(item, dict):
            raise ModelError("invalid stub output entry")
        outputs.append(item)
    return outputs


def _mini_observation_template() -> str:
    return (
        "{%- if output.output | length < 10000 -%}\n"
        "{\n"
        '  "returncode": {{ output.returncode }},\n'
        '  "output": {{ output.output | tojson }}\n'
        "  {%- if output.exception_info %}, \"exception_info\": {{ output.exception_info | tojson }}{% endif %}\n"
        "}\n"
        "{%- else -%}\n"
        "{\n"
        '  "returncode": {{ output.returncode }},\n'
        '  "output_head": {{ output.output[:5000] | tojson }},\n'
        '  "output_tail": {{ output.output[-5000:] | tojson }},\n'
        '  "elided_chars": {{ output.output | length - 10000 }},\n'
        '  "warning": "Output too long."\n'
        "  {%- if output.exception_info %}, \"exception_info\": {{ output.exception_info | tojson }}{% endif %}\n"
        "}\n"
        "{%- endif -%}"
    )


class _MinimalOpenAIModel:
    """Minimal OpenAI-compatible chat-completions client implementing mini's Model protocol.

    Used when litellm is not installed.  POSTs to {api_base}/chat/completions
    with a single bash tool definition and parses tool_calls with mini's own
    parser so observations match the vendored model classes.
    """

    def __init__(self, *, model_name: str, api_base: str | None, api_key: str | None, context_window: int):
        if not model_name:
            raise ModelError("no model configured (use --model or AGENTKIT_MODEL)")
        if not api_base:
            raise ModelError("no API base configured (set AGENTKIT_API_BASE)")
        self.model_name = model_name
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self._context_window = int(context_window)
        self._observation_template = _mini_observation_template()
        self._format_error_template = (
            "Tool call error:\n\n<error>\n{{error}}\n</error>\n\n"
            "Reply with exactly one bash tool call with arguments {\"command\": \"your_command_here\"}."
        )
        self.config = type("Cfg", (), {"model_name": model_name, "context_window": context_window})()

    @property
    def context_window(self) -> int:
        return self._context_window

    # --- protocol -------------------------------------------------------
    def _chat(self, messages: list[dict], tools: list[dict] | None) -> dict:
        payload: dict[str, Any] = {"model": self.model_name, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.api_base + "/chat/completions", data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise ModelError(f"model HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise ModelError(f"model request failed: {e}") from e
        try:
            return json.loads(body)
        except ValueError as e:
            raise ModelError(f"model returned invalid JSON: {body[:300]}") from e

    @staticmethod
    def _prepare(messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            item = {k: v for k, v in m.items() if k in ("role", "content", "tool_calls", "tool_call_id", "name")}
            if item.get("role") == "tool" and "content" not in item:
                item["content"] = ""
            out.append(item)
        return out

    def query(self, messages: list[dict], **kwargs) -> dict:
        from minisweagent.exceptions import FormatError
        from minisweagent.models.utils.actions_toolcall import (
            BASH_TOOL,
            format_toolcall_observation_messages,
            parse_toolcall_actions,
        )

        response = self._chat(self._prepare(messages), tools=[BASH_TOOL])
        try:
            choice = response["choices"][0]
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError(f"unexpected model response: {str(response)[:300]}") from e
        msg = choice.get("message") or {}
        tool_calls = msg.get("tool_calls") or []
        finish_reason = choice.get("finish_reason")
        try:
            actions = parse_toolcall_actions(
                _ToolCallShim.wrap(tool_calls),
                format_error_template=self._format_error_template,
                template_kwargs={"finish_reason": finish_reason},
            )
        except FormatError as e:
            e.messages[0].setdefault("extra", {}).update(
                {"cost": 0.0, "response": response, "timestamp": time.time()}
            )
            raise
        out = {"role": "assistant", "content": msg.get("content")}
        if tool_calls:
            out["tool_calls"] = tool_calls
        out["extra"] = {"actions": actions, "response": response, "cost": 0.0, "timestamp": time.time()}
        return out

    def query_text(self, messages: list[dict]) -> dict:
        response = self._chat(self._prepare(messages), tools=None)
        try:
            content = response["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError(f"unexpected model response: {str(response)[:300]}") from e
        return {"role": "assistant", "content": content, "extra": {"response": response, "cost": 0.0}}

    def format_message(self, **kwargs) -> dict:
        return kwargs

    def format_observation_messages(
        self, message: dict, outputs: list[dict], template_vars: dict | None = None
    ) -> list[dict]:
        from minisweagent.models.utils.actions_toolcall import format_toolcall_observation_messages

        actions = message.get("extra", {}).get("actions", [])
        return format_toolcall_observation_messages(
            actions=actions,
            outputs=outputs,
            observation_template=self._observation_template,
            template_vars=template_vars,
        )

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        return {"model_name": self.model_name, "context_window": self._context_window}

    def serialize(self) -> dict:
        return {
            "info": {
                "config": {
                    "model": {"model_name": self.model_name, "api_base": self.api_base},
                    "model_type": "agentkit.runner._MinimalOpenAIModel",
                }
            }
        }


class _ToolCallShim:
    """Give dict tool_calls the .id/.function.name/.function.arguments attributes mini expects."""

    @staticmethod
    def wrap(tool_calls: list[dict]):
        wrapped = []
        for tc in tool_calls:
            if hasattr(tc, "function"):
                wrapped.append(tc)
                continue
            fn = tc.get("function") or {}
            wrapped.append(
                type(
                    "TC",
                    (),
                    {
                        "id": tc.get("id") or f"call_{len(wrapped)}",
                        "function": type(
                            "FN",
                            (),
                            {"name": fn.get("name", ""), "arguments": fn.get("arguments", "")},
                        )(),
                    },
                )()
            )
        return wrapped


def _api_key_from(env: dict[str, str]) -> str | None:
    """Explicit AGENTKIT_API_KEY first; OPENAI_API_KEY as fallback (captured before env scrub)."""
    return env.get("AGENTKIT_API_KEY") or env.get("OPENAI_API_KEY") or None


def _build_litellm_model(brief: dict, env: dict[str, str], model_name: str):
    import litellm  # noqa: F401  (presence check)
    from minisweagent.models.litellm_model import LitellmModel

    kwargs: dict[str, Any] = {"drop_params": True}
    api_base = env.get("AGENTKIT_API_BASE")
    api_key = _api_key_from(env)
    if api_base:
        kwargs["api_base"] = api_base
    if api_key:
        kwargs["api_key"] = api_key
    litellm_name = model_name if "/" in model_name else f"openai/{model_name}"
    context_window = int(brief.get("context_window") or env.get("AGENTKIT_CONTEXT_WINDOW") or 200000)
    return LitellmModel(
        model_name=litellm_name,
        model_kwargs=kwargs,
        cost_tracking="ignore_errors",
        context_window=context_window,
    )


def build_model(brief: dict, env: dict[str, str]):
    stub = env.get("AGENTKIT_STUB_TRANSCRIPT") or brief.get("stub_transcript")
    if stub:
        from minisweagent.models.test_models import DeterministicModel

        outputs = _load_stub_outputs(stub)
        return DeterministicModel(outputs=outputs)
    model_name = brief.get("model") or env.get("AGENTKIT_MODEL") or ""
    client = (env.get("AGENTKIT_MODEL_CLIENT") or DEFAULT_MODEL_CLIENT).lower()
    if not model_name:
        raise ModelError("no model configured (use --model or AGENTKIT_MODEL)")
    if client not in ("auto", "minimal", "litellm"):
        raise ModelError(f"unknown AGENTKIT_MODEL_CLIENT: {client}")
    if client != "minimal":
        try:
            return _build_litellm_model(brief, env, model_name)
        except ImportError:
            if client == "litellm":
                raise ModelError("litellm is not installed")
        except Exception as e:  # noqa: BLE001
            raise ModelError(f"cannot initialise litellm model: {e}") from e
    context_window = int(brief.get("context_window") or env.get("AGENTKIT_CONTEXT_WINDOW") or 200000)
    return _MinimalOpenAIModel(
        model_name=model_name,
        api_base=env.get("AGENTKIT_API_BASE"),
        api_key=_api_key_from(env),
        context_window=context_window,
    )


def scrub_env(env: dict[str, str] | None = None) -> list[str]:
    """Remove *_API_KEY, *_TOKEN, *_SECRET from the process environment (used by bash children)."""
    env = os.environ if env is None else env
    removed = []
    for key in list(env.keys()):
        upper = key.upper()
        if upper.endswith("_API_KEY") or upper.endswith("_TOKEN") or upper.endswith("_SECRET"):
            env.pop(key, None)
            removed.append(key)
    return removed


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------

def _load_mini_agent_config() -> dict:
    st.ensure_vendor_on_path()
    import yaml

    config_dir = Path(sys.modules["minisweagent"].__file__).resolve().parent / "config"
    data = yaml.safe_load((config_dir / "mini.yaml").read_text(encoding="utf-8"))
    return data or {}


def _make_supervised_agent(store: RunStore, run_id: str, model, env, task: str, scan_stub: bool):
    """Build a DefaultAgent subclass that only hooks step() for status/events."""
    st.ensure_vendor_on_path()
    from minisweagent.agents.default import DefaultAgent

    cfg = _load_mini_agent_config()
    agent_cfg = dict(cfg.get("agent") or {})
    model_cfg = dict(cfg.get("model") or {})
    env_cfg = dict(cfg.get("environment") or {})
    run_dir = store.run_dir(run_id)

    class SupervisedAgent(DefaultAgent):
        def step(self):
            try:
                return super().step()
            finally:
                _record_step(store, run_id, self.n_calls, self._ak_started_at)

    agent = SupervisedAgent(
        model,
        env,
        system_template=agent_cfg.get("system_template", "You are a helpful assistant."),
        instance_template=agent_cfg.get("instance_template", "Please solve this issue: {{task}}"),
        step_limit=DEFAULT_STEP_LIMIT,
        cost_limit=0.0,  # disabled: only step_limit + supervisor wall limit
        wall_time_limit_seconds=0,  # enforced by guardian/supervisor wall-clock kill
        max_consecutive_format_errors=int(agent_cfg.get("max_consecutive_format_errors", 3)),
        output_path=run_dir / "trajectory.json",
        context=dict(agent_cfg.get("context") or {}),
    )
    agent.extra_template_vars = dict(agent_cfg.get("extra_template_vars") or {})
    return agent, model_cfg, env_cfg


def worker_main(runs_dir: Path, run_id: str) -> int:
    st.ensure_vendor_on_path()
    store = RunStore(runs_dir)
    run_dir = store.run_dir(run_id)
    brief = read_json(run_dir / "brief.json")
    if brief is None:
        print(f"missing brief.json in {run_dir}", file=sys.stderr)
        return 1
    started_at = float(read_json(run_dir / "status.json").get("started_at", now()))
    # env vars for mini's LitellmModel / minimal client are read before scrubbing
    env_snapshot = dict(os.environ)
    if brief.get("model"):
        os.environ.setdefault("AGENTKIT_MODEL", brief["model"])
    try:
        model = build_model(brief, env_snapshot)
    except ModelError as e:
        traceback.print_exc()
        _fail(store, run_id, "model_error", str(e))
        return 0
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _fail(store, run_id, "crash", f"model setup failed: {e}")
        return 0

    # Scrub secrets from the worker's own environment BEFORE any bash child runs.
    # LocalEnvironment merges os.environ at execute time; the model client has
    # already captured its credentials.
    scrub_env()

    from minisweagent.environments.local import LocalEnvironment

    agent, model_cfg, env_cfg = _make_supervised_agent(
        store, run_id, model, None, brief.get("task", ""), True
    )
    agent._ak_started_at = float(read_json(run_dir / "status.json").get("started_at", started_at))
    worktree = brief["worktree"]
    local_env = LocalEnvironment(
        cwd=worktree,
        env=dict(env_cfg.get("env") or {}),
        timeout=int(env_cfg.get("timeout", 30)),
    )
    agent.env = local_env

    task = brief.get("task", "")
    if brief.get("target_files"):
        task = f"{task}\n\nHint: focus on these files: {', '.join(brief['target_files'])}"
    agent.extra_template_vars |= {"task": task}

    try:
        info = agent.run(task)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        reason = "model_error" if _is_model_exception(e) else "crash"
        _fail(store, run_id, reason, f"{type(e).__name__}: {e}")
        _safe_save_trajectory(agent, run_dir)
        return 0
    _safe_save_trajectory(agent, run_dir)

    exit_status = info.get("exit_status", "") if isinstance(info, dict) else ""
    submission = info.get("submission", "") if isinstance(info, dict) else ""
    step = agent.n_calls

    if exit_status == "Submitted":
        append_event_raw(run_dir, "submitted", None)
        try:
            extracted = extract_patch(Path(worktree), brief["base_sha"])
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            detail = f"patch extraction failed: {e}"
            (run_dir / "extract_error.txt").write_text(detail + "\n", encoding="utf-8")
            _fail(store, run_id, "crash", detail, step=step)
            return 0
        patch_text = extracted["patch"]
        try:
            patch_path = run_dir / "patch.diff"
            patch_path.write_text(patch_text, encoding="utf-8")
        except OSError as e:
            _fail(store, run_id, "crash", f"cannot write patch.diff: {e}", step=step)
            return 0
        if not patch_text.strip():
            _fail(
                store,
                run_id,
                "empty_submission",
                "agent submitted but worktree diff is empty",
                step=step,
                files=[],
                diffstat="",
            )
            return 0
        _finalize(
            store,
            run_id,
            "done",
            None,
            "done",
            None,
            step=step,
            patch=str(patch_path.resolve()),
            files=extracted["files"],
            diffstat=extracted["diffstat"],
            submission_len=len(submission or ""),
        )
        return 0

    # Non-submitted terminal conditions from mini's loop.
    if exit_status == "LimitsExceeded":
        _fail(store, run_id, "step_limit", f"step limit reached ({DEFAULT_STEP_LIMIT})", step=step)
    elif exit_status == "TimeExceeded":
        _fail(store, run_id, "wall_limit", "wall time limit reached", step=step)
    elif exit_status == "RepeatedFormatError":
        _fail(store, run_id, "model_error", "repeated format errors from model", step=step)
    elif exit_status in ("UserInterruption", "NeedsInput"):
        _fail(store, run_id, "needs_input", f"agent stopped: {exit_status}", step=step)
    elif exit_status == "Submitted":
        pass
    else:
        _fail(store, run_id, "crash", f"agent exited with status {exit_status!r}", step=step)
    return 0


def _is_model_exception(e: BaseException) -> bool:
    if isinstance(e, ModelError):
        return True
    mod = type(e).__module__ or ""
    root = mod.split(".")[0]
    return root in {"litellm", "openai", "httpx", "requests", "urllib", "urllib3", "aiohttp", "httpcore"}


def _safe_save_trajectory(agent, run_dir: Path) -> None:
    try:
        agent.save(run_dir / "trajectory.json")
    except Exception:  # noqa: BLE001
        traceback.print_exc()


# ---------------------------------------------------------------------------
# guardian (detached wall-clock killer + dead-pid watcher)
# ---------------------------------------------------------------------------

def guardian_main(runs_dir: Path, run_id: str) -> int:
    store = RunStore(runs_dir)
    run_dir = store.run_dir(run_id)
    while True:
        with run_lock(run_dir):
            status = read_json(run_dir / "status.json")
            if not status or status.get("state") != "running":
                return 0
            pid = status.get("pid")
            started = float(status.get("started_at") or now())
            wall = int(status.get("wall_limit_s", 0) or 0)
            t = now()
            if wall > 0 and t - started >= wall:
                status.update(
                    state="failed",
                    reason="wall_limit",
                    finished_at=t,
                    elapsed_s=int(max(0.0, t - started)),
                    detail=f"wall limit {wall}s exceeded; worker killed",
                )
                atomic_write_json(run_dir / "status.json", status)
                append_event_raw(run_dir, "failed", "wall_limit")
                _kill_worker(pid)
                return 0
            if pid is not None and not pid_alive(pid):
                # double-check: maybe worker finalised just before dying
                status2 = read_json(run_dir / "status.json")
                if status2 and status2.get("state") == "running":
                    status2.update(
                        state="failed",
                        reason="crash",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        detail="worker process died without writing terminal status",
                    )
                    atomic_write_json(run_dir / "status.json", status2)
                    append_event_raw(run_dir, "failed", "crash")
                    _kill_worker(pid)
                return 0
            if pid is None and t - started > 5:
                status.update(
                    state="failed",
                    reason="crash",
                    finished_at=t,
                    elapsed_s=int(max(0.0, t - started)),
                    detail="worker was never launched",
                )
                atomic_write_json(run_dir / "status.json", status)
                append_event_raw(run_dir, "failed", "crash")
                return 0
            sleep_for = 0.25
            if wall > 0:
                sleep_for = max(0.02, min(sleep_for, wall - (t - started)))
        time.sleep(sleep_for)


def _kill_worker(pid: int | None) -> None:
    if not pid:
        return
    kill_tree(int(pid))
    # leader may already be gone; kill its session group directly
    try:
        import signal

        os.killpg(int(pid), signal.SIGKILL)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# recovery on read (never leave a run stuck "running")
# ---------------------------------------------------------------------------

def recover_status(store: RunStore, run_id: str) -> dict | None:
    run_dir = store.run_dir(run_id)
    status = read_json(run_dir / "status.json")
    if status is None:
        return None
    if status.get("state") != "running":
        return status
    with run_lock(run_dir):
        status = read_json(run_dir / "status.json")
        if not status or status.get("state") != "running":
            return status
        t = now()
        started = float(status.get("started_at") or t)
        wall = int(status.get("wall_limit_s", 0) or 0)
        pid = status.get("pid")
        if wall > 0 and t - started > wall + 1:
            status.update(
                state="failed",
                reason="wall_limit",
                finished_at=t,
                elapsed_s=int(max(0.0, t - started)),
                detail="wall limit exceeded (detected on status read)",
            )
            atomic_write_json(run_dir / "status.json", status)
            append_event_raw(run_dir, "failed", "wall_limit")
            _kill_worker(pid)
        elif pid is not None and not pid_alive(pid):
            status.update(
                state="failed",
                reason="crash",
                finished_at=t,
                elapsed_s=int(max(0.0, t - started)),
                detail="worker process is gone (detected on status read)",
            )
            atomic_write_json(run_dir / "status.json", status)
            append_event_raw(run_dir, "failed", "crash")
            _kill_worker(pid)
        elif pid is None and t - started > 5:
            status.update(
                state="failed",
                reason="crash",
                finished_at=t,
                elapsed_s=int(max(0.0, t - started)),
                detail="worker pid missing (detected on status read)",
            )
            atomic_write_json(run_dir / "status.json", status)
            append_event_raw(run_dir, "failed", "crash")
        return status
    return status


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------

def _spawn_detached(cmd: list[str], cwd: Path | str, env: dict[str, str], log_path: Path) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as logf:
        return subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )


def _check_disk(runs_dir: Path) -> None:
    import shutil

    try:
        usage = shutil.disk_usage(runs_dir)
    except OSError as e:
        raise EnvError(f"cannot stat runs dir: {e}") from e
    if usage.free < 1024 * 1024:
        raise EnvError(f"disk full: only {usage.free} bytes free under {runs_dir}")


def start_run(
    store: RunStore,
    *,
    repo: str,
    task: str,
    key: str | None = None,
    base: str | None = None,
    wall_minutes: float = DEFAULT_WALL_MINUTES,
    model: str | None = None,
    target_files: list[str] | None = None,
) -> tuple[dict, int]:
    """Create run + worktree, launch detached worker/guardian; returns (json, exit_code)."""
    if not task or not task.strip():
        raise UsageError("--task must be non-empty")
    if wall_minutes <= 0:
        raise UsageError("--wall-minutes must be > 0")
    store.ensure()

    with store.exclusive():
        # Janitor runs before start (serialized by the runs-dir lock).
        try:
            store.janitor()
        except OSError as e:
            raise EnvError(f"janitor failed: {e}") from e
        if key:
            existing = store.get_key(key)
            if existing:
                status = recover_status(store, existing)
                if status is not None:
                    state = status.get("state", "running")
                    nxt = f"agentkit run status {existing}" if state == "running" else f"agentkit run result {existing}"
                    return {"run_id": existing, "state": state, "next": nxt}, 0

        repo_root, _ = resolve_repo(repo)
        base_sha = resolve_base(repo_root, base)
        run_id = _new_run_id(store)
        run_dir = store.run_dir(run_id)
        worktree = store.worktree_dir(run_id)
        started_at = now()
        wall_seconds = max(1, int(round(float(wall_minutes) * 60)))
        target = [x.strip() for x in (target_files or []) if x.strip()]

        try:
            _check_disk(store.runs_dir)
            run_dir.mkdir(parents=True, exist_ok=False)
            store.write_marker(run_dir / st.MARKER, {"kind": "run", "run_id": run_id, "created_at": started_at})
            create_worktree(repo_root, worktree, base_sha)
            store.write_marker(
                worktree / st.MARKER,
                {"kind": "worktree", "run_id": run_id, "repo": str(repo_root), "created_at": started_at},
            )
            brief = {
                "run_id": run_id,
                "task": task,
                "repo": str(repo_root),
                "worktree": str(worktree),
                "base_sha": base_sha,
                "base": base or "HEAD",
                "wall_minutes": float(wall_minutes),
                "wall_limit_s": wall_seconds,
                "step_limit": DEFAULT_STEP_LIMIT,
                "model": model or os.environ.get("AGENTKIT_MODEL") or "",
                "target_files": target,
                "key": key,
                "created_at": started_at,
                "stub_transcript": os.environ.get("AGENTKIT_STUB_TRANSCRIPT") or None,
            }
            atomic_write_json(run_dir / "brief.json", brief)
            (run_dir / "events.jsonl").write_text("", encoding="utf-8")
            status = {
                "run_id": run_id,
                "state": "running",
                "step": 0,
                "elapsed_s": 0,
                "wall_limit_s": wall_seconds,
                "reason": None,
                "pid": None,
                "started_at": started_at,
                "last_step_at": None,
            }
            atomic_write_json(run_dir / "status.json", status)
            append_event_raw(run_dir, "started", None)

            env = st.worker_env()
            worker_cmd = [
                sys.executable,
                "-m",
                "agentkit.runner",
                "--worker",
                "--runs-dir",
                str(store.runs_dir),
                "--run-id",
                run_id,
            ]
            proc = _spawn_detached(worker_cmd, st.next_dir_of_package(), env, run_dir / "worker.log")
            with run_lock(run_dir):
                cur = read_json(run_dir / "status.json") or status
                if cur.get("state") == "running":
                    cur["pid"] = proc.pid
                    atomic_write_json(run_dir / "status.json", cur)
            guardian_cmd = [
                sys.executable,
                "-m",
                "agentkit.runner",
                "--guardian",
                "--runs-dir",
                str(store.runs_dir),
                "--run-id",
                run_id,
            ]
            _spawn_detached(guardian_cmd, store.runs_dir, env, run_dir / "worker.log")
            if key:
                store.set_key(key, run_id)
        except EnvError:
            raise
        except OSError as e:
            raise EnvError(f"cannot start run: {e}") from e

        return {"run_id": run_id, "state": "running", "next": f"agentkit run status {run_id}"}, 0


def _new_run_id(store: RunStore) -> str:
    import uuid

    for _ in range(100):
        rid = f"r{int(time.time())}-{uuid.uuid4().hex[:8]}"
        if not store.run_dir(rid).exists():
            return rid
    raise EnvError("cannot allocate run id")


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------

def cancel_run(store: RunStore, run_id: str) -> tuple[dict, int]:
    if not store.run_dir(run_id).is_dir():
        raise EnvError(f"unknown run: {run_id}")
    status = recover_status(store, run_id) or {}
    if status.get("state") == "running":
        pid = status.get("pid")
        with run_lock(store.run_dir(run_id)):
            status = read_json(store.run_dir(run_id) / "status.json") or {}
            if status.get("state") == "running":
                t = now()
                started = float(status.get("started_at") or t)
                status.update(
                    state="failed",
                    reason="cancelled",
                    finished_at=t,
                    elapsed_s=int(max(0.0, t - started)),
                    detail="cancelled by manager",
                )
                atomic_write_json(store.run_dir(run_id) / "status.json", status)
                append_event_raw(store.run_dir(run_id), "cancelled", "cancelled")
                pid = status.get("pid")
        _kill_worker(pid)
        status = read_json(store.run_dir(run_id) / "status.json") or status
    view = status_view(store, run_id, status)
    return view, 0


# ---------------------------------------------------------------------------
# entry point used by cli.py
# ---------------------------------------------------------------------------

def runner_cli(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentkit.runner")
    p.add_argument("--worker", action="store_true")
    p.add_argument("--guardian", action="store_true")
    p.add_argument("--runs-dir", required=True)
    p.add_argument("--run-id", required=True)
    args = p.parse_args(argv)
    if args.worker:
        return worker_main(Path(args.runs_dir), args.run_id)
    if args.guardian:
        return guardian_main(Path(args.runs_dir), args.run_id)
    return 2


if __name__ == "__main__":
    raise SystemExit(runner_cli())
