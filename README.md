# Local Front Door AI — Free Local Face Recognition & Smart Door Unlock

[![Tests](https://github.com/kaswani29/local-front-door-ai/actions/workflows/tests.yml/badge.svg)](https://github.com/kaswani29/local-front-door-ai/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab)
![License Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-276749)
![Core dependencies zero](https://img.shields.io/badge/core_dependencies-0-276749)

**A $0-subscription local alternative to Wyze Cam Unlimited / Friendly Faces + smart door lock arrival automation** — works with **Wyze (`docker-wyze-bridge`)**, **Frigate**, or any **RTSP camera** plus **Home Assistant** and **HomeKit** smart locks.

Recognize repeat visitors with diversity-gated self-learning face embeddings, review proposed Wi-Fi + face identities, and measure which arrival signal fired first — 100% locally in Python and SQLite. No cloud fees, subscription, camera, or model download is needed for the demo.

A phone returns after a confirmed absence. A camera sees a face. Which signal arrived first? Is the face familiar? Should the two observations be linked? The loop keeps these decisions separate. Only an explicit access policy can authorize a lock command.

- **Private by design.** Device identifiers are keyed locally with 256-bit HMAC-SHA256. The built-in stores filter raw MAC formats and persist owner-only (`0600`) SQLite WAL files. Embeddings and visit histories are still sensitive.
- **Conservative departures, fast returns.** A live reply can accelerate a confirmed return. A silent LAN never overrides a home decision, and physical lock automation requires an authoritative primary absence provider (router or Home Assistant).
- **Human review.** Approving a suggestion links identity evidence for a new person. It cannot silently attach new devices or faces to an existing resident, and it grants zero lock access.
- **Fail-closed actuation.** Empty allowlist, visual unlock off, dry-run by default, HTTPS required for credential-bearing requests, and zero physical unlock commands in the CLI.

## Web Review Dashboard

```sh
local-front-door-ai ui --demo
```

Or run directly from this checkout with Python 3.10+ and no installation.

```sh
PYTHONPATH=src python3 -m local_identity_loop ui --demo
```

Open **http://127.0.0.1:8765** to review two fictional Wi-Fi + face matches, inspect gallery slots and compare six arrival signals. Ctrl-C removes the temporary demo. Omit `--demo` to use your local stores. Both CLI names work.

<img src="assets/web_ui_preview.png" alt="Local review dashboard with two pending identities, protected face anchors and six arrival signal timings" width="100%">

## Home Assistant Add-on & Blueprint (1-Click Setup)

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fkaswani29%2Flocal-front-door-ai)
[![Import Blueprint into Home Assistant](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fkaswani29%2Flocal-front-door-ai%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Flocal_front_door_unlock.yaml)

1. **Add the repository** on a Supervisor installation (amd64 or aarch64). To add it manually, open the add-on store, choose **⋮ → Repositories** and enter `https://github.com/kaswani29/local-front-door-ai`. Install **Local Front Door AI**, start it and select **Open Web UI**. Set `demo_mode` to `true` and restart for disposable sample data.
2. **Review through Ingress.** The add-on has zero lock endpoints. It reads and updates review data in `/data/local-identity-loop` as UID 10001. A fresh store is empty. The UI runs no collection worker and makes no MQTT connection, even when MQTT options are set.
3. **Optional physical unlock.** Import the [automation Blueprint](blueprints/automation/local_front_door_unlock.yaml) separately. Keep the kill switch off during setup. Use protected Frigate MQTT events, a comma-separated allowlist in an `input_text` helper and a presence entity for the same resident. Only enable it after checking the camera, porch zone and lock.

The Blueprint requires an enabled switch, a locked door, a matching person frame at most 15 seconds old, confidence ≥ 0.85 (default 0.88) and a return within 180 seconds. It waits five minutes between attempts and requests auto-relock after 30 seconds by default. Enable hardware auto-relock too, since a Home Assistant restart can interrupt the delay. Dashboard approvals never change the allowlist.

## Try it in under a minute

From the repository root with Python 3.10 or later, run

```sh
python3 examples/demo_synthetic.py
```

<p align="center">
  <img src="assets/demo_walkthrough.gif" alt="Animated 5-step walkthrough of examples/demo_synthetic.py showing diversity-gated face learning, cross-signal auto-enrollment, human review, fail-closed arrival guard, and the 6-signal zero-based scorecard" width="100%">
</p>

The walkthrough uses seeded synthetic 512-dimensional vectors and a temporary directory. It skips a near-duplicate (`0.995`), learns a novel angle (`0.652`), pairs a fictional visitor with a phone, and approves the suggestion without granting lock access. The simulated resident return ends in `dry_run_would_unlock`. The six rows in the scorecard are offsets from the first observation, even when it precedes the trip reference time.

## Architecture

<p align="center">
  <img src="assets/hero_architecture.png" alt="local-identity-loop modular architecture showing standalone and swappable layers across vision, presence, human review, and fail-closed actuation" width="100%">
</p>

```mermaid
flowchart TD
    Camera["Camera or NVR"] --> Pin["Optional pinned RTSPS relay"]
    Camera --> Feed["Frigate MQTT snapshots or decoded frames"]
    Pin --> Feed
    Feed --> Embed["InsightFace on CUDA, CoreML or CPU"]
    Embed --> Gallery["SQLite face gallery and Visitor clusters"]
    Primary["Router callback or Home Assistant"] --> History["HMAC device history"]
    LAN["ARP, NDP and mDNS with live probes"] --> Tracker["Asymmetric presence tracker"]
    History --> Tracker
    History --> Review["Visit and face correlation"]
    Gallery --> Review
    Extra["Optional BLE and schedule hints"] --> Review
    Review --> Human["Human approval or dismissal"]
    Human --> Profiles["Device profiles"]
    Human --> Gallery
    Profiles --> Tracker
    Tracker --> Guard["Arrival guard"]
    Gallery --> Guard
    Motion["Approach and departure events"] --> Guard
    Policy["Explicit allowlist and final revalidation"] --> Guard
    Guard --> Lock["Dry-run or explicitly wired actuator"]
    Guard --> Report["Six-signal trip scorecard"]
    Sensors["BLE and indoor measurements"] --> Report
```

This is a Python toolkit with a collection worker. `watch` samples presence, scans for proposals, and optionally consumes Frigate person snapshots. Supply camera approach events, indoor observations, BLE evidence, and a live safety callback in your own controller to use the guard and scorecard. The worker never starts a lock controller.

## Why Diversity-Gated Continuous Learning?

Frigate 0.16's face recognition documentation cautions against bulk-training similar frames because near-duplicate images skew a person's gallery toward one angle and lighting condition. `face_gallery.py` prevents gallery collapse with three hard guardrails: a strict **redundancy ceiling (`max_sim < 0.82`)**, **protected `enrolled`/`photo` anchor slots** that never evict as the 25-sample auto-learned FIFO rotates, and **4× photo enrollment augmentation** (`orig`, horizontal `flip`, monochrome `ir_gray`, and `0.78×` `shadow`).

<p align="center">
  <img src="assets/diversity_vs_naive.png" alt="Diversity-gated gallery versus naive bulk auto-training across lighting and angle drift, showing exact thresholds, protected anchor slots, and 4x photo augmentation" width="100%">
</p>

## Mix & Match — Use Standalone or Swap Any Layer

| Layer | Use it independently | Integration choices |
|---|---|---|
| `face_gallery` | Store normalized 512-float vectors, name clusters, relabel sightings | Bring embeddings or use `InsightFaceEmbedder` |
| `secure_rtsp` | Copy the single stdlib file into a video service | Pinned RTSPS, optional on-link DHCP rediscovery |
| `presence` | Feed timestamped online/offline samples into `evaluate_history` | Home Assistant, router callback, LAN probe, mDNS refresh |
| `auto_enroll` | Correlate visits with unnamed faces and review a graph | CLI or a user-configured webhook, optional BLE and schedules |
| `guard` | Poll an arrival state machine with known events | Dry-Run ↔ Home Assistant REST/MQTT ↔ HomeKit |
| Camera/NVR | Supply decoded BGR frames or snapshots | docker-wyze-bridge ↔ Frigate ↔ direct RTSP via your decoder |
| ONNX Runtime | Inspect available execution providers | CUDA → CoreML → CPU fallback |
| `scorecard` | Store trips and compare detection latency and hit rates | Camera, LAN, primary provider, BLE, indoor sensor, face |

## How it compares

Prices below are US annual list prices from the linked publishers and may change. These tools can work together. The comparison describes their documented focus and where this package fits.

| Project or plan | What it provides | What this loop adds |
|---|---|---|
| **local-identity-loop** · $0 subscription | Local, keyed device history, reviewed Wi-Fi + face enrollment, diversity-gated continuous learning | Asymmetric away/fast-arrival guard, six-signal timing, pinned RTSPS and MAC-verified DHCP rediscovery in one toolkit |
| [Wyze Cam Unlimited](https://www.wyze.com/pages/compare) · $99.99/yr | Managed camera plan with Friendly Faces and cloud recording | A local gallery with retained anchors, device correlation and independent access decisions |
| [Frigate 0.16](https://github.com/blakeblackshear/frigate/releases/tag/v0.16.0) · free, optional [Frigate+](https://frigate.video/plus/) · $50/yr | Local NVR, [face recognition](https://docs.frigate.video/configuration/face_recognition/) and optional custom object models | Consume MQTT snapshots, review cross-signal suggestions and compare return timing across sensors |
| [Double Take](https://github.com/jakowenko/double-take) | Unified UI and API for facial recognition and training | Embedding diversity checks, keyed visit graph and an explicit arrival guard |
| [CompreFace](https://github.com/exadel-inc/CompreFace) | Self-hosted recognition service and API | A stdlib gallery for compatible embeddings, presence logic, camera pinning and trip telemetry |

Use a consistent embedding model across a gallery. Similar vector lengths alone do not imply compatible embeddings. A bridge may require a vendor account or cloud access. Direct local sources avoid that dependency.

## Installation

### Python and CLI

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
local-identity-loop providers
local-identity-loop gallery summary
local-identity-loop enroll list
local-identity-loop scorecard status
```

Windows users can activate with `.venv\Scripts\Activate.ps1`. JSON is built in. Install `'.[yaml]'` to read [the annotated YAML example](examples/config.example.yaml). Additional extras are `vision`, `cuda`, `homekit`, `mqtt`, `mdns` and `all` (CPU vision plus integrations). Optional packages may support fewer Python versions or architectures than the core.

### Apple Silicon and Linux

On macOS, run `./scripts/install_macos.sh` with a native arm64 Python. The script creates a personal virtual environment and prints the detected providers. Check for [CoreMLExecutionProvider](https://onnxruntime.ai/docs/execution-providers/CoreML-ExecutionProvider.html). CPU remains available if the installed runtime lacks CoreML.

For Linux CPU vision, install `python -m pip install '.[vision]'`. For NVIDIA, use a fresh environment with `python -m pip install '.[cuda]'` and install [matching CUDA and cuDNN libraries](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html). Avoid installing both runtime wheels together. Check `local-identity-loop providers` before loading a model. A selected CPU fallback with an empty detected list means ONNX Runtime is absent.

### Docker, Raspberry Pi and Home Assistant

```sh
docker compose --profile demo run --rm demo
docker compose run --rm loop providers
docker compose up -d loop
docker compose exec loop enroll list
docker build --build-arg BACKEND=cpu -t identity-vision .
docker compose --profile cuda run --rm gpu
```

The image runs as UID 10001 with XDG storage under `/data`. The default `core` build includes YAML. Choose `cpu` for vision and MQTT, or `cuda` with compatible GPU libraries and container runtime support. On a Raspberry Pi, start with the core and offload inference if necessary. A container's neighbor table may cover only its virtual network. Run LAN sampling on the host or configure Home Assistant as the primary provider.

1. Copy the YAML example outside the checkout. Set the Home Assistant base URL and map each `device_tracker.*` to the stable ID produced locally by `hmac_mac` with your installation key. Use verified HTTPS. Supply the bearer credential in `HA_TOKEN` through your service manager.
2. Run `local-identity-loop --config /path/to/loop.yaml watch`. The primary provider should report explicit offline states. Missing observations never qualify as a confirmed absence.
3. Optionally install [the automation package](examples/home_assistant_automation.yaml). Configure a private webhook ID, a mobile notification target, and `ENROLL_WEBHOOK_URL` in the worker environment. The example assumes the CLI is on the HA process PATH with access to the same data directory. For isolated HA installations, keep review in the CLI or provide a trusted local command bridge. Approve prompts for a display name and always assigns the friend role. Dismiss leaves the identity unlinked.
4. For an optional camera stack, use [the Compose example](examples/docker-compose.wyze-frigate.yml). Set `LOOP_CONFIG` to your absolute YAML path, supply the bridge variables listed there, and set `STREAM_LOGIN` to the URL-encoded bridge username and password separated by a colon. Set `CAMERA_SLUG` to the bridge stream name. Run `docker compose -f examples/docker-compose.wyze-frigate.yml up --build`. The internal MQTT broker allows anonymous access only on its isolated Compose network. Do not expose its port. The worker subscribes to [Frigate person snapshots](https://docs.frigate.video/integrations/mqtt/), ignores retained images and records embeddings without auto-learning. The bridge leg uses plain RTSP inside the deployment. For authenticated camera transport use the pinned relay.

### Copy-Paste Deployment (`deploy/`)

| Template | Provides | Safety notes |
|---|---|---|
| [Docker Compose](deploy/docker-compose.yml) | Wyze Bridge, Frigate, internal MQTT and the review UI | Supply credentials privately. Create `deploy/data` for UID 10001. Published ports use host loopback. Run a separate worker to collect observations. |
| [Frigate 0.16](deploy/frigate_snippet.yaml) | Native face recognition, porch events and cropped MQTT snapshots | Edit the zone and train Frigate separately. Keep the anonymous example broker isolated. |
| [Home Assistant automation](deploy/home_assistant_automation.yaml) | Optional physical unlock with camera, zone, resident, confidence and return checks, then relock after 30 seconds | Use protected MQTT. Replace the entities, provide a confirmed-return sensor and test with notifications while the enable switch is off. |

### Data and review

The directory lookup order is explicit override, `LOCAL_IDENTITY_DATA_DIR`, `$XDG_DATA_HOME/local-identity-loop`, then `~/.local/share/local-identity-loop`. Keep the directory private. POSIX files use owner-only permissions. On Windows configure equivalent ACLs. The key, device profiles, gallery, enrollment and scorecard databases belong together. Back them up securely. Losing the key breaks device continuity.

```sh
local-identity-loop gallery summary
local-identity-loop gallery name Visitor-1 Sam --role friend
local-identity-loop gallery relabel
local-identity-loop enroll scan
local-identity-loop enroll list
local-identity-loop enroll approve 1 Sam --role friend
local-identity-loop enroll graph
local-identity-loop enroll dismiss 2
local-identity-loop gallery delete Sam
```

These are independent examples. Choose either cluster naming or suggestion approval for a pending face. Gallery deletion removes that person's face records. Device links, visit history, reports and external images have separate lifecycles. Use only with informed consent. Set a retention policy for those stores and any backups. The gallery prunes sightings after 30 days on ingestion and removes unreferenced files only under its managed `crops/` directory.

## Signal contracts

- **Gallery.** Score each identity with 65% of its best cosine plus 35% of its top-three mean. Multi-person matches require 0.40 and a 0.10 margin. Single-person matches require 0.46. Learning is opt-in and needs score ≥ 0.48, margin ≥ 0.14, peak similarity below 0.82, detection ≥ 0.72, face width ≥ 52 pixels and sharpness ≥ 45. The 25-sample cap applies only to auto-learned rows. Enrolled and photo anchors survive.
- **Presence.** History rows are `(epoch_seconds, {stable_id: {"state": "online", "label": "mobile"}})`. Require three explicit offline samples spanning 300 seconds with gaps ≤ 150 seconds. Samples expire at 45 seconds. A keyed LAN reply with `live=True`, online state and `t` no older than 15 seconds can promote confirmed away to arriving. A cache entry alone cannot. The return window is 180 seconds.
- **Review.** Two samples debounce each Wi-Fi transition. Completed visits need 90 seconds, ongoing visits 120. The scanner looks for solo transitions and one unnamed cluster within the window. Optional BLE records contain `id` (keyed), `label` and `t`. Rules use `label`, local `start` and `end` in HH:MM and optional `weekdays` (Monday is 0). Rules provide hints only. Evidence reinforcement requires at least ten minutes between observations.
- **Guard.** Feed `ArrivalGuard.evaluate` timestamps from a common clock. Poll at least once per minute. Pass an approach with `kind` and `t`, plus any `exit_at`. A fresh strict or short approach can survive a 15-second clip rotation. Walkway requires a recent live LAN return. Visual unlock requires explicit opt-in, an allowlisted resident, high confidence, at least two matching frames and confidence ≥ 0.46. Recognition is probabilistic and does not establish liveness.
- **Actuators.** Call `guard.actuate(decision, actuator, revalidate_unlock)` or await `actuate_async` in a running event loop. Supply a callback that rereads live departure, authorization and sensor state and returns exactly `True` only while safe. A file mutex serializes the final check and write. The five-minute cooldown is reserved before sending, including uncertain results. HA verifies locked state by REST. Use MQTT only on a protected broker. HomeKit accepts a live aiohomekit pairing, the independently verified SHA-256 of the accessory's decoded long-term public key, and current/target characteristic tuples. Verify the intended accessory and characteristic IDs out of band. Test with dry-run first.
- **Scorecard.** Pass timestamped per-signal dictionaries to `record_trip` as in the demo. Missing timestamps are misses. Within 90 seconds a physical result can upgrade a shadow trip. Trends compare the latest five trips with up to fifteen older trips, prioritizing hit rate and then latency. A latency change under half a second at equal hit rate is steady.

## Standalone pinned camera transport

Set `CAMERA_URL` through a private environment source. Run `local-identity-loop rtsp pin` only on a trusted network and verify the printed SHA-256 independently. Trust on first use cannot detect an attacker already present. Use `--replace` only after verifying a rotation. `local-identity-loop rtsp resolve` stores a keyed neighbor binding for one configured IPv4 camera. Use it only on an authorized on-link network. Rediscovery is bounded to its /24 and at most one sweep every five minutes per resolver. Duplicate claims fail closed. ARP is a routing hint, never a substitute for the certificate.

```python
import os
from local_identity_loop.config import get_data_dir
from local_identity_loop.secure_rtsp import pinned_media_source

def read_camera(open_stream):
    with pinned_media_source(os.environ["CAMERA_URL"], get_data_dir() / "camera.pin") as local_url:
        return open_stream(local_url, transport="tcp")
```

Consume the stream inside the context. Use interleaved TCP media. The ephemeral loopback URL retains credentials for the decoder, so keep it out of logs and process arguments. The relay compares the certificate on each connection before forwarding any client data. A local process with access to the same host remains part of the trust boundary.

## Security & Privacy Design

- **Local review.** The standalone UI defaults to loopback and blocks framing. It escapes stored text, loads no external assets, disables caching and checks a per-server CSRF token on both POST actions (64 KiB limit). Approval creates a new non-resident identity only. There are no lock endpoints. `--i-understand-lan-exposure` permits other bind addresses. HTTP has no login or encryption, so anyone who can reach the dashboard can review and change suggestions.
- **Supervisor Ingress.** Use `--ha-ingress` only inside the add-on. It defaults to all IPv4 interfaces, accepts only loopback and the Supervisor gateway, validates Host and the optional Ingress prefix, and permits same-origin framing. Keep the container port private.
- **Privilege Separation (`auto_enroll.py` ↔ `guard.py`):** Approving a pending identity suggestion never modifies `ArrivalGuard.allowlist` and refuses to attach new devices or face embeddings to an already-enrolled identity or resident unless a caller explicitly opts in with `allow_existing=True`.
- **Authoritative Presence Contract (`presence.py`):** Missing samples never establish absence. Use an authoritative primary provider (Home Assistant or router association callback) to confirm `away` before enabling physical lock actuation; keep `LanArpPresenceProvider` for fast-return acceleration (`merge_lan_fast_path`) and visitor review.
- **Synchronized Fail-Closed Actuation (`guard.py`):** `ArrivalGuard` serializes `evaluate()` and `actuate_async()` with an internal lock plus a cross-process file mutex (`actuator.lock`), persists both the 5-minute cooldown (`last-unlock`) and consumed absence episodes (`consumed-returns.json`) across restarts, and re-runs a live `revalidate_unlock()` callback immediately before writing.
- **Verified Transports & Input Bounds (`presence.py`, `guard.py`, `auto_enroll.py`, `cli.py`, `secure_rtsp.py`):**
  - Home Assistant REST and webhook clients require `https://` by default (loopback `http://` allowed for local webhooks) and reject HTTP 3xx credential redirects.
  - Home Assistant entity IDs are strictly validated (`lock.<slug>`, `device_tracker.<slug>`), remote MQTT lock actuation requires both `mqtt_tls` and `mqtt_auth`, and MQTT snapshot ingestion bounds payloads to 10 MiB.
  - `secure_rtsp.py` enforces TLS 1.2+, compares the peer SHA-256 DER pin in constant time before reading a single client byte, binds its relay strictly to `127.0.0.1`, and confines `pin_file` to the private data directory.
- **Private Local Storage (`_storage.py`, `privacy.py`, `face_gallery.py`):** Keys, pins, profiles, cooldown state, and SQLite WAL/SHM sidecars are stored with owner-only (`0600`) POSIX permissions and `O_NOFOLLOW` regular-file checks. Labels reject colon, hyphen, underscore, dotted, and 12-hex MAC formats. Deleting a person removes both gallery rows and unreferenced managed files under `crops/`.
- **Public-Release Hygiene:** Tracked files contain zero production secrets, private LAN IPs (RFC 5737 documentation addresses only), raw MACs, or personal paths — verified continuously by `test_repository_contains_only_documentation_addresses`.

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 examples/demo_synthetic.py
python3 -m pytest
```

The tests use temporary storage, generated identifiers and synthetic vectors. The image test skips when OpenCV or NumPy is unavailable. No physical devices or credentials are required.

Build the review add-on from the checkout with `docker build -f addon/local-front-door-ai/Dockerfile .`. When Supervisor supplies only the add-on folder, the builder downloads this repository's public `main` archive and verifies the package files before installation. Refresh the checksums from the repository root after changing package sources, metadata, the license or this README.

```sh
shasum -a 256 LICENSE README.md pyproject.toml src/local_identity_loop/*.py > addon/local-front-door-ai/source.sha256
```

## Model Weight Licensing Notice

The [Apache License 2.0](LICENSE) covers all code in this repository. No models are bundled. When the user first initializes vision inference, InsightFace downloads the `buffalo_l` weights locally if absent. The [InsightFace model license](https://github.com/deepinsight/insightface/blob/master/model_zoo/README.md) limits those weights to **non-commercial research**. Obtain separate authorization or supply appropriately licensed weights for other uses. Review third-party software and service terms independently.
