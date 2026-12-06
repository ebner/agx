"""``agx memory enable honcho`` — wire a Hermes agent to the project's Honcho.

The server is ``agx honcho`` (one per VM, ``honcho_cmd``). This module gives
one agent (default profile) its own workspace and installs the Hermes plugin
that talks to it. Design: ``.claude``-independent summary in AGENTS.md
("Honcho" pitfall); user docs: https://ebner.github.io/agx/how-to/honcho/

Load-bearing rules:

- **Ordered switch, one restart.** An installed but unselected plugin does
  nothing (verified: zero requests). So the plugin is installed pinned to an
  exact commit (``--ref``; Hermes' live catalog otherwise decides), its
  ``honcho.json`` block is written completely, access is verified from a
  separate process, and only then ``memory.provider: honcho`` is written in
  ONE atomic config write, followed by one restart. ``disable`` reverses the
  order: the provider goes back first (Hermes lazily reinstalls a selected
  plugin that is missing, so never leave it selected without the plugin).
- **The key never leaves the VM.** It is minted inside honcho-api and piped
  straight into the agent's writer; it never reaches the host process, argv,
  journals, logs or output. agx keeps no copy.
- **Registry** (``.memory-state/.honcho/registry.json``, fail-closed, no
  keys): workspace id per agent, fixed at the first enable. The per-agent
  memory record flips to ``honcho`` only at the commit.
- Plugin 1.3.0 fixes the privacy behaviour itself: every peer observes only
  itself and automatic recall is about the speaker; its tools still reach
  every peer of the workspace. agx writes no observation settings.
"""

from __future__ import annotations

import json
import re
import secrets as secrets_mod
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agx_cli import compose_runner, hermes_config, honcho_cmd, mp, secretfile, ui
from agx_cli.agents_cmd import service_name
from agx_cli.config import AgentsConfig
from agx_cli.errors import RuntimeFailure, UserError
from agx_cli.journal import JOURNAL_DIR_NAME, Journal
from agx_cli.ops import RUNTIME_GID, RUNTIME_UID, _compose_exec_in_vm_argv

NAME: Final = "honcho"
TIER: Final = "server"
SUMMARY: Final = (
    "Honcho memory server (`agx honcho`): per-person memory and recall, one workspace per agent"
)

PLUGIN_REPO: Final = "https://github.com/plastic-labs/honcho"
PLUGIN_SHA: Final = "b36280b3f83aa12b53b81b04dd66c95a4e7a2143"
PLUGIN_VERSION: Final = "1.3.0"
BASE_URL: Final = "http://honcho-api:8000"
LANGUAGE_INSTRUCTIONS: Final = "Always write in English."
CARD_INSTRUCTIONS: Final = "Write every card entry in English."

ENABLE_OP: Final = "memory-honcho-enable"
DISABLE_OP: Final = "memory-honcho-disable"
ENABLE_PHASES: Final = ["reserved", "workspace", "installed", "configured", "verified", "selected"]
DISABLE_PHASES: Final = ["deselected", "unconfigured", "restarted", "purged"]

_PEER_RE: Final = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_WS_RE: Final = re.compile(r"^agx-[0-9a-f]{12}$")
_AGENT_PY: Final = "/opt/hermes/.venv/bin/python"
_HONCHO_JSON: Final = "/opt/data/honcho.json"


# ---------------------------------------------------------------- registry


def registry_path(cfg: AgentsConfig) -> Path:
    # leading dot: never an agent name (agent records are .memory-state/<name>.json)
    return cfg.paths.host_data_dir / ".memory-state" / ".honcho" / "registry.json"


def read_registry(cfg: AgentsConfig) -> dict[str, Any]:
    """``{"version": 1, "workspaces": {id: entry}}``; fail closed."""
    data = secretfile.read_private_json(registry_path(cfg))
    if data is None:
        return {"version": 1, "workspaces": {}}
    if data.get("version") != 1 or not isinstance(data.get("workspaces"), dict):
        raise UserError(f"{registry_path(cfg)} has an unknown format; refusing to use it")
    return data


def write_registry(cfg: AgentsConfig, reg: dict[str, Any]) -> None:
    secretfile.ensure_private_dir(registry_path(cfg).parent)
    secretfile.write_private_json(registry_path(cfg), reg)


def entry_for(reg: dict[str, Any], agent: str) -> tuple[str, dict[str, Any]] | None:
    """The agent's live (not tombstoned/purged) workspace entry."""
    for ws, e in reg["workspaces"].items():
        if e.get("agent") == agent and e.get("status") in ("pending", "enabled", "detached"):
            return ws, e
    return None


