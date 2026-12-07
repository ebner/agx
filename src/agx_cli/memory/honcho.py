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
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agx_cli import compose, compose_runner, hermes_config, honcho_cmd, mp, secretfile, ui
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

_STATUS_RETRY_S: Final = 3.0
_STATUS_WAIT_S: Final = 90.0
# removed = the agent and its data are gone, the workspace was kept on purpose
_STATUSES: Final = (
    "pending",
    "enabled",
    "detached",
    "removed",
    "tombstoned",
    "purge-pending",
    "purged",
)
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
    for ws, e in data["workspaces"].items():
        if not isinstance(e, dict) or e.get("status") not in _STATUSES:
            raise UserError(f"{registry_path(cfg)}: workspace {ws!r} has an unknown status")
    return data


def write_registry(cfg: AgentsConfig, reg: dict[str, Any]) -> None:
    secretfile.ensure_private_dir(registry_path(cfg).parent)
    secretfile.write_private_json(registry_path(cfg), reg)


def entry_for(reg: dict[str, Any], agent: str) -> tuple[str, dict[str, Any]] | None:
    """The agent's workspace entry: a connected one first, else a detached
    (reconnectable) one. Removed, purged and purge-pending entries don't
    belong to a (new) agent of that name."""
    for wanted in (("pending", "enabled"), ("detached",)):
        for ws, e in reg["workspaces"].items():
            if e.get("agent") == agent and e.get("status") in wanted:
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
    out["plugin_enabled"] = "honcho" in (((doc.get("plugins") or {}).get("enabled")) or [])
except Exception as e:
    out["provider_error"] = type(e).__name__
p = "/opt/data/honcho.json"
if os.path.exists(p):
    try:
        d = json.load(open(p))
        block = ((d.get("hosts") or {}).get("hermes")) if isinstance(d, dict) else None
        out["honcho_json"] = {"block": isinstance(block, dict),
                              "workspace": (block or {}).get("workspace") if isinstance(block, dict) else None,
                              "default_host": d.get("defaultHost") if isinstance(d, dict) else None}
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
def honcho_name(k):
    return k.startswith("HONCHO_") or k == "HERMES_HONCHO_HOST"
names = {k for k in os.environ if honcho_name(k)}
try:  # the plugin also reads the profile's .env (Hermes' secret scope)
    for line in open("/opt/data/.env"):
        k = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if honcho_name(k):
            names.add(k)
except FileNotFoundError:
    pass
out["env"] = sorted(names)
import sys
if len(sys.argv) > 1 and json.loads(sys.argv[1]).get("installer"):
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
home = P.get("home", "/opt/data")
path, bk = home + "/honcho.json", home + "/.agx-honcho-before.json"
import glob, secrets
for stale in glob.glob(home + "/honcho.json.agx.*"):  # a killed write; may hold a key
    os.unlink(stale)
def write(p, data):
    tmp = "%s.agx.%s" % (p, secrets.token_hex(8))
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
if P["mode"] == "strip":
    # drop an agx-written block (agx-<12 hex>) that isn't the expected one;
    # hand-made blocks are never touched
    ws = cur.get("workspace") if isinstance(cur, dict) else None
    import re
    if ws and re.fullmatch(r"agx-[0-9a-f]{12}", str(ws)) and ws != P.get("keep"):
        hosts.pop("hermes", None)
        write(path, d)
    if os.path.exists(bk):
        os.unlink(bk)
    print("AGX_HJ:" + json.dumps({"ok": True})); sys.exit(0)
