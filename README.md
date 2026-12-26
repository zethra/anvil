# Anvil

Anvil is a work-in-progress collection of tools for provisioning and maintaining
homelab systems. The initial project is an interactive Proxmox VE cloud-image VM
helper; Docker and NetBird installation or upgrade helpers are possible future
additions and are **not implemented**.

> [!CAUTION]
> **Prototype: do not run this helper on a production Proxmox host.** The helper
> has not been tested by creating or booting a VM. A safety regression test
> currently fails because the selected storage and bridge are not revalidated
> immediately before VM creation. Other issues may also exist. The code can
> create VMs and allocate storage; it is published for development, not use.

## Current work

- `scripts/proxmox-cloud-vm.py`: prototype interactive helper with profiles for
  Debian 13 and Alpine Linux x86-64 cloud-init images.
- `tests/test_proxmox_cloud_vm.py`: work-in-progress unit tests using mocks; these
  do not prove successful provisioning, network access, guest boot, cloud-init,
  SSH login, or disk expansion on Proxmox.

The image profiles pin versions and checksums. They will become stale and require
reviewed updates; they are not a substitute for verifying image provenance.

## Development tests

Run tests only in a development environment, not as a way to create a VM:

```sh
python3 -m unittest discover -s tests -v
```

The known failing test is `test_execute_rechecks_storage_before_create`.
Before the helper is used on any host, complete its safety review, fix the tests,
and obtain approval for an isolated disposable-VM test with a recovery plan.
