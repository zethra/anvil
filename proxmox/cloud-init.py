#!/usr/bin/env python3
"""Prototype: create Proxmox VMs from supported cloud images."""
import argparse
import curses
import textwrap
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import stat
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


def read_validated_public_key(path):
    key_path = Path(path).expanduser().resolve(strict=True)
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(key_path, flags)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 16384:
            raise ValueError("public key must be a small regular file")
        content = source.read(16385)
    if len(content) > 16384:
        raise ValueError("public key must be a small regular file")
    if any(byte > 126 or (byte < 32 and byte not in (9, 10, 13)) for byte in content):
        raise ValueError("public key file must contain ASCII text without control characters")
    if re.search(rb"\r(?!\n)", content):
        raise ValueError("public key file contains an invalid line control character")
    lines = [line.strip() for line in content.decode("ascii").split("\n")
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
    return str(key_path), content


def validate_public_key(path):
    return read_validated_public_key(path)[0]


def prepare_review_plan(plan):
    """Bind the reviewed key to immutable bytes, not a mutable pathname."""
    path, content = read_validated_public_key(plan["public_key"])
    return dict(plan, public_key=path, public_key_bytes=content,
                public_key_sha256=hashlib.sha256(content).hexdigest())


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
         "--net0", net, "--onboot", "0", "--agent", "0",
         "--scsi0", plan["storage"] + ":0,import-from=" + str(image),
         "--ide2", plan.get("cloudinit_storage", plan["storage"]) + ":cloudinit", "--boot", "order=scsi0",
         "--serial0", "socket", "--citype", "nocloud", "--ciupgrade", "0",
         "--ciuser", plan["username"], "--sshkeys", plan["public_key"],
         "--ipconfig0", plan["ipconfig"]],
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


def check_image_geometry(path, disk_gib, require_exact=False):
    result = subprocess.run(["qemu-img", "info", "--output=json", str(path)],
                            text=True, capture_output=True, check=True)
    info = json.loads(result.stdout)
    details = info.get("format-specific", {}).get("data", {})
    if (info.get("format") != "qcow2" or info.get("backing-filename")
            or info.get("encrypted") or details.get("data-file")):
        raise ValueError("image must be unencrypted standalone qcow2 without external files")
    size = info.get("virtual-size")
    if type(size) is not int or size <= 0 or size > disk_gib * 1024 ** 3:
        raise ValueError("requested disk size is smaller than the image or image size is invalid")
    if require_exact and size != disk_gib * 1024 ** 3:
        raise ValueError("resized image virtual size does not match the requested disk size")


def expand_staged_image(path, disk_gib):
    """Resize only the private image before importing; never resize a VM disk."""
    subprocess.run(["qemu-img", "resize", "-f", "qcow2", str(path), str(disk_gib) + "G"], check=True)


def trusted_staging_parent(path=None):
    """Reject staging paths replaceable by an untrusted local account."""
    parent = Path(path or tempfile.gettempdir()).resolve(strict=True)
    for component in reversed((parent, *parent.parents)):
        info = component.lstat()
        writable = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or (writable and not info.st_mode & stat.S_ISVTX)):
            raise ValueError("temporary staging path has an untrusted ancestor: {}".format(component))
    return str(parent)


def execute_plan(plan):
    profile = PROFILES[plan["profile"]]
    key_bytes = plan.get("public_key_bytes")
    if (not isinstance(key_bytes, bytes) or not key_bytes
            or hashlib.sha256(key_bytes).hexdigest() != plan.get("public_key_sha256")):
        raise ValueError("reviewed public-key snapshot is missing or inconsistent")
    with tempfile.TemporaryDirectory(prefix="proxmox-cloud-vm-", dir=trusted_staging_parent()) as temporary:
        if "," in temporary or "\n" in temporary:
            raise ValueError("temporary directory must not contain commas or newlines")
        image = Path(temporary) / "image.qcow2"
        key_file = Path(temporary) / "reviewed-keys.pub"
        with open(key_file, "xb") as output:
            output.write(key_bytes)
        if shutil.disk_usage(temporary).free < profile["download_bytes"] + 256 * 1024 ** 2:
            raise ValueError("insufficient temporary staging space for the image and headroom")
        download_image(profile, image)
        verify_image(image, profile["sha512"])
        check_image_geometry(image, plan["disk_gib"])
        expand_staged_image(image, plan["disk_gib"])
        check_image_geometry(image, plan["disk_gib"], require_exact=True)
        validate_target(plan, discover_host())
        check_vmid_available(plan["vmid"])
        try:
            execution_plan = dict(plan, public_key=str(key_file))
            for command in build_commands(execution_plan, str(image)):
                run_checked(command)
        except (subprocess.CalledProcessError, OSError, KeyboardInterrupt):
            print("A partial VM or disk may remain. Inspect VMID {} and storage {} / {}; "
                  "no automatic rollback was attempted.".format(
                      plan["vmid"], plan["storage"], plan.get("cloudinit_storage", plan["storage"])),
                  file=sys.stderr)
            raise
    print("qm create returned successfully for VM {}. The resulting configuration and state "
          "were not verified; inspect them before any further action.".format(plan["vmid"]))


