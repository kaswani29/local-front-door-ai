"""Local administration and observation only. No unlock command."""
import argparse
import ipaddress
import json
import os
import re
import time
from pathlib import Path

from ._storage import mutex
from .auto_enroll import AutoEnrollEngine, WebhookNotifier
from .config import get_data_dir, load_config
from .face_gallery import FaceGallery, VALID_ROLES
from .presence import HomeAssistantPresenceProvider, LanArpPresenceProvider, PresenceHistoryStore
from .privacy import ProfileStore, atomic_write_text, hmac_mac, load_or_create_hmac_key, read_private_text
from .providers import select_onnx_providers
from .scorecard import SignalScorecard, format_report
from .secure_rtsp import ArpCameraResolver, parse_rtsps_endpoint, pin_camera_cert

MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024


def _confined_pin_path(directory: Path, filename: str) -> Path:
    if (not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename
            or filename in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]{1,124}\.pin", filename)):
        raise ValueError("pin_file must be a simple .pin filename inside data_dir")
    resolved_root = directory.resolve()
    candidate = (directory / filename)
    if candidate.is_symlink() or not candidate.resolve().is_relative_to(resolved_root):
        raise ValueError("pin_file escapes data_dir")
    return candidate


class _Parser(argparse.ArgumentParser):
    def parse_args(self, *args, **kwargs):
        args = super().parse_args(*args, **kwargs)
        if args.group == "ui" and args.host is None:
            args.host = str(ipaddress.IPv4Address(0)) if args.ha_ingress else "127.0.0.1"
        return args


def parser():
    root = _Parser(prog="local-identity-loop")
    root.add_argument("--config")
    root.add_argument("--data-dir")
    groups = root.add_subparsers(dest="group", required=True)
    groups.add_parser("providers")
    ui = groups.add_parser("ui", help="Serve the local identity review dashboard")
    ui.add_argument("--host", help="Bind address (default: 127.0.0.1, all IPv4 interfaces in Ingress mode)")
    ui.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    ui.add_argument("--demo", action="store_true", help="Use disposable synthetic data")
    exposure = ui.add_mutually_exclusive_group()
    exposure.add_argument("--ha-ingress", action="store_true",
                          help="Home Assistant Supervisor Ingress proxy mode (gateway and loopback only)")
    exposure.add_argument("--i-understand-lan-exposure", action="store_true",
                          help="Allow non-loopback HTTP without authentication or encryption")
    watch = groups.add_parser("watch", help="Collect presence and scan for suggestions")
    watch.add_argument("--mqtt-host", help="Also ingest Frigate person snapshots")
    for group, commands in {
        "gallery": ("summary", "name", "delete", "relabel"),
        "enroll": ("scan", "list", "approve", "dismiss", "graph"),
        "scorecard": ("status",), "rtsp": ("pin", "resolve")
    }.items():
        actions = groups.add_parser(group).add_subparsers(dest="action", required=True)
        for command in commands:
            sub = actions.add_parser(command)
            if command in ("dismiss", "approve"):
                sub.add_argument("id", type=int)
            if command == "name":
                sub.add_argument("cluster")
            if command in ("name", "delete", "approve"):
                sub.add_argument("name")
            if command in ("approve", "name"):
                sub.add_argument("--role", choices=VALID_ROLES, default="friend")
            if command == "pin":
                sub.add_argument("--replace", action="store_true")
    return root