def connected_agents(cfg: AgentsConfig) -> list[str]:
    """Agents whose workspace is enabled or mid-enable (stack guards)."""
    reg = read_registry(cfg)
    return sorted(
        str(e["agent"])
        for e in reg["workspaces"].values()
        if e.get("status") in ("pending", "enabled")
    )


def _set_entry(cfg: AgentsConfig, ws: str, **fields: Any) -> dict[str, Any]:
    reg = read_registry(cfg)
    entry = reg["workspaces"].setdefault(ws, {})
    entry.update(fields)
    entry["updated_at"] = datetime.now(UTC).isoformat()
    write_registry(cfg, reg)
    return dict(entry)


# ---------------------------------------------------------------- journals


def memory_journals(cfg: AgentsConfig, agent: str | None = None) -> list[Journal]:
    """Pending enable/disable journals (all agents, or one); unreadable = error."""
    d = cfg.paths.host_data_dir / JOURNAL_DIR_NAME
    out: list[Journal] = []
    if not d.is_dir():
        return out
    for op in (ENABLE_OP, DISABLE_OP):
        for p in sorted(d.glob(f"{op}-*.json")):
            try:
                j = Journal.load(p)
            except (ValueError, KeyError, TypeError, OSError) as e:
                raise UserError(
                    f"the journal {p} is unreadable ({type(e).__name__}); agx won't guess what the "
                    "interrupted memory operation did. Check `agx memory status`, then move it away."
                ) from e
            if j.op == op and (agent is None or j.name == agent):
                out.append(j)
    return out


# ---------------------------------------------------------------- VM primitives (patched in tests)


def _agent(
    cfg: AgentsConfig, agent: str, *cmd: str, stdin: bytes | None = None, root: bool = False
) -> mp.MpResult:
    argv = _compose_exec_in_vm_argv(
        cfg, service_name(agent, "hermes"), *cmd, no_tty=True, as_root=root
    )
    if stdin is not None:
        return mp.exec_in_vm_with_stdin(cfg.vm.name, *argv, input_bytes=stdin, check=False)
    return mp.exec_in_vm(cfg.vm.name, *argv, check=False)


def _api(cfg: AgentsConfig, script: str) -> mp.MpResult:
    """Run a Python script inside honcho-api (admin and workspace tokens are
    minted there and never leave the container)."""
    return honcho_cmd._compose_stdin(
        cfg,
        script.encode("utf-8"),
        "exec",
        "-T",
        "-w",
        "/app",
        "-e",
        "PYTHONPATH=/app",
        "honcho-api",
        "/app/.venv/bin/python",
        "-",
    )


def _pipe_key(cfg: AgentsConfig, agent: str, ws: str, writer_args: str) -> mp.MpResult:
    """Mint the workspace key in honcho-api and pipe it into the agent's
    honcho.json writer, in ONE VM-side pipeline: the key never reaches the
    host process."""
    base = " ".join(shlex.quote(a) for a in compose_runner._base_argv(cfg))
    mint = f"from src.security import JWTParams, create_jwt; print(create_jwt(JWTParams(w={ws!r})))"
    svc = service_name(agent, "hermes")
    script = (
        "set -euo pipefail; "
        f"{base} exec -T -w /app -e PYTHONPATH=/app honcho-api /app/.venv/bin/python "
        f"-c {shlex.quote(mint)} < /dev/null | "
        f"{base} exec -T --user {RUNTIME_UID}:{RUNTIME_GID} {svc} {_AGENT_PY} "
        f"-c {shlex.quote(HONCHO_JSON_WRITER)} {shlex.quote(writer_args)}"
    )
    return mp.exec_bash(cfg.vm.name, script, check=False, timeout=300)


def _marker(res: mp.MpResult, tag: str) -> Any:
    m = re.search(rf"^{tag}:(.*)$", res.stdout or "", re.M)
    if not m:
        detail = honcho_cmd.redact((res.stderr or "").strip()).splitlines()[-2:]
        raise RuntimeFailure(f"{tag.lower()} did not answer: {' | '.join(detail) or 'no output'}")
    try:
        return json.loads(m.group(1))
    except ValueError as e:
        raise RuntimeFailure(f"unparseable {tag.lower()} answer") from e


# ---------------------------------------------------------------- in-container scripts

