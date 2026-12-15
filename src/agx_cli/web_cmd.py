"""``agx web``: HTTPS for agent web UIs under the user's own domain, tailnet only.

    tailnet client ── <agent>.<domain> → the VM's tailnet IPv4 (public A record)
      └─:443─ VM tailscaled: ``tailscale serve --bg --tcp=443`` (TLS passthrough)
               └─ agx-web-proxy (stock Caddy) on VM loopback, wildcard cert read-only
                    └─ network agx-web (internal, fixed proxy IP) ─ hermes-/openclaw-<agent>

Certificates: one wildcard ``*.<domain>`` from an ACME CA via DNS-01 at the
DNS provider (``web.dns_provider``: Cloudflare or Hetzner, see ``dnsapi``),
obtained and renewed by the official lego image that agx runs
(``agx web renew``, daily from an agx-managed cron entry). The provider's
token lives in ``.web/secrets.json`` (0600) and, during a lego run only, in a
dotenv file next to it; never in the proxy, never in an agent.

State: ``<data-dir>/.web/`` (hidden: agent names can't start with a dot).
Every mutation holds ``.agents.lock`` and writes a journal; re-running the
command resumes. Exposure (rule 6): an agent's route goes live only after a
probe through the proxy network proved its web UI requires sign-in.

Supported: libvirt with the data dir on the host (Honcho's precedent).
"""

from __future__ import annotations

import contextlib
import datetime
import ipaddress
import json
import os
import re
import shlex
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

from agx_cli import compose, compose_runner, dnsapi, mp, secretfile, ui, web_render
from agx_cli import config as cfg_mod
from agx_cli.config import AgentsConfig
from agx_cli.errors import CliError, RuntimeFailure, UserError
from agx_cli.journal import Journal

WEB_DIR: Final = ".web"
UP_OP: Final = "web-up"
EXPOSE_OP: Final = "web-expose"
UNEXPOSE_OP: Final = "web-unexpose"
DESTROY_OP: Final = "web-destroy"
OPS: Final = (UP_OP, EXPOSE_OP, UNEXPOSE_OP, DESTROY_OP)

UP_PHASES: Final = [
    "pins",
    "dns",
    "cert",
    "config",
    "compose",
    "started",
    "serve",
    "cron",
    "verified",
]
EXPOSE_PHASES: Final = ["admitted", "agent_config", "network", "recreated", "probed", "routed"]
UNEXPOSE_PHASES: Final = ["unrouted", "network", "agent_config", "recreated"]
DESTROY_PHASES: Final = ["unexposed", "serve", "proxy", "dns", "cron", "state"]

FLOATING: Final = {"caddy": "caddy:2", "lego": "goacme/lego:latest"}
HERMES_UI_PORT: Final = 9119
OPENCLAW_UI_PORT: Final = 18789
CRON_MARKER: Final = "# agents toolkit — managed web-renew entry"
RENEW_LOG: Final = ".web-renew.log"
WARN_DAYS: Final = 14


# ---------------------------------------------------------------- paths/state


def web_dir(cfg: AgentsConfig) -> Path:
    return cfg.paths.host_data_dir / WEB_DIR


def _vm_web_dir(cfg: AgentsConfig) -> str:
    return f"{cfg.paths.vm_agents_root}/{WEB_DIR}"


def _state_path(cfg: AgentsConfig) -> Path:
    return web_dir(cfg) / "state.json"


def _secrets_path(cfg: AgentsConfig) -> Path:
    return web_dir(cfg) / "secrets.json"


def read_state(cfg: AgentsConfig) -> dict[str, Any]:
    data = secretfile.read_private_json(_state_path(cfg))
    return data if data is not None else {}


