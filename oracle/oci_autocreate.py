"""Keep trying to create an Always Free Ampere VM on Oracle Cloud until capacity frees up.

Free tier only: VM.Standard.A1.Flex inside the Always Free limit (4 OCPU / 24 GB in total).
It never upgrades the account and never creates anything that is billed.

Setup (once):
  1. Oracle console -> avatar -> My profile -> API keys -> Add API key -> "Generate API key pair",
     download the private key, click Add, copy the shown config text into  %USERPROFILE%\\.oci\\config
     and fix key_file= to the downloaded .pem path.
  2. python -m pip install oci
Run:
  python oracle/oci_autocreate.py --ssh-pub C:\\path\\to\\ssh-key.pub          (loops until success)
  python oracle/oci_autocreate.py --ssh-pub C:\\path\\to\\ssh-key.pub --check  (no launch, checks setup)
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import oci

SHAPE = "VM.Standard.A1.Flex"
MICRO = "VM.Standard.E2.1.Micro"      # x86 Always Free fallback (1/8 OCPU, 1 GB)
NAME = "btc-agent-a1"
VCN_NAME, SUBNET_NAME = "btc-agent-vcn", "btc-agent-public-subnet"
CAPACITY_HINTS = ("out of host capacity", "out of capacity", "capacity")


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z  {msg}", flush=True)


def notify(text: str) -> None:
    """Telegram note using .env at the repo root (written by tools/telegram_setup.py). Never fails the run."""
    try:
        env = dict(l.split("=", 1) for l in (Path(__file__).resolve().parents[1] / ".env").read_text(
            encoding="utf8").splitlines() if "=" in l)
        import urllib.parse, urllib.request
        data = urllib.parse.urlencode({"chat_id": env["TELEGRAM_CHAT_ID"], "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/sendMessage",
                               data=data, timeout=20).read()
    except Exception as e:                                   # no .env yet, or Telegram unreachable
        log(f"telegram skipped: {type(e).__name__}")


def transient(e: BaseException) -> bool:
    """Network trouble or a temporary service error: wait and try again, never exit."""
    if isinstance(e, (OSError, oci.exceptions.MaximumWaitTimeExceeded)):   # ConnectTimeout, ConnectionError…
        return True
    if isinstance(e, oci.exceptions.ServiceError):
        return e.status == 429 or e.status >= 500 or isinstance(e, oci.exceptions.TransientServiceError)
    return False


def patient(fn, label: str):
    """Run fn until it succeeds, backing off on transient errors (30 s doubling to 10 min)."""
    wait = 30
    while True:
        try:
            return fn()
        except Exception as e:
            if not transient(e):
                raise
            log(f"{label}: temporary error ({type(e).__name__}: {str(e)[:120]}), retry in {wait}s")
            time.sleep(wait)
            wait = min(wait * 2, 600)


def ensure_network(vn: oci.core.VirtualNetworkClient, comp: str) -> str:
    """Return a public subnet id, creating VCN + internet gateway + route + subnet if needed."""
    vcns = [v for v in vn.list_vcns(comp).data if v.display_name == VCN_NAME and v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        log("creating VCN")
        vcn = vn.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=comp, display_name=VCN_NAME, cidr_blocks=["10.0.0.0/16"], dns_label="btcagent")).data
        vcn = oci.wait_until(vn, vn.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE").data
    subs = [s for s in vn.list_subnets(comp, vcn_id=vcn.id).data
            if s.display_name == SUBNET_NAME and s.lifecycle_state == "AVAILABLE"]
    if subs:
        return subs[0].id
    igws = vn.list_internet_gateways(comp, vcn_id=vcn.id).data
    igw = igws[0] if igws else vn.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
        compartment_id=comp, vcn_id=vcn.id, is_enabled=True, display_name="btc-agent-igw")).data
    oci.wait_until(vn, vn.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")
    vn.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(route_rules=[
        oci.core.models.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))
    log("creating public subnet (default security list allows SSH 22)")
    sub = vn.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=comp, vcn_id=vcn.id, cidr_block="10.0.0.0/24", display_name=SUBNET_NAME,
        dns_label="pub", prohibit_public_ip_on_vnic=False)).data
    return oci.wait_until(vn, vn.get_subnet(sub.id), "lifecycle_state", "AVAILABLE").data.id


def pick_image(cc: oci.core.ComputeClient, comp: str, version: str, shape: str = SHAPE) -> oci.core.models.Image:
    imgs = cc.list_images(comp, operating_system="Canonical Ubuntu", shape=shape,
                          sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "Minimal" not in (i.display_name or "")]
    for want in (version, "24.04"):
        for i in imgs:
            if i.operating_system_version == want:
                return i
    if not imgs:
        raise SystemExit("NO_UBUNTU_IMAGE_FOR_A1")
    return imgs[0]


def existing(cc, comp):
    return [i for i in cc.list_instances(comp).data
            if i.display_name == NAME and i.lifecycle_state not in ("TERMINATED", "TERMINATING")]


def public_ip(cc, vn, comp, inst_id):
    for att in cc.list_vnic_attachments(comp, instance_id=inst_id).data:
        ip = vn.get_vnic(att.vnic_id).data.public_ip
        if ip:
            return ip
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ssh-pub", type=Path, required=True)
    ap.add_argument("--profile", default="DEFAULT")
    ap.add_argument("--sizes", default="2x12,1x6",
                    help="comma list to try in order: A1 OCPUxGB (Always Free max 2x12 since 2026) or micro (E2.1.Micro)")
    ap.add_argument("--ubuntu", default="26.04")
    ap.add_argument("--min-wait", type=int, default=120)
    ap.add_argument("--max-wait", type=int, default=300)
    ap.add_argument("--check", action="store_true", help="verify setup only, launch nothing")
    ap.add_argument("--deadline-min", type=float, default=0, help="give up after this many minutes (exit 3); 0 = never")
    ap.add_argument("--redact", action="store_true", help="keep instance id / IP out of the log (public CI)")
    ap.add_argument("--result", type=Path, default=Path(__file__).with_name("instance_created.json"))
    a = ap.parse_args(argv)

    cfg = oci.config.from_file(profile_name=a.profile)
    oci.config.validate_config(cfg)
    comp = cfg["tenancy"]                                  # root compartment
    to = {"timeout": (15, 90)}                             # never hang forever (seen after PC sleep)
    ident, cc, vn = (oci.identity.IdentityClient(cfg, **to), oci.core.ComputeClient(cfg, **to),
                     oci.core.VirtualNetworkClient(cfg, **to))
    key = a.ssh_pub.read_text().strip()
    if not key.startswith(("ssh-rsa", "ssh-ed25519", "ecdsa-")):
        raise SystemExit("SSH_PUB_KEY_LOOKS_WRONG: pass the .pub file")
    sizes = [(MICRO, 1.0, 1.0) if s == "micro" else (SHAPE, *(float(x) for x in s.split("x")))
             for s in a.sizes.split(",")]
    if any(sh == SHAPE and (o > 2 or g > 12) for sh, o, g in sizes):
        raise SystemExit("ABOVE_ALWAYS_FREE_LIMIT (A1 max 2 OCPU / 12 GB)")

    ads = patient(lambda: [d.name for d in ident.list_availability_domains(comp).data], "list ADs")
    images = {sh: patient(lambda sh=sh: pick_image(cc, comp, a.ubuntu, sh), "pick image") for sh in {x[0] for x in sizes}}
    image = images.get(SHAPE) or images[MICRO]
    log(f"region={cfg['region']} ADs={ads} images={ {k: v.display_name for k, v in images.items()} } sizes={sizes}")
    if a.check:
        log(f"CHECK OK; existing {NAME}: {[i.lifecycle_state for i in existing(cc, comp)]}")
        return 0

    subnet = patient(lambda: ensure_network(vn, comp), "network")   # reuses btc-agent-vcn/subnet if present
    wait, attempt, inst = a.min_wait, 0, None
    t_end = time.time() + a.deadline_min * 60 if a.deadline_min else None
    while inst is None:
        try:
            found = existing(cc, comp)
            if found:
                inst = found[0]
                log(f"instance {NAME} already exists ({inst.lifecycle_state})")
                break
            attempt += 1
            for (shape, ocpu, gb) in sizes:
                for ad in ads:
                    details = oci.core.models.LaunchInstanceDetails(
                        compartment_id=comp, availability_domain=ad, display_name=NAME, shape=shape,
                        shape_config=(oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpu, memory_in_gbs=gb)
                                      if shape == SHAPE else None),
                        source_details=oci.core.models.InstanceSourceViaImageDetails(
                            image_id=images[shape].id, boot_volume_size_in_gbs=50),
                        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True),
                        metadata={"ssh_authorized_keys": key})
                    try:
                        inst = cc.launch_instance(details).data
                        image = images[shape]
                        log(f"LAUNCHED {shape} {ocpu:g} OCPU / {gb:g} GB in {ad}")
                        break
                    except oci.exceptions.ServiceError as e:
                        msg = (e.message or "").lower()
                        if e.status == 429:
                            wait = min(wait * 2, 1800)
                            log(f"rate limited, next try in about {wait}s")
                            break
                        if e.status >= 500 or any(h in msg for h in CAPACITY_HINTS):
                            log(f"try {attempt}: no capacity for {shape.split('.')[-1]} {ocpu:g}x{gb:g} in {ad} ({e.status})")
                            continue
                        log(f"STOP: {e.status} {e.code} {e.message}")   # limits, auth, bad params: do not loop
                        return 2
                if inst:
                    break
        except Exception as e:                               # network blips, timeouts, 429/5xx outside launch
            if not transient(e):
                raise
            wait = min(max(wait, 60) * 2, 1800)
            log(f"network/temporary error ({type(e).__name__}: {str(e)[:120]}), retry in about {wait}s")
        if inst is None and t_end and time.time() + wait > t_end:
            log("deadline reached, no instance this run")
            return 3
        if inst is None:
            time.sleep(random.uniform(wait, max(wait, a.max_wait)))
            wait = max(a.min_wait, int(wait * 0.9))

    inst = patient(lambda: oci.wait_until(cc, cc.get_instance(inst.id), "lifecycle_state", "RUNNING",
                                          max_wait_seconds=900).data, "wait RUNNING")
    ip = patient(lambda: public_ip(cc, vn, comp, inst.id), "public IP")
    out = {"instance_id": inst.id, "shape": inst.shape, "ocpus": inst.shape_config.ocpus,
           "memory_gb": inst.shape_config.memory_in_gbs, "public_ip": ip, "image": image.display_name,
           "created_utc": datetime.now(timezone.utc).isoformat(), "ssh": f"ssh -i <private key> ubuntu@{ip}"}
    a.result.write_text(json.dumps(out, indent=1), encoding="utf8")
    log("DONE (details sent via Telegram)" if a.redact else f"DONE {out}")
    notify(f"✅ Oracle: đã tạo được máy {out['ocpus']:g} OCPU / {out['memory_gb']:g} GB, IP {ip}. "
           f"SSH: ssh -i <private key> ubuntu@{ip}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