# Inspect the agent (never prints a key): provider (strict), honcho.json state,
# plugin provenance, HONCHO_* env names, installer capabilities.
AGENT_INSPECT: Final = r"""
import json, os, re, subprocess
out = {}
def load_yaml(text):
    try:
        import yaml
        return yaml.safe_load(text)
    except ImportError:
        from ruamel.yaml import YAML
        return YAML(typ="safe").load(text)
try:
    doc = load_yaml(open("/opt/data/config.yaml").read()) or {}
    if not isinstance(doc, dict):
        raise ValueError("not a mapping")
    out["provider"] = ((doc.get("memory") or {}).get("provider")) or None
except Exception as e:
    out["provider_error"] = type(e).__name__
p = "/opt/data/honcho.json"
if os.path.exists(p):
    try:
        d = json.load(open(p))
        block = ((d.get("hosts") or {}).get("hermes")) if isinstance(d, dict) else None
        out["honcho_json"] = {"block": isinstance(block, dict),
                              "workspace": (block or {}).get("workspace") if isinstance(block, dict) else None}
    except Exception:
        out["honcho_json"] = {"malformed": True}
out["other_config"] = os.path.exists("/opt/data/.honcho/config.json")
meta = "/opt/data/plugins/honcho/.hermes-catalog.json"
if os.path.isdir("/opt/data/plugins/honcho"):
    try:
        out["plugin_sha"] = json.load(open(meta)).get("sha")
    except Exception:
        out["plugin_sha"] = None
    try:
        out["plugin_version"] = re.search(r"^version:\s*(\S+)", open("/opt/data/plugins/honcho/plugin.yaml").read(), re.M).group(1)
    except Exception:
        out["plugin_version"] = None
out["other_honcho_plugin"] = os.path.isdir("/opt/data/plugins/hermes-honcho-plugin")
out["env"] = sorted(k for k in os.environ if k.startswith("HONCHO_") or k == "HERMES_HONCHO_HOST")
h = subprocess.run(["hermes", "plugins", "install", "--help"], capture_output=True, text=True)
out["installer_ok"] = "--ref" in h.stdout and "--no-enable" in h.stdout
print("AGX_INSPECT:" + json.dumps(out))
"""

# honcho.json writer. argv[1] = JSON params; stdin = the key (mode write).
# Atomic: same-dir O_EXCL temp, 0600, fsync file + dir, rename. Keeps every
# key it doesn't manage; keeps a before-image of the hermes block for rollback.
HONCHO_JSON_WRITER: Final = r"""
import json, os, sys
P = json.loads(sys.argv[1])
path, bk = "/opt/data/honcho.json", "/opt/data/.agx-honcho-before.json"
def write(p, data):
    tmp = "%s.agx.%d" % (p, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (json.dumps(data, indent=2) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, p)
    dfd = os.open(os.path.dirname(p), os.O_RDONLY)
    os.fsync(dfd); os.close(dfd)
try:
    d = json.load(open(path))
except FileNotFoundError:
    d = {}
except ValueError:
    print("AGX_HJ:" + json.dumps({"error": "malformed"})); sys.exit(0)
if not isinstance(d, dict) or not isinstance(d.get("hosts", {}), dict):
    print("AGX_HJ:" + json.dumps({"error": "malformed"})); sys.exit(0)
hosts = d.setdefault("hosts", {})
cur = hosts.get("hermes")
if P["mode"] == "write":
    key = sys.stdin.read().strip()
    if not key.startswith("eyJ"):
        print("AGX_HJ:" + json.dumps({"error": "no key"})); sys.exit(0)
    if not os.path.exists(bk):
        write(bk, {"had_block": cur is not None, "block": cur})
    block = dict(cur) if isinstance(cur, dict) and cur.get("workspace") == P["workspace"] else {}
    block.update({"schemaVersion": 2, "apiKey": key, "baseUrl": P["base_url"], "workspace": P["workspace"],
                  "aiPeer": P["ai_peer"], "peerName": P["peer_name"], "enabled": True})
    hosts["hermes"] = block
    write(path, d)
else:
    before = json.load(open(bk)) if os.path.exists(bk) else {"had_block": False}
    if isinstance(cur, dict) and cur.get("workspace") not in (None, P["workspace"]):
        print("AGX_HJ:" + json.dumps({"error": "foreign block"})); sys.exit(0)
    if before.get("had_block") and before.get("block") is not None:
        hosts["hermes"] = before["block"]
    else:
        hosts.pop("hermes", None)
    write(path, d)
    if os.path.exists(bk):
        os.unlink(bk)
print("AGX_HJ:" + json.dumps({"ok": True}))
"""

# From the agent, with the key from honcho.json in-process (never printed):
# own workspace readable, anonymous refused, a foreign workspace refused.
AGENT_VERIFY: Final = r"""
import json, sys, urllib.request, urllib.error
P = json.loads(sys.argv[1])
b = json.load(open("/opt/data/honcho.json"))["hosts"]["hermes"]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def call(ws, tok):
    h = {"Content-Type": "application/json"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    r = urllib.request.Request(b["baseUrl"] + "/v3/workspaces/%s/peers/list" % ws, data=b"{}", headers=h, method="POST")
    try:
        return opener.open(r, timeout=15).status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return type(e).__name__
print("AGX_VERIFY:" + json.dumps({
    "base_url": b.get("baseUrl"), "workspace": b.get("workspace"), "schema": b.get("schemaVersion"),
    "own": call(b["workspace"], b.get("apiKey")), "anonymous": call(b["workspace"], None),
    "foreign": call(P["probe"], b.get("apiKey")),
}))
"""

