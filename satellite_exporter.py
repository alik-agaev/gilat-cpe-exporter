#!/usr/bin/env python3
"""
Prometheus exporter for iDirect/VSAT satellite CPE terminal.

Polls JSON endpoints on the terminal HTTP API and exposes metrics
on /metrics (default port 9877).
"""

import logging
import os
import sys
import threading
import time
from argparse import ArgumentParser, Namespace
from typing import Any

import requests
import urllib3
from prometheus_client import Counter, Gauge, Info, start_http_server

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger("satellite_exporter")

MAX_32BIT = 2**32
SPEED_MAP = {0: 10, 1: 100, 2: 1000, 3: 10000}


def setup_logging(level_str: str) -> None:
    level = getattr(logging, level_str.upper(), logging.INFO)
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=level,
        stream=sys.stdout,
    )


class SatelliteExporter:
    def __init__(self, host: str, port: int, scrape_interval: float) -> None:
        self.host = host
        self.port = port
        self.scrape_interval = scrape_interval
        self.base_url = f"http://{host}:{port}"
        self.session = self._build_session()
        # Previous raw counter values per port for delta/wrap calculation.
        self._prev_counters: dict[str, dict[str, int]] = {}
        self._setup_metrics()

    def _build_session(self) -> requests.Session:
        s = requests.Session()
        s.cookies.set("loc", "en")
        s.headers.update(
            {
                "Accept": "*/*",
                "Referer": f"http://{self.host}/en/home.htm",
                "User-Agent": "Mozilla/5.0",
            }
        )
        return s

    def _setup_metrics(self) -> None:
        # Static device info (labels only, value always 1)
        self.info = Info("satellite", "Static device information")

        # Signal quality
        self.rx_signal = Gauge("satellite_rx_signal_db", "Current Rx signal level (dB)")
        self.rx_signal_max = Gauge("satellite_rx_signal_max_db", "Max Rx signal level (dB)")
        self.tx_capability = Gauge("satellite_tx_capability_db", "Current Tx capability (dB)")
        self.tx_capability_max = Gauge("satellite_tx_capability_max_db", "Max Tx capability (dB)")

        # Link / auth status
        self.quick_status = Gauge(
            "satellite_quick_status",
            "Quick status enum (0=OK, 1=NoLock, 2=NoSync, 3=NoSatLink, 4=Connecting, 5=Loading)",
        )
        self.link_state = Gauge("satellite_link_state", "Satellite link state enum")
        self.auth_state = Gauge("satellite_auth_state", "Authentication state enum")
        self.authz_state = Gauge("satellite_authz_state", "Authorization state enum")
        self.user_access = Gauge("satellite_user_access", "User access state")
        self.led_state = Gauge(
            "satellite_led_state",
            "LED state (0=off, 1=on, 2=blink, 3=error)",
            ["led"],
        )

        # LAN ports
        self.lan_port_state = Gauge(
            "satellite_lan_port_state",
            "LAN port connected state (1=connected, 0=disconnected)",
            ["port"],
        )
        self.lan_port_speed = Gauge(
            "satellite_lan_port_speed_mbps",
            "LAN port speed (10/100/1000/10000 Mbps)",
            ["port"],
        )

        # Traffic counters (monotonic; handle 32-bit wrap on device side)
        self.lan_rx_bytes = Counter("satellite_lan_rx_bytes_total", "LAN port Rx bytes", ["port"])
        self.lan_tx_bytes = Counter("satellite_lan_tx_bytes_total", "LAN port Tx bytes", ["port"])
        self.lan_rx_packets = Counter(
            "satellite_lan_rx_packets_total", "LAN port Rx packets", ["port"]
        )
        self.lan_tx_packets = Counter(
            "satellite_lan_tx_packets_total", "LAN port Tx packets", ["port"]
        )

        # System
        self.uptime = Gauge("satellite_uptime_seconds", "System uptime in seconds")
        self.session_id = Gauge("satellite_session_id", "Current session number")
        self.acu_status = Gauge("satellite_acu_status", "ACU connection status")
        self.polarizer_status = Gauge("satellite_polarizer_status", "RF polarizer switch status")

        # Per-endpoint scrape health
        self.scrape_success = Gauge(
            "satellite_scrape_success",
            "1 if the last scrape of this endpoint succeeded, 0 if it failed",
            ["endpoint"],
        )

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _fetch(self, path: str) -> Any | None:
        """Fetch a JSON endpoint; update scrape_success; return data or None."""
        endpoint = path.strip("/").split("/")[-1]
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.get(url, timeout=5, verify=False)
            resp.raise_for_status()
            data = resp.json()
            self.scrape_success.labels(endpoint=endpoint).set(1)
            log.debug("OK %s → %s", path, data)
            return data
        except Exception as exc:
            log.warning("Failed to fetch %s: %s", path, exc)
            self.scrape_success.labels(endpoint=endpoint).set(0)
            return None

    # ------------------------------------------------------------------
    # Per-endpoint update methods
    # ------------------------------------------------------------------

    def _fetch_info(self) -> bool:
        """Fetch static device info and set the Info metric. Returns True on success."""
        data = self._fetch("/cgi-bin/modeminfo/")
        if data is None:
            return False
        self.info.info(
            {
                "sw_version": str(data.get("sw", "")),
                "hw_version": str(data.get("hw", "")),
                "serial": str(data.get("serial", "")),
                "mac": str(data.get("mac", "")),
                "cpeid": str(data.get("cpeid", "")),
                "cluster": str(data.get("cluster", "")),
                "vsat_id": str(data.get("vsatid", "")),
                "rtn_filter": str(data.get("rtnfilter", "")),
            }
        )
        log.info(
            "Device info: cpeid=%s serial=%s sw=%s",
            data.get("cpeid"),
            data.get("serial"),
            data.get("sw"),
        )
        return True

    def _update_modem_status(self) -> None:
        data = self._fetch("/cgi-bin/modemstatus/")
        if data is None:
            return
        self.rx_signal.set(data["rx"])
        self.rx_signal_max.set(data["maxrx"])
        self.tx_capability.set(data["tx"])
        self.tx_capability_max.set(data["maxtx"])
        self.quick_status.set(data["qstatus"])
        for led_name, val in data.get("leds", {}).items():
            self.led_state.labels(led=led_name).set(val)

    def _update_detailed_status(self) -> None:
        data = self._fetch("/cgi-bin/detailedstatus/")
        if data is None:
            return
        self.link_state.set(data["satlink"])
        self.auth_state.set(data["authen"])
        self.authz_state.set(data["author"])
        self.user_access.set(data["useraccess"])
        self.uptime.set(data["time"])
        for lp in data.get("lanports", []):
            port = str(lp["port"])
            self.lan_port_state.labels(port=port).set(lp["state"])
            if lp["state"] == 1 and "speed" in lp:
                self.lan_port_speed.labels(port=port).set(SPEED_MAP.get(lp["speed"], 0))
            else:
                self.lan_port_speed.labels(port=port).set(0)

    @staticmethod
    def _delta_32bit(prev: int, curr: int) -> int:
        """Compute forward delta accounting for 32-bit counter wrap-around."""
        if curr >= prev:
            return curr - prev
        # Wrap: device counter rolled over from ~2^32 back to a small value.
        return (MAX_32BIT - prev) + curr

    def _update_lan_stats(self) -> None:
        data = self._fetch("/cgi-bin/lanstat/")
        if data is None:
            return
        for idx, port_data in enumerate(data):
            if not port_data.get("exists", False):
                continue
            port = str(idx + 1)
            curr = {
                "rxbytes": port_data["rxbytes"],
                "txbytes": port_data["txbytes"],
                "rxpackets": port_data["rxpackets"],
                "txpackets": port_data["txpackets"],
            }
            prev = self._prev_counters.get(port)
            if prev is not None:
                self.lan_rx_bytes.labels(port=port).inc(
                    self._delta_32bit(prev["rxbytes"], curr["rxbytes"])
                )
                self.lan_tx_bytes.labels(port=port).inc(
                    self._delta_32bit(prev["txbytes"], curr["txbytes"])
                )
                self.lan_rx_packets.labels(port=port).inc(
                    self._delta_32bit(prev["rxpackets"], curr["rxpackets"])
                )
                self.lan_tx_packets.labels(port=port).inc(
                    self._delta_32bit(prev["txpackets"], curr["txpackets"])
                )
            self._prev_counters[port] = curr

    def _update_status(self) -> None:
        data = self._fetch("/cgi-bin/status/")
        if data is None:
            return
        self.session_id.set(data["session"])

    def _update_acu(self) -> None:
        data = self._fetch("/cgi-bin/getacuconstatus/")
        if data is None:
            return
        self.acu_status.set(data["acuconstat"])

    def _update_polarizer(self) -> None:
        data = self._fetch("/cgi-bin/getpolarizerstatus/")
        if data is None:
            return
        self.polarizer_status.set(data["switchpolstatus"])

    # ------------------------------------------------------------------
    # Main collection cycle
    # ------------------------------------------------------------------

    def collect_once(self) -> None:
        log.debug("Starting collection cycle")
        self._update_modem_status()
        self._update_detailed_status()
        self._update_lan_stats()
        self._update_status()
        self._update_acu()
        self._update_polarizer()
        log.debug("Collection cycle complete")

    def run_loop(self) -> None:
        """Background thread: fetch static info once, then poll in a loop."""
        log.info("Polling target %s", self.base_url)
        info_fetched = False
        while True:
            if not info_fetched:
                info_fetched = self._fetch_info()
            start = time.monotonic()
            self.collect_once()
            elapsed = time.monotonic() - start
            sleep_time = max(0.0, self.scrape_interval - elapsed)
            log.debug("Cycle took %.2fs, sleeping %.2fs", elapsed, sleep_time)
            time.sleep(sleep_time)


