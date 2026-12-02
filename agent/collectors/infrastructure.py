"""Coletor de métricas de infraestrutura (CPU, memória, disco, rede, processos, uptime).

Produz um dicionário no formato do MetricCreate da API (POST /agent/metrics).
"""

import os
import platform
import time

import psutil


def system_disk_path() -> str:
    # Disco do sistema: C:\ no Windows (ou o que estiver em SystemDrive), / no Linux.
    if platform.system() == "Windows":
        return os.environ.get("SystemDrive", "C:") + "\\"
    return "/"


def is_loopback(interface_name: str) -> bool:
    # Tráfego da própria máquina com ela mesma não é tráfego de rede real.
    name = interface_name.lower()
    return name == "lo" or name.startswith("lo:") or "loopback" in name


def clamp_percent(value: float) -> float:
    return round(min(100.0, max(0.0, float(value))), 2)


class InfrastructureCollector:
    def __init__(self, disk_path: str | None = None):
        self.disk_path = disk_path or system_disk_path()
        # As bases de CPU e rede são tiradas aqui, na criação. Assim a primeira
        # coleta já mede o intervalo desde a criação (o ciclo de aquecimento).

        # cpu_percent(interval=None) mede o uso desde a chamada anterior; a primeira
        # chamada só "zera o cronômetro". Cada coleta representa a média de CPU do
        # ciclo inteiro (60 s), e não um pico de 1 s.
        psutil.cpu_percent(interval=None)

        # Leitura anterior dos contadores de rede, por interface: {nome: (recebidos, enviados)}.
        self._previous_network = self._read_network()

    @staticmethod
    def _read_network() -> dict[str, tuple[int, int]]:
        counters = psutil.net_io_counters(pernic=True)
        return {
            name: (stats.bytes_recv, stats.bytes_sent)
            for name, stats in counters.items()
            if not is_loopback(name)
        }

    def _network_delta(self) -> tuple[int, int]:
        """Bytes recebidos/enviados desde a coleta anterior (soma das interfaces reais)."""
        current = self._read_network()
        previous = self._previous_network
        self._previous_network = current

        received = sent = 0
        for name, (recv_now, sent_now) in current.items():
            if name not in previous:
                # Interface nova (ex.: VPN conectada): passa a contar a partir de agora.
                continue
            recv_before, sent_before = previous[name]
            # Contador menor que o anterior = zerou (driver reiniciado, overflow).
            # Nesse caso o valor atual já é o tráfego desde a zeragem.
            received += recv_now - recv_before if recv_now >= recv_before else recv_now
            sent += sent_now - sent_before if sent_now >= sent_before else sent_now

        return received, sent

    def collect(self) -> dict:
        network_in, network_out = self._network_delta()

        return {
            "cpu_usage": clamp_percent(psutil.cpu_percent(interval=None)),
            "memory_usage": clamp_percent(psutil.virtual_memory().percent),
            "disk_usage": clamp_percent(psutil.disk_usage(self.disk_path).percent),
            "network_in_bytes": network_in,
            "network_out_bytes": network_out,
            "process_count": len(psutil.pids()),
            "uptime_seconds": max(0, int(time.time() - psutil.boot_time())),
            # Requer a URL de saúde da aplicação no cadastro do servidor (ainda não existe).
            "response_time_ms": None,
        }