_API_PRELUDE: Final = r"""
import json, time, urllib.request, urllib.error
from src.security import JWTParams, create_jwt
def call(m, p, body, tok):
    r = urllib.request.Request("http://127.0.0.1:8000" + p, data=None if body is None else json.dumps(body).encode(),
                               method=m, headers={"Content-Type": "application/json", "Authorization": "Bearer " + tok})
    try:
        with urllib.request.urlopen(r, timeout=30) as x:
            return x.status, json.loads(x.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None
def admin():
    import datetime
    return create_jwt(JWTParams(ad=True, exp=datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=10)))
def workspace_exists(ws):
    tok, page = admin(), 1
    while page < 200:
        st, data = call("POST", "/v3/workspaces/list?page=%d&size=100" % page, {}, tok)
        if st != 200:
            raise SystemExit("AGX_ERR:list %s" % st)
        items = data.get("items") or []
        if any(i.get("id") == ws for i in items):
            return True
        if len(items) < 100:
            return False
        page += 1
    return False
"""

# Get-or-create the workspace with its own key and merge the language
# instructions into its configuration (PUT replaces the object, so read first).
API_WORKSPACE: Final = (
    _API_PRELUDE
    + r"""
P = json.loads(__P__)
ws = P["workspace"]
if P.get("must_be_new") and workspace_exists(ws):
    print("AGX_WS:" + json.dumps({"error": "exists"})); raise SystemExit(0)
key = create_jwt(JWTParams(w=ws))
st, w = call("POST", "/v3/workspaces", {"id": ws}, key)
if st not in (200, 201):
    print("AGX_WS:" + json.dumps({"error": "create %s" % st})); raise SystemExit(0)
conf = dict(w.get("configuration") or {})
conf["custom_instructions"] = P["instructions"]
card = dict(conf.get("peer_card") or {})
card["custom_instructions"] = P["card_instructions"]
conf["peer_card"] = card
st, _ = call("PUT", "/v3/workspaces/" + ws, {"configuration": conf}, key)
st2, w2 = call("POST", "/v3/workspaces", {"id": ws}, key)
print("AGX_WS:" + json.dumps({"status": st, "uid": (w2 or {}).get("uid"),
                               "configuration": (w2 or {}).get("configuration")}))
"""
)

API_PROBE_CREATE: Final = (
    _API_PRELUDE
    + r"""
ws = __P__
st, w = call("POST", "/v3/workspaces", {"id": ws}, create_jwt(JWTParams(w=ws)))
print("AGX_PROBE:" + json.dumps({"status": st}))
"""
)

# Delete a workspace: end its sessions first (v3.8.0 refuses with active ones),
# then wait until the admin list no longer shows it.
API_DELETE: Final = (
    _API_PRELUDE
    + r"""
ws = __P__
if not workspace_exists(ws):
    print("AGX_DEL:" + json.dumps({"gone": True})); raise SystemExit(0)
key = create_jwt(JWTParams(w=ws))
for _ in range(60):
    st, page = call("POST", "/v3/workspaces/%s/sessions/list?size=100" % ws, {}, key)
    items = (page or {}).get("items") or []
    if not items:
        break
    for s in items:
        call("DELETE", "/v3/workspaces/%s/sessions/%s" % (ws, s["id"]), None, key)
    time.sleep(2)
st, _ = call("DELETE", "/v3/workspaces/" + ws, None, key)
for _ in range(90):
    if not workspace_exists(ws):
        print("AGX_DEL:" + json.dumps({"gone": True})); raise SystemExit(0)
    time.sleep(2)
print("AGX_DEL:" + json.dumps({"gone": False, "status": st}))
"""
)


def _api_workspace(cfg: AgentsConfig, ws: str, *, must_be_new: bool) -> dict[str, Any]:
    params = {
        "workspace": ws,
        "must_be_new": must_be_new,
        "instructions": LANGUAGE_INSTRUCTIONS,
        "card_instructions": CARD_INSTRUCTIONS,
    }
    out = _marker(_api(cfg, API_WORKSPACE.replace("__P__", repr(json.dumps(params)))), "AGX_WS")
    if out.get("error") == "exists":
        raise UserError(
            f"Honcho already has a workspace {ws!r} that agx didn't create; refusing to adopt it"
        )
    if out.get("error") or out.get("status") != 200 or not out.get("uid"):
        raise RuntimeFailure(f"setting up the Honcho workspace failed ({out})")
    conf = out.get("configuration") or {}
    if conf.get("custom_instructions") != LANGUAGE_INSTRUCTIONS:
        raise RuntimeFailure("Honcho did not store the workspace instructions")
    return dict(out)