def write_state(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    state["generation"] = int(state.get("generation") or 0) + 1
    secretfile.write_private_json(_state_path(cfg), state)


def is_installed(cfg: AgentsConfig) -> bool:
    return bool(read_state(cfg).get("installed"))


def exposed(cfg: AgentsConfig) -> dict[str, dict[str, Any]]:
    agents = read_state(cfg).get("agents") or {}
    return dict(agents)


def is_exposed(cfg: AgentsConfig, name: str) -> bool:
    return name in exposed(cfg)


def _manifest_path(cfg: AgentsConfig, agent: str) -> Path:
    return cfg.paths.host_data_dir / agent / ".web.json"


def managed_networks(cfg: AgentsConfig) -> dict[str, list[str]]:
    """service → the ``networks`` list agx wrote into the override for it
    (read by the override-ownership check of ``agx remove``)."""
    out: dict[str, list[str]] = {}
    for name, info in exposed(cfg).items():
        man = secretfile.read_private_json(_manifest_path(cfg, name)) or {}
        nets = man.get("networks")
        if isinstance(nets, list):
            out[str(info.get("service") or "")] = [str(n) for n in nets]
    return out


def owns_networks(value: Any, managed: list[str] | None) -> bool:
    """Whether an override ``networks`` value is exactly what agx wrote: the
    same plain list (a mapping with aliases etc. is the user's)."""
    return managed is not None and isinstance(value, list) and [str(v) for v in value] == managed


@contextlib.contextmanager
def _maybe_lock(cfg: AgentsConfig, held: bool) -> Iterator[None]:
    if held:
        yield
    else:
        with compose.acquire_lock(cfg.paths.host_data_dir):
            yield


def _journals(cfg: AgentsConfig) -> list[Journal]:
    jdir = cfg.paths.host_data_dir / ".journal"
    found: list[Journal] = []
    if not jdir.is_dir():
        return found
    for path in sorted(jdir.glob("web-*.json")):
        try:
            j = Journal.load(path)
        except Exception as e:  # a corrupt web journal is an error, never skipped
            raise RuntimeFailure(f"unreadable web journal {path.name}: {e}") from e
        if j.op in OPS:
            found.append(j)
    return found


def _refuse_other_pending(
    cfg: AgentsConfig,
    op: str,
    name: str,
    *,
    allow: tuple[tuple[str, str | None], ...] = (),
) -> Journal | None:
    """Return the pending journal of exactly this operation (to resume);
    refuse when another web operation is half-done, except those ``allow``
    names as ``(op, name)`` (``None`` = any name), which the caller settles
    itself."""
    mine: Journal | None = None
    for j in _journals(cfg):
        if j.op == op and j.name == name:
            mine = j
            continue
        if any(j.op == a_op and a_name in (None, j.name) for a_op, a_name in allow):
            continue
        verb = (
            "agx web "
            + j.op.removeprefix("web-")
            + ("" if j.op in (UP_OP, DESTROY_OP) else f" {j.name}")
        )
        raise UserError(f"an interrupted `{verb}` is pending; run it again to finish it first")
    return mine


def _check_supported(cfg: AgentsConfig) -> None:
    if cfg.vm.backend != "libvirt" or cfg.paths.data_dir_in_vm:
        raise UserError(
            "agx web supports the libvirt backend with the data dir on the host only "
            "(other backends and --data-dir-in-vm aren't verified yet)"
        )


def _require_domain(cfg: AgentsConfig) -> str:
    if not cfg.web.domain:
        raise UserError(
            "set web.domain first: `agx web set-domain <domain>` (e.g. agents.example.com)"
        )
    return cfg.web.domain


def _provider(cfg: AgentsConfig) -> str:
    """The DNS provider in use: the one recorded at `up` (records and the
    certificate live there), else web.dns_provider."""
    return str(read_state(cfg).get("dns_provider") or cfg.web.dns_provider)


def _token(cfg: AgentsConfig) -> str:
    provider = _provider(cfg)
    data = secretfile.read_private_json(_secrets_path(cfg)) or {}
    token = str(data.get(f"{provider}_token") or "")
    if not token:
        raise UserError(
            f"no {provider} API token; run `agx web set-token --file <path>` "
            f"({dnsapi.token_hint(provider)})"
        )
    return token


def _dns(cfg: AgentsConfig) -> dnsapi.Dns:
    return dnsapi.provider(_provider(cfg), _token(cfg))


# ---------------------------------------------------------------- VM helpers


def _vm(cfg: AgentsConfig, *argv: str) -> mp.MpResult:
    return mp.exec_in_vm(cfg.vm.name, *argv, check=False)


def _sh(cfg: AgentsConfig, script: str) -> mp.MpResult:
    return mp.exec_in_vm(cfg.vm.name, "sh", "-c", script, check=False)


def _need(res: mp.MpResult, what: str) -> mp.MpResult:
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip().splitlines()
        raise RuntimeFailure(f"{what} failed: {err[-1] if err else 'rc=' + str(res.returncode)}")
    return res


def _tailnet_ipv4(cfg: AgentsConfig) -> str:
    from agx_cli import tailscale_cmd

    status = tailscale_cmd._vm_status(cfg)
    if (
        not status.get("installed")
        or status.get("error")
        or status.get("backend_state") != "Running"
    ):
        raise UserError("the VM isn't connected to your tailnet; run `agx tailscale up` first")
    for ip in status.get("ips") or []:
        with contextlib.suppress(ValueError):
            if ipaddress.ip_address(ip).version == 4:
                return str(ip)
    raise RuntimeFailure("the VM has no tailnet IPv4 address")


def _serve_config(cfg: AgentsConfig) -> dict[str, Any]:
    """The node's serve config. ``serve status --json`` (``{"TCP": {"443":
    {"TCPForward": "127.0.0.1:18443"}}}``); ``serve get-config --all`` lists
    only Tailscale Services and omits node entries (tailscale 1.104)."""
    res = _vm(cfg, "sudo", "tailscale", "serve", "status", "--json")
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _serve_target(cfg: AgentsConfig) -> str:
    return f"127.0.0.1:{cfg.web.tls_port}"


def _node_tcp443(cfg: AgentsConfig) -> str | None:
    """What the node's :443 forwards to (``host:port``), or None."""
    data = _serve_config(cfg)
    tcp = (data.get("TCP") or {}).get("443") or {}
    if tcp.get("HTTPS") or tcp.get("HTTP"):
        return "https-serve"
    fwd = str(tcp.get("TCPForward") or "")
    return fwd or None


# ---------------------------------------------------------------- images


def _resolve_pins(cfg: AgentsConfig, state: dict[str, Any], *, upgrade: bool) -> dict[str, str]:
    from agx_cli import sidecar

    images = dict(state.get("images") or {})
    if upgrade or set(images) != set(FLOATING):
        for role, floating in FLOATING.items():
            ui.progress(f"web: pulling {floating} and resolving its digest...")
            images[role] = compose.validate_web_pin(role, sidecar.resolve_digest(cfg, floating))
    for role, ref in images.items():
        compose.validate_web_pin(role, ref)
    return images


# ---------------------------------------------------------------- DNS


def _marker(state: dict[str, Any]) -> str:
    return f"agx:{state['deployment']}"


def _dns_name(domain: str) -> str:
    return f"*.{domain}"


def _acme_alias(cfg: AgentsConfig) -> str:
    """The CNAME target of ``_acme-challenge.<domain>`` when the user keeps
    the domain's records themselves (recorded at `up`), else ""."""
    state = read_state(cfg)
    if "acme_alias" in state:
        return str(state["acme_alias"] or "")
    return cfg.web.acme_alias


def _token_zone_name(cfg: AgentsConfig) -> str:
    """The name the token's zone must contain: the challenge alias when the
    domain's records are the user's, else the domain."""
    return _acme_alias(cfg) or _require_domain(cfg)


def _dig(cfg: AgentsConfig, rtype: str, name: str) -> list[str]:
    """Answers for ``name`` from the VM's resolver (the view lego and the
    tailnet clients' resolvers share), lowercased, without trailing dots."""
    res = _vm(cfg, "dig", "+short", rtype, name)
    return [ln.strip().rstrip(".").lower() for ln in (res.stdout or "").splitlines() if ln.strip()]


def manual_records(domain: str, ip: str, alias: str) -> list[str]:
    """The two records the user keeps at the domain's DNS in alias mode."""
    return [
        f"*.{domain}  A  {ip}  (DNS only, not proxied)",
        f"_acme-challenge.{domain}  CNAME  {alias}  (DNS only)",
    ]


def _check_manual_records(cfg: AgentsConfig, domain: str, ip: str, alias: str) -> None:
    probe = f"agx-probe-{uuid.uuid4().hex[:8]}.{domain}"  # fresh: no cached negative answer
    a = _dig(cfg, "A", probe)
    cname = _dig(cfg, "CNAME", f"_acme-challenge.{domain}")
    problems = []
    if ip not in a:
        problems.append(f"*.{domain} resolves to {', '.join(a) or 'nothing'}, not {ip}")
    if cname != [alias.rstrip(".").lower()]:
        problems.append(
            f"_acme-challenge.{domain} is {'a CNAME to ' + ', '.join(cname) if cname else 'no CNAME'}"
        )
    if problems:
        raise UserError(
            f"the records for {domain} aren't in place ({'; '.join(problems)}). "
            "Create them at your DNS provider:\n  "
            + "\n  ".join(manual_records(domain, ip, alias))
            + "\n(if you just created them, give DNS caches a few minutes)"
        )


def _sync_dns(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    domain = _require_domain(cfg)
    alias = _acme_alias(cfg)
    if alias:
        ip = _tailnet_ipv4(cfg)
        _check_manual_records(cfg, domain, ip, alias)
        state["dns"] = {"name": _dns_name(domain), "content": ip, "manual": True}
        write_state(cfg, state)
        ui.progress(f"web: DNS *.{domain} → {ip} and the challenge CNAME → {alias} are in place")
        return
    dns = _dns(cfg)
    zone = state.get("zone_id") or dns.zone_id(domain)
    ip = _tailnet_ipv4(cfg)
    # intent first: a lost create response is adopted by its marker later
    state["zone_id"] = zone
    state["dns"] = {
        "name": _dns_name(domain),
        "content": ip,
        "marker": _marker(state),
        "pending": True,
    }
    write_state(cfg, state)
    rec = dns.ensure_record(zone, name=_dns_name(domain), content=ip, marker=_marker(state))
    state["dns"] = {
        "name": _dns_name(domain),
        "content": ip,
        "marker": _marker(state),
        "record_id": rec.get("id"),
    }
    write_state(cfg, state)
    ui.progress(f"web: DNS *.{domain} → {ip} (DNS-only, tailnet address)")


# ---------------------------------------------------------------- certificates


def _lego_paths(cfg: AgentsConfig) -> tuple[Path, Path, str, str]:
    lego = web_dir(cfg) / "lego"
    env_dir = web_dir(cfg) / "run"
    return lego, env_dir, f"{_vm_web_dir(cfg)}/lego", f"{_vm_web_dir(cfg)}/run"


def _run_lego(
    cfg: AgentsConfig, state: dict[str, Any], *, random_sleep: bool, force: bool = False
) -> mp.MpResult:
    domain = _require_domain(cfg)
    dns = _dns(cfg)
    lego, env_dir, vm_lego, vm_env = _lego_paths(cfg)
    lego.mkdir(parents=True, exist_ok=True)
    secretfile.ensure_private_dir(env_dir)
    env_file = env_dir / "lego.env"
    secretfile.write_private(env_file, secretfile.render_env(dns.lego_env()).encode())
    try:
        compose.require_vm_view(cfg, env_file)
        argv = web_render.lego_argv(
            image=state["images"]["lego"],
            vm_lego_dir=vm_lego,
            vm_env_dir=vm_env,
            domain=domain,
            server=cfg.web.acme_server,
            renew_days=cfg.web.renew_days,
            dns=dns.lego_code,
            email=cfg.web.acme_email,
            random_sleep=random_sleep,
            force=force,
        )
        return _vm(cfg, *argv)
    finally:
        env_file.unlink(missing_ok=True)


def _cert_info(cfg: AgentsConfig, vm_path: str) -> dict[str, Any] | None:
    """serial / not_after / SANs / issuer of a PEM certificate (via openssl in the VM)."""
    res = _vm(
        cfg,
        "openssl",
        "x509",
        "-in",
        vm_path,
        "-noout",
        "-serial",
        "-enddate",
        "-issuer",
        "-ext",
        "subjectAltName",
    )
    if res.returncode != 0:
        return None
    info: dict[str, Any] = {"sans": []}
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("serial="):
            info["serial"] = line.split("=", 1)[1]
        elif line.startswith("notAfter="):
            info["not_after_text"] = line.split("=", 1)[1]
            with contextlib.suppress(ValueError):
                dt = datetime.datetime.strptime(info["not_after_text"], "%b %d %H:%M:%S %Y %Z")
                info["not_after"] = dt.replace(tzinfo=datetime.UTC).isoformat()
        elif line.startswith("issuer="):
            info["issuer"] = line.split("=", 1)[1].strip()
        elif "DNS:" in line:
            info["sans"] = [p.strip().removeprefix("DNS:") for p in line.split(",") if "DNS:" in p]
    return info if info.get("serial") else None


def _install_cert(cfg: AgentsConfig, state: dict[str, Any]) -> bool:
    """Copy lego's certificate into ``.web/certs/`` when it differs from the
    one installed. Returns True when it installed a new one."""
    domain = _require_domain(cfg)
    stem = web_render.lego_cert_name(domain)
    lego, _env, vm_lego, _vm_env = _lego_paths(cfg)
    src_crt = lego / "certificates" / f"{stem}.crt"
    src_key = lego / "certificates" / f"{stem}.key"
    if not src_crt.is_file() or not src_key.is_file():
        raise RuntimeFailure(
            f"lego produced no certificate for *.{domain} (expected {src_crt.name})"
        )
    info = _cert_info(cfg, f"{vm_lego}/certificates/{stem}.crt")
    if info is None:
        raise RuntimeFailure(f"can't read the certificate lego wrote ({src_crt.name})")
    if f"*.{domain}" not in info["sans"]:
        raise RuntimeFailure(f"lego's certificate doesn't cover *.{domain} (SANs: {info['sans']})")
    certs = web_dir(cfg) / "certs"
    certs.mkdir(parents=True, exist_ok=True)
    if (state.get("cert") or {}).get("serial") == info["serial"] and (
        certs / "wildcard.crt"
    ).is_file():
        return False
    for src, dst_name in ((src_crt, "wildcard.crt"), (src_key, "wildcard.key")):
        tmp = certs / f".{dst_name}.{os.getpid()}.new"
        secretfile.write_private(tmp, src.read_bytes())
        os.replace(tmp, certs / dst_name)
    compose.require_vm_view(cfg, certs / "wildcard.crt")
    compose.require_vm_view(cfg, certs / "wildcard.key")
    state["cert"] = info
    write_state(cfg, state)
    return True


def _obtain_cert(
    cfg: AgentsConfig, state: dict[str, Any], *, random_sleep: bool, force: bool = False
) -> bool:
    res = _run_lego(cfg, state, random_sleep=random_sleep, force=force)
    if res.returncode != 0:
        # lego logs to stdout; stderr carries Docker's own notices
        lines = [
            ln
            for ln in f"{res.stdout or ''}\n{res.stderr or ''}".strip().splitlines()
            if ln.strip() and "IPv4 forwarding is disabled" not in ln
        ]
        err = "\n".join(lines[-5:])
        state["last_renew"] = {"at": _now(), "ok": False, "error": ui.redact_secrets(err)[:600]}
        write_state(cfg, state)
        raise RuntimeFailure(
            f"lego (ACME DNS-01 via {_provider(cfg)}) failed:\n{ui.redact_secrets(err)}"
        )
    changed = _install_cert(cfg, state)
    state["last_renew"] = {"at": _now(), "ok": True, "error": None}
    write_state(cfg, state)
    return changed


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- Caddy config


def _routes(cfg: AgentsConfig, state: dict[str, Any]) -> dict[str, str]:
    # the domain the deployment was set up with (unexpose/remove must work
    # whatever today's config says)
    domain = str(state.get("domain") or "") or _require_domain(cfg)
    out: dict[str, str] = {}
    for name, info in (state.get("agents") or {}).items():
        if info.get("routed"):
            out[web_render.hostname(name, domain)] = f"{info['service']}:{info['port']}"
    return out


def _proxy_running(cfg: AgentsConfig) -> bool:
    res = _vm(cfg, "docker", "inspect", "-f", "{{.State.Running}}", compose.WEB_PROXY_SERVICE)
    return res.returncode == 0 and res.stdout.strip() == "true"


def _write_caddyfile(cfg: AgentsConfig, state: dict[str, Any], *, reload: bool) -> None:
    """Render → stage → ``caddy validate`` → atomic rename → reload →
    verify. Validation runs in the proxy when it's up (the staged file is in
    its mounted config dir), else in a throwaway container of the same image."""
    caddy_dir = web_dir(cfg) / "caddy"
    caddy_dir.mkdir(parents=True, exist_ok=True)
    content = web_render.render_caddyfile(_routes(cfg, state))
    stage = caddy_dir / "Caddyfile.new"
    stage.write_text(content, encoding="utf-8")
    compose.require_vm_view(cfg, stage)
    vm_caddy = f"{_vm_web_dir(cfg)}/caddy"
    vm_certs = f"{_vm_web_dir(cfg)}/certs"
    if _proxy_running(cfg):
        res = _vm(
            cfg,
            "docker",
            "exec",
            compose.WEB_PROXY_SERVICE,
            "caddy",
            "validate",
            "--config",
            "/etc/caddy/Caddyfile.new",
            "--adapter",
            "caddyfile",
        )
    else:
        res = _vm(
            cfg,
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            f"{vm_caddy}:/etc/caddy:ro",
            "-v",
            f"{vm_certs}:/certs:ro",
            state["images"]["caddy"],
            "caddy",
            "validate",
            "--config",
            "/etc/caddy/Caddyfile.new",
            "--adapter",
            "caddyfile",
        )
    if res.returncode != 0:
        stage.unlink(missing_ok=True)
        err = (res.stderr or res.stdout or "").strip().splitlines()
        raise RuntimeFailure(
            f"the rendered Caddy config doesn't validate: {err[-1] if err else res.returncode}"
        )
    os.replace(stage, caddy_dir / "Caddyfile")
    compose.require_vm_view(cfg, caddy_dir / "Caddyfile")
    if reload and _proxy_running(cfg):
        _reload_proxy(cfg, force=False)


def _reload_proxy(cfg: AgentsConfig, *, force: bool) -> None:
    """``caddy reload`` in the running proxy. ``force``: also when the
    Caddyfile is unchanged (Caddy otherwise skips it, keeping an old
    certificate loaded)."""
    argv = ["docker", "exec", compose.WEB_PROXY_SERVICE, "caddy", "reload"]
    if force:
        argv.append("--force")
    argv += ["--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
    _need(_vm(cfg, *argv), "caddy reload")


def _ensure_served(cfg: AgentsConfig, state: dict[str, Any]) -> bool:
    """Make the running proxy serve the installed certificate: force a
    reload when the served serial differs. Every `up`/`renew` calls it, so a
    reload that failed after a renewal is retried instead of forgotten.
    Returns whether it reloaded."""
    want = (state.get("cert") or {}).get("serial")
    if not want or not _proxy_running(cfg):
        return False
    probe = f"agx-probe.{state.get('domain') or _require_domain(cfg)}"
    served = _served_serial(cfg, probe)
    if served is None or served == want:  # None: couldn't tell (starting); verify decides
        return False
    _reload_proxy(cfg, force=True)
    return True


def _https_probe(cfg: AgentsConfig, host: str, path: str) -> tuple[int, str]:
    """HTTP status + body of ``https://host<path>`` through the proxy's
    loopback listener (from the VM; certificate checked separately)."""
    port = cfg.web.tls_port
    script = (
        f"curl -sk --max-time 10 -o /tmp/agx-web-probe.$$ -w '%{{http_code}}' "
        f"--resolve {shlex.quote(host)}:{port}:127.0.0.1 {shlex.quote(f'https://{host}:{port}{path}')}; "
        "echo; head -c 2000 /tmp/agx-web-probe.$$; rm -f /tmp/agx-web-probe.$$"
    )
    res = _sh(cfg, script)
    first, _, body = (res.stdout or "").partition("\n")
    try:
        return int(first.strip() or "0"), body
    except ValueError:
        return 0, body


def _served_serial(cfg: AgentsConfig, host: str) -> str | None:
    """Serial of the certificate the proxy presents for ``host``."""
    script = (
        f"echo | openssl s_client -connect 127.0.0.1:{cfg.web.tls_port} "
        f"-servername {shlex.quote(host)} 2>/dev/null | openssl x509 -noout -serial 2>/dev/null"
    )
    out = (_sh(cfg, script).stdout or "").strip()
    return out.split("=", 1)[1] if out.startswith("serial=") else None


# ---------------------------------------------------------------- set-token / set-domain


def set_token(*, token_file: Path, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> None:
    """Store the DNS provider's API token (Cloudflare: Zone:Read + DNS:Edit
    on one zone; Hetzner: read & write in the project holding the zone)."""
    cfg = cfg_mod.load(config_path)
    provider = cfg.web.dns_provider
    recorded = read_state(cfg).get("dns_provider")
    if recorded and recorded != provider:
        raise UserError(
            f"agx web is set up with {recorded}, web.dns_provider is now {provider}; "
            "set it back, or `agx web destroy` first"
        )
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise UserError(f"can't read {token_file}: {e.strerror}") from e
    if not token or any(c.isspace() for c in token):
        raise UserError(f"{token_file} must contain just the token")
    secretfile.check_value(f"{provider} token", token)
    dns = dnsapi.provider(provider, token)
    if cfg.web.domain:
        dns.zone_id(_token_zone_name(cfg))  # proves the token sees the zone before storing
    with compose.acquire_lock(cfg.paths.host_data_dir):
        secretfile.ensure_private_dir(web_dir(cfg))
        data = secretfile.read_private_json(_secrets_path(cfg)) or {}
        secretfile.write_private_json(_secrets_path(cfg), {**data, f"{provider}_token": token})
    ui.emit(
        {"stored": True, "dns_provider": provider},
        human=f"web: {dns.name} token stored (0600); it is only ever handed to lego",
    )


def set_domain(
    domain: str,
    *,
    dns_provider: str | None = None,
    acme_alias: str | None = None,
    config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH,
) -> None:
    cfg = cfg_mod.load(config_path)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        state = read_state(cfg)
        if is_installed(cfg) and state.get("domain") not in (None, domain):
            raise UserError("web is set up for another domain; `agx web destroy` first")
        provider = dns_provider or cfg.web.dns_provider
        if is_installed(cfg) and state.get("dns_provider") not in (None, provider):
            raise UserError(f"web is set up with {state['dns_provider']}; `agx web destroy` first")
        alias = cfg.web.acme_alias if acme_alias is None else acme_alias
        if is_installed(cfg) and "acme_alias" in state and state["acme_alias"] != alias:
            raise UserError("web is set up with another acme alias; `agx web destroy` first")
        cfg.web = cfg_mod.WebConfig.model_validate(
            {
                **cfg.web.model_dump(),
                "domain": domain,
                "dns_provider": provider,
                "acme_alias": alias,
            }
        )
        cfg_mod.save(cfg, config_path)
    ui.emit(
        {
            "domain": cfg.web.domain,
            "dns_provider": cfg.web.dns_provider,
            "acme_alias": cfg.web.acme_alias,
        },
        human=(
            f"web.domain = {cfg.web.domain} (DNS at {cfg.web.dns_provider}); "
            f"agents become <agent>.{cfg.web.domain}. Next: `agx web set-token --file <path>` "
            f"with {dnsapi.token_hint(cfg.web.dns_provider, cfg.web.acme_alias or cfg.web.domain)}"
            + (
                f". Your records at {cfg.web.domain}'s DNS "
                "(agx only checks them): "
                + "; ".join(
                    manual_records(cfg.web.domain, "<the VM's tailnet IPv4>", cfg.web.acme_alias)
                )
                if cfg.web.acme_alias
                else ""
            )
        ),
    )


# ---------------------------------------------------------------- up


def up(*, upgrade: bool = False, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    payload = up_locked(cfg, lock_held=False, upgrade=upgrade)
    ui.emit(payload, human=_human_status(payload))
    return payload


def up_locked(cfg: AgentsConfig, *, lock_held: bool, upgrade: bool = False) -> dict[str, Any]:
    with _maybe_lock(cfg, lock_held):
        _check_supported(cfg)
        domain = _require_domain(cfg)
        journal = _refuse_other_pending(cfg, UP_OP, cfg.vm.name)
        state = read_state(cfg)
        _preflight(cfg, state)
        if journal is None:
            journal = Journal.begin(cfg.paths.host_data_dir, UP_OP, cfg.vm.name, UP_PHASES)
        state.setdefault("deployment", uuid.uuid4().hex[:12])
        state.setdefault("dns_provider", cfg.web.dns_provider)
        state.setdefault("acme_alias", cfg.web.acme_alias)
        state.setdefault("agents", {})
        state["domain"] = domain
        state["subnet"] = state.get("subnet") or cfg.web.subnet
        if not journal.is_phase_done("pins"):
            state["images"] = _resolve_pins(cfg, state, upgrade=upgrade)
            write_state(cfg, state)
            journal.advance("pins")
        if not journal.is_phase_done("dns"):
            _sync_dns(cfg, state)
            journal.advance("dns")
        if not journal.is_phase_done("cert"):
            if not (web_dir(cfg) / "certs" / "wildcard.crt").is_file() or _cert_due(cfg, state):
                ui.progress(
                    f"web: obtaining the certificate for *.{domain} (ACME DNS-01 via {state['dns_provider']})..."
                )
                _obtain_cert(cfg, state, random_sleep=False)
            journal.advance("cert")
        if not journal.is_phase_done("config"):
            _write_caddyfile(cfg, state, reload=True)  # reloads only a running proxy
            journal.advance("config")
        if not journal.is_phase_done("compose"):
            doc = compose.read_compose_doc(cfg)
            compose.set_web_blocks(
                doc,
                compose.web_proxy_fragment(
                    image=state["images"]["caddy"],
                    tls_port=cfg.web.tls_port,
                    proxy_ip=web_render.proxy_ip(state["subnet"]),
                ),
                compose.web_networks(
                    subnet=state["subnet"], ip_range=web_render.ip_range(state["subnet"])
                ),
            )
            compose.write_compose_atomically(cfg, doc)
            journal.advance("compose")
        if not journal.is_phase_done("started"):
            compose_runner.up(cfg, compose.WEB_PROXY_SERVICE)
            if not _proxy_running(cfg):
                raise RuntimeFailure(
                    f"{compose.WEB_PROXY_SERVICE} didn't start; see `agx web logs`"
                )
            journal.advance("started")
        if not journal.is_phase_done("serve"):
            _ensure_serve(cfg, state)
            journal.advance("serve")
        if not journal.is_phase_done("cron"):
            _install_cron()
            journal.advance("cron")
        if not journal.is_phase_done("verified"):
            _ensure_served(cfg, state)  # an already-running proxy and a new certificate
            _verify_proxy(cfg, state)
            journal.advance("verified")
        state["installed"] = True
        state["stopped"] = False
        write_state(cfg, state)
        journal.complete()
        return _status_payload(cfg, state)


def _preflight(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    if state.get("dns_provider") and state["dns_provider"] != cfg.web.dns_provider:
        raise UserError(
            f"web.dns_provider changed from {state['dns_provider']} to {cfg.web.dns_provider}; "
            "the record and certificate live at the old one. Set it back, or `agx web destroy` first."
        )
    if "acme_alias" in state and state["acme_alias"] != cfg.web.acme_alias:
        raise UserError(
            f"web.acme_alias changed from {state['acme_alias'] or '(none)'} to "
            f"{cfg.web.acme_alias or '(none)'}; `agx web destroy` first"
        )
    _token(cfg)
    _tailnet_ipv4(cfg)
    if state.get("subnet") and state["subnet"] != cfg.web.subnet:
        raise UserError(
            f"web.subnet changed from {state['subnet']} to {cfg.web.subnet}; agents trust the proxy's "
            "address in the old one. Set it back, or `agx web destroy` and set up again."
        )
    socket_holders = _docker_socket_holders(cfg)
    if socket_holders:
        raise UserError(
            "refusing to run the web stack while an agent can reach the Docker daemon "
            f"({', '.join(socket_holders)}): it could read the certificate key and the DNS token. "
            "`agx reseat` the agent (agx no longer mounts the socket) and remove any socket mount "
            "from docker-compose.override.yml."
        )
    _refuse_override_conflicts(cfg)
    fwd = _node_tcp443(cfg)
    if fwd not in (None, _serve_target(cfg), f"tcp://{_serve_target(cfg)}"):
        raise UserError(
            f"the VM's tailnet port 443 is already served by something else ({fwd}); "
            "remove that `tailscale serve` entry first"
        )
    if not _proxy_running(cfg):
        res = _sh(cfg, f"ss -ltnH 'sport = :{cfg.web.tls_port}' | head -1")
        if (res.stdout or "").strip():
            raise UserError(
                f"VM port {cfg.web.tls_port} is in use; set web.tls_port to a free port"
            )
    _check_subnet_overlap(cfg, state.get("subnet") or cfg.web.subnet)


def _refuse_override_conflicts(cfg: AgentsConfig) -> None:
    """docker-compose.override.yml must not reach into the proxy or the web
    networks: it could swap the image, publish the port beyond loopback, or
    attach containers agx doesn't know about."""
    found = compose.web_override_conflicts(compose.read_override_doc(cfg), managed_networks(cfg))
    if found:
        raise UserError(
            "docker-compose.override.yml has settings for the web proxy or its networks that agx "
            f"didn't write ({'; '.join(found)}); remove them first"
        )


def _check_subnet_overlap(cfg: AgentsConfig, subnet: str) -> None:
    ours = ipaddress.ip_network(subnet)
    res = _vm(cfg, "ip", "-4", "route", "show")
    for line in (res.stdout or "").splitlines():
        dest = line.split()[0] if line.split() else ""
        if dest in ("default", "") or "/" not in dest:
            continue
        with contextlib.suppress(ValueError):
            net = ipaddress.ip_network(dest, strict=False)
            if net.overlaps(ours) and "dev br-" not in line:
                raise UserError(
                    f"web.subnet {subnet} overlaps the VM route {dest}; pick another web.subnet"
                )


def _docker_socket_holders(cfg: AgentsConfig) -> list[str]:
    holders: list[str] = []
    for doc in (compose.read_compose_doc(cfg), compose.read_override_doc(cfg)):
        for name, block in ((doc or {}).get("services") or {}).items():
            for vol in (block or {}).get("volumes") or []:
                text = str(vol.get("source", "") if isinstance(vol, dict) else vol)
                if "docker.sock" in text and name not in holders:
                    holders.append(name)
    return holders


def _cert_due(cfg: AgentsConfig, state: dict[str, Any]) -> bool:
    left = _days_left(state)
    return left is None or left <= cfg.web.renew_days


def _days_left(state: dict[str, Any]) -> float | None:
    na = (state.get("cert") or {}).get("not_after")
    if not na:
        return None
    try:
        end = datetime.datetime.fromisoformat(na)
    except ValueError:
        return None
    return (end - datetime.datetime.now(datetime.UTC)).total_seconds() / 86400


def _ensure_serve(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    fwd = _node_tcp443(cfg)
    target = _serve_target(cfg)
    if fwd in (target, f"tcp://{target}"):
        state["serve"] = {"tcp": 443, "target": target}
        write_state(cfg, state)
        return
    if fwd is not None:
        raise UserError(
            f"the VM's tailnet port 443 is served by something else ({fwd}); remove it first"
        )
    state["serve"] = {"tcp": 443, "target": target, "pending": True}  # intent before the change
    write_state(cfg, state)
    _need(
        _vm(cfg, "sudo", "tailscale", "serve", "--bg", "--tcp=443", f"tcp://{target}"),
        "tailscale serve",
    )
    state["serve"] = {"tcp": 443, "target": target}
    write_state(cfg, state)


def _remove_serve(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    """Remove agx's :443 entry only when it still forwards to the proxy
    (never ``serve reset``: other entries are the user's)."""
    fwd = _node_tcp443(cfg)
    target = _serve_target(cfg)
    if fwd in (target, f"tcp://{target}"):
        _need(
            _vm(cfg, "sudo", "tailscale", "serve", "--tcp=443", "off"),
            "tailscale serve --tcp=443 off",
        )
    elif fwd is not None:
        ui.warn(f"the VM's tailnet port 443 now forwards to {fwd}, not agx's proxy; left alone")
    state.pop("serve", None)
    write_state(cfg, state)


def _verify_proxy(cfg: AgentsConfig, state: dict[str, Any]) -> None:
    domain = _require_domain(cfg)
    probe = f"agx-probe-{uuid.uuid4().hex[:6]}.{domain}"
    serial = _served_serial(cfg, probe)
    want = (state.get("cert") or {}).get("serial")
    if not serial or serial != want:
        raise RuntimeFailure(
            f"the proxy doesn't serve the installed certificate (served {serial or 'none'}, expected {want})"
        )
    code, _body = _https_probe(cfg, probe, "/")
    if code not in (0,):
        raise RuntimeFailure(
            f"the proxy answered an unknown host with HTTP {code} instead of aborting"
        )


# ---------------------------------------------------------------- cron + renew


def _install_cron(binary: str | None = None) -> None:
    import shutil
    import sys

    from agx_cli.export_cmd import _read_crontab, _write_crontab

    existing = _read_crontab()
    if any(CRON_MARKER in ln for ln in existing.splitlines()):
        return
    binary = binary or shutil.which("agx") or sys.argv[0]
    cfg = None
    with contextlib.suppress(Exception):
        cfg = cfg_mod.load()
    log = f"{cfg.paths.host_data_dir}/{RENEW_LOG}" if cfg else "/dev/null"
    line = f"17 3 * * * {binary} --yes web renew --cron >> {log} 2>&1 {CRON_MARKER}"
    _write_crontab("\n".join([*existing.splitlines(), line]).strip() + "\n")


def _remove_cron() -> None:
    from agx_cli.export_cmd import _read_crontab, _write_crontab

    existing = _read_crontab()
    kept = [ln for ln in existing.splitlines() if CRON_MARKER not in ln]
    if len(kept) != len(existing.splitlines()):
        new = "\n".join(kept).strip()
        _write_crontab((new + "\n") if new else "")


def cron_installed() -> bool:
    from agx_cli.export_cmd import _read_crontab

    try:
        return any(CRON_MARKER in ln for ln in _read_crontab().splitlines())
    except CliError:
        return False


def renew(
    *, cron: bool = False, force: bool = False, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH
) -> dict[str, Any]:
    """Renew the wildcard certificate when due (lego decides with
    ``--renew-days``), install it and reload the proxy. Also re-points DNS
    when the VM's tailnet address changed. ``--cron``: quiet unless something
    happened or failed; keeps lego's random pre-renewal sleep."""
    cfg = cfg_mod.load(config_path)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        _check_supported(cfg)
        state = read_state(cfg)
        if not state.get("installed"):
            if cron:
                return {"installed": False}
            raise UserError("agx web isn't set up; run `agx web up` first")
        ip = _tailnet_ipv4(cfg)
        dns = state.get("dns") or {}
        # a failed update is retried; the user's own records are reported by doctor
        if not dns.get("manual") and (dns.get("pending") or dns.get("content") != ip):
            _sync_dns(cfg, state)
        changed = _obtain_cert(cfg, state, random_sleep=cron, force=force)
        # also retries a reload that a past renewal didn't get through
        reloaded = _ensure_served(cfg, state)
        if reloaded:
            _verify_proxy(cfg, state)
        payload = {
            "renewed": changed,
            "reloaded": reloaded,
            "not_after": (state.get("cert") or {}).get("not_after"),
        }
    if not cron or changed:
        ui.emit(
            payload,
            human=(
                f"web: new certificate installed (valid until {payload['not_after']})"
                if changed
                else f"web: certificate not due (valid until {payload['not_after']})"
            ),
        )
    return payload


# ---------------------------------------------------------------- down / destroy / status / logs


def down(*, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> None:
    cfg = cfg_mod.load(config_path)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        _check_supported(cfg)
        _refuse_other_pending(cfg, "", "")
        state = read_state(cfg)
        if not state.get("installed"):
            raise UserError("agx web isn't set up")
        _remove_serve(cfg, state)  # ingress first, then the port behind it
        compose_runner.stop(cfg, compose.WEB_PROXY_SERVICE)
        state["stopped"] = True
        write_state(cfg, state)
    ui.emit(
        {"stopped": True},
        human="web: stopped (agents stay configured; `agx web up` brings it back)",
    )


def destroy(*, purge: bool = False, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> None:
    cfg = cfg_mod.load(config_path)
    state0 = read_state(cfg)
    names = sorted(state0.get("agents") or {})
    if not ui.confirm(
        "Remove the web proxy, its DNS record and serve entry"
        + (f", and stop exposing {', '.join(names)}" if names else "")
        + ("; also delete the stored token, lego account and certificates" if purge else "")
        + "?"
    ):
        raise UserError("aborted")
    with compose.acquire_lock(cfg.paths.host_data_dir):
        _check_supported(cfg)
        # destroy settles half-done expose/unexpose runs itself (below)
        journal = _refuse_other_pending(
            cfg, DESTROY_OP, cfg.vm.name, allow=((EXPOSE_OP, None), (UNEXPOSE_OP, None))
        ) or Journal.begin(cfg.paths.host_data_dir, DESTROY_OP, cfg.vm.name, DESTROY_PHASES)
        state = read_state(cfg)
        if not journal.is_phase_done("unexposed"):
            pending = _journals(cfg)
            for j in pending:
                if j.op == EXPOSE_OP:  # backing out of an interrupted expose
                    j.complete()
            unexposing = {j.name: j for j in pending if j.op == UNEXPOSE_OP}
            to_unexpose = set(state.get("agents") or {}) | set(unexposing)
            to_unexpose |= {j.name for j in pending if j.op == EXPOSE_OP}
            for name in sorted(to_unexpose):
                _unexpose_locked(cfg, name, recreate=True, journal=unexposing.get(name))
                state = read_state(cfg)
            journal.advance("unexposed")
        if not journal.is_phase_done("serve"):
            if state.get("serve"):
                _remove_serve(cfg, state)
            journal.advance("serve")
        if not journal.is_phase_done("proxy"):
            doc = compose.read_compose_doc(cfg)
            if compose.WEB_PROXY_SERVICE in (doc.get("services") or {}):
                compose_runner.rm(cfg, compose.WEB_PROXY_SERVICE)
                compose.remove_web_blocks(doc)
                compose.write_compose_atomically(cfg, doc)
            _remove_networks(cfg)
            journal.advance("proxy")
        if not journal.is_phase_done("dns"):
            dns = state.get("dns") or {}
            if dns.get("marker") and state.get("zone_id"):
                try:
                    _dns(cfg).delete_record(
                        state["zone_id"], name=dns["name"], marker=dns["marker"]
                    )
                except (RuntimeFailure, UserError) as e:
                    raise RuntimeFailure(
                        f"couldn't delete the DNS record {dns['name']} ({e}); run `agx web destroy` again"
                    ) from e
            journal.advance("dns")
        if not journal.is_phase_done("cron"):
            _remove_cron()
            journal.advance("cron")
        if not journal.is_phase_done("state"):
            _state_path(cfg).unlink(missing_ok=True)
            for sub in ("caddy", "certs", "run"):
                _remove_tree(web_dir(cfg) / sub)
            if purge and web_dir(cfg).is_dir():
                # keep the snapshot ledger: it is what refuses restoring a VM
                # snapshot that still carries this deployment's exposure
                keep = _snapshot_record_path(cfg).name
                for child in web_dir(cfg).iterdir():
                    if child.name == keep:
                        continue
                    if child.is_dir() and not child.is_symlink():
                        _remove_tree(child)
                    else:
                        child.unlink(missing_ok=True)
            journal.advance("state")
        journal.complete()
    ui.emit(
        {"destroyed": True, "purged": purge},
        human="web: removed" + (" (token, account and certificates deleted)" if purge else ""),
    )


def _remove_networks(cfg: AgentsConfig) -> None:
    """Remove the web networks by their compose label (`compose rm` leaves
    networks behind), scoped to this compose project. One query per network:
    Docker ANDs repeated filters, which is wanted for project + network but
    would match nothing for two network names."""
    project = shlex.quote(compose_project(cfg))
    for net in (compose.WEB_NETWORK, compose.WEB_EDGE_NETWORK):
        _sh(
            cfg,
            f"for n in $(docker network ls -q --filter label=com.docker.compose.project={project} "
            f"--filter label=com.docker.compose.network={net}); do docker network rm $n; done",
        )


def compose_project(cfg: AgentsConfig) -> str:
    """docker compose's default project name (agx passes no ``-p``): the
    project directory's basename, lowercased, reduced to ``[a-z0-9_-]``."""
    name = re.sub(r"[^a-z0-9_-]", "", Path(str(cfg.paths.vm_agents_root)).name.lower())
    return name or "default"


def _remove_tree(path: Path) -> None:
    import shutil

    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True) if path.is_symlink() else None
        return
    shutil.rmtree(path)


def _status_payload(cfg: AgentsConfig, state: dict[str, Any]) -> dict[str, Any]:
    domain = state.get("domain") or cfg.web.domain
    cert = state.get("cert") or {}
    return {
        "installed": bool(state.get("installed")),
        "stopped": bool(state.get("stopped")),
        "domain": domain,
        "dns": (state.get("dns") or {}).get("content"),
        "cert_not_after": cert.get("not_after"),
        "cert_days_left": None if _days_left(state) is None else round(_days_left(state) or 0, 1),
        "last_renew": state.get("last_renew"),
        "agents": {
            name: {
                "url": f"https://{name}.{domain}",
                "type": info.get("type"),
                "routed": bool(info.get("routed")),
            }
            for name, info in (state.get("agents") or {}).items()
        },
    }


def _human_status(p: dict[str, Any]) -> str:
    if not p.get("installed"):
        return "web: not set up"
    lines = [
        f"web: {'stopped' if p['stopped'] else 'up'} for *.{p['domain']} (DNS → {p['dns']})",
        f"  certificate valid until {p['cert_not_after']} ({p['cert_days_left']} days)",
    ]
    for name, a in sorted(p["agents"].items()):
        lines.append(f"  {name}: {a['url']}" + ("" if a["routed"] else " (not routed yet)"))
    if not p["agents"]:
        lines.append("  no agents exposed yet: `agx web expose <agent>`")
    return "\n".join(lines)


def status(*, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    payload = _status_payload(cfg, read_state(cfg))
    ui.emit(payload, human=_human_status(payload))
    return payload


def logs(*, tail: int = 200, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> None:
    cfg = cfg_mod.load(config_path)
    res = _vm(cfg, "docker", "logs", "--tail", str(tail), compose.WEB_PROXY_SERVICE)
    ui.emit(
        {"logs": ui.sanitize_terminal(res.stdout + res.stderr)},
        human=ui.sanitize_terminal((res.stdout + res.stderr).rstrip()),
    )


# ---------------------------------------------------------------- expose


_HERMES_PROBE: Final = """\
import json, sys, urllib.error, urllib.request
base = sys.argv[1]
def get(path):
    try:
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return r.status, r.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return 0, type(e).__name__
code, body = get("/api/status")
try:
    status = json.loads(body) if code == 200 else {}
except ValueError:
    status = {}
anon, _ = get("/api/config")
print(json.dumps({"status": code, "auth_required": status.get("auth_required"),
                  "providers": status.get("auth_providers") or [], "anonymous_config": anon}))
"""

_OPENCLAW_PROBE: Final = """\
const base = process.argv[1];
async function get(p) {
  try { const r = await fetch(base + p, {signal: AbortSignal.timeout(5000)}); return r.status; }
  catch (e) { return 0; }
}
(async () => {
  console.log(JSON.stringify({health: await get('/healthz'), anonymous_config: await get('/control-ui-config.json')}));
})();
"""


def _agent_kind(cfg: AgentsConfig, name: str) -> tuple[str, str]:
    from agx_cli.agents_cmd import _detect_type_from_compose, service_name

    agent_type = _detect_type_from_compose(cfg, name)
    if agent_type is None:
        raise UserError(f"agent {name!r} not in compose")
    return agent_type, service_name(name, agent_type)


def _ui_port(agent_type: str) -> int:
    return HERMES_UI_PORT if agent_type == "hermes" else OPENCLAW_UI_PORT


def _container_running(cfg: AgentsConfig, svc: str) -> bool:
    res = _vm(cfg, "docker", "inspect", "-f", "{{.State.Running}}", svc)
    return res.returncode == 0 and res.stdout.strip() == "true"


def _effective_service(cfg: AgentsConfig, svc: str) -> dict[str, Any]:
    res = _need(
        _vm(cfg, *compose_runner._base_argv(cfg), "config", "--format", "json"),
        "docker compose config",
    )
    try:
        data = json.loads(res.stdout)
    except ValueError as e:
        raise RuntimeFailure("docker compose config printed no JSON") from e
    block = (data.get("services") or {}).get(svc)
    return block if isinstance(block, dict) else {}


def _non_loopback_publications(cfg: AgentsConfig, svc: str, port: int) -> list[str]:
    """Where the agent's UI port is published outside VM loopback: in the
    effective compose (main + override) and on the running container."""
    found: list[str] = []
    for p in _effective_service(cfg, svc).get("ports") or []:
        if not isinstance(p, dict) or str(p.get("target")) != str(port) or not p.get("published"):
            continue
        host_ip = str(p.get("host_ip") or "0.0.0.0")
        if host_ip not in ("127.0.0.1", "::1", "localhost"):
            found.append(f"compose: {host_ip}:{p.get('published')}->{port}")
    res = _vm(cfg, "docker", "inspect", "-f", "{{json .HostConfig.PortBindings}}", svc)
    with contextlib.suppress(ValueError):
        bindings = json.loads(res.stdout or "null") or {}
        for key, binds in bindings.items():
            if key.split("/")[0] != str(port):
                continue
            for b in binds or []:
                host_ip = str(b.get("HostIp") or "0.0.0.0")
                if host_ip not in ("127.0.0.1", "::1"):
                    found.append(f"running container: {host_ip}:{b.get('HostPort')}->{port}")
    return found


def _agent_web_ip(cfg: AgentsConfig, svc: str) -> str | None:
    res = _vm(
        cfg,
        "docker",
        "inspect",
        "-f",
        "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}={{$v.IPAddress}} {{end}}",
        svc,
    )
    for pair in (res.stdout or "").split():
        net, _, ip = pair.partition("=")
        if (net == compose.WEB_NETWORK or net.endswith("_" + compose.WEB_NETWORK)) and ip:
            return ip
    return None


def _openclaw_get(cfg: AgentsConfig, svc: str, key: str) -> Any:
    from agx_cli.ops import _compose_exec_in_vm_argv

    res = mp.exec_in_vm(
        cfg.vm.name,
        *_compose_exec_in_vm_argv(
            cfg, svc, "openclaw", "config", "get", key, "--json", no_tty=True
        ),
        check=False,
    )
    # Pretty-printed (multi-line) JSON; an unset key prints
    # {"ok": false, "error": {...}}; warnings ("[openclaw] ...") may be mixed in.
    text = "\n".join(
        ln for ln in (res.stdout or "").splitlines() if not ln.startswith("[openclaw]")
    )
    try:
        value = json.loads(text) if text.strip() else None
    except ValueError:
        value = None
    if isinstance(value, dict) and value.get("ok") is False and "error" in value:
        return None  # unset
    if res.returncode != 0:
        # not a verdict on the key: the exec itself failed (container
        # restarting, OpenClaw refusing to start, ...)
        err = (res.stderr or res.stdout or "").strip().splitlines()
        raise RuntimeFailure(
            f"couldn't read OpenClaw's config in {svc} ({err[-1] if err else res.returncode}); "
            "is the gateway running? See `agx logs` for why it isn't"
        )
    return value


def openclaw_problems(cfg: AgentsConfig, svc: str, host: str, proxy: str) -> list[str]:
    """What keeps an OpenClaw gateway from being exposed through the proxy,
    as ``openclaw config set`` commands to run (agx never writes OpenClaw's
    config). Requirements from OpenClaw's gateway (2026.10+): shared-secret
    auth, exactly the proxy trusted, the https origin allowed, no fallback
    that would treat or attribute requests loosely."""
    origin = f"https://{host}"
    problems: list[str] = []
    if _openclaw_get(cfg, svc, "gateway.auth.mode") not in ("token", "password"):
        problems.append(
            "openclaw config set gateway.auth.mode token   (then: openclaw doctor --generate-gateway-token)"
        )
    trusted = _openclaw_get(cfg, svc, "gateway.trustedProxies")
    if not isinstance(trusted, list) or sorted(str(t) for t in trusted) not in (
        [proxy],
        [f"{proxy}/32"],
    ):
        problems.append(f"openclaw config set gateway.trustedProxies '[\"{proxy}\"]' --strict-json")
    origins = _openclaw_get(cfg, svc, "gateway.controlUi.allowedOrigins")
    if origins is None:
        ok = _openclaw_get(cfg, svc, "gateway.publicOrigin") == origin
    else:
        ok = isinstance(origins, list) and origin in origins and "*" not in origins
    if not ok:
        problems.append(
            f"openclaw config set gateway.controlUi.allowedOrigins '[\"{origin}\"]' --strict-json"
        )
    for key in (
        "gateway.controlUi.dangerouslyAllowHostHeaderOriginFallback",
        "gateway.allowRealIpFallback",
    ):
        if _openclaw_get(cfg, svc, key):
            problems.append(f"openclaw config set {key} false")
    cidrs = _openclaw_get(cfg, svc, "gateway.nodes.pairing.autoApproveCidrs")
    if cidrs:
        problems.append(
            "openclaw config set gateway.nodes.pairing.autoApproveCidrs '[]' --strict-json"
        )
    return problems


def _probe_agent(cfg: AgentsConfig, agent_type: str, svc: str, port: int) -> dict[str, Any]:
    """Rule 6 admission: ask the agent's UI on its agx-web address (not
    loopback, the address the proxy will use) whether sign-in is enforced.
    Retries while the UI starts."""
    import time

    ip = _agent_web_ip(cfg, svc)
    if not ip:
        raise RuntimeFailure(f"{svc} isn't on the {compose.WEB_NETWORK} network")
    from agx_cli.ops import _compose_exec_in_vm_argv  # ops imports this module

    base = f"http://{ip}:{port}"
    # as the runtime user, never container root (older Hermes images have an
    # agent-writable directory on root's PATH)
    if agent_type == "hermes":
        cmd: tuple[str, ...] = ("python3", "-c", _HERMES_PROBE, base)
    else:
        cmd = ("node", "-e", _OPENCLAW_PROBE, base)
    argv = _compose_exec_in_vm_argv(cfg, svc, *cmd, no_tty=True)
    last: dict[str, Any] = {}
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        res = _vm(cfg, *argv)
        lines = (res.stdout or "").strip().splitlines()
        with contextlib.suppress(ValueError, IndexError):
            last = json.loads(lines[-1])
        if agent_type == "hermes" and last.get("status") == 200:
            return last
        if agent_type != "hermes" and last.get("anonymous_config") not in (None, 0, 503):
            return last
        time.sleep(3)
    return last


def _admission_ok(agent_type: str, probe: dict[str, Any]) -> str | None:
    """None when sign-in is proven, else why not."""
    if agent_type == "hermes":
        if probe.get("status") != 200:
            return f"its web UI didn't answer ({probe or 'no response'})"
        if probe.get("auth_required") is not True or not probe.get("providers"):
            return "its web UI doesn't require sign-in (configure a sign-in provider, e.g. HERMES_DASHBOARD_BASIC_AUTH_*)"
        if probe.get("anonymous_config") not in (401, 403):
            return f"an anonymous request to /api/config answered {probe.get('anonymous_config')}, not 401/403"
        return None
    if probe.get("anonymous_config") == 403:
        return "the gateway rejects the proxy (gateway.trustedProxies doesn't list it)"
    if probe.get("anonymous_config") not in (401,):
        return f"an anonymous request to /control-ui-config.json answered {probe.get('anonymous_config')}, not 401"
    return None


def expose(name: str, *, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    cfg = cfg_mod.load(config_path)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        payload = _expose_locked(cfg, name)
    ui.emit(
        payload,
        human=f"web: {name} is reachable at {payload['url']} (tailnet only; sign-in required)",
    )
    return payload


def _expose_locked(cfg: AgentsConfig, name: str) -> dict[str, Any]:
    from agx_cli import hermes_config

    _check_supported(cfg)
    domain = _require_domain(cfg)
    host = web_render.hostname(name, domain)
    journal = _refuse_other_pending(cfg, EXPOSE_OP, name)
    state = read_state(cfg)
    if not state.get("installed") or state.get("stopped"):
        raise UserError("agx web isn't up; run `agx web up` first")
    agent_type, svc = _agent_kind(cfg, name)
    port = _ui_port(agent_type)
    proxy = web_render.proxy_ip(state["subnet"])
    current = (state.get("agents") or {}).get(name)
    if journal is None and current and current.get("routed"):
        return {"agent": name, "url": f"https://{host}", "already": True}
    if journal is None:
        journal = Journal.begin(cfg.paths.host_data_dir, EXPOSE_OP, name, EXPOSE_PHASES)

    if not journal.is_phase_done("admitted"):
        if not _container_running(cfg, svc):
            raise UserError(f"{name} isn't running; `agx start {name}` first")
        published = _non_loopback_publications(cfg, svc, port)
        if published:
            raise UserError(
                f"{name}'s web UI port {port} is published outside the VM's loopback "
                f"({'; '.join(published)}). That would bypass the HTTPS proxy: remove the "
                f"publication (usually a `ports:` line for {svc} in docker-compose.override.yml), "
                f"`agx restart {name}`, then expose again."
            )
        override = compose.read_override_doc(cfg)
        oblock = ((override.get("services") or {}).get(svc)) or {}
        if "networks" in oblock or "network_mode" in oblock:
            raise UserError(
                f"docker-compose.override.yml sets networking for {svc}; agx won't change it. "
                f"Add `{compose.WEB_NETWORK}` to its networks yourself or remove the entry, then expose again."
            )
        main_block = (compose.read_compose_doc(cfg).get("services") or {}).get(svc) or {}
        if "networks" in main_block or "network_mode" in main_block:
            raise UserError(
                f"{svc}'s compose block has its own networking; `agx reseat {name}` first"
            )
        shadow: list[Any]
        if state.get("acme_alias"):
            answers = _dig(cfg, "A", host)
            shadow = [] if not answers or _tailnet_ipv4(cfg) in answers else answers
        else:
            shadow = _dns(cfg).shadowing_records(state["zone_id"], host=host)
        if shadow:
            raise UserError(
                f"{_provider(cfg)} DNS has a record for {host} that overrides the wildcard; "
                f"remove it to expose {name}"
            )
        if agent_type == "openclaw":
            problems = openclaw_problems(cfg, svc, host, proxy)
            if problems:
                raise UserError(
                    f"{name}'s OpenClaw gateway isn't ready to sit behind the proxy. Run in it "
                    f"(`agx exec {name} -- <command>`), restart it, then expose again:\n  "
                    + "\n  ".join(problems)
                )
        journal.advance("admitted")

    if not journal.is_phase_done("agent_config"):
        entry: dict[str, Any] = {"type": agent_type, "service": svc, "port": port, "routed": False}
        if agent_type == "hermes":
            doc = hermes_config.read_doc(cfg, name)
            wanted = _hermes_values(host, proxy, port)
            entry["previous"] = {key: _get_path(doc, key) for key in wanted}
            entry["written"] = wanted
        # recorded BEFORE the agent's config changes: a crash in between must
        # leave unexpose the values to restore
        state.setdefault("agents", {})[name] = entry
        write_state(cfg, state)
        if agent_type == "hermes":
            for key, value in wanted.items():
                _set_path(doc, key, value)
            hermes_config.write_atomically(cfg, name, doc)
        journal.advance("agent_config")

    if not journal.is_phase_done("network"):
        override = compose.read_override_doc(cfg)
        block = override.setdefault("services", {}).setdefault(svc, {})
        nets = ["default", compose.WEB_NETWORK]
        block["networks"] = nets
        secretfile.write_private_json(_manifest_path(cfg, name), {"networks": nets})
        compose.write_override_validated(cfg, override)
        journal.advance("network")

    if not journal.is_phase_done("recreated"):
        compose_runner.up(cfg, svc)
        if agent_type == "hermes":
            from agx_cli import ops

            ops.wait_for_hermes_gateway(cfg, svc, name)
        journal.advance("recreated")

    if not journal.is_phase_done("probed"):
        probe = _probe_agent(cfg, agent_type, svc, port)
        why = _admission_ok(agent_type, probe)
        if why:
            raise UserError(
                f"not exposing {name}: {why}. Fix it and run `agx web expose {name}` again, "
                f"or `agx web unexpose {name}` to back out."
            )
        journal.advance("probed")

    if not journal.is_phase_done("routed"):
        state = read_state(cfg)
        state["agents"][name]["routed"] = True
        write_state(cfg, state)
        try:
            _write_caddyfile(cfg, state, reload=True)
            _verify_route(cfg, agent_type, host)
        except Exception:
            state["agents"][name]["routed"] = False
            write_state(cfg, state)
            with contextlib.suppress(Exception):
                _write_caddyfile(cfg, state, reload=True)
            raise
        journal.advance("routed")
    journal.complete()
    return {"agent": name, "url": f"https://{host}", "type": agent_type}


def _verify_route(cfg: AgentsConfig, agent_type: str, host: str) -> None:
    if agent_type == "hermes":
        code, body = _https_probe(cfg, host, "/api/status")
        try:
            data = json.loads(body) if code == 200 else {}
        except ValueError:
            data = {}
        anon, _ = _https_probe(cfg, host, "/api/config")
        if code != 200 or data.get("auth_required") is not True or anon not in (401, 403):
            raise RuntimeFailure(
                f"the route to {host} doesn't behave (status {code}, anonymous /api/config {anon})"
            )
    else:
        anon, _ = _https_probe(cfg, host, "/control-ui-config.json")
        if anon != 401:
            raise RuntimeFailure(
                f"the route to {host} answers an anonymous request with {anon}, not 401"
            )


def _hermes_values(host: str, proxy: str, port: int) -> dict[str, Any]:
    return {
        "webapp.enabled": True,
        "webapp.host": "0.0.0.0",
        "webapp.port": port,
        "webapp.public_url": f"https://{host}",
        "dashboard.trusted_proxies": [proxy],
    }


def _get_path(doc: Any, dotted: str) -> Any:
    node = doc
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _set_path(doc: Any, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = doc
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def _del_path(doc: Any, dotted: str) -> None:
    """Delete a dotted key and the parent mappings that end up empty
    (agx created them when it set the key)."""
    parts = dotted.split(".")
    chain = [doc]
    for part in parts[:-1]:
        node = chain[-1].get(part) if isinstance(chain[-1], dict) else None
        if not isinstance(node, dict):
            return
        chain.append(node)
    chain[-1].pop(parts[-1], None)
    for i in range(len(chain) - 1, 0, -1):
        if chain[i]:
            break
        chain[i - 1].pop(parts[i - 1], None)


# ---------------------------------------------------------------- unexpose


def unexpose(name: str, *, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH) -> None:
    cfg = cfg_mod.load(config_path)
    with compose.acquire_lock(cfg.paths.host_data_dir):
        _check_supported(cfg)
        # unexpose is how an interrupted expose of this agent is backed out
        journal = _refuse_other_pending(cfg, UNEXPOSE_OP, name, allow=((EXPOSE_OP, name),))
        pending_expose = [j for j in _journals(cfg) if j.op == EXPOSE_OP and j.name == name]
        for j in pending_expose:
            j.complete()
        if not is_exposed(cfg, name) and journal is None and not pending_expose:
            raise UserError(f"{name} isn't exposed")
        _unexpose_locked(cfg, name, recreate=True, journal=journal)
    ui.emit({"agent": name, "exposed": False}, human=f"web: {name} is no longer exposed")


def _unexpose_locked(
    cfg: AgentsConfig,
    name: str,
    *,
    recreate: bool,
    journal: Journal | None,
    touch_agent: bool = True,
) -> None:
    """Withdraw the route first (nothing reaches the agent through the proxy
    from then on), then the network entry, then the agent's settings."""
    from agx_cli import hermes_config

    if journal is None:
        journal = Journal.begin(cfg.paths.host_data_dir, UNEXPOSE_OP, name, UNEXPOSE_PHASES)
    state = read_state(cfg)
    entry = (state.get("agents") or {}).get(name) or {}
    svc = str(entry.get("service") or "")
    if not svc:
        with contextlib.suppress(UserError):
            svc = _agent_kind(cfg, name)[1]
    if not journal.is_phase_done("unrouted"):
        if entry.get("routed"):
            entry["routed"] = False
            write_state(cfg, state)
        # re-rendered on every unfinished attempt: a reload that failed after
        # the state said "unrouted" must not be skipped on the retry
        if state.get("installed") and _proxy_running(cfg):
            _write_caddyfile(cfg, state, reload=True)
        journal.advance("unrouted")
    if not journal.is_phase_done("network"):
        manifest = secretfile.read_private_json(_manifest_path(cfg, name)) or {}
        override = compose.read_override_doc(cfg)
        block = (override.get("services") or {}).get(svc) if svc else None
        if block is not None and "networks" in block:
            if owns_networks(block.get("networks"), manifest.get("networks")):
                del block["networks"]
                if not block:
                    del override["services"][svc]
                compose.write_override_validated(cfg, override)
            else:
                ui.warn(
                    f"{svc}'s networks in docker-compose.override.yml were changed by hand; left alone"
                )
        _manifest_path(cfg, name).unlink(missing_ok=True)
        journal.advance("network")
    if not journal.is_phase_done("agent_config"):
        written = (entry.get("written") or {}) if touch_agent else {}
        if written and svc and _container_running(cfg, svc):
            doc = hermes_config.read_doc(cfg, name)
            changed = False
            for key, value in written.items():
                if _get_path(doc, key) != value:
                    ui.warn(f"{name}: {key} was changed since agx set it; left alone")
                    continue
                prev = (entry.get("previous") or {}).get(key)
                if prev is None:
                    _del_path(doc, key)
                else:
                    _set_path(doc, key, prev)
                changed = True
            if changed:
                hermes_config.write_atomically(cfg, name, doc)
        elif written:
            ui.warn(
                f"{name} isn't running: its webapp/trusted_proxies settings stay as agx set them"
            )
        journal.advance("agent_config")
    if not journal.is_phase_done("recreated"):
        if recreate and svc and _container_running(cfg, svc):
            compose_runner.up(cfg, svc)  # leaves agx-web; ends its open streams
        journal.advance("recreated")
    state = read_state(cfg)
    (state.get("agents") or {}).pop(name, None)
    write_state(cfg, state)
    journal.complete()


def unexpose_for_remove(cfg: AgentsConfig, name: str) -> None:
    """``agx remove`` (lock held): withdraw the route and the override
    entry; the container and its settings go away with the agent."""
    pending = [j for j in _journals(cfg) if j.name == name and j.op in (EXPOSE_OP, UNEXPOSE_OP)]
    if not is_exposed(cfg, name) and not _manifest_path(cfg, name).exists() and not pending:
        return
    for j in pending:
        if j.op == EXPOSE_OP:  # an interrupted expose of the agent being removed
            j.complete()
    resume = next((j for j in pending if j.op == UNEXPOSE_OP), None)
    _unexpose_locked(cfg, name, recreate=False, journal=resume, touch_agent=False)


# ---------------------------------------------------------------- mobile pairing

MOBILE_PLUGIN: Final = "hermes-mobile-app-connector"


def mobile(
    name: str, *, profile: str | None = None, config_path: Path = cfg_mod.DEFAULT_CONFIG_PATH
) -> None:
    """Install Hermes' mobile-app connector into an exposed Hermes agent
    (explicit, pinned to the image catalog's commit; agx keeps Hermes'
    unattended installs off) and print the address to pair the app with."""
    from agx_cli import hermes_config
    from agx_cli.memory import catalog

    cfg = cfg_mod.load(config_path)
    profile = hermes_config.normalize_profile(profile)
    agent_type, svc = _agent_kind(cfg, name)
    if agent_type != "hermes":
        raise UserError("the mobile app pairs with Hermes agents only")
    info = (read_state(cfg).get("agents") or {}).get(name) or {}
    if not info.get("routed"):
        raise UserError(
            f"expose {name} first (`agx web expose {name}`): the app pairs over its https address"
        )
    pin = catalog.catalog_pin(cfg, name, MOBILE_PLUGIN)
    if pin is None:
        raise UserError(f"{name}'s image has no catalog entry for {MOBILE_PLUGIN}")
    repo, sha = pin
    if not ui.confirm(
        f"Install {MOBILE_PLUGIN} into {name}{f' (profile {profile})' if profile else ''} from {repo} at {sha[:12]}? "
        "It runs inside the agent with its credentials, adds push/device tools and dashboard routes."
    ):
        raise UserError("aborted")
    with compose.acquire_lock(cfg.paths.host_data_dir):
        res = catalog._exec(
            cfg,
            svc,
            profile,
            "hermes",
            "plugins",
            "install",
            MOBILE_PLUGIN,
            "--ref",
            sha,
            "--yes-deps",
            "--enable",
        )
        if catalog.plugin_state(cfg, name, MOBILE_PLUGIN, profile) != "installed":
            err = (res.stderr or res.stdout or "").strip().splitlines()
            raise RuntimeFailure(
                f"{MOBILE_PLUGIN} didn't install: {err[-1] if err else res.returncode}"
            )
    domain = _require_domain(cfg)
    url = f"https://{web_render.hostname(name, domain)}"
    ui.emit(
        {"agent": name, "plugin": MOBILE_PLUGIN, "ref": sha, "pair_url": url},
        human=(
            f"web: {MOBILE_PLUGIN} installed in {name}. Restart it (`agx restart {name}`), sign in at {url} on "
            "a device in your tailnet and pair the Hermes app from its settings."
        ),
    )


# ---------------------------------------------------------------- lifecycle hooks


def refuse_if_exposed(cfg: AgentsConfig, name: str, action: str) -> None:
    if is_exposed(cfg, name):
        raise UserError(
            f"{name} is exposed over HTTPS; `agx web unexpose {name}` before you {action} it"
        )


def refuse_while_up(cfg: AgentsConfig, action: str) -> None:
    state = read_state(cfg)
    if state.get("installed") and not state.get("stopped"):
        raise UserError(f"agx web is up; `agx web down` (or `agx web destroy`) before {action}")


def refuse_if_installed(cfg: AgentsConfig, action: str) -> None:
    if is_installed(cfg):
        raise UserError(f"agx web is set up; `agx web destroy` before {action}")


def current_blocks(doc: Any) -> dict[str, Any]:
    """The proxy service + web networks of ``doc`` (for agent rollback)."""
    services = doc.get("services") or {}
    nets = doc.get("networks") or {}
    return {
        "proxy": services.get(compose.WEB_PROXY_SERVICE),
        "networks": {
            n: nets[n] for n in (compose.WEB_NETWORK, compose.WEB_EDGE_NETWORK) if n in nets
        },
    }


def merge_blocks(doc: Any, blocks: dict[str, Any]) -> None:
    """Replace whatever web state ``doc`` (a restored archive's compose) has
    with today's ``blocks``: the override may reference agx-web."""
    compose.remove_web_blocks(doc)
    if blocks.get("proxy") is not None:
        compose.set_web_blocks(doc, blocks["proxy"], blocks["networks"])


def _snapshot_record_path(cfg: AgentsConfig) -> Path:
    return web_dir(cfg) / "snapshots.json"


def _fingerprint(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "installed": bool(state.get("installed")),
        "routed": sorted(n for n, a in (state.get("agents") or {}).items() if a.get("routed")),
        "serve": bool(state.get("serve")),
    }


def record_snapshot(cfg: AgentsConfig, snapshot: str) -> None:
    """``vm.take_snapshot``: remember what the snapshot's Docker + tailscaled
    state exposes (its containers and serve entry come back on restore)."""
    state = read_state(cfg)
    if not state:
        return
    path = _snapshot_record_path(cfg)
    record = secretfile.read_private_json(path) or {}
    record[snapshot] = _fingerprint(state)
    secretfile.write_private_json(path, record)


def check_snapshot_restore(cfg: AgentsConfig, snapshot: str) -> None:
    """Before a VM snapshot restore stops anything: refuse when the snapshot
    could bring back an exposure that agx has since withdrawn."""
    state = read_state(cfg)
    rec = (secretfile.read_private_json(_snapshot_record_path(cfg)) or {}).get(snapshot)
    current = _fingerprint(state)
    if rec is None:
        if state.get("installed"):
            raise UserError(
                f"refusing to restore VM snapshot {snapshot!r}: it was taken before agx web was set up "
                "(or by another tool). `agx web destroy` first, or roll back without it "
                "(`agx rollback <name> --no-vm-snapshot`)."
            )
        return
    extra = sorted(set(rec.get("routed") or []) - set(current["routed"]))
    if extra or (rec.get("serve") and not current["serve"]):
        what = ", ".join(extra) if extra else "the tailnet :443 entry"
        raise UserError(
            f"refusing to restore VM snapshot {snapshot!r}: it would bring back HTTPS exposure "
            f"that was withdrawn since ({what}). Expose it again first, or roll back without the snapshot."
        )


def after_snapshot_restore(cfg: AgentsConfig, *, lock_held: bool) -> None:
    """After a VM snapshot restore: re-apply today's config (Caddyfile,
    serve entry, DNS) through the normal `up`, or keep it stopped."""
    state = read_state(cfg)
    if not state.get("installed"):
        return
    if state.get("stopped"):
        with contextlib.suppress(Exception):
            _remove_serve(cfg, state)
        compose_runner.stop(cfg, compose.WEB_PROXY_SERVICE)
        return
    try:
        up_locked(cfg, lock_held=lock_held)
    except Exception as e:
        ui.warn(f"web did not come back after the snapshot restore ({e}); run `agx web up`")


def rebuild_hint(cfg: AgentsConfig) -> str | None:
    if not is_installed(cfg):
        return None
    return (
        "agx web: the new VM has a fresh tailnet identity. Run `agx tailscale up`, then `agx web up` "
        "(re-points DNS, re-adds the :443 entry, re-pulls the pinned images)."
    )


# ---------------------------------------------------------------- doctor


def doctor_rows(cfg: AgentsConfig) -> list[tuple[str, str, str]]:
    """``(check, ok|warn, detail)``; all warn, never fail (a web problem must
    not roll back an unrelated agent upgrade). Nothing when not set up."""
    state = read_state(cfg)
    if not state.get("installed"):
        return []
    rows: list[tuple[str, str, str]] = []
    if state.get("stopped"):
        return [("web_proxy", "ok", "stopped with `agx web down`")]
    try:
        running = _proxy_running(cfg)
        rows.append(
            (
                "web_proxy",
                "ok" if running else "warn",
                "running" if running else "the proxy isn't running; `agx web up`",
            )
        )
        left = _days_left(state)
        last = state.get("last_renew") or {}
        cert_problems: list[str] = []
        if left is None or left < WARN_DAYS:
            cert_problems.append(
                f"certificate expires in {left:.0f} days" if left is not None else "no certificate"
            )
        if last and not last.get("ok"):
            cert_problems.append(f"last renewal failed: {last.get('error')}")
        if not cron_installed():
            cert_problems.append(
                "the daily renewal cron entry is missing (`agx web up` re-adds it)"
            )
        rows.append(
            (
                "web_cert",
                "warn" if cert_problems else "ok",
                "; ".join(cert_problems) or f"valid for {left:.0f} more days",
            )
        )
        try:
            ip = _tailnet_ipv4(cfg)
            dns = state.get("dns") or {}
            dns_ip = dns.get("content")
            if dns.get("manual"):
                seen = _dig(cfg, "A", f"agx-probe-{uuid.uuid4().hex[:8]}.{state['domain']}")
                rows.append(
                    (
                        "web_dns",
                        "ok" if ip in seen else "warn",
                        f"*.{state['domain']} → {ip} (your record)"
                        if ip in seen
                        else f"*.{state['domain']} resolves to {', '.join(seen) or 'nothing'}; "
                        f"the VM is {ip} now: update that A record at your DNS provider",
                    )
                )
            elif dns.get("pending"):
                rows.append(
                    (
                        "web_dns",
                        "warn",
                        f"the last update of *.{state['domain']} (→ {dns_ip}) didn't complete; "
                        "`agx web renew` retries it",
                    )
                )
            else:
                rows.append(
                    (
                        "web_dns",
                        "ok" if dns_ip == ip else "warn",
                        f"*.{state['domain']} → {dns_ip}"
                        if dns_ip == ip
                        else f"DNS points at {dns_ip}, the VM is {ip} now; `agx web renew` re-points it",
                    )
                )
        except UserError as e:
            rows.append(("web_dns", "warn", str(e)))
        fwd = _node_tcp443(cfg)
        target = _serve_target(cfg)
        rows.append(
            (
                "web_serve",
                "ok" if fwd in (target, f"tcp://{target}") else "warn",
                "tailnet :443 → proxy"
                if fwd in (target, f"tcp://{target}")
                else f"tailnet :443 isn't forwarded to the proxy ({fwd or 'nothing'}); `agx web up`",
            )
        )
        domain = state["domain"]
        for name, info in sorted((state.get("agents") or {}).items()):
            if not info.get("routed"):
                rows.append(
                    (f"{name}.web_url", "warn", f"expose of {name} didn't finish; run it again")
                )
                continue
            host = web_render.hostname(name, domain)
            try:
                _verify_route(cfg, str(info.get("type")), host)
                rows.append((f"{name}.web_url", "ok", f"https://{host}: sign-in required"))
            except RuntimeFailure as e:
                rows.append((f"{name}.web_url", "warn", str(e)))
            published = _non_loopback_publications(
                cfg, str(info.get("service")), int(info.get("port") or 0)
            )
            if published:
                rows.append(
                    (
                        f"{name}.web_url",
                        "warn",
                        f"its UI port is also published outside the VM's loopback: {'; '.join(published)}",
                    )
                )
    except CliError as e:
        rows.append(("web_proxy", "warn", f"check failed: {e}"))
    return rows
