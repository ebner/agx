"""web_render: pure renderers for `agx web`."""

from __future__ import annotations

import pytest

from agx_cli import compose, web_render
from agx_cli.errors import UserError


def test_proxy_ip_and_ip_range_keep_the_proxy_out_of_the_dynamic_pool() -> None:
    assert web_render.proxy_ip("172.31.250.0/24") == "172.31.250.2"
    assert web_render.ip_range("172.31.250.0/24") == "172.31.250.128/25"
    assert web_render.proxy_ip("10.77.0.0/20") == "10.77.0.2"
    assert web_render.ip_range("10.77.0.0/20") == "10.77.8.0/21"


@pytest.mark.parametrize("name", ["coder", "coder2", "my-agent", "a"])
def test_valid_labels(name: str) -> None:
    assert web_render.hostname(name, "agents.example.com") == f"{name}.agents.example.com"


@pytest.mark.parametrize("name", ["my_agent", "trailing-", "-lead", "x" * 64, "Upper"])
def test_names_that_cant_be_hostnames_are_refused(name: str) -> None:
    with pytest.raises(UserError, match="hostname label"):
        web_render.check_agent_label(name)


def test_caddyfile_routes_exact_hosts_and_aborts_everything_else() -> None:
    text = web_render.render_caddyfile(
        {
            "personal.agents.example.com": "openclaw-personal:18789",
            "coder.agents.example.com": "hermes-coder:9119",
        }
    )
    assert text == (
        "# MANAGED BY agx (`agx web`). DO NOT EDIT: rewritten on every expose/unexpose/up.\n"
        "{\n"
        "\tadmin localhost:2019\n"
        "\tauto_https off\n"
        "\tstorage file_system /data\n"
        "\tservers {\n"
        "\t\tstrict_sni_host on\n"
        "\t}\n"
        "}\n"
        "\n"
        "https://coder.agents.example.com:8443 {\n"
        "\ttls /certs/wildcard.crt /certs/wildcard.key\n"
        "\theader -Server\n"
        "\treverse_proxy hermes-coder:9119 {\n"
        "\t\tstream_close_delay 8h\n"
        "\t}\n"
        "}\n"
        "\n"
        "https://personal.agents.example.com:8443 {\n"
        "\ttls /certs/wildcard.crt /certs/wildcard.key\n"
        "\theader -Server\n"
        "\treverse_proxy openclaw-personal:18789 {\n"
        "\t\tstream_close_delay 8h\n"
        "\t}\n"
        "}\n"
        "\n"
        "https://:8443 {\n"
        "\ttls /certs/wildcard.crt /certs/wildcard.key\n"
        "\tabort\n"
        "}\n"
    )
    assert "trusted_proxies" not in text  # clients' X-Forwarded-* stay ignored


def test_caddyfile_without_agents_only_aborts() -> None:
    text = web_render.render_caddyfile({})
    assert "reverse_proxy" not in text
    assert text.rstrip().endswith("abort\n}")


def test_lego_argv() -> None:
    argv = web_render.lego_argv(
        image="goacme/lego@sha256:" + "a" * 64,
        vm_lego_dir="/home/ubuntu/agents/.web/lego",
        vm_env_dir="/home/ubuntu/agents/.web/run",
        domain="agents.example.com",
        server="letsencrypt-staging",
        renew_days=30,
        email="ops@example.com",
        random_sleep=False,
    )
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "/home/ubuntu/agents/.web/run:/run-env:ro" in argv
    i = argv.index("goacme/lego@sha256:" + "a" * 64)
    assert argv[i + 1 :] == [
        "run", "--path", "/data", "--env-file", "/run-env/lego.env", "--accept-tos",
        "--dns", "cloudflare", "--dns.propagation.disable-rns", "--domains", "*.agents.example.com", "--key-type", "EC384",
        "--server", "letsencrypt-staging", "--renew-days", "30", "--log.format", "text",
        "--email", "ops@example.com", "--no-random-sleep",
    ]  # fmt: skip
    # the token never appears on the command line
    assert not any("TOKEN" in a for a in argv)
    assert web_render.lego_cert_name("agents.example.com") == "_.agents.example.com"


def test_proxy_fragment_is_hardened_and_loopback_only() -> None:
    frag = compose.web_proxy_fragment(
        image="caddy@sha256:" + "b" * 64, tls_port=18443, proxy_ip="172.31.250.2"
    )
    assert frag["ports"] == ["127.0.0.1:18443:8443"]
    assert frag["cap_drop"] == ["ALL"]
    assert frag["read_only"] is True
    assert frag["security_opt"] == ["no-new-privileges:true"]
    # directories, not files: a single-file bind keeps the old inode
    assert frag["volumes"] == ["./.web/caddy:/etc/caddy:ro", "./.web/certs:/certs:ro"]
    assert frag["networks"][compose.WEB_NETWORK] == {"ipv4_address": "172.31.250.2"}
    assert compose.WEB_EDGE_NETWORK in frag["networks"]
    nets = compose.web_networks(subnet="172.31.250.0/24", ip_range="172.31.250.128/25")
    assert nets[compose.WEB_NETWORK]["internal"] is True


@pytest.mark.parametrize(
    "role,ref",
    [
        ("caddy", "caddy:2"),
        ("caddy", "goacme/lego@sha256:" + "a" * 64),
        ("lego", "caddy@sha256:" + "a" * 64),
        ("other", "caddy@sha256:" + "a" * 64),
    ],
)
def test_web_pins_are_role_bound_digests(role: str, ref: str) -> None:
    with pytest.raises(UserError):
        compose.validate_web_pin(role, ref)


def test_web_pin_accepts_its_own_digest() -> None:
    ref = "goacme/lego@sha256:" + "c" * 64
    assert compose.validate_web_pin("lego", ref) == ref


def test_lego_force_renews_now() -> None:
    kw = dict(
        image="goacme/lego@sha256:" + "b" * 64,
        vm_lego_dir="/d/lego",
        vm_env_dir="/d/run",
        domain="agents.example.com",
        server="letsencrypt",
        renew_days=30,
        email="",
        random_sleep=False,
    )
    assert "--renew-force" not in web_render.lego_argv(**kw)  # type: ignore[arg-type]
    assert "--renew-force" in web_render.lego_argv(**kw, force=True)  # type: ignore[arg-type]


def test_lego_checks_propagation_at_the_authoritative_servers_only() -> None:
    argv = web_render.lego_argv(
        image="goacme/lego@sha256:" + "b" * 64,
        vm_lego_dir="/d/lego",
        vm_env_dir="/d/run",
        domain="agents.example.com",
        server="letsencrypt",
        renew_days=30,
        email="",
        random_sleep=False,
    )
    assert "--dns.propagation.disable-rns" in argv
    assert "--dns.propagation.disable-ans" not in argv