def _api_delete_workspace(cfg: AgentsConfig, ws: str) -> None:
    out = _marker(_api(cfg, API_DELETE.replace("__P__", repr(ws))), "AGX_DEL")
    if not out.get("gone"):
        raise RuntimeFailure(f"Honcho did not delete workspace {ws} in time ({out}); run it again")


# ---------------------------------------------------------------- inspection


def inspect_agent(cfg: AgentsConfig, agent: str) -> dict[str, Any]:
    out = _marker(_agent(cfg, agent, _AGENT_PY, "-c", AGENT_INSPECT), "AGX_INSPECT")
    if not isinstance(out, dict):
        raise RuntimeFailure("unexpected inspection result")
    return out


def _current_provider(info: dict[str, Any]) -> str | None:
    if "provider_error" in info:
        raise RuntimeFailure(
            f"could not read the agent's config.yaml ({info['provider_error']}); refusing to guess "
            "its memory provider"
        )
    p = info.get("provider")
    return str(p) if p else None


# ---------------------------------------------------------------- enable


def validate_options(
    profile: str | None, peer_name: str | None, existing: dict[str, Any] | None
) -> str:
    if profile is not None:
        raise UserError("agx memory enable honcho supports the default profile only (for now)")
    stored = (existing or {}).get("peer_name")
    if peer_name is None:
        if stored:
            return str(stored)
        raise UserError(
            "--peer-name is required: the Honcho peer for turns without a sender (CLI). Use the "
            "name of the person the agent mainly serves, e.g. --peer-name alice"
        )
    if re.fullmatch(r"\+?\d{6,}", peer_name):
        raise UserError("--peer-name looks like a phone number; use a plain name")
    if not _PEER_RE.fullmatch(peer_name):
        raise UserError("--peer-name may contain letters, digits, '-' and '_' only (max 64)")
    if stored and stored != peer_name:
        raise UserError(
            f"this agent's Honcho peer is {stored!r}; it can't change (stored memories stay with it)"
        )
    return peer_name


def consent_text(cfg: AgentsConfig, agent: str, peer_name: str) -> str:
    h = cfg.honcho
    emb = h.embedding.base_url or h.llm_base_url
    return (
        f"Connect {agent!r} to Honcho?\n"
        f"  - Installs the community plugin {PLUGIN_REPO} @ {PLUGIN_SHA[:12]} (v{PLUGIN_VERSION}). "
        "It runs inside the agent with access to its data and credentials.\n"
        "  - Every message of every conversation is stored in Honcho, with the people's ids; the "
        f"agent's MEMORY.md, USER.md and SOUL.md are uploaded once, for {peer_name!r}.\n"
        f"  - Honcho sends them to its LLM ({h.llm_base_url}) and embedding endpoint ({emb}) to "
        "derive conclusions, and adds what it knows about the speaker to the agent's turns.\n"
        "  - Each person's memory is built from their own messages, and automatic recall is about "
        "whoever is talking. This is not a security boundary: the agent's Honcho tools can read "
        "about everyone in its workspace.\n"
        "  - The agent restarts once."
    )


def prepare(
    cfg: AgentsConfig,
    agent: str,
    profile: str | None = None,
    *,
    peer_name: str | None = None,
    yes: bool = False,
    **_opts: Any,
) -> dict[str, Any]:
    """Before the lock: validate options and get consent (never inside the
    lock — a prompt would block every other agx command)."""
    reg = read_registry(cfg)
    found = entry_for(reg, agent)
    peer = validate_options(profile, peer_name, found[1] if found else None)
    if not honcho_cmd.read_state(cfg).get("initialized"):
        raise UserError("Honcho is not installed: run `agx honcho up` first")
    if not yes and not ui.confirm(consent_text(cfg, agent, peer), default=False):
        raise UserError("aborted; nothing changed")
    return {"peer_name": peer}


