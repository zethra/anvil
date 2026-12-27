# Anvil

Anvil is a work-in-progress collection of tools for provisioning and maintaining
homelab systems. The initial project is an interactive Proxmox VE cloud-image VM
helper; Docker and NetBird installation or upgrade helpers are possible future
additions and are **not implemented**.

> [!CAUTION]
> **Prototype: do not run this helper on a production Proxmox host.** The helper
> has not been tested by creating or booting a VM. Other issues may exist even
> when development tests pass. The code can create VMs and allocate storage; it
> is published for development, not use.

## Current work

- `proxmox/cloud-init.py`: prototype interactive helper with profiles for
  Debian 13 and Alpine Linux x86-64 cloud-init images. See the
  [Proxmox helper README](proxmox/README.md) for commands and usage.
- `tests/`: unit, fake-host, and pseudo-terminal tests. These do not prove
  successful provisioning, network access, guest boot, cloud-init, SSH login, or
  disk expansion on Proxmox.

The prototype uses a full-screen terminal wizard: use the arrow keys to select
options, Enter to continue, Esc to go back, and F10 or Ctrl+C to cancel. Q also
quits on selection and review screens. At review, scroll to the bottom to see
all settings; actual creation also requires typing an exact confirmation. A
terminal of at least 60 columns by 18 rows is required.

The wizard permits separate VM-disk and Cloud-Init storage. It displays a
configuration review before confirmation, rechecks VM ID, selected storage and
bridge before creating resources. Partial VMs or disks may remain after failure;
the helper does not automatically roll them back. It only supports the listed
profiles and creates VMs stopped. These safeguards have not been validated on a
live Proxmox host.

The image profiles pin versions and checksums. They will become stale and require
reviewed updates; they are not a substitute for verifying image provenance.

Known safety work remains before any live test: storage and network definitions
can change between review and creation, and concurrent actors may affect resource
ownership or capacity. A single `qm create` replaces separate create, set and
resize operations, but its behavior and isolation are not yet proven on a real
Proxmox host. The reviewed SSH public-key bytes are snapshotted and their file
SHA-256 is shown at review; this is not an OpenSSH key fingerprint.

## Development tests

Run tests only in a development environment, not as a way to create a VM:

```sh
python3 -m unittest discover -s tests -v
```

Before the helper is used on any host, complete its safety review and obtain
approval for an isolated disposable-VM test with a recovery plan. The staged
terminal workflow was inspired by [Ronan Allen's Emporium cloud-init helper](https://github.com/ronan-allen/emporium/blob/dda314f7a81af8ace13cd922c8827c83f1faac35/proxmox/cloud-init.py).
