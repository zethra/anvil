#!/usr/bin/env python3
"""Safely create Proxmox VMs from supported cloud images."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, build_opener
import ipaddress
import re

PROFILES = {
    "debian13": {
        "label": "Debian 13 (build 20261217-2695)", "username": "debian",
        "url": "https://cloud.debian.org/images/cloud/trixie/20261217-2695/debian-13-generic-amd64-20261217-2695.qcow2",
        "sha512": "9f1a8c1fbca490070086a4c815400a9e6da6815aabe14cc855f295177feb51b4d24eb88beeafcd8979231f7b0571b03cea264aa4a1c4eb8e18fcbcf8fb953c96",
        "download_bytes": 437321728,
    },
    "alpine": {
        "label": "Alpine 3.25.1 (cloud-init, r0)", "username": "alpine",
        "url": "https://cdn.alpinelinux.org/v3.25/releases/cloud/alpine-3.25.1-x86_64-cloudinit-r0.qcow2",
        "sha512": "4d63904efaf98fa2ac46b15a5ba5260e961e8638c328705ff410aa7246211d4c68c91b736d2a442b562cf3521ea7428b107a08d97b7de60db2610db8fd5bf641",
        "download_bytes": 172359680,
    },
}


def validate_public_key(path):
    key_path = Path(path).expanduser().resolve(strict=True)
    if not key_path.is_file() or key_path.stat().st_size > 16384:
        raise ValueError("public key must be a small regular file")
    lines = [line.strip() for line in key_path.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    allowed = ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-nistp256 ",
               "ecdsa-sha2-nistp384 ", "ecdsa-sha2-nistp521 ",
               "sk-ssh-ed25519@openssh.com ", "sk-ecdsa-sha2-nistp256@openssh.com ")
    if not lines or any(not line.startswith(allowed) for line in lines):
        raise ValueError("supply only OpenSSH public keys, not private keys or key options")
    for line in lines:
        result = subprocess.run(["ssh-keygen", "-l", "-f", "-"], input=line + "\n",
                                text=True, capture_output=True)
        if result.returncode:
            raise ValueError("SSH public key file contains an invalid public key")
    return str(key_path)


def verify_image(path, expected):
    digest = hashlib.sha512()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("image checksum does not match pinned profile")


def valid_hostname(value):
    return bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value))


def make_ipconfig(address, gateway):
    if address == "dhcp":
        if gateway:
            raise ValueError("a DHCP address cannot have a static gateway")
        return "ip=dhcp"
    if "/" not in address:
        raise ValueError("static IP requires CIDR notation")
    interface = ipaddress.IPv4Interface(address)
    result = "ip=" + str(interface)
    if gateway:
        result += ",gw=" + str(ipaddress.IPv4Address(gateway))
    return result


def build_commands(plan, image):
    """Build argument vectors; no shell, force, deletion, start, or upgrades."""
    vmid = str(plan["vmid"])
    net = "virtio,bridge=" + plan["bridge"]
    if plan["vlan"] is not None:
        net += ",tag=" + str(plan["vlan"])
    return [
        ["qm", "create", vmid, "--name", plan["name"], "--memory", str(plan["memory"]),
         "--cores", str(plan["cores"]), "--ostype", "l26", "--scsihw", "virtio-scsi-single",
         "--net0", net, "--onboot", "0", "--agent", "0"],
        ["qm", "set", vmid, "--scsi0", plan["storage"] + ":0,import-from=" + str(image),
         "--ide2", plan["storage"] + ":cloudinit", "--boot", "order=scsi0",
         "--serial0", "socket", "--citype", "nocloud", "--ciupgrade", "0",
         "--ciuser", plan["username"], "--sshkeys", plan["public_key"],
         "--ipconfig0", plan["ipconfig"]],
        ["qm", "resize", vmid, "scsi0", str(plan["disk_gib"]) + "G"],
    ]


class HTTPSOnlyRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).scheme != "https":
            raise ValueError("refusing a non-HTTPS redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_image(profile, destination):
    if urlparse(profile["url"]).scheme != "https":
        raise ValueError("image URL must use HTTPS")
    print("Downloading pinned image from", profile["url"], flush=True)
    opener = build_opener(HTTPSOnlyRedirect())
    with opener.open(profile["url"], timeout=60) as source, open(destination, "xb") as target:
        remaining = profile["download_bytes"]
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError("download ended before the expected size")
            target.write(chunk)
            remaining -= len(chunk)
        if source.read(1):
            raise ValueError("download exceeds the expected size")


def run_checked(command):
    subprocess.run(command, check=True)


def check_image_geometry(path, disk_gib):
    result = subprocess.run(["qemu-img", "info", "--output=json", str(path)],
                            text=True, capture_output=True, check=True)
    info = json.loads(result.stdout)
    if info.get("format") != "qcow2" or info.get("backing-filename"):
        raise ValueError("image must be standalone qcow2 without a backing file")
    size = info.get("virtual-size")
    if not isinstance(size, int) or size <= 0 or size > disk_gib * 1024 ** 3:
        raise ValueError("requested disk size is smaller than the image or image size is invalid")


def execute_plan(plan):
    profile = PROFILES[plan["profile"]]
    with tempfile.TemporaryDirectory(prefix="proxmox-cloud-vm-") as temporary:
        if "," in temporary or "\n" in temporary:
            raise ValueError("temporary directory must not contain commas or newlines")
        image = Path(temporary) / "image.qcow2"
        download_image(profile, image)
        verify_image(image, profile["sha512"])
        check_image_geometry(image, plan["disk_gib"])
        check_vmid_available(plan["vmid"])
        try:
            for command in build_commands(plan, str(image)):
                run_checked(command)
        except (subprocess.CalledProcessError, OSError):
            print("A partial VM or disk may remain. Inspect VMID {} and storage; nothing was deleted.".format(plan["vmid"]), file=sys.stderr)
            raise
    print("Created VM {} (stopped). Start it separately after reviewing its configuration.".format(plan["vmid"]))


def validate_target(plan, info):
    if info["node"] != plan["node"]:
        raise ValueError("Proxmox node changed")
    if plan["bridge"] not in info["bridges"]:
        raise ValueError("selected network bridge is no longer available")
    storage = next((item for item in info["storages"] if item["storage"] == plan["storage"]), None)
    if not storage or storage["avail"] < (plan["disk_gib"] + 1) * 1024 ** 3:
        raise ValueError("selected storage is unavailable or has insufficient free space")


def check_vmid_available(vmid):
    resources = api_get("/cluster/resources", "--type", "vm")
    if any(str(item.get("vmid")) == str(vmid) for item in resources):
        raise ValueError("VMID {} already exists in the cluster".format(vmid))


def confirm_and_execute(plan, dry_run=False):
    if dry_run:
        print("Dry run: no VM created, image downloaded, or storage changed.")
        return False
    confirmation = input("Type CREATE {} to create this VM, or press Enter to cancel: ".format(plan["vmid"]))
    if confirmation != "CREATE {}".format(plan["vmid"]):
        print("Cancelled; no VM created.")
        return False
    execute_plan(plan)
    return True


def api_get(path, *options):
    result = subprocess.run(["pvesh", "get", path, *options, "--output-format", "json"],
                            check=True, text=True, capture_output=True)
    return json.loads(result.stdout)


def discover_host():
    node = socket.gethostname().split(".", 1)[0]
    nodes = api_get("/nodes")
    if not any(item.get("node") == node and item.get("status") == "online" for item in nodes):
        raise ValueError("local hostname is not an online Proxmox node")
    all_storage = api_get("/nodes/{}/storage".format(node))
    storages = [item for item in all_storage
                if item.get("active") and "images" in item.get("content", "").split(",")
                and isinstance(item.get("avail"), int) and item["avail"] > 0]
    network = api_get("/nodes/{}/network".format(node))
    bridges = [item["iface"] for item in network
               if item.get("type") == "bridge" and item.get("active") and item.get("iface")]
    if not storages or not bridges:
        raise ValueError("no active VM-image storage or active network bridge was found")
    nextid = int(api_get("/cluster/nextid"))
    return {"node": node, "nextid": nextid, "storages": storages, "bridges": bridges}


def prompt_text(label, default=None, predicate=None):
    while True:
        suffix = " [{}]".format(default) if default is not None else ""
        value = input(label + suffix + ": ").strip()
        if not value and default is not None:
            value = str(default)
        if value and (predicate is None or predicate(value)):
            return value
        print("Invalid value; please try again.")


def prompt_number(label, default, minimum, maximum):
    value = prompt_text(label, default, lambda x: x.isascii() and x.isdigit()
                        and minimum <= int(x) <= maximum)
    return int(value)


def select_option(label, options, formatter=str):
    print("\n" + label + ":")
    for index, item in enumerate(options, 1):
        print("  {}. {}".format(index, formatter(item)))
    return options[prompt_number("Selection", 1, 1, len(options)) - 1]


def interactive(dry_run=False):
    info = discover_host()
    profile_name = select_option("Operating system", list(PROFILES),
                                 lambda x: PROFILES[x]["label"])
    profile = PROFILES[profile_name]
    vmid = prompt_number("VM ID", info["nextid"], 100, 999999999)
    check_vmid_available(vmid)
    name = prompt_text("VM hostname", predicate=valid_hostname)
    cores = prompt_number("CPU cores", 2, 1, 1024)
    memory = prompt_number("Memory in MiB", 2048, 256, 1048576)
    disk_gib = prompt_number("Disk size in GiB", 8, 4, 65536)
    storage = select_option("VM storage", info["storages"],
                            lambda x: "{} ({:.1f} GiB free)".format(x["storage"], x["avail"] / 1024**3))
    if storage["avail"] < (disk_gib + 1) * 1024 ** 3:
        raise ValueError("storage has insufficient free space for the disk plus 1 GiB headroom")
    bridge = select_option("Network bridge", info["bridges"])
    vlan_value = input("VLAN tag [none]: ").strip()
    if vlan_value and (not vlan_value.isascii() or not vlan_value.isdigit() or not 1 <= int(vlan_value) <= 4094):
        raise ValueError("VLAN tag must be between 1 and 4094")
    address = prompt_text("IPv4 address/CIDR or dhcp", "dhcp")
    gateway = "" if address == "dhcp" else input("IPv4 gateway [none]: ").strip()
    ipconfig = make_ipconfig(address, gateway)
    key_path = validate_public_key(prompt_text("Path to SSH public key file on this host"))
    username = prompt_text("Cloud-init username", profile["username"],
                           lambda x: bool(re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", x)) and x != "root")
    plan = {"node": info["node"], "profile": profile_name, "vmid": vmid,
            "name": name, "cores": cores, "memory": memory, "disk_gib": disk_gib,
            "storage": storage["storage"], "bridge": bridge,
            "vlan": int(vlan_value) if vlan_value else None, "ipconfig": ipconfig,
            "public_key": key_path, "username": username}
    print("\nReview: node={node}, VMID={vmid}, name={name}, profile={profile}, "
          "cores={cores}, memory={memory} MiB, disk={disk_gib} GiB on {storage}, "
          "bridge={bridge}, VLAN={vlan}, {ipconfig}, user={username}, key={public_key}".format(**plan))
    print("Image:", profile["url"])
    print("The VM will be created stopped; no guest agent or package upgrades are configured.")
    confirm_and_execute(plan, dry_run)
    return plan


def require_proxmox():
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise ValueError("run on the Proxmox node as root")
    if os.uname().sysname != "Linux" or os.uname().machine != "x86_64":
        raise ValueError("only x86_64 Proxmox Linux hosts are currently supported")
    missing = [item for item in ("pvesh", "qm", "qemu-img", "ssh-keygen") if not shutil.which(item)]
    if missing:
        raise ValueError("missing host commands: " + ", ".join(missing))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-os", action="store_true", help="show supported OS profiles")
    parser.add_argument("--dry-run", action="store_true", help="interactive plan without VM changes or downloads")
    args = parser.parse_args()
    if args.list_os:
        for name, profile in PROFILES.items():
            print(f"{name}: {profile['label']}")
        return 0
    try:
        require_proxmox()
        interactive(dry_run=args.dry_run)
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled; inspect any previously reported partial VM before retrying.", file=sys.stderr)
        return 1
    except (ValueError, OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        print("Error:", error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