def _preflight(
    cfg: AgentsConfig, agent: str, *, replace: bool, journal: Journal | None
) -> dict[str, Any]:
    """Read-only checks under the lock."""
    state = honcho_cmd.read_state(cfg)
    if not state.get("initialized") or state.get("stopped"):
        raise UserError("Honcho is not running: `agx honcho up` first")
    if state.get("failed_upgrade"):
        raise UserError("the last Honcho upgrade failed; fix that first (`agx honcho status`)")
    pending = honcho_cmd.honcho_journals(cfg)
    if pending:
        raise UserError(
            f"an interrupted `agx honcho {pending[0].op.removeprefix('honcho-')}` is pending"
        )
    if honcho_cmd.api_reachable_for_agents(cfg) is not True:
        raise UserError("honcho-api is not reachable for agents: `agx honcho up` first")
    info = inspect_agent(cfg, agent)
    if not info.get("installer_ok"):
        raise UserError(
            "this Hermes version's plugin installer lacks --ref/--no-enable; upgrade the agent first"
        )
    if info.get("env"):
        raise UserError(
            f"the agent's environment sets {', '.join(info['env'])}; these would override the "
            "settings agx writes. Remove them (`agx secret unset`) first."
        )
    if info.get("other_honcho_plugin"):
        raise UserError(
            "another Honcho plugin (hermes-honcho-plugin) is installed; remove it first"
        )
    sha = info.get("plugin_sha", "absent")
    if sha not in ("absent", PLUGIN_SHA):
        raise UserError(
            f"a different Honcho plugin build is installed in the agent ({sha!r}); agx installs only "
            f"{PLUGIN_SHA[:12]}. Remove it (`agx exec {agent} -- hermes plugins remove honcho`) first."
        )
    hj = info.get("honcho_json") or {}
    if hj.get("malformed"):
        raise UserError("the agent's honcho.json is not valid JSON; fix or remove it first")
    reg = read_registry(cfg)
    found = entry_for(reg, agent)
    if hj.get("block") and (not found or hj.get("workspace") != found[0]):
        raise UserError(
            "the agent's honcho.json already configures Honcho (not by agx); remove that block first"
        )
    provider = _current_provider(info)
    if journal is None and provider not in (None, "honcho") and not replace:
        raise UserError(
            f"{agent!r} uses the memory backend {provider!r}; pass --replace to switch it to Honcho "
            f"(`agx memory disable {agent}` later returns to built-in memory, not to {provider!r})"
        )
    if journal is None and provider == "openviking":
        raise UserError("openviking runs as its own service; `agx memory disable` it first")
    if journal is None and provider == "honcho" and not (found and found[1]["status"] == "enabled"):
        raise UserError(
            "the agent already selects Honcho without agx; run `agx memory disable` first"
        )
    return {"info": info, "provider": provider}


def enable(
    cfg: AgentsConfig,
    agent_name: str,
    profile: str | None = None,
    *,
    peer_name: str | None = None,
    replace: bool = False,
    **_opts: Any,
) -> dict[str, Any]:
    """Under the lock (``memory.enable``). Resumes an interrupted enable."""
    agent = agent_name
    reg = read_registry(cfg)
    found = entry_for(reg, agent)
    peer = validate_options(profile, peer_name, found[1] if found else None)
    pending = memory_journals(cfg, agent)
    journal = next((j for j in pending if j.op == ENABLE_OP), None)
    if any(j.op == DISABLE_OP for j in pending):
        raise UserError(
            f"an interrupted `agx memory disable {agent}` is pending; run it again first"
        )
    if journal is not None and journal.meta.get("peer_name") != peer:
        raise UserError("resume the interrupted enable with the same --peer-name")
    if found and found[1]["status"] == "enabled" and journal is None:
        ui.info(f"{agent!r} is already connected to Honcho (workspace {found[0]})")
        return {"workspace": found[0], "status": "enabled", "changed": False}
    pre = _preflight(cfg, agent, replace=replace, journal=journal)

    if journal is None:
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            ENABLE_OP,
            agent,
            ENABLE_PHASES,
            meta={"peer_name": peer, "previous_provider": pre["provider"]},
        )
    try:
        # reserved: the workspace id is fixed before anything remote happens
        if found:
            ws, entry = found
        else:
            ws = f"agx-{secrets_mod.token_hex(6)}"
            entry = {}
        if not journal.is_phase_done("reserved"):
            entry = _set_entry(
                cfg,
                ws,
                agent=agent,
                ai_peer=entry.get("ai_peer") or agent,
                peer_name=peer,
                status="pending",
                deployment_id=honcho_cmd.read_secrets(cfg).get("deployment_id"),
                created_at=entry.get("created_at") or datetime.now(UTC).isoformat(),
                previous_provider=pre["provider"],
            )
            journal.meta["workspace"] = ws
            journal.advance("reserved")
        ws = str(journal.meta["workspace"])
        entry = read_registry(cfg)["workspaces"][ws]

        ui.progress(f"honcho: setting up workspace {ws} ...")
        out = _api_workspace(cfg, ws, must_be_new=not entry.get("uid"))
        if entry.get("uid") and entry["uid"] != out["uid"]:
            raise RuntimeFailure(
                f"workspace {ws} was deleted and re-created since it was set up; refusing"
            )
        _set_entry(cfg, ws, uid=out["uid"])
        journal.advance("workspace")

        if pre["info"].get("plugin_sha") != PLUGIN_SHA:
            ui.progress(
                f"honcho: installing the Hermes plugin {PLUGIN_VERSION} ({PLUGIN_SHA[:12]}) ..."
            )
            res = _agent(
                cfg,
                agent,
                "sh",
                "-c",
                f"hermes plugins install honcho --ref {PLUGIN_SHA} --yes-deps --no-enable </dev/null",
            )
            info = inspect_agent(cfg, agent)
            if info.get("plugin_sha") != PLUGIN_SHA:
                raise RuntimeFailure(
                    "installing the Honcho plugin failed: "
                    + " | ".join(
                        honcho_cmd.redact(res.stdout or res.stderr or "").splitlines()[-3:]
                    )
                )
        journal.advance("installed")

        params = {
            "mode": "write",
            "workspace": ws,
            "base_url": BASE_URL,
            "ai_peer": entry["ai_peer"],
            "peer_name": peer,
        }
        out = _marker(_pipe_key(cfg, agent, ws, json.dumps(params)), "AGX_HJ")
        if not out.get("ok"):
            raise RuntimeFailure(f"writing the agent's honcho.json failed ({out.get('error')})")
        res = _agent(cfg, agent, "sh", "-c", "hermes plugins enable honcho </dev/null")
        if res.returncode != 0:
            raise RuntimeFailure(
                "enabling the Honcho plugin (and installing its dependencies) failed"
            )
        journal.advance("configured")

        _verify_access(cfg, agent, ws)
        journal.advance("verified")

        # the one atomic switch: until here the agent ran on its old memory
        doc = hermes_config.read_doc(cfg, agent)
        doc.setdefault("memory", {})["provider"] = NAME
        hermes_config.write_atomically(cfg, agent, doc)
        journal.advance("selected")
    except BaseException:
        if not journal.is_phase_done("selected"):
            _rollback_enable(cfg, agent, journal)
        raise

    # committed: from here an interruption is finished by running enable again
    _restart_and_check(cfg, agent, expect="honcho")
    from agx_cli import memory as memory_mod

    memory_mod.write_state(cfg, agent, {"plugin": NAME, "workspace": ws})
    _set_entry(cfg, ws, status="enabled", plugin_sha=PLUGIN_SHA, plugin_version=PLUGIN_VERSION)
    journal.complete()
    prev = journal.meta.get("previous_provider")
    return {
        "workspace": ws,
        "peer_name": peer,
        "status": "enabled",
        "changed": True,
        "replaced": prev,
    }


