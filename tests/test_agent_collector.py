"""Coletor de infraestrutura do agente (agent/collectors/infrastructure.py)."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# O agente é um programa separado que importa seus módulos pela própria pasta.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import collectors.infrastructure as infra_module  # noqa: E402
import main as agent_main  # noqa: E402
from collectors.infrastructure import InfrastructureCollector, clamp_percent, is_loopback  # noqa: E402

from app.schemas.metric_schema import MetricCreate  # noqa: E402


def nic(recv, sent):
    return SimpleNamespace(bytes_recv=recv, bytes_sent=sent)


@pytest.fixture
def fake_network(monkeypatch):
    """Permite definir, a cada coleta, o que o SO devolve para os contadores de rede."""
    state = {"counters": {}}
    monkeypatch.setattr(infra_module.psutil, "net_io_counters",
                        lambda pernic=False: state["counters"])
    return state


def test_real_collection_matches_api_contract():
    collector = InfrastructureCollector()
    metrics = collector.collect()
    # Se o agente sair do contrato, a API devolveria 422 em produção.
    validated = MetricCreate(**metrics)
    assert 0 <= validated.cpu_usage <= 100
    assert validated.process_count > 0
    assert validated.uptime_seconds > 0
    assert validated.response_time_ms is None


def test_first_collection_measures_since_creation(fake_network):
    # Regressão: o ciclo de aquecimento só cria o coletor. A base da rede precisa
    # ser tirada na criação; senão a primeira coleta enviada sairia 0/0.
    fake_network["counters"] = {"eth0": nic(10_000, 5_000)}
    collector = InfrastructureCollector()
    fake_network["counters"] = {"eth0": nic(10_700, 5_300)}
    metrics = collector.collect()
    assert (metrics["network_in_bytes"], metrics["network_out_bytes"]) == (700, 300)


def test_network_is_difference_between_collections(fake_network):
    fake_network["counters"] = {"eth0": nic(10_000, 5_000), "eth1": nic(100, 100)}
    collector = InfrastructureCollector()
    fake_network["counters"] = {"eth0": nic(12_500, 5_400), "eth1": nic(150, 120)}
    metrics = collector.collect()
    assert metrics["network_in_bytes"] == 2_500 + 50
    assert metrics["network_out_bytes"] == 400 + 20
    # A coleta seguinte compara com a anterior, não com a criação.
    fake_network["counters"] = {"eth0": nic(12_600, 5_400), "eth1": nic(150, 120)}
    assert collector.collect()["network_in_bytes"] == 100


def test_loopback_is_ignored(fake_network):
    fake_network["counters"] = {"lo": nic(0, 0), "Loopback Pseudo-Interface 1": nic(0, 0),
                                "eth0": nic(1_000, 1_000)}
    collector = InfrastructureCollector()
    fake_network["counters"] = {"lo": nic(9_999_999, 9_999_999),
                                "Loopback Pseudo-Interface 1": nic(8_888, 8_888),
                                "eth0": nic(1_100, 1_200)}
    metrics = collector.collect()
    assert (metrics["network_in_bytes"], metrics["network_out_bytes"]) == (100, 200)


def test_counter_reset_never_produces_negative(fake_network):
    fake_network["counters"] = {"eth0": nic(50_000, 40_000)}
    collector = InfrastructureCollector()
    # Contador zerou e já contou 300/200 bytes desde então.
    fake_network["counters"] = {"eth0": nic(300, 200)}
    metrics = collector.collect()
    assert (metrics["network_in_bytes"], metrics["network_out_bytes"]) == (300, 200)
    MetricCreate(**metrics)


def test_new_and_removed_interfaces(fake_network):
    fake_network["counters"] = {"eth0": nic(1_000, 1_000), "vpn0": nic(500, 500)}
    collector = InfrastructureCollector()
    # vpn0 caiu e wlan0 apareceu: só eth0 tem base de comparação.
    fake_network["counters"] = {"eth0": nic(1_010, 1_020), "wlan0": nic(7_000, 7_000)}
    metrics = collector.collect()
    assert (metrics["network_in_bytes"], metrics["network_out_bytes"]) == (10, 20)
    # No ciclo seguinte wlan0 já conta.
    fake_network["counters"] = {"eth0": nic(1_010, 1_020), "wlan0": nic(7_100, 7_000)}
    assert collector.collect()["network_in_bytes"] == 100


@pytest.mark.parametrize("name,expected", [
    ("lo", True), ("lo:0", True), ("Loopback Pseudo-Interface 1", True),
    ("eth0", False), ("Ethernet", False), ("Wi-Fi", False), ("local-net", False),
])
def test_is_loopback(name, expected):
    assert is_loopback(name) is expected


@pytest.mark.parametrize("raw,expected", [(-0.5, 0.0), (0, 0.0), (55.5678, 55.57), (100, 100.0), (100.4, 100.0)])
def test_clamp_percent(raw, expected):
    assert clamp_percent(raw) == expected


def test_collection_failure_does_not_crash_agent(monkeypatch):
    collector = InfrastructureCollector()

    def broken():
        raise PermissionError("acesso negado")

    monkeypatch.setattr(collector, "collect", broken)
    assert agent_main.collect_infrastructure(collector) is None