def validate_target(plan, info):
    if info["node"] != plan["node"]:
        raise ValueError("Proxmox node changed")
    if plan["bridge"] not in info["bridges"]:
        raise ValueError("selected network bridge is no longer available")
    storage = next((item for item in info["storages"] if item["storage"] == plan["storage"]), None)
    if not storage or storage["avail"] < (plan["disk_gib"] + 1) * 1024 ** 3:
        raise ValueError("selected storage is unavailable or has insufficient free space")
    ci_name = plan.get("cloudinit_storage", plan["storage"])
    ci_storage = next((item for item in info["storages"] if item["storage"] == ci_name), None)
    if not ci_storage or ci_storage["avail"] < 1024 ** 3:
        raise ValueError("Cloud-Init storage is unavailable or has insufficient free space")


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
    result = subprocess.run(["pvesh", "get", path, *options, "--output-format", "json", "--human-readable", "0"],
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


def select_option(label, options, formatter=str, default=1):
    print("\n" + label + ":")
    for index, item in enumerate(options, 1):
        print("  {}. {}".format(index, formatter(item)))
    return options[prompt_number("Selection", default, 1, len(options)) - 1]


def format_review(plan):
    """Render a human-readable summary without public-key contents."""
    profile = PROFILES[plan["profile"]]
    vlan = str(plan["vlan"]) if plan["vlan"] is not None else "untagged"
    return "\n".join([
        "\n=== Review VM configuration ===",
        "Node:              {}".format(plan["node"]),
        "Operating system:  {}".format(profile["label"]),
        "Image:             {}".format(profile["url"]),
        "Image SHA-512:     {}".format(profile["sha512"]),
        "VM ID / name:      {} / {}".format(plan["vmid"], plan["name"]),
        "CPU / memory:      {} cores / {} MiB".format(plan["cores"], plan["memory"]),
        "Disk / storage:    {} GiB / {}".format(plan["disk_gib"], plan["storage"]),
        "Cloud-Init store:  {}".format(plan["cloudinit_storage"]),
        "Network / VLAN:    {} / {}".format(plan["bridge"], vlan),
        "IPv4:              {}".format(plan["ipconfig"]),
        "User / public key: {} / {}".format(plan["username"], plan["public_key"]),
        "Key file SHA-256:  {}".format(plan.get("public_key_sha256", "not bound")),
        "Intended: VM stopped; guest agent disabled; ciupgrade disabled.",
    ])


def interactive(dry_run=False):
    info = discover_host()
    print("\n[1/6] Operating system")
    profile_name = select_option("Operating system", list(PROFILES),
                                 lambda x: PROFILES[x]["label"])
    profile = PROFILES[profile_name]
    print("\n[2/6] VM identity and compute")
    vmid = prompt_number("VM ID", info["nextid"], 100, 999999999)
    check_vmid_available(vmid)
    name = prompt_text("VM hostname", predicate=valid_hostname)
    cores = prompt_number("CPU cores", 2, 1, 1024)
    memory = prompt_number("Memory in MiB", 2048, 256, 1048576)
    print("\n[3/6] Storage")
    disk_gib = prompt_number("Disk size in GiB", 8, 4, 65536)
    storage = select_option("VM storage", info["storages"],
                            lambda x: "{} ({:.1f} GiB free)".format(x["storage"], x["avail"] / 1024**3))
    if storage["avail"] < (disk_gib + 1) * 1024 ** 3:
        raise ValueError("storage has insufficient free space for the disk plus 1 GiB headroom")
    ci_storage = select_option("Cloud-Init storage", info["storages"],
                               lambda x: "{} ({:.1f} GiB free)".format(x["storage"], x["avail"] / 1024**3),
                               default=info["storages"].index(storage) + 1)
    if ci_storage["avail"] < 1024 ** 3:
        raise ValueError("Cloud-Init storage has insufficient free space")
    print("\n[4/6] Network")
    bridge = select_option("Network bridge", info["bridges"])
    vlan_value = input("VLAN tag [none]: ").strip()
    if vlan_value and (not vlan_value.isascii() or not vlan_value.isdigit() or not 1 <= int(vlan_value) <= 4094):
        raise ValueError("VLAN tag must be between 1 and 4094")
    address = prompt_text("IPv4 address/CIDR or dhcp", "dhcp")
    gateway = "" if address == "dhcp" else input("IPv4 gateway [none]: ").strip()
    ipconfig = make_ipconfig(address, gateway)
    print("\n[5/6] Guest access")
    key_path = validate_public_key(prompt_text("Path to SSH public key file on this host"))
    username = prompt_text("Cloud-init username", profile["username"],
                           lambda x: bool(re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", x)) and x != "root")
    plan = {"node": info["node"], "profile": profile_name, "vmid": vmid,
            "name": name, "cores": cores, "memory": memory, "disk_gib": disk_gib,
            "storage": storage["storage"], "cloudinit_storage": ci_storage["storage"], "bridge": bridge,
            "vlan": int(vlan_value) if vlan_value else None, "ipconfig": ipconfig,
            "public_key": key_path, "username": username}
    plan = prepare_review_plan(plan)
    print("\n[6/6] Review")
    print(format_review(plan))
    confirm_and_execute(plan, dry_run)
    return plan


class WizardBack(Exception):
    """Return to the previous input without changing the host."""


class WizardCancel(Exception):
    """Exit the wizard without creating a VM."""


class FullScreenWizard:
    """Curses front end; it builds a plan but never executes host changes."""

    FIELDS = (
        ("profile", "Operating system", "choice"),
        ("vmid", "VM ID", "text"),
        ("name", "VM hostname", "text"),
        ("cores", "CPU cores", "text"),
        ("memory", "Memory (MiB)", "text"),
        ("disk_gib", "Disk size (GiB)", "text"),
        ("storage", "VM disk storage", "choice"),
        ("cloudinit_storage", "Cloud-Init storage", "choice"),
        ("bridge", "Network bridge", "choice"),
        ("vlan", "VLAN tag (blank for untagged)", "text"),
        ("network_mode", "IPv4 configuration", "choice"),
        ("address", "IPv4 address in CIDR notation", "text"),
        ("gateway", "IPv4 gateway (optional)", "text"),
        ("public_key", "SSH public-key file on this host", "text"),
        ("username", "Cloud-Init username", "text"),
    )
    OPTIONAL = {"vlan", "gateway"}

    def __init__(self, screen, info, dry_run=False):
        self.screen, self.info, self.dry_run = screen, info, dry_run
        self.message = ""
        self.pending_key = None
        self.values = {"profile": next(iter(PROFILES)), "vmid": str(info["nextid"]),
                       "name": "anvil-vm", "cores": "2", "memory": "2048", "disk_gib": "8",
                       "storage": info["storages"][0]["storage"],
                       "cloudinit_storage": info["storages"][0]["storage"],
                       "bridge": info["bridges"][0], "vlan": "", "network_mode": "dhcp",
                       "address": "", "gateway": "", "public_key": "",
                       "username": PROFILES[next(iter(PROFILES))]["username"]}
        self.screen.keypad(True)

    @staticmethod
    def display_text(value):
        """Render control, wide and backslash characters unambiguously as ASCII."""
        return "".join(ch if 32 <= ord(ch) <= 126 and ch != "\\"
                       else ch.encode("unicode_escape").decode("ascii") for ch in str(value))

    def write(self, row, col, value, style=0, escaped=False):
        height, width = self.screen.getmaxyx()
        if row < 0 or row >= height or col < 0 or col >= width - 1:
            return
        text = str(value) if escaped else self.display_text(value)
        try:
            self.screen.addnstr(row, col, text, max(0, width - col - 1), style)
        except curses.error:
            pass

    def draw(self, title, progress, instructions):
        self.screen.erase()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        height, width = self.screen.getmaxyx()
        if height < 18 or width < 60:
            self.write(0, 0, "Terminal too small; resize to at least 60 x 18 or press F10 to cancel.")
            self.screen.refresh()
            return False
        label = "DRY RUN" if self.dry_run else "PROTOTYPE"
        self.write(0, 1, " ANVIL  |  PROXMOX CLOUD VM  |  " + label, curses.A_BOLD)
        self.write(1, 1, "-" * (width - 2))
        self.write(2, 2, "{}   {}".format(progress, title), curses.A_BOLD)
        self.write(3, 2, "Node: {}   VM: {}   OS: {}".format(
            self.info["node"], self.values["vmid"], PROFILES[self.values["profile"]]["label"]))
        self.write(height - 4, 1, "-" * (width - 2))
        self.write(height - 3, 2, self.message, curses.A_BOLD)
        self.write(height - 1, 1, instructions)
        return True

    def back_or_resize(self):
        height, width = self.screen.getmaxyx()
        if height < 18 or width < 60:
            return curses.KEY_RESIZE
        raise WizardBack()

    def key(self):
        self.screen.refresh()
        if self.pending_key is not None:
            key, self.pending_key = self.pending_key, None
        else:
            key = self.screen.get_wch()
        if key == curses.KEY_F10 or key in ("\x03", "\x04"):
            raise WizardCancel()
        if key == "\x1b":
            # Some SSH/tmux TERM combinations send home/end as raw escape
            # sequences not listed in terminfo. Preserve a following ordinary key.
            if not hasattr(self.screen, "timeout"):
                return self.back_or_resize()
            self.screen.timeout(80)
            try:
                try:
                    first = self.screen.get_wch()
                except curses.error:
                    return self.back_or_resize()
                if first == curses.KEY_F10 or first in ("\x03", "\x04"):
                    raise WizardCancel()
                if first not in ("[", "O"):
                    self.pending_key = first
                    return self.back_or_resize()
                sequence = first
                for _ in range(8):
                    try:
                        part = self.screen.get_wch()
                    except curses.error:
                        return curses.KEY_RESIZE
                    if part == curses.KEY_F10 or part in ("\x03", "\x04"):
                        raise WizardCancel()
                    if not isinstance(part, str):
                        return curses.KEY_RESIZE
                    if part == "\x1b":
                        # An interrupted sequence must not swallow a later F10.
                        self.pending_key = part
                        return curses.KEY_RESIZE
                    sequence += part
                    if part == "~" or part.isalpha():
                        break
                if sequence == "[21~":
                    raise WizardCancel()
                return {"[A": curses.KEY_UP, "[B": curses.KEY_DOWN,
                        "[C": curses.KEY_RIGHT, "[D": curses.KEY_LEFT,
                        "OA": curses.KEY_UP, "OB": curses.KEY_DOWN,
                        "OC": curses.KEY_RIGHT, "OD": curses.KEY_LEFT,
                        "[F": curses.KEY_END, "OF": curses.KEY_END,
                        "[4~": curses.KEY_END, "[8~": curses.KEY_END,
                        "[H": curses.KEY_HOME, "OH": curses.KEY_HOME,
                        "[1~": curses.KEY_HOME, "[7~": curses.KEY_HOME,
                        "[3~": curses.KEY_DC}.get(sequence, curses.KEY_RESIZE)
            finally:
                self.screen.timeout(-1)
        return key

    def options(self, key):
        if key == "profile":
            return [(name, info["label"]) for name, info in PROFILES.items()]
        if key in ("storage", "cloudinit_storage"):
            return [(item["storage"], "{}  ({:.1f} GiB free)".format(
                item["storage"], item["avail"] / 1024 ** 3)) for item in self.info["storages"]]
        if key == "bridge":
            return [(name, name) for name in self.info["bridges"]]
        if key == "network_mode":
            return [("dhcp", "DHCP"), ("static", "Static IPv4")]
        raise ValueError("unknown choice field")

    def menu(self, key, label, index):
        options = self.options(key)
        selected = next((i for i, item in enumerate(options) if item[0] == self.values[key]), 0)
        while True:
            ready = self.draw(label, "{}/{}".format(index + 1, len(self.FIELDS)),
                              "Up/Down select  Enter next  Esc back  Q/F10 quit")
            height, _ = self.screen.getmaxyx()
            if ready:
                visible = max(1, height - 9)
                first = max(0, min(selected - visible // 2, len(options) - visible))
                for row, (_, text) in enumerate(options[first:first + visible], 5):
                    active = row - 5 + first == selected
                    self.write(row, 4, ("> " if active else "  ") + text,
                               curses.A_REVERSE if active else 0)
            pressed = self.key()
            if not ready:
                continue
            if pressed in ("q", "Q"):
                raise WizardCancel()
            if pressed in (curses.KEY_UP, "k"):
                selected = (selected - 1) % len(options)
            elif pressed in (curses.KEY_DOWN, "j"):
                selected = (selected + 1) % len(options)
            elif pressed in ("\n", "\r", curses.KEY_ENTER):
                return options[selected][0]

    def edit(self, label, initial, index, validator, strip=True):
        value, cursor, fresh = str(initial), len(str(initial)), True
        while True:
            ready = self.draw(label, "{}/{}".format(index + 1, len(self.FIELDS)),
                              "Type  Left/Right move  Enter next  Esc back  F10 quit")
            height, width = self.screen.getmaxyx()
            if ready:
                span = max(1, width - 10)
                rendered = self.display_text(value)
                rendered_cursor = len(self.display_text(value[:cursor]))
                offset = max(0, rendered_cursor - span + 1)
                self.write(6, 4, rendered[offset:offset + span], curses.A_REVERSE, escaped=True)
                try:
                    curses.curs_set(1)
                    self.screen.move(6, 4 + rendered_cursor - offset)
                except curses.error:
                    pass
            pressed = self.key()
            if not ready:
                continue
            if pressed in ("\n", "\r", curses.KEY_ENTER):
                try:
                    checked = validator(value.strip() if strip else value)
                except (ValueError, OSError, subprocess.CalledProcessError) as error:
                    self.message = str(error)
                    continue
                self.message = ""
                return checked
            if pressed == curses.KEY_LEFT:
                cursor, fresh = max(0, cursor - 1), False
            elif pressed == curses.KEY_RIGHT:
                cursor, fresh = min(len(value), cursor + 1), False
            elif pressed == curses.KEY_HOME:
                cursor, fresh = 0, False
            elif pressed == curses.KEY_END:
                cursor, fresh = len(value), False
            elif pressed in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                if fresh:
                    value, cursor = "", 0
                elif cursor:
                    value, cursor = value[:cursor - 1] + value[cursor:], cursor - 1
                fresh = False
            elif pressed == curses.KEY_DC:
                value, fresh = value[:cursor] + value[cursor + 1:], False
            elif pressed == "\x15":
                value, cursor, fresh = "", 0, False
            elif isinstance(pressed, str) and pressed.isprintable():
                if fresh:
                    value, cursor = "", 0
                value = value[:cursor] + pressed + value[cursor:]
                cursor, fresh = cursor + len(pressed), False
            self.message = ""

    def validate(self, key, value):
        if key in ("vmid", "cores", "memory", "disk_gib"):
            bounds = {"vmid": (100, 999999999), "cores": (1, 1024),
                      "memory": (256, 1048576), "disk_gib": (4, 65536)}
            low, high = bounds[key]
            if not value.isascii() or not value.isdigit() or not low <= int(value) <= high:
                raise ValueError("Enter a number from {} to {}".format(low, high))
            if key == "vmid":
                check_vmid_available(int(value))
            return str(int(value))
        if key == "name" and not valid_hostname(value):
            raise ValueError("Use a lowercase hostname of up to 63 characters")
        if key == "vlan" and value and (not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 4094):
            raise ValueError("VLAN must be blank or a number from 1 to 4094")
        if key == "address":
            if "/" not in value:
                raise ValueError("Enter an IPv4 address with a CIDR prefix")
            ipaddress.IPv4Interface(value)
        if key == "gateway" and value:
            ipaddress.IPv4Address(value)
        if key == "public_key":
            return validate_public_key(value)
        if key == "username" and (not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", value) or value == "root"):
            raise ValueError("Enter a non-root Linux username")
        if not value and key not in self.OPTIONAL:
            raise ValueError("This value is required")
        return value

    def plan(self):
        v = self.values
        return {"node": self.info["node"], "profile": v["profile"], "vmid": int(v["vmid"]),
                "name": v["name"], "cores": int(v["cores"]), "memory": int(v["memory"]),
                "disk_gib": int(v["disk_gib"]), "storage": v["storage"],
                "cloudinit_storage": v["cloudinit_storage"], "bridge": v["bridge"],
                "vlan": int(v["vlan"]) if v["vlan"] else None,
                "ipconfig": make_ipconfig("dhcp", "") if v["network_mode"] == "dhcp"
                            else make_ipconfig(v["address"], v["gateway"]),
                "public_key": v["public_key"], "username": v["username"]}

    def review(self, plan):
        offset = 0
        display_plan = dict(plan)
        for key in ("node", "name", "storage", "cloudinit_storage", "bridge", "ipconfig", "public_key", "username"):
            display_plan[key] = self.display_text(plan[key])
        while True:
            height, width = self.screen.getmaxyx()
            rows = []
            for line in format_review(display_plan).splitlines():
                rows.extend(textwrap.wrap(line, width=max(1, width - 6),
                                          replace_whitespace=False, drop_whitespace=False) or [""])
            visible = max(1, height - 9)
            limit = max(0, len(rows) - visible)
            offset = min(offset, limit)
            if offset >= limit and self.message == "Scroll to the bottom to review all settings.":
                self.message = ""
            ready = self.draw("Review configuration", "REVIEW",
                              "Up/Down scroll  End bottom  Enter  Esc back  Q/F10 quit")
            if ready:
                for row, line in enumerate(rows[offset:offset + visible], 4):
                    self.write(row, 2, line, escaped=True)
                if limit:
                    self.write(height - 5, 2, "Lines {}-{} of {}{}".format(
                        offset + 1, min(offset + visible, len(rows)), len(rows),
                        "  (more below)" if offset < limit else "  (end)"))
            pressed = self.key()
            if not ready:
                continue
            if pressed in ("q", "Q"):
                raise WizardCancel()
            if pressed == curses.KEY_DOWN:
                offset = min(limit, offset + 1)
            elif pressed == curses.KEY_UP:
                offset = max(0, offset - 1)
            elif pressed == curses.KEY_END:
                offset = limit
            elif pressed == curses.KEY_HOME:
                offset = 0
            elif pressed in ("\n", "\r", curses.KEY_ENTER):
                if offset < limit:
                    self.message = "Scroll to the bottom to review all settings."
                    continue
                self.message = ""
                return

    def run(self):
        position = 0
        try:
            while True:
                while 0 <= position < len(self.FIELDS):
                    key, label, kind = self.FIELDS[position]
                    if key in ("address", "gateway") and self.values["network_mode"] == "dhcp":
                        position += 1
                        continue
                    try:
                        if kind == "choice":
                            value = self.menu(key, label, position)
                        else:
                            value = self.edit(label, self.values[key], position,
                                              lambda entry: self.validate(key, entry))
                        if key == "profile":
                            old_default = PROFILES[self.values[key]]["username"]
                            if self.values["username"] == old_default:
                                self.values["username"] = PROFILES[value]["username"]
                        if key == "storage" and self.values["cloudinit_storage"] == self.values["storage"]:
                            self.values["cloudinit_storage"] = value
                        self.values[key] = value
                        self.message = ""
                        position += 1
                    except WizardBack:
                        self.message = ""
                        position -= 1
                        while position >= 0 and self.FIELDS[position][0] in ("address", "gateway") and self.values["network_mode"] == "dhcp":
                            position -= 1
                if position < 0:
                    return None, False
                plan = self.plan()
                try:
                    validate_target(plan, self.info)
                except ValueError as error:
                    self.message = str(error)
                    position = 6
                    continue
                try:
                    plan = prepare_review_plan(plan)
                except (ValueError, OSError, subprocess.CalledProcessError) as error:
                    self.message = str(error)
                    position = next(i for i, item in enumerate(self.FIELDS) if item[0] == "public_key")
                    continue
                try:
                    self.review(plan)
                except WizardBack:
                    self.message = ""
                    position = len(self.FIELDS) - 1
                    continue
                if self.dry_run:
                    return plan, False
                phrase = "CREATE {}".format(plan["vmid"])
                def validate_confirmation(value):
                    if value != phrase:
                        raise ValueError("Confirmation does not match; type " + phrase)
                    return value
                try:
                    self.edit("Type {} to create, or Esc to return".format(phrase), "", len(self.FIELDS) - 1,
                              validate_confirmation, strip=False)
                except WizardBack:
                    self.message = ""
                    continue
                return plan, True
        except WizardCancel:
            return None, False
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass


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
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise ValueError("a full-screen interactive terminal is required")
        info = discover_host()
        plan, confirmed = curses.wrapper(lambda screen: FullScreenWizard(screen, info, args.dry_run).run())
        if confirmed and not args.dry_run:
            execute_plan(plan)
        elif args.dry_run and plan is not None:
            print("Dry run: no VM created, image downloaded, or storage changed.")
        else:
            print("Cancelled; no VM created.")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled; inspect any previously reported partial VM before retrying.", file=sys.stderr)
        return 1
    except (ValueError, OSError, subprocess.CalledProcessError, json.JSONDecodeError, curses.error) as error:
        print("Error:", error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