def _rollback_enable(cfg: AgentsConfig, agent: str, journal: Journal) -> None:
    """Before the switch nothing selected Honcho: put honcho.json back, disable
    the plugin, keep the workspace (detached; the next enable reuses it)."""
    ws = journal.meta.get("workspace")
    try:
        if journal.is_phase_done("installed") or journal.is_phase_done("configured"):
            _agent(
                cfg,
                agent,
                _AGENT_PY,
                "-c",
                HONCHO_JSON_WRITER,
                json.dumps({"mode": "restore", "workspace": ws}),
            )
            _agent(cfg, agent, "sh", "-c", "hermes plugins disable honcho </dev/null")
        if ws:
            _set_entry(cfg, str(ws), status="detached")
    except Exception as e:  # report the original failure, not the cleanup's
        ui.warn(f"honcho: cleaning up the failed enable did not finish ({e})")
    journal.complete()


def _verify_access(cfg: AgentsConfig, agent: str, ws: str) -> None:
    """From the agent, as a separate process, before Honcho is selected."""
    probe = f"agx-probe-{secrets_mod.token_hex(6)}"
    created = _marker(_api(cfg, API_PROBE_CREATE.replace("__P__", repr(probe))), "AGX_PROBE")
    try:
        if created.get("status") not in (200, 201):
            raise RuntimeFailure(f"creating the probe workspace failed ({created})")
        out = _marker(
            _agent(cfg, agent, _AGENT_PY, "-c", AGENT_VERIFY, json.dumps({"probe": probe})),
            "AGX_VERIFY",
        )
    finally:
        try:
            _api_delete_workspace(cfg, probe)
        except Exception as e:
            ui.warn(f"honcho: the probe workspace {probe} was not deleted ({e})")
    problems = []
    if out.get("base_url") != BASE_URL or out.get("workspace") != ws or out.get("schema") != 2:
        problems.append("the agent's honcho.json does not hold what agx wrote")
    if out.get("own") != 200:
        problems.append(f"its own workspace answered {out.get('own')}")
    if out.get("anonymous") not in (401, 403):
        problems.append(f"an anonymous request was answered with {out.get('anonymous')}")
    if out.get("foreign") not in (401, 403):
        problems.append(f"another workspace answered {out.get('foreign')} to the agent's key")
    if problems:
        raise RuntimeFailure("verifying the agent's Honcho access failed: " + "; ".join(problems))


