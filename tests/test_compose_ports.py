"""Only Caddy publishes a port; vLLM binds only to the GPU host's private IP."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's `!override` and `!reset` tags as the plain value."""


def _plain(loader, tag_suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _plain)


def _services(name: str) -> dict:
    return yaml.load((ROOT / name).read_text(), Loader=_ComposeLoader)["services"]


def test_only_proxy_publishes_a_port():
    published = {
        name for name, svc in _services("compose.yml").items() if svc.get("ports")
    }
    assert published == {"proxy"}


def test_https_override_publishes_only_80_and_443_and_only_on_the_proxy():
    services = _services("compose.https.yml")
    published = {
        name: svc["ports"] for name, svc in services.items() if svc.get("ports")
    }
    assert set(published) == {"proxy"}
    ports = {str(p).split(":")[-1].split("/")[0] for p in published["proxy"]}
    assert ports == {"80", "443"}


def test_release_override_publishes_nothing():
    for name, svc in _services("compose.release.yml").items():
        assert not svc.get("ports"), name


def test_vllm_ports_bind_only_to_the_private_ip():
    services = _services("compose.gpu.yml")
    assert set(services) == {"vllm-small", "vllm-large"}
    for name, svc in services.items():
        assert svc["ports"], name
        for port in svc["ports"]:
            # A bare "8001:8000" would bind to every interface, public included.
            assert isinstance(port, str) and port.startswith("${VLLM_BIND_IP:?"), (
                name,
                port,
            )


def test_vllm_requires_an_api_key():
    for name, svc in _services("compose.gpu.yml").items():
        key = svc["environment"]["VLLM_API_KEY"]
        # Required: an unset or empty key stops Compose instead of serving open.
        assert key.startswith("${VLLM_API_KEY:?"), (name, key)
        assert not any(arg.startswith("--api-key") for arg in svc["command"]), name


def test_vllm_names_match_backend_config():
    names = {b["name"] for b in json.loads((ROOT / "config/backends.json").read_text())}
    served = {
        arg.split("=", 1)[1]
        for svc in _services("compose.gpu.yml").values()
        for arg in svc["command"]
        if arg.startswith("--served-model-name=")
    }
    assert served == names


def test_model_cache_is_a_required_host_directory():
    for name, svc in _services("compose.gpu.yml").items():
        mounts = [v for v in svc["volumes"] if v.endswith(":/root/.cache/huggingface")]
        assert len(mounts) == 1, name
        assert mounts[0].startswith("${MODEL_CACHE_DIR:?"), (name, mounts[0])


def test_probe_server_binds_only_to_the_private_ip_and_needs_the_key():
    services = _services("compose.gpu-probe.yml")
    assert set(services) == {"vllm-probe"}
    svc = services["vllm-probe"]
    assert len(svc["ports"]) == 1
    assert svc["ports"][0].startswith("${VLLM_BIND_IP:?")
    assert svc["ports"][0].endswith(":8003:8000")
    assert svc["environment"]["VLLM_API_KEY"].startswith("${VLLM_API_KEY:?")
    assert not any(arg.startswith("--api-key") for arg in svc["command"])
    assert svc["restart"] == "no"
    # The gateway's default name for it (APP_PROBE_SERVED_MODEL).
    from app_assignment_1.config import Settings

    served = Settings.model_fields["probe_served_model"].default
    assert f"--served-model-name={served}" in svc["command"]