# ------------------------------------------------------------------
# CLI entry point
# ------------------------------------------------------------------


def parse_args() -> Namespace:
    p = ArgumentParser(description="Prometheus exporter for VSAT/iDirect CPE terminal")
    p.add_argument(
        "--host",
        default=os.environ.get("SATELLITE_HOST", "10.28.202.133"),
        help="Terminal IP/hostname (env: SATELLITE_HOST)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("SATELLITE_PORT", "80")),
        help="Terminal HTTP port (env: SATELLITE_PORT)",
    )
    p.add_argument(
        "--exporter-port",
        type=int,
        default=int(os.environ.get("EXPORTER_PORT", "9877")),
        help="Port to expose /metrics on (env: EXPORTER_PORT)",
    )
    p.add_argument(
        "--scrape-interval",
        type=float,
        default=float(os.environ.get("SCRAPE_INTERVAL", "15")),
        help="Polling interval in seconds (env: SCRAPE_INTERVAL)",
    )
    p.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        help="Log level (env: LOG_LEVEL)",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.log_level)

    log.info(
        "satellite-exporter starting — target=%s:%d  exporter_port=%d  interval=%.0fs",
        args.host,
        args.port,
        args.exporter_port,
        args.scrape_interval,
    )

    exporter = SatelliteExporter(args.host, args.port, args.scrape_interval)

    t = threading.Thread(target=exporter.run_loop, daemon=True, name="collector")
    t.start()

    start_http_server(args.exporter_port)
    log.info("Metrics available at http://0.0.0.0:%d/metrics", args.exporter_port)

    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        log.info("Shutting down")
        sys.exit(0)


if __name__ == "__main__":
    main()
