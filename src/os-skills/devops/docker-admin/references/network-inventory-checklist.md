# Custom network inventory checklist

`docker system prune` removes unused custom networks together with stopped
containers, dangling images and build cache. List and inspect those networks
before the first prune step so the operator can confirm what will disappear.

## Read-only inventory

```bash
docker network ls --filter type=custom --format 'table {{.ID}}\t{{.Name}}\t{{.Driver}}\t{{.Scope}}'
docker network inspect <network-id> --format 'name={{.Name}} created={{.Created}} driver={{.Driver}} scope={{.Scope}} internal={{.Internal}} attachable={{.Attachable}} endpoints={{len .Containers}}'
```

- `docker network ls --filter type=custom` excludes the built-in `bridge`,
  `host` and `none` networks.
- Inspect every listed ID. The endpoint count (`len .Containers`) shows how
  many containers still reference the network.
- Compare each `created` timestamp with the `--until` cutoff when the plan is
  time-bounded. Without a cutoff, confirm the intended unused-network set
  manually.
- If a network disappears between listing and inspection, refresh the list
  and review the replacement inventory before pruning.
- On an inspection error, the planner's loop checks the full ID again with
  `docker network ls -q --filter "id=$network_id"`. If the ID is still listed
  or the lookup fails, the loop returns a nonzero status. Stop and resolve
  the error before pruning.

## Planner integration

`scripts/docker_prune_plan.py` adds both commands to the read-only inventory
and prints the review notes before the first prune step. It never runs
`docker network rm`, `docker network prune` or any other Docker command.
