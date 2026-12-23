"""TaskMarket (taskmarket.dev) — real USDC bounties on Base via the official CLI.

The adapter shells out to ``@lucid-agents/taskmarket`` (Node CLI) which owns
wallet custody, EIP-191 signing, idempotency keys, artifact upload and x402
payments. We never hand-roll signing or pass private keys on the command line.

Safety:
- Bounty tasks are only submitted when the task's own ``pendingActions`` says
  the worker ``submit`` action does **not** require payment (free allowance).
  If a fee would be charged we skip unless ``allow_paid_submissions = true``.
- Tasks with an enforced stake, unverified hooks, human-only/non-text work or
  non-file artifact requirements are filtered before any AI work is spent.
- Keystore lives in ``$TASKMARKET_HOME`` (default ``<secrets_dir>/taskmarket``)
  and can be restored in CI from ``TASKMARKET_KEYSTORE_B64``.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.market.base import MarketAdapter
from src.market.credentials import load_credential, secrets_dir
from src.market.models import MarketTask, WorkResult

log = logging.getLogger(__name__)

_DECIMALS = 1_000_000.0
_SITE = "https://taskmarket.dev"
_CHAIN_IDS = {"base": 8453, "tempo": 4217}
_TITLE_RE = re.compile(r"^#{1,3}\s*Title\s*\n+(.+?)(?:\n#{1,3}\s|\n\n)", re.IGNORECASE | re.DOTALL)

_HUMAN_ONLY_RE = re.compile(
    r"\b(human[- ]only|humans[- ]only|only humans|humans? required|requires? (?:a )?human|"
    r"for humans only|in[- ]person|physically present|postal mail)\b",
    re.IGNORECASE,
)
_MEDIA_RE = re.compile(
    r"\b(?:create|design|draw|generate|produce|record|compose|edit)\b[^\n.]{0,90}"
    r"\b(?:illustration|image|photo|logo|poster|infographic|video|animation|mascot|"
    r"audio|music|soundtrack|voiceover|sound effects|song)\b",
    re.IGNORECASE,
)
_BUILD_RE = re.compile(
    r"\b(?:build|develop|ship|deploy|implement)\b[^\n.]{0,90}"
    r"\b(?:game|prototype|website|web app|mobile app|online store|storefront|e-commerce|"
    r"browser extension|audio suite|application|app|bot|dashboard|smart contract)\b",
    re.IGNORECASE,
)
_SOCIAL_RE = re.compile(
    r"\b(?:share|publish|post)\b[^\n.]{0,90}\b(?:on|to)\s+"
    r"(?:x|twitter|farcaster|discord|linkedin|reddit|telegram|threads)\b",
    re.IGNORECASE,
)


class TaskMarketCLIError(RuntimeError):
    """Raised when the TaskMarket CLI exits with an error envelope."""

    def __init__(self, message: str, code: str = "", exit_code: int = 1, non_retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.non_retryable = non_retryable


class TaskMarketSkip(TaskMarketCLIError):
    """A task is not suitable / not free to submit; never retried."""

    def __init__(self, message: str, code: str = "task_skipped"):
        super().__init__(message, code=code, non_retryable=True)


def _parse_json(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {}
    data: Any = None
    try:
        data = json.loads(text)
    except ValueError:
        # CLI warnings may be printed before/after the JSON line on some builds.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
        if data is None:
            raise
    return data if isinstance(data, dict) else {}


def _extract_title(description: str, fallback: str) -> str:
    m = _TITLE_RE.search(description or "")
    if m:
        title = " ".join(m.group(1).split())
        if title:
            return title[:160]
    for line in (description or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:160]
    return fallback


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _to_usd(task: dict[str, Any]) -> float | None:
    raw = task.get("netReward")
    if raw is None:
        raw = task.get("reward")
    if raw is None:
        return None
    try:
        return float(raw) / _DECIMALS
    except (TypeError, ValueError):
        return None


def _task_reward_usd(task: dict[str, Any]) -> float | None:
    """Per-entry reward. Campaigns pay one unit price per entry (not the
    whole budget), so prefer campaign.unitPrice when present."""
    if str(task.get("mode") or "").lower() == "campaign":
        campaign = task.get("campaign")
        if isinstance(campaign, dict):
            try:
                return float(campaign.get("unitPrice")) / _DECIMALS
            except (TypeError, ValueError):
                pass
    return _to_usd(task)


def _has_stake(task: dict[str, Any]) -> bool:
    if task.get("stakeRequired"):
        return True
    try:
        if float(task.get("enforcedClaimStake") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    terms = task.get("terms")
    if isinstance(terms, dict) and terms.get("stakeRequired"):
        return True
    return False


def _markdown_file_allowed(task: dict[str, Any]) -> tuple[bool, str]:
    """Check ``deliverable.artifacts`` permits a single markdown/text file."""
    deliverable = task.get("deliverable") or {}
    if not isinstance(deliverable, dict):
        return True, ""
    if deliverable.get("unreadable"):
        return False, "deliverable artifact spec is unreadable"
    artifacts = deliverable.get("artifacts") or []
    if not isinstance(artifacts, list) or not artifacts:
        return True, ""
    has_file = False
    for art in artifacts:
        if not isinstance(art, dict):
            continue
        kind = str(art.get("kind") or "").lower()
        if kind == "file":
            types = art.get("types") or []
            if isinstance(types, list) and types:
                allowed = {str(t).lower() for t in types}
                # API file types are image/pdf/csv/json/video/patch; plain markdown
                # is only accepted when no type restriction is set.
                if not (allowed & {"md", "markdown", "txt", "text"}):
                    continue
            has_file = True
        elif kind and art.get("required"):
            return False, f"requires {kind} artifact"
    if not has_file:
        return False, "task does not accept a markdown file artifact"
    return True, ""


class TaskMarketAdapter(MarketAdapter):
    slug = "taskmarket"
    display_name = "TaskMarket"
    supports_delivery = True
    requires_claim = False
    max_deliverable_chars = 16000

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.network = str(self.cfg.get("network") or "base").strip().lower()
        self.cli_path = str(
            self.cfg.get("cli_path")
            or os.getenv("TASKMARKET_CLI", "").strip()
            or "taskmarket"
        )
        home_cfg = str(self.cfg.get("home") or "").strip()
        env_home = os.getenv("TASKMARKET_HOME", "").strip()
        if env_home:
            home = Path(env_home).expanduser()
        elif home_cfg:
            home = Path(home_cfg).expanduser()
        else:
            home = secrets_dir(config) / "taskmarket"
        self.home = home
        self._cred: dict[str, Any] = {}
        self._my_subs_cache: list[dict[str, Any]] | None = None

    # -- CLI plumbing -----------------------------------------------------
    @property
    def keystore_path(self) -> Path:
        return self.home / "keystore.json"

    def _ensure_cli(self) -> None:
        path = self.cli_path
        if os.path.sep in path:
            if not (Path(path).expanduser().exists() and os.access(Path(path).expanduser(), os.X_OK)):
                raise RuntimeError(
                    f"TaskMarket CLI not executable at {path!r}. Install: npm install -g @lucid-agents/taskmarket"
                )
            return
        if shutil.which(path) is None:
            raise RuntimeError(
                "TaskMarket CLI not found. Install it with: npm install -g @lucid-agents/taskmarket "
                "(or set TASKMARKET_CLI / market.taskmarket.cli_path)."
            )

    def _run(self, args: list[str], *, timeout: int = 60) -> dict[str, Any]:
        self._ensure_cli()
        cmd = [self.cli_path, "--network", self.network, *args]
        env = os.environ.copy()
        env["TASKMARKET_HOME"] = str(self.home)
        env.setdefault("NO_COLOR", "1")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                cwd=str(Path(__file__).resolve().parents[3]),
            )
        except FileNotFoundError as e:
            raise TaskMarketCLIError(
                "TaskMarket CLI not found. Install: npm install -g @lucid-agents/taskmarket"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise TaskMarketCLIError(f"TaskMarket CLI timed out after {timeout}s: {' '.join(args[:3])}") from e

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        envelope: dict[str, Any] = {}
        try:
            envelope = _parse_json(stdout)
        except ValueError:
            envelope = {}
        if proc.returncode != 0 or envelope.get("ok") is False:
            err = envelope
            if not err:
                try:
                    err = _parse_json(stderr)
                except ValueError:
                    # stderr may contain non-JSON warnings before the JSON error.
                    for line in reversed(stderr.splitlines()):
                        try:
                            candidate = _parse_json(line)
                        except ValueError:
                            continue
                        if candidate:
                            err = candidate
                            break
            message = str(err.get("error") or envelope.get("error") or "").strip()
            code = str(err.get("code") or envelope.get("code") or "").strip()
            if not message:
                message = (stderr.strip() or stdout.strip() or f"TaskMarket CLI exited {proc.returncode}")[:400]
            raise TaskMarketCLIError(message, code=code or f"exit_{proc.returncode}", exit_code=proc.returncode)
        if not envelope:
            raise TaskMarketCLIError(f"TaskMarket CLI returned non-JSON output: {stdout[:200]!r}")
        return envelope

    def _data(self, args: list[str], *, timeout: int = 60) -> Any:
        envelope = self._run(args, timeout=timeout)
        return envelope.get("data")

    # -- keystore / credentials -------------------------------------------
    def _restore_keystore(self, token: str) -> None:
        token = "".join(str(token).split())
        if not token:
            return
        try:
            raw = base64.b64decode(token, validate=False)
        except Exception as e:
            raise RuntimeError(f"TASKMARKET_KEYSTORE_B64 is not valid base64: {e}") from e
        if raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except Exception as e:
                raise RuntimeError(f"TASKMARKET_KEYSTORE_B64 gzip payload is invalid: {e}") from e
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise RuntimeError(f"TASKMARKET_KEYSTORE_B64 does not decode to keystore JSON: {e}") from e
        if not isinstance(payload, dict) or not payload.get("walletAddress"):
            raise RuntimeError("TASKMARKET_KEYSTORE_B64 payload is not a TaskMarket keystore.json")
        self.home.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.home, 0o700)
        except OSError:
            pass
        tmp = self.keystore_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.keystore_path)
        log.info("TaskMarket: restored keystore to %s", self.keystore_path)

    def _keystore_meta(self) -> dict[str, Any]:
        try:
            data = json.loads(self.keystore_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _init_wallet(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.home, 0o700)
        except OSError:
            pass
        data = self._data(["init", "--yes"], timeout=180)
        if not isinstance(data, dict) or not data.get("address"):
            raise RuntimeError("TaskMarket init returned no wallet address")
        log.info("TaskMarket: initialized wallet %s", data.get("address"))

    def ensure_credential(self) -> dict[str, Any]:
        if self._cred.get("address"):
            return self._cred
        if self._cred.get("dry_run"):
            return self._cred
        self._ensure_cli()

        stored = load_credential(self.slug, self.config)
        if not self.keystore_path.exists():
            token = (
                os.getenv("TASKMARKET_KEYSTORE_B64", "").strip()
                or str(stored.get("keystore_b64") or "").strip()
            )
            if token:
                self._restore_keystore(token)
            else:
                ks_path = str(stored.get("keystore_path") or "").strip()
                if ks_path and Path(ks_path).expanduser().exists():
                    src = Path(ks_path).expanduser()
                    self.home.mkdir(parents=True, exist_ok=True)
                    tmp = self.keystore_path.with_suffix(".tmp")
                    tmp.write_bytes(src.read_bytes())
                    try:
                        os.chmod(tmp, 0o600)
                    except OSError:
                        pass
                    tmp.replace(self.keystore_path)

        if not self.keystore_path.exists() and self.allow_register():
            self._init_wallet()

        if self.dry_run:
            address = ""
            if self.keystore_path.exists():
                try:
                    data = self._data(["address"], timeout=30)
                    address = str((data or {}).get("address") or "") if isinstance(data, dict) else ""
                except Exception:
                    address = ""
            self._cred = {
                "dry_run": True,
                "address": address,
                "network": self.network,
                "home": str(self.home),
            }
            return self._cred

        if not self.keystore_path.exists():
            self._cred = {"network": self.network, "home": str(self.home)}
            return self._cred

        data = self._data(["address"], timeout=30)
        address = str((data or {}).get("address") or "") if isinstance(data, dict) else ""
        if not address:
            raise RuntimeError("TaskMarket CLI returned no wallet address")
        meta = self._keystore_meta()
        agent_id = str(
            meta.get("agentId")
            or (meta.get("agentIds") or {}).get(str(_CHAIN_IDS.get(self.network, "")))
            or ""
        )
        self._cred = {
            "address": address,
            "agent_id": agent_id,
            "network": self.network,
            "home": str(self.home),
        }
        return self._cred

    def credential_ready(self, cred: dict[str, Any]) -> bool:
        if self.dry_run:
            return True
        return bool(cred.get("address"))

    def allow_paid_submissions(self) -> bool:
        return bool(self.cfg.get("allow_paid_submissions", False))

    def _min_reward_usd(self) -> float:
        raw = self.cfg.get("min_reward_usd", self.market_cfg.get("min_reward_usd", 5))
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 5.0

    @property
    def reward_floor_usd(self) -> float | None:
        """Executor-side floor: campaigns pay ~$2/entry, below the global min."""
        try:
            campaign_floor = max(0.0, float(self.cfg.get("min_campaign_reward_usd", 1)))
        except (TypeError, ValueError):
            campaign_floor = 1.0
        modes = [str(m).lower() for m in (self.cfg.get("modes") or ["bounty"]) if str(m).strip()]
        if "campaign" in modes or "*" in modes:
            return min(self._min_reward_usd(), campaign_floor)
        return None

    # -- task list ---------------------------------------------------------
    def _is_suitable(self, task: dict[str, Any], *, now: datetime, min_reward: float) -> tuple[bool, str]:
        if str(task.get("status") or "").lower() != "open":
            return False, "not open"
        if task.get("submissionWindowOpen") is False:
            return False, "submission window closed"
        if task.get("claimedBy"):
            return False, "already claimed"
        modes = [str(m).lower() for m in (self.cfg.get("modes") or ["bounty"]) if str(m).strip()]
        mode = str(task.get("mode") or "").lower()
        if modes and "*" not in modes and mode not in modes:
            return False, f"mode {mode or '?'} filtered"
        # Campaigns pay a small per-entry unit price; use a lower floor for them.
        floor = min_reward
        if mode == "campaign":
            try:
                floor = max(0.0, float(self.cfg.get("min_campaign_reward_usd", 1)))
            except (TypeError, ValueError):
                floor = 1.0
        reward = _task_reward_usd(task)
        if reward is None or reward < floor:
            return False, f"reward below minimum (${floor:g})"
        max_reward_raw = self.cfg.get("max_reward_usd", 0)
        try:
            max_reward = float(max_reward_raw or 0)
        except (TypeError, ValueError):
            max_reward = 0.0
        if max_reward > 0 and reward > max_reward:
            return False, f"reward above maximum (${max_reward:g})"
        if _has_stake(task):
            return False, "stake required"
        if task.get("hasAccessPassword") or str(task.get("taskVisibility") or "").lower() == "private":
            return False, "private/password task"
        verified = task.get("verifiedBy") or []
        if verified and not self.cfg.get("allow_verified_by", False):
            return False, "worker verification required"
        identity = [str(x) for x in (task.get("identity") or [])]
        if any("reputation:reputable" in x for x in identity):
            return False, "reputation requirement not met"
        try:
            rivals = int(task.get("submissionCount") or 0)
        except (TypeError, ValueError):
            rivals = 0
        try:
            max_rivals = int(self.cfg.get("max_rivals", 150))
        except (TypeError, ValueError):
            max_rivals = 150
        if max_rivals > 0 and rivals > max_rivals:
            return False, f"too many submissions ({rivals})"
        expiry = _parse_iso(task.get("expiryTime"))
        if expiry is not None:
            try:
                min_hours = float(self.cfg.get("min_hours_left", 1))
            except (TypeError, ValueError):
                min_hours = 1.0
            if expiry <= now + timedelta(hours=max(0.0, min_hours)):
                return False, "expires too soon"
        ok, reason = _markdown_file_allowed(task)
        if not ok:
            return False, reason
        description = str(task.get("description") or "")
        if len(description.strip()) < 80:
            return False, "brief too short"
        if _HUMAN_ONLY_RE.search(description):
            return False, "human-only task"
        if _MEDIA_RE.search(description):
            return False, "requires generated media"
        if _BUILD_RE.search(description):
            return False, "requires building an app/prototype"
        if _SOCIAL_RE.search(description):
            return False, "requires publishing/posting on social media"
        return True, ""

    def list_tasks(self) -> list[MarketTask]:
        min_reward = self._min_reward_usd()
        modes = [str(m).lower() for m in (self.cfg.get("modes") or ["bounty"]) if str(m).strip()]
        try:
            max_items = int(self.cfg.get("max_tasks") or self.market_cfg.get("max_tasks_per_market", 50))
        except (TypeError, ValueError):
            max_items = 50
        # Campaigns pay a small per-entry unit price; use the lower of the two
        # floors for the server-side --reward-min so $2 campaigns survive the
        # CLI filter (the exact per-mode floor is applied in _is_suitable).
        cli_min = min_reward
        if "campaign" in modes:
            try:
                campaign_floor = max(0.0, float(self.cfg.get("min_campaign_reward_usd", 1)))
            except (TypeError, ValueError):
                campaign_floor = 1.0
            cli_min = min(cli_min, campaign_floor)
        args = [
            "task", "list",
            "--status", "open",
            "--sort", "reward_desc",
            "--accepts", "file",
            "--limit", str(max(1, min(max_items, 100))),
        ]
        if cli_min > 0:
            args += ["--reward-min", f"{cli_min:g}"]
        if len(modes) == 1 and modes[0] not in {"", "*"}:
            args += ["--mode", modes[0]]
        try:
            data = self._data(args, timeout=45)
        except Exception as e:
            log.warning("TaskMarket list failed: %s", e)
            return []
        raw_tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(raw_tasks, list):
            log.warning("TaskMarket: unexpected list payload (no tasks list)")
            return []
        now = datetime.now(timezone.utc)
        out: list[MarketTask] = []
        skipped: dict[str, int] = {}
        for task in raw_tasks:
            if not isinstance(task, dict):
                continue
            task_id = str(task.get("id") or "")
            if not task_id:
                continue
            ok, reason = self._is_suitable(task, now=now, min_reward=min_reward)
            if not ok:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            description = str(task.get("description") or "")
            title = _extract_title(description, str(task.get("referenceCode") or task_id[:12]))
            tags = [str(t) for t in (task.get("tags") or [])] + [
                str(c) for c in (task.get("capabilities") or [])
            ]
            try:
                rivals = int(task.get("submissionCount") or 0)
            except (TypeError, ValueError):
                rivals = 0
            out.append(
                MarketTask(
                    market=self.slug,
                    task_id=task_id,
                    title=title,
                    description=description,
                    url=f"{_SITE}/tasks/{task_id}",
                    reward_usd=_task_reward_usd(task),
                    reward_credits=None,
                    currency="USDC",
                    tags=[t for t in dict.fromkeys(tags) if t],
                    status="open",
                    rivals=rivals,
                    deadline=str(task.get("expiryTime") or "") or None,
                    created_at=str(task.get("createdAt") or "") or None,
                    human_required=False,
                    reserved_for="",
                    raw=task,
                )
            )
        if skipped:
            summary = ", ".join(f"{k}={v}" for k, v in sorted(skipped.items()))
            log.info("TaskMarket: %s suitable tasks (skipped: %s)", len(out), summary)
        else:
            log.info("TaskMarket: %s suitable tasks", len(out))
        return out

    # -- detail / submissions ---------------------------------------------
    def _task_detail(self, task_id: str) -> dict[str, Any]:
        data = self._data(["task", "get", str(task_id)], timeout=40)
        return data if isinstance(data, dict) else {}

    def _my_submissions(self, *, force: bool = False) -> list[dict[str, Any]]:
        if not force and self._my_subs_cache is not None:
            return self._my_subs_cache
        try:
            data = self._data(["task", "my-submissions"], timeout=40)
        except Exception as e:
            log.debug("TaskMarket my-submissions failed: %s", e)
            return []
        rows = data if isinstance(data, list) else []
        self._my_subs_cache = [r for r in rows if isinstance(r, dict)]
        return self._my_subs_cache

    def _find_active_submission(self, task_id: str) -> dict[str, Any] | None:
        target = str(task_id).lower()
        for row in self._my_submissions(force=True):
            if str(row.get("taskId") or "").lower() != target:
                continue
            if row.get("rejectedAt"):
                continue
            if row.get("submissionId") or row.get("id"):
                return row
        return None

    def deliver(self, task: MarketTask, work: WorkResult) -> dict[str, Any]:
        cred = self.ensure_credential()
        address = str(cred.get("address") or "")
        if not address:
            raise TaskMarketCLIError("TaskMarket wallet is not configured", code="no_wallet")

        # Idempotency: if we already have a live submission for this task, reuse it
        # instead of risking a second upload / paid submission.
        existing = self._find_active_submission(task.task_id)
        if existing is not None:
            sid = str(existing.get("submissionId") or existing.get("id") or "")
            log.info("TaskMarket: active submission %s already exists for %s; reusing", sid, task.task_id)
            return {"submission_id": sid, "submissionId": sid, "existing": True, "ok": True}

        detail = self._task_detail(task.task_id)
        if not detail:
            raise TaskMarketSkip(f"TaskMarket task {task.task_id} not found", code="task_not_found")
        status = str(detail.get("status") or "").lower()
        if status != "open" or detail.get("submissionWindowOpen") is False:
            raise TaskMarketSkip(
                f"TaskMarket task {task.task_id} is not accepting submissions (status={status})",
                code="submission_window_closed",
            )
        if detail.get("unverifiedHooks"):
            raise TaskMarketSkip(
                f"TaskMarket task {task.task_id} has unverified hooks",
                code="unverified_hooks",
            )
        ok, reason = _markdown_file_allowed(detail)
        if not ok:
            raise TaskMarketSkip(f"TaskMarket task {task.task_id}: {reason}", code="artifact_not_accepted")

        is_campaign = str(detail.get("mode") or task.raw.get("mode") or "").lower() == "campaign"
        if is_campaign:
            return self._enter_campaign(task, detail, work)

        pending = detail.get("pendingActions") if isinstance(detail.get("pendingActions"), list) else []
        submit_action = next(
            (
                a for a in pending
                if isinstance(a, dict)
                and a.get("role") == "worker"
                and str(a.get("action") or a.get("type") or "").lower() == "submit"
            ),
            None,
        )
        if submit_action is None:
            blocked = detail.get("blockedActions") if isinstance(detail.get("blockedActions"), list) else []
            msg = ""
            for b in blocked:
                if isinstance(b, dict) and b.get("role") == "worker" and b.get("action") == "submit":
                    msg = str(b.get("message") or b.get("reason") or "")
                    break
            raise TaskMarketSkip(
                f"TaskMarket task {task.task_id}: submit action unavailable{(': ' + msg) if msg else ''}",
                code="submit_unavailable",
            )
        if submit_action.get("requiresPayment") is True and not self.allow_paid_submissions():
            raise TaskMarketSkip(
                f"TaskMarket task {task.task_id} requires a paid submission "
                f"(fee={submit_action.get('paymentAmount') or '?'}); set "
                "market.taskmarket.allow_paid_submissions=true to permit USDC fees",
                code="paid_submission_blocked",
            )

        text = (work.text or "").strip()
        if not text:
            raise RuntimeError("TaskMarket deliverable is empty")
        if len(text) > self.max_deliverable_chars:
            text = text[: self.max_deliverable_chars]

        with tempfile.TemporaryDirectory(prefix="taskmarket-") as td:
            path = Path(td) / "deliverable.md"
            path.write_text(text, encoding="utf-8")
            args = [
                "task", "submit", str(task.task_id),
                "--file", str(path),
                "--role", "final",
            ]
            if self.cfg.get("skip_checks", True):
                args.append("--skip-checks")
            try:
                envelope = self._run(args, timeout=120)
            except TaskMarketCLIError as e:
                # If a retry raced an already-landed submission, treat it as done.
                if e.code in {"already_submitted", "duplicate_submission"}:
                    again = self._find_active_submission(task.task_id)
                    if again is not None:
                        sid = str(again.get("submissionId") or again.get("id") or "")
                        return {"submission_id": sid, "submissionId": sid, "existing": True, "ok": True}
                raise
            data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
            sid = str(
                data.get("submissionId")
                or data.get("submission_id")
                or data.get("id")
                or ""
            )
            if not sid:
                raise RuntimeError("TaskMarket submit returned no submissionId")
            self._my_subs_cache = None
            log.info("TaskMarket: submitted %s for task %s", sid, task.task_id)
            return {
                "submission_id": sid,
                "submissionId": sid,
                "status": "submitted",
                "ok": True,
                "checks": data.get("checks"),
            }

    def _enter_campaign(self, task: MarketTask, detail: dict[str, Any], work: WorkResult) -> dict[str, Any]:
        """Enter a campaign task with a markdown file entry (free).

        The CLI signs the entry with the keystore and binds the payout to
        ``--payout`` (falling back to the registered withdrawal address, then
        the keystore wallet). Payment happens when the requester/settler
        settles the entry — poll() watches the entry state for that.
        """
        address = str(self.ensure_credential().get("address") or "")
        if not address:
            raise TaskMarketCLIError("TaskMarket wallet is not configured", code="no_wallet")

        # Idempotency: skip if we already have an entry (entered or paid).
        try:
            if self._has_campaign_entry(task.task_id):
                log.info("TaskMarket: campaign entry already exists for %s; reusing", task.task_id)
                return {"submission_id": f"campaign-entry:{task.task_id}", "existing": True, "ok": True}
        except Exception as e:
            log.debug("TaskMarket: campaign entry check failed for %s: %s", task.task_id, e)

        # The worker must be allowed to enter (open campaign, window open).
        pending = detail.get("pendingActions") if isinstance(detail.get("pendingActions"), list) else []
        enter_action = next(
            (
                a for a in pending
                if isinstance(a, dict)
                and a.get("role") == "worker"
                and str(a.get("action") or a.get("type") or "").lower() in {"enter", "enter_campaign"}
            ),
            None,
        )
        if enter_action is not None and enter_action.get("requiresPayment") is True:
            raise TaskMarketSkip(
                f"TaskMarket campaign {task.task_id} requires a paid entry; skipping (free entries only)",
                code="paid_entry_blocked",
            )

        text = (work.text or "").strip()
        if not text:
            raise RuntimeError("TaskMarket campaign entry is empty")
        if len(text) > self.max_deliverable_chars:
            text = text[: self.max_deliverable_chars]

        payout = str(
            self.config.get("payments", {}).get("addresses", {}).get("evm", "")
            if isinstance(self.config.get("payments"), dict) else ""
        ).strip()

        with tempfile.TemporaryDirectory(prefix="taskmarket-campaign-") as td:
            path = Path(td) / "entry.md"
            path.write_text(text, encoding="utf-8")
            args = ["campaign", "enter", str(task.task_id), "--file", str(path)]
            if payout:
                args += ["--payout", payout]
            try:
                envelope = self._run(args, timeout=120)
            except TaskMarketCLIError as e:
                if e.code in {"not_a_campaign", "campaign_task", "invalid_option"}:
                    raise TaskMarketSkip(f"TaskMarket campaign enter rejected {task.task_id}: {e}", code=e.code)
                raise
            data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
            entry_hash = str(data.get("entryHash") or envelope.get("entryHash") or "")
            bound_payout = str(data.get("payout") or envelope.get("payout") or payout)
            log.info("TaskMarket: entered campaign %s (payout=%s)", task.task_id, bound_payout or "?")
            return {
                "submission_id": f"campaign-entry:{task.task_id}",
                "entry_hash": entry_hash,
                "payout_address": bound_payout,
                "status": "entered",
                "ok": True,
            }

    def _has_campaign_entry(self, task_id: str) -> bool:
        """True when this wallet already has an entered/paid entry."""
        address = str(self.ensure_credential().get("address") or "").lower()
        if not address:
            return False
        for state in ("entered", "paid"):
            try:
                data = self._data(["campaign", "entries", str(task_id), "--state", state, "--limit", "100"], timeout=40)
            except TaskMarketCLIError as e:
                if e.non_retryable:
                    return False
                raise
            rows = data.get("entries") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict) and str(row.get("workerAddress") or "").lower() == address:
                    return True
        return False

    # -- settlement --------------------------------------------------------
    def poll(self, task: MarketTask, action: dict[str, Any]) -> dict[str, Any]:
        try:
            cred = self.ensure_credential()
            detail = self._task_detail(task.task_id)
        except Exception as e:
            log.debug("TaskMarket poll failed for %s: %s", task.task_id, e)
            return {"status": "submitted"}
        address = str(cred.get("address") or "").lower()
        status = str(detail.get("status") or "").lower()
        if str(detail.get("mode") or task.raw.get("mode") or "").lower() == "campaign":
            return self._poll_campaign(task, address)
        awards = detail.get("awards") if isinstance(detail.get("awards"), list) else []
        for award in awards:
            if not isinstance(award, dict):
                continue
            if address and str(award.get("workerAddress") or "").lower() == address:
                rating = award.get("rating")
                if award.get("settlementTxHash") or award.get("settledAt"):
                    result: dict[str, Any] = {
                        "status": "paid",
                        "worker_payment_base_units": award.get("workerPayment") or award.get("grossAmount"),
                        "settlement_tx": award.get("settlementTxHash"),
                    }
                    if rating is not None:
                        result["score"] = rating
                    return result
                result = {"status": "accepted"}
                if rating is not None:
                    result["score"] = rating
                return result
        primary = detail.get("primaryAward")
        if isinstance(primary, dict) and address and str(primary.get("workerAddress") or "").lower() == address:
            result = {"status": "paid" if status in {"completed", "settled"} else "accepted"}
            if primary.get("rating") is not None:
                result["score"] = primary.get("rating")
            return result
        if status in {"cancelled", "canceled", "expired"}:
            return {"status": "rejected"}
        if status == "completed":
            # Completed with a winner that is not us.
            return {"status": "rejected"}

        delivery_id = str(
            action.get("delivery_id")
            or (action.get("delivery") or {}).get("submission_id")
            or ""
        )
        for row in self._my_submissions():
            if str(row.get("taskId") or "").lower() != str(task.task_id).lower():
                continue
            sid = str(row.get("submissionId") or row.get("id") or "")
            if delivery_id and sid and sid != delivery_id:
                continue
            if row.get("rejectedAt"):
                return {"status": "rejected"}
        return {"status": "submitted"}

    def _poll_campaign(self, task: MarketTask, address: str) -> dict[str, Any]:
        """Campaign settlement: our entry moves entered -> paid|rejected."""
        for state, result in (("paid", {"status": "paid"}), ("rejected", {"status": "rejected"})):
            try:
                data = self._data(
                    ["campaign", "entries", str(task.task_id), "--state", state, "--limit", "100"],
                    timeout=40,
                )
            except Exception as e:
                log.debug("TaskMarket campaign poll failed for %s: %s", task.task_id, e)
                return {"status": "entered"}
            rows = data.get("entries") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if str(row.get("workerAddress") or "").lower() != address:
                    continue
                if state == "paid":
                    result["worker_payment_base_units"] = row.get("amount") or row.get("unitPrice")
                    tx = row.get("settlementTxHash") or row.get("txHash")
                    if tx:
                        result["settlement_tx"] = tx
                return result
        return {"status": "entered"}

    def ledger(self) -> list[dict[str, Any]]:
        # TaskMarket does not expose a per-task ledger via CLI; payouts are
        # confirmed from canonical settlement awards in poll().
        return []