def _watch(cfg, directory, history, engine, broker):
    p = cfg.presence
    if p.provider == "home_assistant":
        provider = HomeAssistantPresenceProvider(p.base_url, p.entities, p.bearer_env)
    elif p.provider == "lan":
        provider = LanArpPresenceProvider(load_or_create_hmac_key(directory / "identity.key"))
    else:
        raise ValueError("Choose lan or home_assistant")
    client = None
    if broker:
        import cv2
        import numpy as np
        import paho.mqtt.client as mqtt
        from .providers import InsightFaceEmbedder
        embedder = InsightFaceEmbedder(cfg.gallery.models_dir or directory, cfg.gallery.preferred)
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

        def connected(client, userdata, flags, reason_code, properties):
            client.subscribe("frigate/+/person/snapshot")

        def snapshot(client, userdata, msg):
            if not msg.payload or msg.retain or len(msg.payload) > MAX_SNAPSHOT_BYTES:
                return
            image = cv2.imdecode(np.frombuffer(msg.payload, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is not None:
                for vector in embedder.extract_embeddings(image):
                    engine.gallery.record_sighting(vector)

        client.on_connect, client.on_message = connected, snapshot
        client.connect(broker)
        client.loop_start()
    try:
        while True:
            now = time.time()
            history.record(now, provider.observe(now))
            engine.scan(history.rows(now-86400), now=now)
            time.sleep(30)
    finally:
        if client:
            client.disconnect()
            client.loop_stop()


def run(args):
    cfg = load_config(args.config)
    directory = get_data_dir(args.data_dir or cfg.data_dir)
    if args.group == "ui":
        from .web_ui import create_server
        with create_server(directory, cfg, host=args.host, port=args.port, demo=args.demo,
                           allow_lan=args.i_understand_lan_exposure, ingress=args.ha_ingress) as server:
            host = f"[{server.server_name}]" if ":" in server.server_name else server.server_name
            mode = "DEMO · temporary synthetic data" if args.demo else "Local data"
            print(f"Local Front Door AI · {mode} · http://{host}:{server.server_port}\n"
                  "Review only · No lock endpoints · HTTP without authentication · Ctrl-C to stop",
                  flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return
    if args.group == "providers":
        try:
            import onnxruntime
        except ImportError:
            available = []
        else:
            available = onnxruntime.get_available_providers()
        return dict(detected=available, selected=select_onnx_providers(available, cfg.gallery.preferred))
    if args.group == "rtsp":
        url = os.environ[cfg.rtsp.url_env]
        pin = _confined_pin_path(directory, cfg.rtsp.pin_file)
        if args.action == "pin":
            return pin_camera_cert(url, pin, args.replace)
        host, _ = parse_rtsps_endpoint(url)
        key = load_or_create_hmac_key(directory / "identity.key")
        binding = pin.with_name(pin.name + ".id")
        sweep = pin.with_name(pin.name + ".sweep")

        def reserve_sweep():
            now = time.time()
            if (sweep.exists() or sweep.is_symlink()) and not now - float(read_private_text(sweep)) >= 300:
                return False
            atomic_write_text(sweep, str(now))
            return True

        with mutex(pin.with_name(pin.name + ".lock")):
            expected = read_private_text(binding).strip() if (binding.exists() or binding.is_symlink()) else None
            resolver = ArpCameraResolver(identify=lambda mac: hmac_mac(key, mac),
                                         expected_id=expected, reserve_sweep=reserve_sweep)
            addr = resolver.resolve(host)
            if expected is None:
                atomic_write_text(binding, resolver.expected_id)
            return addr
    if args.group == "scorecard":
        card = SignalScorecard(directory / "scorecard.sqlite", cfg.scorecard.dedup_seconds)
        recent = card.recent()
        return format_report(recent[0], card.compute_trends(recent[0]["person"])) if recent else "No trips"
    gallery = FaceGallery(directory / "gallery.sqlite")
    if args.group == "gallery":
        if args.action == "name":
            return gallery.name_cluster(args.cluster, args.name, args.role)
        if args.action == "delete":
            return gallery.delete_person(args.name)
        if args.action == "relabel":
            return gallery.relabel_unknowns()
        return gallery.summary()
    url = os.getenv(cfg.webhook.url_env)
    engine = AutoEnrollEngine(directory / "enrollment.sqlite", gallery, ProfileStore(directory),
        **vars(cfg.auto_enroll), notifier=WebhookNotifier(url) if url else None,
        reserved_names=cfg.guard.allowlist)
    if args.group == "watch" or args.action == "scan":
        history = PresenceHistoryStore(directory / "presence.sqlite")
        if args.group == "watch":
            return _watch(cfg, directory, history, engine, args.mqtt_host)
        return engine.scan(history.rows(time.time()-86400))
    if args.action == "approve":
        return engine.approve_suggestion(args.id, args.name, args.role)
    if args.action == "dismiss":
        return engine.dismiss_suggestion(args.id)
    return engine.graph() if args.action == "graph" else engine.suggestions()


def main(argv=None):
    command = parser()
    args = command.parse_args(argv)
    try:
        value = run(args)
    except (KeyError, OSError, ValueError, ImportError, RuntimeError) as exc:
        command.error(f"{type(exc).__name__} during {args.group}. Check configuration and local state.")
    if args.group != "ui":
        print(value if isinstance(value, str) else json.dumps(value, indent=2))


if __name__ == "__main__":
    main()
