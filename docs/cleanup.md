# Guest cleanup

Use the reviewed `general/cleanup.sh` on a Debian/Ubuntu guest, not on the Proxmox host. It is a single Bash script with no retention-state files or bundled timer/service.

| Invocation | Effect |
| --- | --- |
| `cleanup.sh` (no arguments) | Requires root. Removes eligible local Docker images, then runs APT's `autoclean` to reclaim obsolete downloaded archives. |
| `cleanup.sh --dry-run` | Reports root filesystem usage, full Docker candidate image IDs, and the planned APT action. Does not run APT or delete anything. The caller still needs permission to query the local Docker socket. |
| `cleanup.sh --update` | Requires root and `curl`. Updates only the installed script from GitHub. Does not run cleanup or execute the downloaded script. |
| `cleanup.sh --help` | Prints usage without probing the system. |

All other arguments (including `--apply`) and combinations are errors. APT manages its own cache; the script never removes installed packages. It does not touch Docker containers, volumes, networks, or logs, or clean other system files. Docker is limited to `/var/run/docker.sock` via `/usr/bin/docker`; remote contexts and rootless sockets are not used.

## Manual update

Once the reviewed updater is installed (for example at `/usr/local/sbin/cleanup.sh`), run `sudo /usr/local/sbin/cleanup.sh --update` when you choose to update. Use the actual installed path, not a symlink or a path with `..`. The executable and every directory above it must be root-owned and not writable by group or others. Do not run a script as root directly from a user-owned checkout or writable directory.

The only source is [the script on GitHub `main`](https://raw.githubusercontent.com/sendmebits/homelab-scripts/refs/heads/main/general/cleanup.sh). The updater does not check for updates automatically and does not use curl config files, proxies, or redirects. It downloads to a temporary sibling, checks the Bash shebang, end-of-file marker and `bash -n`, and leaves an identical copy in place. Otherwise it preserves the installed mode, owner and group and replaces the file atomically. Run `--dry-run` or cleanup as a **separate command** after reviewing the update.

`main` is a moving branch: opting in trusts whoever can change it and the HTTPS connection to GitHub. The format and syntax checks are not signatures, content authentication beyond HTTPS, or a safety review. Until the new updater-compatible script is published on `main`, the legacy download is intentionally rejected and the installed file remains unchanged. For the initial cutover, install a reviewed copy manually; do not run the legacy updater.

## Docker eligibility

A candidate must have a Docker image **`Created` timestamp strictly older than 14 days** (14 × 24 hours), appear in Docker's dangling list, have neither repository tags nor repository digests, and be unused by **all** containers, including stopped ones. Docker lookups use full image IDs. A pull that moves `:latest` off a much older image can make that image eligible immediately once it is otherwise unreferenced. There is no grace period after untagging. Keep a tag on a known-good rollback image and archive irreplaceable local builds separately.

Before each removal, the script checks the dangling list, container references, and the image again. It removes only the exact ID using `docker image rm --no-prune`, never force. **Do not deploy, pull, build, retag, or run another cleanup during a manual trial:** the recheck and deletion are separate Docker operations, not an atomic condition. A dry run is a point-in-time report, not a promise about a later execution.

A missing or unreachable engine on a Docker guest, an incomplete or malformed inventory, or a failed operation stops the run with a nonzero exit. Earlier deletions may already have succeeded; a client timeout does not prove the daemon made no change. A guest with neither the local Docker CLI nor the socket skips Docker. Individual Docker commands time out after 30 seconds and APT after five minutes, with a further five seconds before forced termination of the command if needed.

## Manual cutover

1. **Before replacing anything**, find and disable all existing cleanup invocations (cron, systemd, and external schedulers). Wait for in-flight runs to finish. A pre-existing no-argument job pointed at the replacement **will delete eligible items**, not report; jobs using `--apply` will fail. Do not schedule `--update`, and do not try `--dry-run` on an old legacy copy: it may ignore the option and clean anyway.
2. Stage only the reviewed script in a root-controlled location on one approved guest with a recoverable backup. Confirm the clock and application health. Make sure rollback images have tags. Keep old schedules disabled; there is nothing to enroll as part of this cutover.
3. During an approved quiet window, run the staged replacement with `--dry-run` first. Review the candidate IDs and resolve errors. If approved, run the staged replacement with no arguments as root once, with no concurrent deployments or cleanup. Check its exit status, the remaining images, disk space, and application health. If recovery is needed, restore an image from a trusted registry by digest or a backup, not from a possibly moved `:latest` tag.

## Offline checks

From the repository root, without sudo:

```sh
bash -n general/cleanup.sh
python3 -B -m unittest discover -s tests -v
git diff --check
```

The tests run fixture copies of the script with the fixed paths redirected to mocks. They do not contact GitHub or exercise a live Docker engine, APT configuration, or guest workloads.
