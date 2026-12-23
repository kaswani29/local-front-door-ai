"""Local administration and observation only. No unlock command."""
import argparse
import json
import os
import time

from ._storage import mutex
from .auto_enroll import AutoEnrollEngine, WebhookNotifier
from .config import get_data_dir, load_config
from .face_gallery import FaceGallery, VALID_ROLES
from .presence import HomeAssistantPresenceProvider, LanArpPresenceProvider, PresenceHistoryStore
from .privacy import ProfileStore, atomic_write_text, hmac_mac, load_or_create_hmac_key
from .providers import select_onnx_providers
from .scorecard import SignalScorecard, format_report
from .secure_rtsp import ArpCameraResolver, parse_rtsps_endpoint, pin_camera_cert


def parser():
    root = argparse.ArgumentParser(prog="local-identity-loop")
    root.add_argument("--config")
    root.add_argument("--data-dir")
    groups = root.add_subparsers(dest="group", required=True)
    groups.add_parser("providers")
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
            if not msg.payload or msg.retain:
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
        pin = directory / cfg.rtsp.pin_file
        if args.action == "pin":
            return pin_camera_cert(url, pin, args.replace)
        host, _ = parse_rtsps_endpoint(url)
        key = load_or_create_hmac_key(directory / "identity.key")
        binding = pin.with_name(pin.name + ".id")
        sweep = pin.with_name(pin.name + ".sweep")

        def reserve_sweep():
            now = time.time()
            if sweep.exists() and not now - float(sweep.read_text()) >= 300:
                return False
            atomic_write_text(sweep, str(now))
            return True

        with mutex(pin.with_name(pin.name + ".lock")):
            expected = binding.read_text().strip() if binding.exists() else None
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
        **vars(cfg.auto_enroll), notifier=WebhookNotifier(url) if url else None)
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
    print(value if isinstance(value, str) else json.dumps(value, indent=2))


if __name__ == "__main__":
    main()
