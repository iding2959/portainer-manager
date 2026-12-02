# Playbooks (look up by scenario; no need to read the whole file)

> Every playbook is a copy-pasteable command sequence. Always `--dry-run` first, then `--yes`.
> Command semantics are in `commands.md`; direct-vs-stack choice is in SKILL.md §4.


## Full sweep

```bash
for c in health "stacks list" "services list" "nodes list" "tasks list --failed-only"; do
  echo "== $c"; python3 scripts/portainer.py $c; echo; done
```

## Update a service image and redeploy

```bash
python3 scripts/portainer.py services get n8n            # current image
python3 scripts/portainer.py stacks file n8n             # current compose

# Dry run prints the exact compose that would be submitted
python3 scripts/portainer.py stacks update n8n \
  --set-image n8n=ghcr.io/deluxebear/n8n:2.37.0 --dry-run

python3 scripts/portainer.py stacks update n8n \
  --set-image n8n=ghcr.io/deluxebear/n8n:2.37.0 --yes

# Verify after ~30s
python3 scripts/portainer.py tasks list --service n8n
```

Use `--repull` (maps to `RepullImageAndRedeploy`) to force a pull when the tag is unchanged.
`PullImage` is deprecated since 2.36.

## Scale

```bash
python3 scripts/portainer.py services scale n8n -r 2 --dry-run
python3 scripts/portainer.py services scale n8n -r 2 --yes
python3 scripts/portainer.py services scale n8n -r 0 --yes   # stop: replicas=0, definition kept
```

`-r 0` is not deletion; the service still appears with `0/0`.

## Troubleshooting a service that will not come up

```bash
# 1) Task states, including history
python3 scripts/portainer.py tasks list --service <svc> --all
#    Status.Message usually states the reason directly

# 2) Logs
python3 scripts/portainer.py services logs <svc> --tail 100

# 3) Node readiness / drain state
python3 scripts/portainer.py nodes list

# 4) Image present?
python3 scripts/portainer.py images list --search <image>

# 5) Port conflict?
python3 scripts/portainer.py services list | grep <port>
```

| Symptom | Likely cause |
|---|---|
| `State=failed`, message contains `No suitable node` | Placement constraint unsatisfiable (e.g. manager-only while drained) |
| `State=rejected` | Scheduler rejected: constraints or resources |
| Task recreated repeatedly at the same slot | Container exits immediately — read log tail |
| `running/desired 0` | Desired replicas is 0 (scaled down, or `replicas: 0` in compose) |
| `0/global` | Global mode has no fixed target; actual equals node count |

## Start / stop a whole stack

```bash
python3 scripts/portainer.py stacks stop n8n  --yes
python3 scripts/portainer.py stacks start n8n --yes
```

These call `POST /api/stacks/{id}/{stop,start}` — **not** setting every replica to 0.

## Create a stack from a local compose file

```bash
python3 scripts/portainer.py stacks create --name demo --file ./docker-compose.yml --dry-run
python3 scripts/portainer.py stacks create --name demo --file ./docker-compose.yml \
  --env TZ=Asia/Shanghai --yes
```

To join an existing overlay network, the compose file must declare it external:

```yaml
networks:
  sf-net:
    external: true
```

## Disk usage: inspect and reclaim

```bash
# 1) Ground truth is on the host — Portainer's volume objects usually lack UsageData
docker system df

# 2) Portainer side: largest images / tagless leftovers / unreferenced volumes
python3 scripts/portainer.py images list --limit 20
python3 scripts/portainer.py images list --dangling
python3 scripts/portainer.py volumes list --dangling

# 3) Preview what would be removed (dry-run does not need --yes)
python3 scripts/portainer.py images prune --all --dry-run

# 4) Execute
python3 scripts/portainer.py images prune --all --yes     # images no container references
python3 scripts/portainer.py --json volumes list --dangling \
  | jq -r '.[].Name' | while read -r v; do
      python3 scripts/portainer.py volumes delete "$v" --yes
    done
```

`images prune` by default removes only **dangling** (tagless) images; `--all` also removes tagged
images that no container references. Those tagged ones are often the rollback versions you kept
on purpose, which is why `--all` has to be explicit.

Volumes in this environment generally lack `UsageData`, so the size/reference columns show `-` —
that does **not** mean the volume is empty. `volumes get <name>` reverse-looks-up the containers
actually using it, which is more reliable than Docker's own ref count.

## Managing volumes, networks, configs, secrets and registries

```bash
# --- Volumes: create, inspect (reverse-lookup containers), delete ---
python3 scripts/portainer.py volumes create appdata --label env=prod
python3 scripts/portainer.py volumes get appdata      # shows which containers mount it
python3 scripts/portainer.py volumes delete appdata --yes

# --- Networks: overlay networks need --overlay (adds Attachable automatically) ---
python3 scripts/portainer.py networks create app-net --overlay --subnet 10.0.20.0/24
python3 scripts/portainer.py networks get app-net
python3 scripts/portainer.py networks delete app-net --yes

# --- Images ---
python3 scripts/portainer.py images pull nginx:1.27-alpine
python3 scripts/portainer.py images delete nginx:1.27-alpine --yes
python3 scripts/portainer.py images prune --all --dry-run   # preview, no --yes needed
python3 scripts/portainer.py images prune --all --yes

# --- Configs / Secrets: content comes from a file or stdin, never the command line ---
python3 scripts/portainer.py configs create nginx-conf --from-file ./nginx.conf --stack myapp
python3 scripts/portainer.py configs get nginx-conf    # lists services referencing it
python3 scripts/portainer.py configs delete nginx-conf --yes

printf '%s' "$STRONG_PASSWORD" | python3 scripts/portainer.py secrets create db-pass --from-stdin
python3 scripts/portainer.py secrets get db-pass
python3 scripts/portainer.py secrets delete db-pass --yes

# --- Registry credentials (password via file or $PORTAINER_REGISTRY_PASSWORD) ---
python3 scripts/portainer.py registries create \
  --name harbor --url registry.example.com:5000 --registry-username admin \
  --password-file /run/secrets/harbor-pass
python3 scripts/portainer.py registries delete harbor --yes
```

Two notes that save an iteration. First, **config and secret objects are immutable** — there is no
update; change the content by creating a new object and updating the services that reference it.
Second, deleting an object that a service still references fails with `409`, so run the `get`
variant first: it tells you exactly which services to update.