if P["mode"] == "write":
    import re
    key = (sys.stdin.readline() or "").strip()
    if not re.fullmatch(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", key):
        print("AGX_HJ:" + json.dumps({"error": "no key"})); sys.exit(0)
    if not os.path.exists(bk):
        write(bk, {"had_block": cur is not None, "block": cur})
    block = dict(cur) if isinstance(cur, dict) and cur.get("workspace") == P["workspace"] else {}
    block.update({"schemaVersion": 2, "apiKey": key, "baseUrl": P["base_url"], "workspace": P["workspace"],
                  "aiPeer": P["ai_peer"], "peerName": P["peer_name"], "enabled": True})
    hosts["hermes"] = block
    write(path, d)
else:
    ours = isinstance(cur, dict) and cur.get("workspace") == P["workspace"]
    if not os.path.exists(bk):
        # nothing to put back: drop only agx's own block (a replay after the
        # before-image was restored and removed must not delete that block)
        if ours:
            hosts.pop("hermes", None)
            write(path, d)
        print("AGX_HJ:" + json.dumps({"ok": True})); sys.exit(0)
    if isinstance(cur, dict) and not ours:
        print("AGX_HJ:" + json.dumps({"error": "foreign block"})); sys.exit(0)
    before = json.load(open(bk))
    if before.get("had_block") and before.get("block") is not None:
        hosts["hermes"] = before["block"]
    else:
        hosts.pop("hermes", None)
    write(path, d)
    os.unlink(bk)
print("AGX_HJ:" + json.dumps({"ok": True}))
"""

# Before an agent starts on files from elsewhere (import, rollback, rebuild,
# create --reuse-data): take the KEY out of an agx-written block
# (agx-<12 hex>) that isn't the workspace agx's record gives this agent. The
# block itself stays, so the reconcile after the start still sees it (and
# deselects Honcho); keyless, the plugin can't reach any workspace meanwhile.
# Runs as the data dir's owner: started as root in a one-off container
# (entrypoint bypassed, so the image's `hermes` uid may not be mapped yet),
# it drops to the numeric owner of /opt/data first — container root can't
# write the subuid-owned share.
DEFUSE: Final = r"""
import glob, json, os, re, secrets, sys
P = json.loads(sys.argv[1])
home = P.get("home", "/opt/data")
if os.getuid() == 0:
    st = os.stat(home)
    os.setgroups([]); os.setgid(st.st_gid); os.setuid(st.st_uid)
def done(**o):
    print("AGX_DEFUSE:" + json.dumps(o)); sys.exit(0)
path = home + "/honcho.json"
for stale in glob.glob(path + ".agx.*"):  # a killed write; may hold a key
    os.unlink(stale)
try:
    d = json.load(open(path))
except FileNotFoundError:
    done(changed=False)
except ValueError:
    done(changed=False, malformed=True)  # left alone; reconcile reports it
cur = d.get("hosts", {}).get("hermes") if isinstance(d, dict) and isinstance(d.get("hosts"), dict) else None
ws = cur.get("workspace") if isinstance(cur, dict) else None
if not (ws and re.fullmatch(r"agx-[0-9a-f]{12}", str(ws)) and ws != P.get("keep") and "apiKey" in cur):
    done(changed=False)
del cur["apiKey"]
tmp = "%s.agx.%s" % (path, secrets.token_hex(8))
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    os.write(fd, (json.dumps(d, indent=2) + "\n").encode()); os.fsync(fd)
finally:
    os.close(fd)
os.replace(tmp, path)
dfd = os.open(home, os.O_RDONLY); os.fsync(dfd); os.close(dfd)
done(changed=True, workspace=ws)
"""

# The block's endpoint and schema, read without making any request.
AGENT_INSPECT_URL: Final = r"""
import json
b = json.load(open("/opt/data/honcho.json"))["hosts"]["hermes"]
print("AGX_URL:" + json.dumps({"base_url": b.get("baseUrl"), "schema": b.get("schemaVersion")}))
"""

# From the agent, with the key from honcho.json in-process (never printed):
# own workspace readable, anonymous refused, a foreign workspace refused.
AGENT_VERIFY: Final = r"""
import json, sys, urllib.request, urllib.error
P = json.loads(sys.argv[1])
b = json.load(open(P.get("home", "/opt/data") + "/honcho.json"))["hosts"]["hermes"]
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # never carry the key to another location
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
def call(ws, tok):
    h = {"Content-Type": "application/json"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    r = urllib.request.Request(b["baseUrl"] + "/v3/workspaces/%s/peers/list" % ws, data=b"{}", headers=h, method="POST")
    try:
        return opener.open(r, timeout=P.get("timeout", 15)).status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return type(e).__name__
print("AGX_VERIFY:" + json.dumps({
    "base_url": b.get("baseUrl"), "workspace": b.get("workspace"), "schema": b.get("schemaVersion"),
    "own": call(b["workspace"], b.get("apiKey")), "anonymous": call(b["workspace"], None),
    "foreign": call(P["probe"], b.get("apiKey")) if P.get("probe") else "-",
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
def find_workspace(ws):
    # the workspace's list item (with its immutable uid), or None; walks every
    # page, and any error is fatal (never "absent")
    tok, page = admin(), 1
    while True:
        st, data = call("POST", "/v3/workspaces/list?page=%d&size=100" % page, {}, tok)
        if st != 200 or not isinstance(data, dict):
            print("AGX_ERR:" + json.dumps({"list": st})); raise SystemExit(0)
        items = data.get("items") or []
        for i in items:
            if i.get("id") == ws:
                return i
        if len(items) < 100:
            return None
        page += 1
"""

# Get-or-create the workspace with its own key and merge the language
# instructions into its configuration (PUT replaces the object, so read first).
API_WORKSPACE: Final = (
    _API_PRELUDE
    + r"""
P = json.loads(__P__)
ws = P["workspace"]
item = find_workspace(ws)
if item is not None and P.get("must_be_new"):
    print("AGX_WS:" + json.dumps({"error": "exists"})); raise SystemExit(0)
if item is not None and P.get("expect_uid") and item.get("uid") != P["expect_uid"]:
    print("AGX_WS:" + json.dumps({"error": "replaced"})); raise SystemExit(0)
key = create_jwt(JWTParams(w=ws))
st, w = call("POST", "/v3/workspaces", {"id": ws}, key)
if st not in (200, 201):
    print("AGX_WS:" + json.dumps({"error": "create %s" % st})); raise SystemExit(0)
conf = dict(w.get("configuration") or {})
conf["custom_instructions"] = P["instructions"]
card = dict(conf.get("peer_card") or {})
card["custom_instructions"] = P["card_instructions"]
conf["peer_card"] = card
if P.get("expect_uid") and w.get("uid") != P["expect_uid"]:
    print("AGX_WS:" + json.dumps({"error": "replaced"})); raise SystemExit(0)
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
print("AGX_PROBE:" + json.dumps({"status": st, "uid": (w or {}).get("uid")}))
"""
)

# Delete a workspace, only if it still is the one agx recorded (immutable
# uid): end its sessions first (v3.8.0 refuses with active ones, 409), then
# wait until the admin list no longer shows it. Every status is checked.
API_DELETE: Final = (
    _API_PRELUDE
    + r"""
P = json.loads(__P__)
ws, uid = P["workspace"], P.get("uid")
item = find_workspace(ws)
if item is None:
    print("AGX_DEL:" + json.dumps({"gone": True})); raise SystemExit(0)
if not uid:
    print("AGX_DEL:" + json.dumps({"error": "no uid"})); raise SystemExit(0)
if item.get("uid") != uid:
    print("AGX_DEL:" + json.dumps({"error": "replaced"})); raise SystemExit(0)
def still_ours():
    # Honcho deletes by name: re-check the immutable uid before every delete
    i = find_workspace(ws)
    return i is not None and i.get("uid") == uid
key = create_jwt(JWTParams(w=ws))
for attempt in range(10):
    for _ in range(60):
        if not still_ours():
            print("AGX_DEL:" + json.dumps({"error": "replaced"})); raise SystemExit(0)
        st, page = call("POST", "/v3/workspaces/%s/sessions/list?size=100" % ws, {}, key)
        if st != 200 or not isinstance(page, dict):
            print("AGX_DEL:" + json.dumps({"error": "sessions list %s" % st})); raise SystemExit(0)
        items = page.get("items") or []
        if not items:
            break
        for s in items:
            st, _ = call("DELETE", "/v3/workspaces/%s/sessions/%s" % (ws, s["id"]), None, key)
            if st not in (202, 404):
                print("AGX_DEL:" + json.dumps({"error": "session delete %s" % st})); raise SystemExit(0)
    if not still_ours():
        print("AGX_DEL:" + json.dumps({"error": "replaced"})); raise SystemExit(0)
    st, _ = call("DELETE", "/v3/workspaces/" + ws, None, key)
    if st in (202, 404):
        break
    if st != 409:
        print("AGX_DEL:" + json.dumps({"error": "delete %s" % st})); raise SystemExit(0)
    time.sleep(2)
else:
    print("AGX_DEL:" + json.dumps({"error": "sessions kept reappearing (409)"})); raise SystemExit(0)
for _ in range(90):
    if find_workspace(ws) is None:
        print("AGX_DEL:" + json.dumps({"gone": True})); raise SystemExit(0)
    time.sleep(2)
print("AGX_DEL:" + json.dumps({"gone": False}))
"""
)


def _api_workspace(
    cfg: AgentsConfig, ws: str, *, must_be_new: bool, expect_uid: str | None
) -> dict[str, Any]:
    params = {
        "workspace": ws,
        "must_be_new": must_be_new,
        "expect_uid": expect_uid,
        "instructions": LANGUAGE_INSTRUCTIONS,
        "card_instructions": CARD_INSTRUCTIONS,
    }
    res = _api(cfg, API_WORKSPACE.replace("__P__", repr(json.dumps(params))))
    _api_error(res)
    out = _marker(res, "AGX_WS")
    if out.get("error") == "exists":
        raise UserError(
            f"Honcho already has a workspace {ws!r} that agx didn't create; refusing to adopt it"
        )
    if out.get("error") == "replaced":
        raise UserError(
            f"workspace {ws} was deleted and re-created since agx set it up; refusing to touch it"
        )
    if out.get("error") or out.get("status") != 200 or not out.get("uid"):
        raise RuntimeFailure(f"setting up the Honcho workspace failed ({out})")
    conf = out.get("configuration") or {}
    card = conf.get("peer_card") or {}
    if (
        conf.get("custom_instructions") != LANGUAGE_INSTRUCTIONS
        or card.get("custom_instructions") != CARD_INSTRUCTIONS
    ):
        raise RuntimeFailure("Honcho did not store the workspace instructions")
    return dict(out)


def _api_error(res: mp.MpResult) -> None:
    m = re.search(r"^AGX_ERR:(.*)$", res.stdout or "", re.M)
    if m:
        raise RuntimeFailure(f"Honcho's workspace list failed ({m.group(1)})")


def _api_delete_workspace(cfg: AgentsConfig, ws: str, uid: str | None) -> None:
    res = _api(cfg, API_DELETE.replace("__P__", repr(json.dumps({"workspace": ws, "uid": uid}))))
    _api_error(res)
    out = _marker(res, "AGX_DEL")
    if out.get("error") == "replaced":
        raise UserError(f"workspace {ws} was re-created by someone else; agx won't delete it")
    if out.get("error") == "no uid":
        raise UserError(
            f"agx never recorded the identity of workspace {ws}, so it won't delete it; "
            f"`agx honcho workspaces forget {ws}` drops the record"
        )
    if out.get("error"):
        raise RuntimeFailure(f"deleting Honcho workspace {ws} failed ({out['error']})")
    if not out.get("gone"):
        raise RuntimeFailure(f"Honcho did not delete workspace {ws} in time; run it again")


# ---------------------------------------------------------------- inspection


def inspect_agent(cfg: AgentsConfig, agent: str, *, installer: bool = False) -> dict[str, Any]:
    out = _marker(
        _agent(cfg, agent, _AGENT_PY, "-c", AGENT_INSPECT, json.dumps({"installer": installer})),
        "AGX_INSPECT",
    )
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


def require_serving(cfg: AgentsConfig) -> None:
    """Honcho is up, settled and reachable for agents."""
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


def _preflight(
    cfg: AgentsConfig, agent: str, *, replace: bool, journal: Journal | None
) -> dict[str, Any]:
    """Read-only checks under the lock."""
    require_serving(cfg)
    info = inspect_agent(cfg, agent, installer=True)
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
    if hj.get("default_host") not in (None, "hermes"):
        raise UserError(
            f"the agent's honcho.json sets defaultHost {hj['default_host']!r}, so the plugin "
            "would not read the settings agx writes; remove it first"
        )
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
    from agx_cli import memory as memory_mod

    record = (memory_mod.read_state(cfg, agent) or {}).get("plugin")
    if journal is None and "openviking" in (provider, record):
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
    if found:
        _check_deployment(cfg, found[1])
    if found and found[1]["status"] == "enabled" and journal is None:
        info = inspect_agent(cfg, agent)
        hj = info.get("honcho_json") or {}
        if info.get("provider") == NAME and hj.get("workspace") == found[0]:
            res = _agent(cfg, agent, _AGENT_PY, "-c", AGENT_VERIFY, json.dumps({"timeout": 5}))
            try:
                own = _marker(res, "AGX_VERIFY").get("own")
            except RuntimeFailure:
                own = None
            if own == 200:
                ui.info(f"{agent!r} is already connected to Honcho (workspace {found[0]})")
                return {"workspace": found[0], "status": "enabled", "changed": False}
        ui.warn(f"{agent!r}'s Honcho settings drifted from what agx set up; repairing them")
    pre = _preflight(cfg, agent, replace=replace, journal=journal)

    if journal is None:
        journal = Journal.begin(
            cfg.paths.host_data_dir,
            ENABLE_OP,
            agent,
            ENABLE_PHASES,
            meta={"peer_name": peer, "previous_provider": pre["provider"]},
        )
    if journal.is_phase_done("selected") or (
        journal.is_phase_done("verified") and pre["provider"] == NAME
    ):
        # the switch landed before an interruption: only finish forward
        return _commit_enable(cfg, agent, journal, peer)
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
        if not _WS_RE.fullmatch(ws):
            raise UserError(f"the enable journal names an invalid workspace id {ws!r}")
        entry = read_registry(cfg)["workspaces"][ws]

        ui.progress(f"honcho: setting up workspace {ws} ...")
        # recorded BEFORE the create: a lost answer must not make the retry
        # refuse the workspace this enable created itself
        first = not entry.get("uid") and not entry.get("create_started")
        _set_entry(cfg, ws, create_started=True)
        out = _api_workspace(cfg, ws, must_be_new=first, expect_uid=entry.get("uid"))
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
        res = _pipe_key(cfg, agent, ws, json.dumps(params))
        out = _marker(res, "AGX_HJ")
        if res.returncode != 0 or not out.get("ok"):
            raise RuntimeFailure(f"writing the agent's honcho.json failed ({out.get('error')})")
        res = _agent(cfg, agent, "sh", "-c", "hermes plugins enable honcho </dev/null")
        if res.returncode != 0:
            raise RuntimeFailure(
                "enabling the Honcho plugin (and installing its dependencies) failed"
            )
        journal.advance("configured")

        _verify_access(cfg, agent, ws, journal)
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
    return _commit_enable(cfg, agent, journal, peer)


def _commit_enable(cfg: AgentsConfig, agent: str, journal: Journal, peer: str) -> dict[str, Any]:
    """After the switch: restart, check, record. An interruption here is
    finished by running enable again (never rolled back)."""
    ws = str(journal.meta["workspace"])
    if not journal.is_phase_done("selected"):
        journal.advance("selected")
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


def _deployment_gone(cfg: AgentsConfig, entry: dict[str, Any]) -> bool:
    """Is the Honcho database this workspace lived in gone (destroyed, or
    replaced by a new deployment with other secrets)?"""
    if not honcho_cmd.read_state(cfg).get("initialized"):
        return not honcho_cmd.is_installed(cfg)
    current = honcho_cmd.read_secrets(cfg).get("deployment_id")
    return bool(entry.get("deployment_id") and current and entry["deployment_id"] != current)


def _check_deployment(cfg: AgentsConfig, entry: dict[str, Any]) -> None:
    current = honcho_cmd.read_secrets(cfg).get("deployment_id")
    if entry.get("deployment_id") and current and entry["deployment_id"] != current:
        raise UserError(
            "this agent's Honcho workspace belongs to another Honcho deployment (different "
            "honcho/secrets.json); `agx memory disable` it first"
        )


def _rollback_enable(cfg: AgentsConfig, agent: str, journal: Journal) -> None:
    """Before the switch nothing selected Honcho: put honcho.json back, disable
    the plugin, keep the workspace (detached; the next enable reuses it).
    If the switch DID land (killed between the config write and its journal
    entry), or the provider can't be read, nothing is rolled back: running
    enable again finishes forward."""
    ws = journal.meta.get("workspace")
    try:
        provider = _current_provider(inspect_agent(cfg, agent))
    except Exception:
        ui.warn("honcho: could not read the agent's provider; run the command again to finish")
        return
    if provider == NAME:
        journal.advance("selected")
        ui.warn("honcho: the switch to Honcho had already happened; run enable again to finish")
        return
    try:
        if journal.is_phase_done("installed") or journal.is_phase_done("configured"):
            res = _agent(
                cfg,
                agent,
                _AGENT_PY,
                "-c",
                HONCHO_JSON_WRITER,
                json.dumps({"mode": "restore", "workspace": ws}),
            )
            if not _marker(res, "AGX_HJ").get("ok"):
                raise RuntimeFailure("restoring honcho.json failed")
            _agent(cfg, agent, "sh", "-c", "hermes plugins disable honcho </dev/null")
            if inspect_agent(cfg, agent).get("plugin_enabled"):
                raise RuntimeFailure("the Honcho plugin is still enabled")
        if ws:
            _set_entry(cfg, str(ws), status="detached")
    except Exception as e:  # report the original failure, not the cleanup's
        ui.warn(
            f"honcho: cleaning up the failed enable did not finish ({e}); run "
            f"`agx memory enable honcho {agent}` again to finish, or `agx memory disable {agent}`"
        )
        return
    journal.complete()


def _cleanup_probe(cfg: AgentsConfig, journal: Journal) -> None:
    probe, uid = journal.meta.get("probe"), journal.meta.get("probe_uid")
    if not probe:
        return
    if uid:  # only ever the workspace this probe created (its uid)
        _api_delete_workspace(cfg, str(probe), str(uid))
    journal.meta.pop("probe", None)
    journal.meta.pop("probe_uid", None)
    journal.save()


def _verify_access(cfg: AgentsConfig, agent: str, ws: str, journal: Journal) -> None:
    """From the agent, as a separate process, before Honcho is selected."""
    try:
        _cleanup_probe(cfg, journal)  # a probe left by an interrupted run
    except Exception as e:
        ui.warn(f"honcho: an earlier probe workspace was not deleted ({e})")
    probe = f"agx-probe-{secrets_mod.token_hex(6)}"
    journal.meta["probe"] = probe
    journal.save()
    created = _marker(_api(cfg, API_PROBE_CREATE.replace("__P__", repr(probe))), "AGX_PROBE")
    if created.get("status") != 201 or not created.get("uid"):
        # 200 = it existed already: not ours, never delete it
        journal.meta.pop("probe", None)
        journal.save()
        raise RuntimeFailure(f"creating a fresh probe workspace failed ({created.get('status')})")
    journal.meta["probe_uid"] = created["uid"]
    journal.save()
    try:
        out = _marker(
            _agent(cfg, agent, _AGENT_PY, "-c", AGENT_VERIFY, json.dumps({"probe": probe})),
            "AGX_VERIFY",
        )
    finally:
        try:
            _cleanup_probe(cfg, journal)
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
    deadline = time.monotonic() + _STATUS_WAIT_S
    while True:  # the container's s6 startup takes a moment after `restart`
        res = _agent(cfg, agent, "sh", "-c", "hermes memory status </dev/null 2>&1")
        out = res.stdout or ""
        m = re.search(r"Provider:\s+(\S+)", out)
        if (res.returncode == 0 and m) or time.monotonic() >= deadline:
            break
        time.sleep(_STATUS_RETRY_S)
    if res.returncode != 0 or not m:
        raise RuntimeFailure(
            f"`hermes memory status` did not answer in {agent!r} after the restart; run the "
            "command again"
        )
    got = m.group(1)
    if expect is None:
        if got != "(none":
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
    stuck = next((j for j in pending if j.op == ENABLE_OP), None)
    if stuck is not None:
        # disable needs no running Honcho, so it is the way out of an enable
        # that can't finish (e.g. Honcho itself needs a restore first)
        ui.warn(f"honcho: abandoning the interrupted enable of {agent!r} and disabling instead")
        try:
            _cleanup_probe(cfg, stuck)
        except Exception as e:
            ui.warn(f"honcho: its probe workspace was not deleted ({e})")
        stuck_ws = stuck.meta.get("workspace")
        stuck.complete()
        if stuck_ws and not purge:
            _set_entry(cfg, str(stuck_ws), status="detached")
    journal = next((j for j in pending if j.op == DISABLE_OP), None)
    if journal is not None and bool(journal.meta.get("purge")) != purge:
        raise UserError(
            "resume the interrupted disable with the same flags"
            + (
                " (it was started with --purge)"
                if journal.meta.get("purge")
                else " (without --purge)"
            )
        )
    reg = read_registry(cfg)
    found = entry_for(reg, agent)
    if found:
        _check_deployment(cfg, found[1])
    ws = found[0] if found else None
    if ws is None:
        from agx_cli import memory as memory_mod

        rec = memory_mod.read_state(cfg, agent) or {}
        if rec.get("plugin") == NAME and _WS_RE.fullmatch(str(rec.get("workspace") or "")):
            ws = str(rec["workspace"])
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
        if ws:  # agx's block only; a config-only setup keeps its honcho.json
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
                raise RuntimeFailure(
                    f"removing agx's honcho.json settings failed ({out.get('error')})"
                )
        _agent(cfg, agent, "sh", "-c", "hermes plugins disable honcho </dev/null")
        if inspect_agent(cfg, agent).get("plugin_enabled"):
            raise RuntimeFailure("the Honcho plugin is still enabled; run the command again")
        journal.advance("unconfigured")
    if not journal.is_phase_done("restarted"):
        _restart_and_check(cfg, agent, expect=None)
        from agx_cli import memory as memory_mod

        memory_mod.clear_state(cfg, agent)
        if ws:
            _set_entry(cfg, str(ws), status="detached")
        journal.advance("restarted")
    if purge and ws and not journal.is_phase_done("purged"):
        entry = read_registry(cfg)["workspaces"].get(str(ws)) or {}
        if _deployment_gone(cfg, entry):
            # `agx honcho destroy` (or a re-install) took the database, and the workspace with it
            ui.info(f"honcho: workspace {ws} went with its Honcho database; nothing left to delete")
        else:
            ui.progress(f"honcho: deleting workspace {ws} and everything in it ...")
            _set_entry(cfg, str(ws), status="purge-pending")
            _api_delete_workspace(cfg, str(ws), entry.get("uid"))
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


# ---------------------------------------------------------------- lifecycle (C2)


def live_entry(cfg: AgentsConfig, agent: str) -> tuple[str, dict[str, Any]] | None:
    """The agent's workspace while it is connected or being connected."""
    found = entry_for(read_registry(cfg), agent)
    return found if found and found[1].get("status") in ("pending", "enabled") else None


def _strip_agent(cfg: AgentsConfig, agent: str, *, keep: str | None, deselect: bool) -> None:
    """Provider back first (if asked), agx's stray block out, plugin off, restart."""
    if deselect:
        doc = hermes_config.read_doc(cfg, agent)
        memory = doc.get("memory") or {}
        if memory.get("provider") == NAME:
            del memory["provider"]
            hermes_config.write_atomically(cfg, agent, doc)
    out = _marker(
        _agent(
            cfg,
            agent,
            _AGENT_PY,
            "-c",
            HONCHO_JSON_WRITER,
            json.dumps({"mode": "strip", "keep": keep}),
        ),
        "AGX_HJ",
    )
    if not out.get("ok"):
        raise RuntimeFailure(f"removing stray Honcho settings failed ({out.get('error')})")
    _agent(cfg, agent, "sh", "-c", "hermes plugins disable honcho </dev/null")
    if deselect:
        _restart_and_check(cfg, agent, expect=None)
    else:  # another backend stays selected: only reload
        res = compose_runner.restart(cfg, service_name(agent, "hermes"))
        if res.returncode != 0:
            raise RuntimeFailure(f"restarting {agent!r} failed")


def reconcile(cfg: AgentsConfig, agent: str) -> str | None:
    """After import / rollback / create --reuse-data / start: make the agent's
    files agree with the registry (the registry wins). Needs the container
    running. Returns what changed, or None. Hand-made Honcho setups (a block
    whose workspace isn't agx's `agx-<12 hex>`) are never touched."""
    if memory_journals(cfg, agent):
        return None  # a pending enable/disable owns the agent
    from agx_cli import memory as memory_mod

    expected = live_entry(cfg, agent)
    exp_ws = expected[0] if expected else None
    info = inspect_agent(cfg, agent)
    hj = info.get("honcho_json") or {}
    if hj.get("malformed"):
        msg = f"{agent!r}'s honcho.json is not valid JSON; agx left it alone (fix or remove it)"
        ui.warn(msg)
        return msg
    block_ws = hj.get("workspace") if hj.get("block") else None
    agx_block = bool(block_ws and _WS_RE.fullmatch(str(block_ws)))
    hand_made = bool(hj.get("block")) and not agx_block
    provider = _current_provider(info)
    record = (memory_mod.read_state(cfg, agent) or {}).get("plugin")

    if exp_ws and block_ws == exp_ws and provider == NAME:
        return None  # consistent; doctor's honcho_memory row checks the key itself
    if hand_made:
        # not agx's: leave the agent's setup as it is, only fix agx's own record
        if exp_ws:
            _set_entry(cfg, exp_ws, status="detached")
        if record == NAME:
            memory_mod.clear_state(cfg, agent)
        return None
    stale_selection = provider == NAME and bool(exp_ws or agx_block or record == NAME)
    if not exp_ws and not agx_block and not stale_selection:
        return None
    _strip_agent(cfg, agent, keep=None, deselect=stale_selection)
    if record == NAME:
        memory_mod.clear_state(cfg, agent)
    now = "built-in memory" if stale_selection or provider is None else repr(provider)
    if exp_ws:
        _set_entry(cfg, exp_ws, status="detached")
        msg = (
            f"{agent!r} was connected to Honcho, but its files no longer match; it uses {now} now. "
            f"`agx memory enable honcho {agent}` reconnects it (same workspace)."
        )
    else:
        known = read_registry(cfg)["workspaces"].get(str(block_ws)) or {}
        if known.get("agent") == agent and known.get("status") == "detached":
            msg = (
                f"{agent!r}'s files still carried its old Honcho settings (workspace {block_ws}, "
                f"disconnected); removed. `agx memory enable honcho {agent}` reconnects it."
            )
        elif known.get("agent") == agent:
            msg = (
                f"{agent!r}'s files still carried Honcho settings of a workspace it no longer has "
                f"({block_ws}, {known.get('status')}); removed. It uses built-in memory now."
            )
        else:
            msg = (
                f"removed Honcho settings from {agent!r} that agx didn't write for it "
                f"(workspace {block_ws})"
            )
    ui.warn(msg)
    return msg


def rename_agent(cfg: AgentsConfig, old: str, new: str) -> None:
    """Hand the workspace over on `agx rename` (idempotent). The AI peer keeps
    its name: it is the agent's identity inside Honcho's stored memories."""
    reg = read_registry(cfg)
    changed = False
    for e in reg["workspaces"].values():
        if e.get("agent") == new and e.get("status") == "detached":
            e["status"] = "removed"  # an earlier agent's: not the renamed one's to inherit
            changed = True
    for e in reg["workspaces"].values():
        if e.get("agent") == old and e.get("status") in ("pending", "enabled", "detached"):
            e["agent"] = new
            changed = True
    if changed:
        write_registry(cfg, reg)


def release_on_remove(
    cfg: AgentsConfig, agent: str, choice: str | None, ws: str | None, *, keep_data: bool
) -> None:
    """`agx remove`: delete (``purge``) or keep (``keep``) the approved
    workspace ``ws``; resumes an unfinished purge. Kept with the data:
    ``detached`` (create --reuse-data + enable reconnects it); kept without:
    ``removed`` (`agx honcho workspaces purge` later). Any other workspace
    still filed under the name stops belonging to it, so a later agent of
    that name never inherits it."""
    reg = read_registry(cfg)
    for wsid, e in list(reg["workspaces"].items()):
        if e.get("agent") != agent:
            continue
        status = e.get("status")
        if (
            wsid == ws
            and choice == "purge"
            and status
            in (
                "enabled",
                "pending",
                "detached",
                "purge-pending",
            )
        ):
            ui.progress(f"honcho: deleting {agent!r}'s workspace {wsid} ...")
            _set_entry(cfg, wsid, status="purge-pending")
            _api_delete_workspace(cfg, wsid, e.get("uid"))
            _set_entry(cfg, wsid, status="purged")
        elif status in ("pending", "enabled", "detached"):
            _set_entry(cfg, wsid, status="detached" if keep_data else "removed")


def ensure_workspaces(cfg: AgentsConfig) -> list[str]:
    """After `honcho up`/restore: a connected agent's workspace that is
    MISSING (a restore or a fresh database lost it) is re-created with its
    instructions — the plugin would otherwise re-create it bare on the next
    message. A present workspace is left exactly as it is (customised
    instructions stay); one with another identity is reported, never adopted."""
    reg = read_registry(cfg)
    current = honcho_cmd.read_secrets(cfg).get("deployment_id")
    entries = [
        (ws, e)
        for ws, e in reg["workspaces"].items()
        if e.get("status") == "enabled"
        and not (e.get("deployment_id") and e["deployment_id"] != current)
    ]
    if not entries:
        return []
    found = _live_workspaces_detail(cfg)
    if found is None:
        raise RuntimeFailure("could not list Honcho's workspaces")
    live, bare = found
    notes: list[str] = []
    for ws, e in entries:
        try:
            if ws in live and live[ws] == e.get("uid"):
                continue
            if ws in live and ws in bare:
                # re-created without instructions in the moments before this repair:
                # only the agent's own key (or the admin) can create this id, so it
                # is the agent's plugin; give it its instructions back
                out = _api_workspace(cfg, ws, must_be_new=False, expect_uid=live[ws])
                _set_entry(cfg, ws, uid=out["uid"])
                notes.append(
                    f"{e.get('agent')!r}'s Honcho workspace {ws} was missing and the agent had "
                    "already re-created it without instructions; agx set them again. What Honcho "
                    "knew from that agent since the restored backup is gone"
                )
                continue
            if ws in live:
                notes.append(
                    f"{e.get('agent')!r}'s workspace {ws} has another identity than agx recorded "
                    "(re-created by someone else); left alone — `agx honcho workspaces list`"
                )
                continue
            out = _api_workspace(cfg, ws, must_be_new=True, expect_uid=None)
            _set_entry(cfg, ws, uid=out["uid"])
            notes.append(
                f"{e.get('agent')!r}'s Honcho workspace {ws} was missing and was set up again: "
                "what Honcho knew from that agent since the restored backup is gone"
            )
        except Exception as err:
            notes.append(f"could not check {e.get('agent')!r}'s workspace {ws} ({err})")
    for n in notes:
        ui.warn("honcho: " + n)
    return notes


# ---------------------------------------------------------------- `agx honcho workspaces`

API_LIST: Final = (
    _API_PRELUDE
    + r"""
tok, page, out, bare = admin(), 1, {}, []
while True:
    st, data = call("POST", "/v3/workspaces/list?page=%d&size=100" % page, {}, tok)
    if st != 200 or not isinstance(data, dict):
        print("AGX_ERR:" + json.dumps({"list": st})); raise SystemExit(0)
    items = data.get("items") or []
    for i in items:
        out[i.get("id")] = i.get("uid")
        if not ((i.get("configuration") or {}).get("custom_instructions")):
            bare.append(i.get("id"))
    if len(items) < 100:
        break
    page += 1
print("AGX_BARE:" + json.dumps(bare))
print("AGX_LIST:" + json.dumps(out))
"""
)


def _live_workspaces(cfg: AgentsConfig) -> dict[str, str] | None:
    """Honcho's workspaces (id -> uid), or None when Honcho isn't reachable."""
    found = _live_workspaces_detail(cfg)
    return found[0] if found else None


def _live_workspaces_detail(cfg: AgentsConfig) -> tuple[dict[str, str], set[str]] | None:
    """(id -> uid, ids without instructions), or None when Honcho isn't reachable."""
    try:
        res = _api(cfg, API_LIST)
        _api_error(res)
        out = _marker(res, "AGX_LIST")
        bare = _marker(res, "AGX_BARE")
    except (RuntimeFailure, UserError):
        return None
    return {str(k): str(v) for k, v in out.items()}, {str(b) for b in bare}


def workspaces_list(cfg: AgentsConfig) -> list[dict[str, Any]]:
    reg = read_registry(cfg)
    live = _live_workspaces(cfg)
    rows = []
    for ws, e in sorted(reg["workspaces"].items(), key=lambda kv: str(kv[1].get("created_at"))):
        if live is None:
            where = "unknown (Honcho not reachable)"
        elif ws not in live:
            where = "absent"
        elif e.get("uid") and live[ws] != e["uid"]:
            where = "replaced"
        else:
            where = "present"
        rows.append(
            {
                "workspace": ws,
                "agent": e.get("agent"),
                "status": e.get("status"),
                "peer": e.get("peer_name"),
                "in_honcho": where,
            }
        )
    return rows


def _settled_entry(cfg: AgentsConfig, ws: str) -> dict[str, Any]:
    if not _WS_RE.fullmatch(ws):
        raise UserError(f"not an agx workspace id: {ws!r}")
    entry = read_registry(cfg)["workspaces"].get(ws)
    if entry is None:
        raise UserError(f"agx has no record of workspace {ws}")
    if entry.get("status") in ("pending", "enabled"):
        raise UserError(
            f"workspace {ws} belongs to the connected agent {entry.get('agent')!r}; "
            f"`agx memory disable {entry.get('agent')} --purge` instead"
        )
    return dict(entry)


def refuse_if_memory_pending(cfg: AgentsConfig, ws: str) -> None:
    entry = read_registry(cfg)["workspaces"].get(ws) or {}
    agent = entry.get("agent")
    if agent and memory_journals(cfg, str(agent)):
        raise UserError(f"an `agx memory` change of {agent!r} is unfinished; finish it first")


def workspaces_purge(cfg: AgentsConfig, ws: str) -> None:
    entry = _settled_entry(cfg, ws)
    _set_entry(cfg, ws, status="purge-pending")
    _api_delete_workspace(cfg, ws, entry.get("uid"))
    _set_entry(cfg, ws, status="purged")


def workspaces_forget(cfg: AgentsConfig, ws: str) -> None:
    """Drop agx's record of a workspace that is gone or was replaced (never one
    that still holds the data agx recorded: purge that)."""
    entry = _settled_entry(cfg, ws)
    live = _live_workspaces(cfg)  # also for "purged": a restore can bring it back
    if live is None:
        raise UserError(
            "Honcho is not reachable; agx can't tell whether the workspace still exists"
        )
    if ws in live and (not entry.get("uid") or live[ws] == entry["uid"]):
        raise UserError(
            f"workspace {ws} still holds the data agx recorded; `agx honcho workspaces purge {ws}`"
        )
    reg = read_registry(cfg)
    reg["workspaces"].pop(ws, None)
    write_registry(cfg, reg)


# ---------------------------------------------------------------- doctor


def doctor_rows(cfg: AgentsConfig, target: str | None = None) -> list[tuple[str, str, str]]:
    """``<agent>.honcho_memory`` per connected agent: warn-only (an agent
    upgrade must not roll back over a memory-server problem). Details are
    status codes and field names, never peer names or configuration text."""
    try:
        reg = read_registry(cfg)
    except UserError as err:
        return [("honcho_memory", "warn", str(err))]
    rows: list[tuple[str, str, str]] = []
    state = honcho_cmd.read_state(cfg)
    serving = bool(state.get("initialized")) and not state.get("stopped")
    for ws, e in reg["workspaces"].items():
        if e.get("status") not in ("pending", "enabled"):
            continue
        agent = str(e.get("agent"))
        if target is not None and agent != target:
            continue
        name = f"{agent}.honcho_memory"
        if e.get("status") == "pending":
            rows.append(
                (name, "warn", "an enable is unfinished: run `agx memory enable honcho` again")
            )
            continue
        if not serving:
            rows.append(
                (name, "warn", "connected, but Honcho is not running: the agent has no memory")
            )
            continue
        try:
            info = inspect_agent(cfg, agent)
        except Exception:
            rows.append((name, "warn", "could not inspect the agent (is it running?)"))
            continue
        hj = info.get("honcho_json") or {}
        problems = []
        if info.get("provider") != NAME:
            problems.append("memory.provider is not honcho")
        if info.get("plugin_sha") != PLUGIN_SHA:
            problems.append("plugin build differs from the pinned one")
        if not info.get("plugin_enabled"):
            problems.append("plugin not enabled")
        if hj.get("workspace") != ws:
            problems.append("honcho.json does not name its workspace")
        if info.get("env"):
            problems.append("HONCHO_* variables override the settings")
        if hj.get("block") and not problems:
            # the check sends the key to the block's baseUrl: only when it is honcho-api
            try:
                res = _agent(cfg, agent, _AGENT_PY, "-c", AGENT_INSPECT_URL, json.dumps({}))
                url = _marker(res, "AGX_URL")
            except Exception:
                url = None
            if url != {"base_url": BASE_URL, "schema": 2}:
                problems.append("honcho.json points somewhere other than honcho-api")
        if not problems:
            try:
                res = _agent(cfg, agent, _AGENT_PY, "-c", AGENT_VERIFY, json.dumps({"timeout": 5}))
                v = _marker(res, "AGX_VERIFY")
                if v.get("own") != 200:
                    problems.append(f"its key is not accepted (HTTP {v.get('own')})")
                elif v.get("anonymous") not in (401, 403):
                    problems.append("Honcho answered a request without a key")
            except Exception:
                problems.append("the access check did not run")
        if problems:
            rows.append(
                (
                    name,
                    "warn",
                    "; ".join(problems) + f" (`agx memory enable honcho {agent}` repairs it)",
                )
            )
        elif not _fixed_hostname(cfg, agent):
            rows.append(
                (
                    name,
                    "warn",
                    f"connected to workspace {ws}, but the container's hostname changes on every "
                    f"recreate, so Honcho files its sessions under a new scope each time: "
                    f"`agx reseat {agent}`",
                )
            )
        else:
            rows.append((name, "ok", f"connected to workspace {ws}"))
    return rows


def _fixed_hostname(cfg: AgentsConfig, agent: str) -> bool:
    """Does the agent's compose service set a hostname (the template does since
    2026-12; older services get it with `agx reseat`)?"""
    try:
        doc = compose.load_compose(cfg.paths.host_data_dir / "docker-compose.yml")
        svc = (doc.get("services") or {}).get(service_name(agent, "hermes"))
    except Exception:
        return True  # can't tell: don't nag
    return not isinstance(svc, dict) or bool(svc.get("hostname"))


def _defuse_params(cfg: AgentsConfig, agent: str) -> str | None:
    """None when there is nothing to guard: agx manages no Honcho workspace
    (an archive's key from another deployment can't reach this one's Honcho)
    or an unfinished `agx memory` change owns the agent's files."""
    if not registry_path(cfg).exists() or not read_registry(cfg)["workspaces"]:
        return None
    if memory_journals(cfg, agent):
        return None
    expected = live_entry(cfg, agent)
    return json.dumps({"keep": expected[0] if expected else None})


def _defuse_result(agent: str, res: mp.MpResult) -> None:
    out = _marker(res, "AGX_DEFUSE")
    if out.get("changed"):
        ui.warn(
            f"honcho: {agent!r}'s files carried a Honcho key for workspace {out.get('workspace')} "
            "that agx's record doesn't give this agent; agx removed the key before the agent could "
            "use it (the leftover settings are cleaned up after the start)"
        )


def defuse_before_start(cfg: AgentsConfig, agent: str) -> None:
    """Before starting an agent on files from elsewhere: remove a Honcho key
    agx's record doesn't give it, in a one-off container (works with the
    agent stopped). Raises when it can't check: the caller must not start
    the agent then."""
    params = _defuse_params(cfg, agent)
    if params is None:
        return
    res = compose_runner.run_as_root(
        cfg, service_name(agent, "hermes"), _AGENT_PY, "-c", DEFUSE, params
    )
    try:
        _defuse_result(agent, res)
    except RuntimeFailure as err:
        raise RuntimeFailure(
            f"could not check {agent!r}'s files for a Honcho key before starting it ({err}); "
            f"agx did not start it. Fix that and run `agx start {agent}`."
        ) from err


def defuse_running(cfg: AgentsConfig, agent: str) -> None:
    """The same for a running agent whose files just changed (import):
    first thing after the extraction, before the reconcile."""
    params = _defuse_params(cfg, agent)
    if params is None:
        return
    _defuse_result(agent, _agent(cfg, agent, _AGENT_PY, "-c", DEFUSE, params))


def reconcile_best_effort(cfg: AgentsConfig, agent: str) -> None:
    """For lifecycle commands: never fail them over Honcho; say what's left."""
    try:
        managed = bool(read_registry(cfg)["workspaces"])
    except Exception:
        managed = True  # unreadable: say so below
    try:
        if not managed:
            # agx manages no workspace: only an archive from elsewhere can bring
            # agx-written settings; stay silent for agents that never had any
            try:
                block = (inspect_agent(cfg, agent).get("honcho_json") or {}).get("block")
            except Exception:
                return
            if not block:
                return
        reconcile(cfg, agent)
    except Exception as e:
        ui.warn(
            f"honcho: could not check {agent!r}'s Honcho settings ({e}); `agx doctor` shows them"
        )
