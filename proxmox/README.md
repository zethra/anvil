# Proxmox Cloud-Init VM helper

`cloud-init.py` is a full-screen, interactive prototype for creating a Proxmox
virtual machine from a supported cloud image. It currently offers Debian 13 and
Alpine Linux cloud-init images for x86-64. These profiles have **not** been
verified by booting a VM or testing cloud-init and SSH login.

> [!CAUTION]
> **Do not run this prototype on a production Proxmox host.** It can allocate
> storage and create VMs. Before any live test, complete the safety review and
> obtain approval for an isolated disposable-VM test with a recovery plan.
> Known unresolved risks include changes to storage and network definitions,
> concurrent resource allocation, and unverified Proxmox create semantics.

## GitHub availability

The commands below download the script from the `main` branch of
[`zethra/anvil`](https://github.com/zethra/anvil); no repository checkout is
required. **The script must first be published at `proxmox/cloud-init.py` on
`main`.** Until then, the download returns HTTP 404 and the script will not run.

`main` is a moving target: review the source before running it as root. For a
repeatable test after publication, replace `main` in the URL with the full
commit SHA that you reviewed. HTTPS protects the connection but is not a
signature or independent verification of the script.

## Requirements for the interactive wizard

- An **isolated x86-64 Linux Proxmox VE node**, not a production host.
- A root shell on that node and an interactive terminal at least 60 columns by
  18 rows. Python 3 must include the standard-library `curses` module.
- The host commands `pvesh`, `qm`, `qemu-img`, `ssh-keygen`, `curl`, and
  `mktemp` available in `PATH`; at least one active VM-image storage and one
  active network bridge.
- An existing OpenSSH **public-key file** accessible on the Proxmox node. Enter
  its path in the wizard; do not copy your private key to the node or enter it
  into chat. The current validator requires ASCII key-file text, including
  comments; non-ASCII comments must be removed from a separate public-key copy.
- For creation, internet access to download the selected pinned image, space in
  the temporary directory for the image plus headroom, and sufficient free VM
  and Cloud-Init storage. Images and checksums are pinned and may become stale;
  a checksum match is not independent proof of publisher provenance.

## Dry run

Once the script has been published, and after the safety review and approval
described above, open a **root shell on an isolated test Proxmox node** and
copy and paste:

```sh
(
  workdir="$(mktemp -d)" || exit 1
  trap 'rm -rf -- "$workdir"' EXIT
  script="$workdir/cloud-init.py"
  curl -fsSL --proto '=https' --proto-redir '=https' \
    -o "$script" https://raw.githubusercontent.com/zethra/anvil/main/proxmox/cloud-init.py || exit 1
  python3 -I "$script" --dry-run
)
```

The wizard reads the local Proxmox inventory and validates the supplied public
key so you can review a plan. Dry-run mode does **not** download the image,
create a VM, or allocate VM storage. It still needs the Proxmox host commands,
root access and a terminal; it is not an offline preview of an arbitrary host.
The command downloads the script into a private temporary directory, runs Python
in isolated mode, keeps the terminal available for the interactive wizard, and
removes the temporary directory on exit. A failed download stops the command
before Python runs.

### Navigating the wizard

- Use **Up/Down** to select an option and **Enter** to continue.
- Type into text fields; use **Left/Right** to move the cursor. **Esc** goes
  back, and **F10** or **Ctrl+C** cancels. **Q** also quits on selection and
  review screens.
- Select the OS, VM ID and name, CPU, memory, disk size, VM-disk storage,
  Cloud-Init storage, bridge, optional VLAN, DHCP or static IPv4, public-key
  path, and guest username. The default usernames are `debian` and `alpine` for
  their respective profiles.
- Review the complete configuration, including the node, image, checksum,
  storage, network, key path and key-file SHA-256. The reviewed key bytes are
  snapshotted and used for the attempted creation even if the original file
  changes. This digest covers the complete file, not an OpenSSH fingerprint.
  Scroll to the bottom with the arrow keys or **End** before continuing.

## Creation mode — not for production

For reference, after publication this GitHub command enters creation mode:

```sh
(
  workdir="$(mktemp -d)" || exit 1
  trap 'rm -rf -- "$workdir"' EXIT
  script="$workdir/cloud-init.py"
  curl -fsSL --proto '=https' --proto-redir '=https' \
    -o "$script" https://raw.githubusercontent.com/zethra/anvil/main/proxmox/cloud-init.py || exit 1
  python3 -I "$script"
)
```

**Do not use this command on a live host while the prototype and its known
safety issues remain unvalidated.** It requires a separate, explicitly approved
isolated test. After the review screen, it asks for the exact confirmation
`CREATE <VMID>`; for example, VM ID `412` requires `CREATE 412`. Once confirmed,
it downloads and verifies the pinned image, checks and expands the private
staged image, rechecks the selected targets and invokes a single `qm create`.
The intended result is a **stopped** VM with the guest agent and cloud-init
package upgrades disabled; this result has not been verified on a real host.

If creation fails or is interrupted, the script reports the VM ID and storage
that may contain partial resources. It does not automatically destroy them.
Inspect the situation first and obtain approval before deleting anything.

## Help and development tests

From the repository root:

```sh
python3 proxmox/cloud-init.py --help
python3 -m unittest discover -s tests -v
```

The tests use mocks, fake host commands and pseudo-terminals. Passing them does
not establish that a real VM boots, completes cloud-init, accepts SSH or expands
its filesystem. See the [repository README](../README.md) for the current
prototype warnings.
