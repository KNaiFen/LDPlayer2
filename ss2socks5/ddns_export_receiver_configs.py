from .config import DDNSReceiverConfig, ReceiverDDNSConfig, ReceiverEndpointConfig


def build_receiver_export_payload(receiver: ReceiverEndpointConfig | DDNSReceiverConfig) -> dict:
    if isinstance(receiver, DDNSReceiverConfig):
        if len(receiver.upstream_socks5) != 1:
            raise ValueError("receiver export requires exactly one SOCKS5 entry")
        target = receiver.upstream_socks5[0]
        name, port, settings = target.name, target.ddns_api_port_lan, receiver.ddns
    else:
        name, port, settings = receiver.name, receiver.ddns_api_port_lan, receiver
    if port is None:
        raise ValueError("receiver export requires ddns_api_port_lan")
    defaults = ReceiverDDNSConfig()
    return {
        "upstream_socks5": [{"type": "socks5", "enabled": True, "name": name, "ddns_api_port_lan": port}],
        "ddns": {
            **{key: getattr(settings, key) for key in (
                "token", "header_name", "timestamp_header_name", "max_clock_skew_seconds",
                "api_path", "monitor_probe_path", "protocol_version", "transport",
            )},
            "receiver_listen_host": defaults.receiver_listen_host,
            "danted_config_path": defaults.danted_config_path,
            "danted_restart_command": list(defaults.danted_restart_command),
        },
    }