def _restart_and_check(cfg: AgentsConfig, agent: str, *, expect: str | None) -> None:
    svc = service_name(agent, "hermes")
    ui.progress(f"restarting {svc} ...")
    res = compose_runner.restart(cfg, svc)
    if res.returncode != 0:
        raise RuntimeFailure(f"restarting {svc} failed; run the command again to finish")
    out = _agent(cfg, agent, "sh", "-c", "hermes memory status </dev/null 2>&1").stdout or ""
    m = re.search(r"Provider:\s+(\S+)", out)
    got = m.group(1) if m else None
    if expect is None:
        if got not in (None, "(none"):
            raise RuntimeFailure(f"{agent!r} still reports memory provider {got!r}")
        return
    if got != expect or not re.search(r"Status:\s+available", out):
        raise RuntimeFailure(
            f"{agent!r} does not report Honcho as an available provider after the restart; "
            "run the command again, or `agx exec <agent> -- hermes memory status`"
        )


# ---------------------------------------------------------------- disable


def disable(
    cfg: AgentsConfig, agent_name: str, profile: str | None = None, *, purge: bool = False
) -> dict[str, Any]:
    """Built-in memory again: provider back FIRST, then honcho.json, plugin
    disabled, restart. The workspace stays (``purge`` deletes it)."""
    agent = agent_name
    if profile is not None:
        raise UserError("agx memory disable for Honcho supports the default profile only")
    pending = memory_journals(cfg, agent)
    if any(j.op == ENABLE_OP for j in pending):
        raise UserError(
            f"an interrupted `agx memory enable honcho {agent}` is pending; run it again first"
        )
    journal = next((j for j in pending if j.op == DISABLE_OP), None)
    reg = read_registry(cfg)
    found = entry_for(reg, agent)
    ws = found[0] if found else None
    if journal is None:
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            DISABLE_OP,
            agent,
            DISABLE_PHASES,
            meta={"workspace": ws, "purge": purge},
        )
    purge = bool(journal.meta.get("purge"))
    ws = journal.meta.get("workspace")
    if not journal.is_phase_done("deselected"):
        doc = hermes_config.read_doc(cfg, agent)
        memory = doc.get("memory") or {}
        if memory.get("provider") == NAME:
            del memory["provider"]
            hermes_config.write_atomically(cfg, agent, doc)
        journal.advance("deselected")
    if not journal.is_phase_done("unconfigured"):
        out = _marker(
            _agent(
                cfg,
                agent,
                _AGENT_PY,
                "-c",
                HONCHO_JSON_WRITER,
                json.dumps({"mode": "restore", "workspace": ws}),
            ),
            "AGX_HJ",
        )
        if not out.get("ok"):
            raise RuntimeFailure(f"removing agx's honcho.json settings failed ({out.get('error')})")
        _agent(cfg, agent, "sh", "-c", "hermes plugins disable honcho </dev/null")
        journal.advance("unconfigured")
    if not journal.is_phase_done("restarted"):
        _restart_and_check(cfg, agent, expect=None)
        from agx_cli import memory as memory_mod

        memory_mod.clear_state(cfg, agent)
        if ws:
            _set_entry(cfg, str(ws), status="detached")
        journal.advance("restarted")
    if purge and ws and not journal.is_phase_done("purged"):
        ui.progress(f"honcho: deleting workspace {ws} and everything in it ...")
        _set_entry(cfg, str(ws), status="purge-pending")
        _api_delete_workspace(cfg, str(ws))
        _set_entry(cfg, str(ws), status="purged")
        journal.advance("purged")
    journal.complete()
    prev = (read_registry(cfg)["workspaces"].get(ws) or {}).get("previous_provider") if ws else None
    if prev:
        ui.info(
            f"{agent!r} uses built-in memory now; it used {prev!r} before Honcho: "
            f"`agx memory enable {prev} {agent}` turns that back on"
        )
    return {"status": "purged" if purge else "detached", "workspace": ws, "previous": prev}


# ---------------------------------------------------------------- status


def status(cfg: AgentsConfig, agent_name: str, profile: str | None = None) -> dict[str, Any]:
    reg = read_registry(cfg)
    found = entry_for(reg, agent_name)
    if not found:
        return {"detail": "not connected to Honcho"}
    ws, entry = found
    detail = f"workspace {ws} ({entry.get('status')}), peer {entry.get('peer_name')}"
    return {
        "workspace": ws,
        "honcho_status": entry.get("status"),
        "peer_name": entry.get("peer_name"),
        "plugin_version": entry.get("plugin_version"),
        "detail": detail,
    }
