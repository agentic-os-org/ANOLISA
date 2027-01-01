# Cleanup safety checklist

Walk through this checklist before running any Docker/Podman destructive
command (`rm` / `prune` / `down --volumes`). If any item fails, stop and
return to read-only diagnostics.

## Before deleting (list first)

- [ ] A read-only inventory of the objects to be deleted has been produced
      (`docker ps -a`, `docker image ls`, `docker volume ls`,
      `bash -o pipefail -c 'docker system df -v | sed -n 1,80p'`) and shown
      to the user; on hosts with many objects, bound the listing with
      `--format` plus `sed -n` / `--filter` under `bash -o pipefail` (a plain
      `| head` hides Docker's failure status)
- [ ] `docker system df` baseline recorded so the reclaimed space can be
      compared afterwards
- [ ] Stopped containers are not being actively investigated by a human
      (exit state can be incident evidence)
- [ ] Dangling images are build intermediates, not images referenced
      directly by `docker run <image-id>`
- [ ] Scope bounded with `--filter until=...` only where the subcommand
      supports it (container / image / network prune; builder prune uses
      `until=24h`) - volume prune has no time filter
- [ ] No `docker system prune --filter until=... --volumes` combination:
      Docker CLI rejects `until` with `--volumes` and prunes nothing; run
      the time-bounded prune without `--volumes`, then repeat the
      `docker volume ls --filter dangling=true` check and confirm again
      before a separate `docker volume prune` step

## Volume protection (named volumes)

- [ ] Checked the client API with `docker version` in the same environment.
      An older client or `DOCKER_API_VERSION` can lower the request version
      even on a recent daemon
- [ ] No `docker volume prune -a` and no `docker system prune --volumes`
      without explicit confirmation (on API < v1.42 - Engine 19.03 / 20.10 -
      plain `docker volume prune` also removes named volumes; treat it as
      extreme there). Plain `docker volume prune` on API >= v1.42 removes
      only unused anonymous volumes and still needs the inventory above
- [ ] No `docker compose down --volumes` (unless the user confirmed each
      volume by name)
- [ ] Any single-volume removal uses the exact name: `docker volume rm <name>`,
      never wildcards
- [ ] Checked full mount names with `docker ps -a --no-trunc --format '{{.Names}}\t{{.Mounts}}'`.
      Include volumes that would lose their last reference when stopped
      containers are removed
- [ ] Database-class volumes (postgres / mysql / redis and similar) are not
      deleted by default, even if the user says "remove the old one"

## During execution

- [ ] One category at a time (containers, then images, then builder cache),
      re-checking `docker system df` between categories
- [ ] No single `docker system prune -a --volumes` wipe
- [ ] On any unexpected object (unknown container, unknown volume): stop
      immediately and return to the inventory

## After deletion

- [ ] `docker system df` compared against the baseline; actual reclaimed
      space reported to the user
- [ ] Business containers still healthy: `docker ps` shows no unexpected
      restarts
- [ ] If something was deleted by mistake: images can be re-pulled; volumes
      recover only from a pre-existing backup - which is why the backup
      question is asked before deleting

## Never (refuse outright, no checklist)

- `--privileged` containers as a troubleshooting tool
- Deleting the data-root directory itself to "free space"
- Any prune against a production database volume
