# Docker diagnostics quick reference (single host)

Read-only commands, ordered global → object → detail. Confirm the target
daemon and the scope of any privileged checks first.

## Global state

| Command | Purpose |
|---------|---------|
| `docker info` | Daemon version, storage driver, data-root, permissions |
| `docker system df` | Totals and reclaimable space per object type |
| `bash -o pipefail -c 'docker system df -v \| sed -n 1,80p'` | Per-image / per-container / per-volume detail (bound it - the longest listing; `pipefail` keeps Docker's failure status and `sed` drains output so Docker does not hit SIGPIPE) |
| `docker ps` | Running containers |
| `docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'` | All containers with exit status |

## Single container

| Command | Purpose |
|---------|---------|
| `docker inspect <c>` | Source of truth for config and state (networks, mounts, restart policy, exit code) |
| `docker inspect --format '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.RestartCount}}' <c>` | Restart-loop snapshot: status, exit code, OOM flag and restart count |
| `docker inspect --format '{{json .State.Health}}' <c> \| jq` | Health check probe history |
| `docker stats --no-stream <c>` | Single-container resource snapshot |
| `docker top <c>` | Processes inside the container |
| `docker port <c>` | Port mappings |
| `docker logs --tail 100 --since 30m <c>` | Bounded log window (always bound log output) |
| `docker exec <c> sh -c 'command'` | Run one observation command without a tty |

## Disk and log footprint

Start with `docker system df` for image and container usage. Measuring only
`overlay2` can miss image data, especially on
[engines using the containerd image store](https://docs.docker.com/engine/daemon/).
Use `docker volume ls` and `docker volume inspect <v>` for volume mountpoints.

Run the following Bash block **only on the Linux daemon host** after
confirming the intended system daemon uses `/var/run/docker.sock` and
approving the individual sudo commands. Skip it for remote contexts,
Docker Desktop, rootless engines and Podman. It reports free space and
the ten largest current JSON logs by apparent size in bytes. GNU find
reads file metadata only. No matching rows is normal for other log drivers.

```bash
(
    set -o pipefail
    root=$(sudo docker --host unix:///var/run/docker.sock info \
        --format '{{.DockerRootDir}}') || exit 1
    if [[ $root != /* || $root =~ ^/+$ || $root == *[[:cntrl:]]* ]]; then
        echo "Expected an absolute Docker data directory" >&2
        exit 1
    fi
    sudo df -h -- "$root" || exit 1
    sudo find "$root/containers" -mindepth 2 -maxdepth 2 -type f \
        -name '*-json.log' -printf '%s\t%p\n' | LC_ALL=C sort -nr | sed -n '1,10p'
)
```

Discard partial results if the block fails. Check log content through
`docker logs --tail 100 --since 30m <c>`. Leave the files to Docker.
The [JSON logging driver](https://docs.docker.com/engine/logging/drivers/json-file/)
supports size and file-count limits. Changing the daemon defaults alone
does not update existing containers.

## Compose project

| Command | Purpose |
|---------|---------|
| `docker compose config` | Validate compose file (run after every edit) |
| `docker compose ps` | Project container status |
| `docker compose top` | Project processes |
| `docker compose logs --tail 50 <svc>` | Single-service logs |

## Daemon side

| Command | Purpose |
|---------|---------|
| `sudo journalctl -u docker -n 100 --no-pager` | Daemon startup failure / crash logs |
| `sudo systemctl status docker` | Service status |
