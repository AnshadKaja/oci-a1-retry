#!/usr/bin/env python3
"""
Retry-launch an Oracle Cloud *Always Free* instance until Oracle has capacity.

Safety first: this script can only create VM.Standard.A1.Flex (<= 2 OCPU / 12 GB
in total) or VM.Standard.E2.1.Micro. It never terminates, deletes or changes
anything, and never creates extra volumes / load balancers / reserved IPs.

Install + run (PowerShell):
    pip install oci
    python oci_a1_retry.py --dry-run        # read-only checks + shows the request
    python oci_a1_retry.py --verbose        # real run, retries until it works
    python oci_a1_retry.py --once           # a single attempt

Keep the laptop awake while it runs (Windows): Settings > System > Power > Screen and
sleep > set "When plugged in, put my device to sleep" to Never (or run
`powercfg /change standby-timeout-ac 0`).

Auth: reads ~/.oci/config (C:\\Users\\<you>\\.oci\\config) via oci.config.from_file().
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import random
import sys
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import oci
except ImportError:  # pragma: no cover
    sys.exit("The 'oci' package is missing. Run:  pip install oci")

# ----------------------------------------------------------------------------------
# CONFIG - every value can be overridden by an env var of the same UPPER_SNAKE name
# and by the matching CLI flag (--lower-kebab). Precedence: CLI > env var > this dict.
# ----------------------------------------------------------------------------------
CONFIG: Dict[str, Any] = {
    "region": "ap-hyderabad-1",          # India South (Hyderabad)
    "compartment_ocid": "",              # empty = tenancy (root) from ~/.oci/config
    "display_name": "n8n-arm",
    "shape": "VM.Standard.A1.Flex",      # or VM.Standard.E2.1.Micro
    "ocpus": 2,                          # only used for the first size when no ladder
    "memory_in_gbs": 12,
    # Ordered (ocpus, memory_gb) sizes to try; first size for N attempts, then next.
    "size_ladder": "2:12,1:6",           # string "ocpus:gb,ocpus:gb"
    "attempts_per_size": 20,
    "availability_domains": "",          # comma list; empty = auto-discover
    "fault_domains": "none,FAULT-DOMAIN-1,FAULT-DOMAIN-2,FAULT-DOMAIN-3",
    "image_ocid": "",                    # empty = auto-resolve Ubuntu 24.04 for the shape
    "subnet_ocid": "",                   # empty = auto-pick a public subnet
    "ssh_public_key_path": "",   # set via env SSH_PUBLIC_KEY_PATH
    "ssh_private_key_hint": "<your private ssh key>",
    "base_delay": 60,                    # seconds (never below 30)
    "max_delay": 600,
    "jitter": 15,
    "max_attempts": 0,                   # 0 = unlimited
    "poll_timeout": 900,                 # seconds to wait for RUNNING
}

ALLOWED_SHAPES = {"VM.Standard.A1.Flex", "VM.Standard.E2.1.Micro"}
FREE_A1_OCPUS = 2
FREE_A1_MEMORY_GB = 12
FREE_MICRO_MAX = 2

log = logging.getLogger("oci_a1_retry")


class FailFast(Exception):
    """Raised for errors that retrying will not fix."""


def short(ocid: Optional[str]) -> str:
    return "..." + ocid[-6:] if ocid else "(none)"


# ------------------------------------------------------------------ config handling
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Retry-launch an OCI Always Free instance.")
    for key, default in CONFIG.items():
        p.add_argument("--" + key.replace("_", "-"), dest=key, default=None,
                       help=f"override CONFIG['{key}'] (default: {default!r})")
    p.add_argument("--dry-run", action="store_true",
                   help="run read-only checks, print the request, do not launch")
    p.add_argument("--once", action="store_true", help="make a single attempt and exit")
    p.add_argument("--verbose", action="store_true", help="DEBUG logging")
    return p


def resolve_config(args: argparse.Namespace) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    for key, default in CONFIG.items():
        value: Any = getattr(args, key, None)
        if value is None:
            value = os.environ.get(key.upper(), default)
        cfg[key] = value
    for key in ("ocpus", "memory_in_gbs", "attempts_per_size", "base_delay",
                "max_delay", "jitter", "max_attempts", "poll_timeout"):
        cfg[key] = float(cfg[key]) if key == "memory_in_gbs" else int(float(cfg[key]))
    cfg["base_delay"] = max(30, cfg["base_delay"])
    return cfg


def parse_ladder(text: str) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        o, g = part.split(":")
        out.append((int(float(o)), int(float(g))))
    return out


def parse_fault_domains(text: str) -> List[Optional[str]]:
    out: List[Optional[str]] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        out.append(None if part.lower() in ("none", "null", "-") else part)
    return out or [None]


def setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = RotatingFileHandler(Path(__file__).with_name("retry.log"),
                             maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    logging.getLogger("oci").setLevel(logging.WARNING)


# ------------------------------------------------------------------ OCI helpers
def load_oci_config(region: str) -> Dict[str, Any]:
    cfg_path = Path.home() / ".oci" / "config"
    if not cfg_path.exists():
        raise FailFast(
            f"No OCI config at {cfg_path}.\n"
            "Create an API key: Oracle console > profile menu (top right) > My profile > "
            "API keys > Add API key > Generate API key pair > download the private key into "
            f"{cfg_path.parent} > copy the 'Configuration file preview' text into "
            f"{cfg_path} (set key_file= to the private key path). Never paste the "
            "private key anywhere else.")
    config = oci.config.from_file()
    oci.config.validate_config(config)
    config["region"] = region
    return config


def is_capacity_error(err: "oci.exceptions.ServiceError") -> bool:
    msg = (err.message or "").lower()
    if "out of capacity" in msg or "out of host capacity" in msg:
        return True
    return err.status == 500 and (err.code == "InternalError") and "capacity" in msg


def find_existing(compute: Any, compartment: str, display_name: str) -> Optional[Any]:
    insts = oci.pagination.list_call_get_all_results(compute.list_instances, compartment).data
    for i in insts:
        if i.display_name == display_name and i.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return i
    return None


def preflight(compute: Any, compartment: str, cfg: Dict[str, Any],
              first_size: Tuple[int, int]) -> None:
    shape = cfg["shape"]
    if shape not in ALLOWED_SHAPES:
        raise FailFast(f"Shape {shape} is not allowed (free-tier guard). Allowed: {sorted(ALLOWED_SHAPES)}")
    insts = oci.pagination.list_call_get_all_results(compute.list_instances, compartment).data
    live = [i for i in insts if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    existing = [i for i in live if i.display_name == cfg["display_name"]]
    if existing:
        raise FailFast(f"An instance named {cfg['display_name']!r} already exists "
                       f"({existing[0].lifecycle_state}, {short(existing[0].id)}). Not launching a duplicate.")
    if shape == "VM.Standard.A1.Flex":
        used_o = used_g = 0.0
        for i in live:
            if i.shape == "VM.Standard.A1.Flex" and i.shape_config:
                used_o += float(i.shape_config.ocpus or 0)
                used_g += float(i.shape_config.memory_in_gbs or 0)
        for o, g in parse_ladder(cfg["size_ladder"]) or [first_size]:
            if o > FREE_A1_OCPUS or g > FREE_A1_MEMORY_GB:
                raise FailFast(f"Size {o} OCPU / {g} GB is above the Always Free A1 limit "
                               f"({FREE_A1_OCPUS} OCPU / {FREE_A1_MEMORY_GB} GB).")
            if used_o + o > FREE_A1_OCPUS or used_g + g > FREE_A1_MEMORY_GB:
                raise FailFast(f"Existing A1 instances already use {used_o} OCPU / {used_g} GB; "
                               f"adding {o} / {g} would exceed the free allowance.")
        log.info("Preflight OK: A1 in use %.0f OCPU / %.0f GB of %d / %d free.",
                 used_o, used_g, FREE_A1_OCPUS, FREE_A1_MEMORY_GB)
    else:
        n = sum(1 for i in live if i.shape == "VM.Standard.E2.1.Micro")
        if n >= FREE_MICRO_MAX:
            raise FailFast("Already running the maximum 2 free E2.1.Micro instances.")
        log.info("Preflight OK: %d of %d free Micro instances in use.", n, FREE_MICRO_MAX)


def resolve_image(compute: Any, compartment: str, shape: str, image_ocid: str) -> Tuple[str, str]:
    if image_ocid:
        return image_ocid, "(given)"
    imgs = compute.list_images(compartment, operating_system="Canonical Ubuntu",
                               operating_system_version="24.04", shape=shape,
                               sort_by="TIMECREATED", sort_order="DESC").data
    if not imgs:
        raise FailFast(f"No Canonical Ubuntu 24.04 image found for shape {shape} in this region.")
    return imgs[0].id, imgs[0].display_name


def resolve_subnet(vcn: Any, compartment: str, subnet_ocid: str) -> Tuple[str, str]:
    if subnet_ocid:
        return subnet_ocid, "(given)"
    subs = oci.pagination.list_call_get_all_results(vcn.list_subnets, compartment).data
    pub = [s for s in subs if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic]
    if len(pub) == 1:
        return pub[0].id, pub[0].display_name
    if not pub:
        raise FailFast("No public subnet found. Create a VCN with a public subnet "
                       "(console: Networking > Virtual cloud networks > Start VCN Wizard > "
                       "Create VCN with Internet Connectivity), or set SUBNET_OCID.")
    names = ", ".join(f"{s.display_name} ({short(s.id)})" for s in pub)
    raise FailFast(f"Several public subnets found: {names}. Set SUBNET_OCID to the one to use.")


def read_ssh_key(path: str) -> str:
    p = Path(path)
    if not p.exists():
        raise FailFast(f"SSH public key not found: {p}")
    key = p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    if not key.startswith("ssh-"):
        raise FailFast(f"{p} does not look like an SSH public key (should start with 'ssh-').")
    return key


def build_details(cfg: Dict[str, Any], ad: str, fd: Optional[str], size: Tuple[int, int],
                  compartment: str, image_id: str, subnet_id: str, ssh_key: str) -> Any:
    models = oci.core.models
    kwargs: Dict[str, Any] = dict(
        availability_domain=ad,
        compartment_id=compartment,
        display_name=cfg["display_name"],
        shape=cfg["shape"],
        source_details=models.InstanceSourceViaImageDetails(image_id=image_id),
        create_vnic_details=models.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": ssh_key},
    )
    if cfg["shape"] == "VM.Standard.A1.Flex":
        kwargs["shape_config"] = models.LaunchInstanceShapeConfigDetails(
            ocpus=float(size[0]), memory_in_gbs=float(size[1]))
    if fd:
        kwargs["fault_domain"] = fd
    return models.LaunchInstanceDetails(**kwargs)


def print_payload(details: Any) -> None:
    sc = getattr(details, "shape_config", None)
    print("--- request payload (dry run, IDs shortened, key redacted) ---")
    print(f"  shape:               {details.shape}")
    print(f"  shape_config:        {sc.ocpus if sc else '-'} OCPU / {sc.memory_in_gbs if sc else '-'} GB")
    print(f"  display_name:        {details.display_name}")
    print(f"  availability_domain: {details.availability_domain}")
    print(f"  fault_domain:        {getattr(details, 'fault_domain', None) or '(automatic)'}")
    print(f"  compartment:         {short(details.compartment_id)}")
    print(f"  image:               {short(details.source_details.image_id)}")
    print(f"  subnet:              {short(details.create_vnic_details.subnet_id)}")
    print(f"  assign_public_ip:    {details.create_vnic_details.assign_public_ip}")
    print("  ssh_authorized_keys: <redacted>")
    print("  boot volume:         default size (not customised)")


def finish_when_running(compute: Any, vcn: Any, compartment: str, instance_id: str,
                        cfg: Dict[str, Any]) -> None:
    log.info("Instance %s created. Waiting for RUNNING (up to %d s)...", short(instance_id), cfg["poll_timeout"])
    deadline = time.time() + cfg["poll_timeout"]
    state = "?"
    while time.time() < deadline:
        state = compute.get_instance(instance_id).data.lifecycle_state
        log.info("State: %s", state)
        if state == "RUNNING":
            break
        if state in ("TERMINATED", "TERMINATING"):
            raise FailFast(f"Instance went to {state}.")
        time.sleep(10)
    else:
        log.warning("Timed out waiting for RUNNING (last state %s). Check the console.", state)
        return
    ip = None
    for _ in range(12):
        atts = compute.list_vnic_attachments(compartment, instance_id=instance_id).data
        atts = [a for a in atts if a.lifecycle_state == "ATTACHED"]
        if atts:
            ip = vcn.get_vnic(atts[0].vnic_id).data.public_ip
            if ip:
                break
        time.sleep(5)
    print()
    print("=" * 60)
    print(f"SUCCESS: {cfg['display_name']} is RUNNING ({short(instance_id)})")
    print(f"Public IP: {ip or '(not assigned yet - check the console)'}")
    print(f'SSH: ssh -i "{cfg["ssh_private_key_hint"]}" ubuntu@{ip or "<PUBLIC_IP>"}')
    print("Note: this host key is new; if SSH complains, remove the old entry with")
    print(f"      ssh-keygen -R {ip or '<PUBLIC_IP>'}")
    print("=" * 60)
    Path(__file__).with_name("success.txt").write_text(
        f"{cfg['display_name']} {short(instance_id)} {ip}\n", encoding="utf-8")
    try:
        import winsound
        for _ in range(4):
            winsound.Beep(1000, 300)
            time.sleep(0.2)
    except Exception:
        pass


# ------------------------------------------------------------------ main loop
def run(args: argparse.Namespace) -> int:
    cfg = resolve_config(args)
    config = load_oci_config(cfg["region"])
    compute = oci.core.ComputeClient(config, retry_strategy=oci.retry.NoneRetryStrategy())
    vcn = oci.core.VirtualNetworkClient(config)
    identity = oci.identity.IdentityClient(config)

    compartment = cfg["compartment_ocid"] or config["tenancy"]
    ladder = parse_ladder(cfg["size_ladder"]) or [(cfg["ocpus"], int(cfg["memory_in_gbs"]))]
    if cfg["shape"] != "VM.Standard.A1.Flex":
        ladder = [(0, 0)]
    fds = parse_fault_domains(cfg["fault_domains"])
    ssh_key = read_ssh_key(cfg["ssh_public_key_path"])

    ads = [a.strip() for a in str(cfg["availability_domains"]).split(",") if a.strip()]
    if not ads:
        ads = [a.name for a in identity.list_availability_domains(config["tenancy"]).data]
    if not ads:
        raise FailFast("No availability domains found.")

    log.info("Region %s | compartment %s | shape %s | ADs: %s",
             cfg["region"], short(compartment), cfg["shape"], ", ".join(ads))
    preflight(compute, compartment, cfg, ladder[0])
    image_id, image_name = resolve_image(compute, compartment, cfg["shape"], cfg["image_ocid"])
    subnet_id, subnet_name = resolve_subnet(vcn, compartment, cfg["subnet_ocid"])
    log.info("Image: %s | Subnet: %s", image_name, subnet_name)

    if args.dry_run:
        print_payload(build_details(cfg, ads[0], fds[0], ladder[0], compartment,
                                    image_id, subnet_id, ssh_key))
        print("Dry run complete: nothing was launched.")
        return 0

    attempt = 0
    delay = float(cfg["base_delay"])
    size_idx = 0
    in_size = 0
    max_attempts = cfg["max_attempts"]
    while True:
        attempt += 1
        if max_attempts and attempt > max_attempts:
            log.error("Reached --max-attempts (%d) without success.", max_attempts)
            return 1
        size = ladder[size_idx % len(ladder)]
        ad = ads[(attempt - 1) % len(ads)]
        fd = fds[(attempt - 1) % len(fds)]
        details = build_details(cfg, ad, fd, size, compartment, image_id, subnet_id, ssh_key)
        token = hashlib.sha256(f"{cfg['display_name']}-{uuid.uuid4()}".encode()).hexdigest()[:32]
        log.info("Attempt %d: size %s OCPU / %s GB, AD %s, fault domain %s",
                 attempt, size[0] or "-", size[1] or "-", ad[-4:], fd or "auto")
        ambiguous = False
        try:
            resp = compute.launch_instance(details, opc_retry_token=token)
            finish_when_running(compute, vcn, compartment, resp.data.id, cfg)
            return 0
        except oci.exceptions.ServiceError as e:
            log.info("Launch failed: status=%s code=%s message=%s", e.status, e.code,
                     (e.message or "")[:200])
            msg = (e.message or "").lower()
            if is_capacity_error(e):
                log.info("-> out of capacity (expected, will retry)")
            elif e.status == 429:
                delay = min(delay * 2, cfg["max_delay"])
                ra = None
                try:
                    ra = float((e.headers or {}).get("Retry-After"))
                except (TypeError, ValueError):
                    pass
                if ra:
                    delay = max(delay, ra)
                log.warning("-> rate limited (429); backing off to %.0fs", delay)
            elif e.status in (401, 403):
                raise FailFast(f"Authentication/permission problem ({e.status} {e.code}): {e.message}")
            elif e.status == 404:
                raise FailFast(f"Not found (404): {e.message}. Check region / OCIDs.")
            elif e.status == 400:
                raise FailFast(f"Invalid request (400 {e.code}): {e.message}")
            elif e.code in ("LimitExceeded", "QuotaExceeded") or "limit" in msg and e.status in (400, 409):
                raise FailFast("Free allowance limit reached (" + str(e.code) + "). Do not upgrade; "
                               "free up resources or lower the size.")
            elif e.status >= 500:
                ambiguous = True
                log.warning("-> server error %s; will check for a half-created instance", e.status)
            else:
                raise FailFast(f"Unexpected error ({e.status} {e.code}): {e.message}")
        except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as e:
            ambiguous = True
            log.warning("Network problem: %s", e)
        except oci.exceptions.ClientError as e:
            raise FailFast(f"Client-side configuration error: {e}")

        if ambiguous:
            try:
                found = find_existing(compute, compartment, cfg["display_name"])
            except Exception as e:  # network blip: keep looping, check again next time
                log.warning("Duplicate check failed (%s); will retry.", type(e).__name__)
                found = None
            if found:
                log.info("Found %s in state %s - treating as success.", short(found.id), found.lifecycle_state)
                finish_when_running(compute, vcn, compartment, found.id, cfg)
                return 0

        if args.once:
            log.info("--once: single attempt done, exiting.")
            return 1

        in_size += 1
        if in_size >= cfg["attempts_per_size"] and len(ladder) > 1:
            size_idx += 1
            in_size = 0
            delay = float(cfg["base_delay"])
            log.info("Switching to size %s OCPU / %s GB", *ladder[size_idx % len(ladder)])
        sleep_for = delay + random.uniform(0, cfg["jitter"])
        log.info("Sleeping %.0fs before the next attempt", sleep_for)
        end = time.time() + sleep_for
        while time.time() < end:
            time.sleep(min(5, max(0.0, end - time.time())))
        delay = min(delay * 2, float(cfg["max_delay"]))


def main() -> int:
    args = build_parser().parse_args()
    setup_logging(args.verbose)
    try:
        return run(args)
    except KeyboardInterrupt:
        print("\nStopped by user. No further launch attempts will be made "
              "(check the console in case an attempt had just succeeded).")
        return 130
    except FailFast as e:
        log.error("%s", e)
        return 2
    except oci.exceptions.ServiceError as e:
        log.error("OCI error %s %s: %s", e.status, e.code, e.message)
        return 2


if __name__ == "__main__":
    sys.exit(main())
