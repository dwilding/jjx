"""Virtual bundle deployer for cos-lite.

When ``juju deploy cos-lite`` is called, this module deploys the COS Lite
components as virtual charms in the target model: grafana, prometheus, loki,
and traefik.

In real COS Lite, the bundle deploys 6 charms (prometheus, loki, grafana,
alertmanager, catalogue, traefik) with relations between them. In jjx, we
deploy only what's needed for the integration tests to pass: loki (for log
forwarding) and traefik (for the ``show-proxied-endpoints`` action that tests
use to discover Loki's URL), plus grafana and prometheus for the observability
integrations the tests exercise.
"""

from __future__ import annotations

from typing import Any

from . import _engine, _virtual_registry

# Virtual bundles: map bundle name to the list of (app_name, virtual_kind)
# components that should be deployed.
# The order fixes the allocation order: components take ascending host
# IPs, matching the order the endpoint lines print (grafana, prometheus, loki).
_VIRTUAL_BUNDLES = {
    "cos-lite": [
        ("grafana", "grafana"),
        ("prometheus", "prometheus"),
        ("loki", "loki"),
        ("traefik", "traefik"),
    ],
}


def is_virtual_bundle(charm_path: str) -> bool:
    """Check if the given charm path is a virtual bundle."""
    return charm_path in _VIRTUAL_BUNDLES


def deploy_bundle(
    state: dict[str, Any],
    model_name: str,
    bundle_name: str,
) -> int:
    """Deploy a virtual bundle (e.g. cos-lite) in the target model.

    Deploys each component as a virtual charm and sets them all to active.
    """
    components = _VIRTUAL_BUNDLES.get(bundle_name)
    if components is None:
        raise _engine.CliError(f"unknown virtual bundle: {bundle_name}")

    model_state = state["models"][model_name]

    for app_name, virtual_kind in components:
        spec = _virtual_registry.get_spec(virtual_kind)
        if spec is None:
            raise _engine.CliError(f"unknown virtual kind in bundle: {virtual_kind}")
        # Allocate a host IP before starting: the app's port publishes on it,
        # and the components already started hold claims the next skips.
        ports = [spec.default_port] if spec.default_port else []
        host_ip = _engine._allocate_host_ip(state, ports) if ports else None
        info = spec.start(model_name, app_name, host_ip)
        model_state["apps"][app_name] = _virtual_registry.make_app_state(
            virtual_kind, app_name, info
        )
        _engine._append_log(
            model_state,
            f"virtual {app_name} deployed ({virtual_kind} at {info.get('ip_address', 'no IP')})",
        )

    _engine._save_state(state)
    return 0
