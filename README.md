# Insights

Service status, container usage and tenant-filtered logs for any containerised application, on
Docker or Kubernetes. It is a common service: nothing in it is tied to one product or company.

**One image, one service.** The image contains both parts:

| Part | In the image | Served at |
|------|--------------|-----------|
| Backend | `app/insights.py` | `/insights/api/...` |
| Pages | `ui/` (`index.html`, `app.js`, `app.css`) | `/insights/` |

There are two ways to look at it, both on the same API:

* **Inside your portal**: a page of your own built on the API. The user is signed in with their
  portal (Keycloak) login and sees their own tenant's logs.
* **Standalone**: `https://<address>/insights/`, the pages in this image. Signs in with the Insights
  username and password and shows all tenants (Containers, Logs, Tenants tabs). For the platform team.

No Grafana, Loki or Prometheus: Python standard library and one SQLite file, about 60 MB of memory.

## Install on Docker

1. Build and push the image (once per version):

   ```
   docker build -t <registry>/insights:1.4.0 .
   docker push <registry>/insights:1.4.0
   ```
2. On the server, put `deploy/docker-compose-insights.yml` next to your other compose files and add to `.env`:

   ```
   INSIGHTS_IMAGE=<registry>/insights
   INSIGHTS_TAG=1.4.0
   INSIGHTS_PASSWORD=<a long password, 10+ characters>
   INSIGHTS_DOCKER_NETWORK=<the Docker network your nginx is on>
   ```
3. Start it:

   ```
   docker compose --env-file .env -f docker-compose-insights.yml up -d
   docker logs insights      # expect: listening on :9420/insights/   and   pages at /insights/: on
   ```

No source folder is needed on the server. To build straight from this folder instead, use the
`docker-compose-insights.yml` here with `up -d --build`.

## Images tab

Lists every image with its tag, digest, image id, size and build date, and the containers running
it, with a filter and an "In use only" switch.

* Docker: all images on the server, including unused and untagged ones.
* Kubernetes: the images the pods in the namespace run, with the workloads using them. Size is shown
  when the `insights-node-reader` ClusterRole is applied (it is read from the nodes); build date is
  not available there.
* **Digest** is the registry digest. An image that was built or loaded locally and never pushed or
  pulled has none and shows `-`; its Image ID still identifies it.

## Works on any server

No service or container names are built into the code. Insights shows whatever containers exist on
the Docker host (or pods in the namespace on Kubernetes), with the names they have there, and reads
their logs. Deployed on another company's server it lists that server's containers. Its own
container is left out. To narrow the view, set `INSIGHTS_NETWORK` to one Docker network.

## Direct access

The compose file publishes port 9420, so the standalone page opens without nginx at
`http://<server-ip>:9420/` (it redirects to `/insights/`). Sign in with the Insights username and
password. This is plain http: the password and the logs travel unencrypted, so keep the port to an
internal network or a firewall rule, and use the nginx route below from outside. Remove the
`ports:` lines from the compose file to switch direct access off. If the page does not open, check
the server firewall: `firewall-cmd --list-ports`.

## nginx (optional)

To reach it over https on your own addresses, add the block in `nginx/insights-location.conf` (a
single `location /insights/`) to each nginx server block where you want it:

* the address(es) of your portal, if the portal has its own Insights page;
* any address where the standalone page `https://<address>/insights/` should open.

Then `docker exec nginx nginx -t && docker exec nginx nginx -s reload`. No nginx volume is needed.

## Install on Kubernetes

Inside a pod the same image reads the Kubernetes API instead of the Docker socket.

```
kubectl -n <namespace> create secret generic insights-secret --from-literal=INSIGHTS_PASSWORD='<10+ characters>'
# edit k8s/insights.yaml: the two NAMESPACE lines, AUTH_SERVER_URL, the image tag
kubectl -n <namespace> apply -f k8s/insights.yaml
kubectl -n <namespace> logs deploy/insights | head     # expect: kubernetes namespaces=<namespace>
```

Route `/insights/` on the portal hosts to the `insights` Service (`k8s/ingress-example.yaml`).

### With Helmfile

The `helm/` folder has the same deployment as a Helm chart driven by Helmfile.

```
cd helm
# edit environments/default.yaml: namespace, image, AUTH_SERVER_URL
export INSIGHTS_PASSWORD='<10+ characters>'
helmfile -e default apply          # "helmfile -e default diff" first needs the helm-diff plugin
kubectl -n <namespace> logs deploy/insights | head
```

* One file per cluster: copy `environments/default.yaml`, add it under `environments:` in
  `helmfile.yaml`, then `helmfile -e <name> apply`.
* Password: taken from `INSIGHTS_PASSWORD` when helmfile runs, or set `existingSecret` to a Secret
  you created with the key `INSIGHTS_PASSWORD`.
* `ingress.enabled: true` creates the `/insights/` route; `nodeMetrics: false` skips the ClusterRole.
* The volume claim is kept on `helmfile destroy`, so stored logs are not lost.
* Use either the Helmfile or `k8s/insights.yaml`, not both in one namespace: Helm will not take
  over objects that `kubectl apply` created.

| | Docker | Kubernetes |
|---|---|---|
| A "service" is | a container | a workload: the pod's `app.kubernetes.io/name` or `app` label, else the pod name without its generated suffix; replicas are combined |
| Up / Degraded / Down | container state and health check | all pods ready / some ready / none ready and failing |
| Logs | container log stream | every container of every running pod |
| CPU and memory per container | Docker stats | metrics-server, if installed |
| Server CPU and memory | the host's `/proc` | cluster total (metrics-server and the `insights-node-reader` ClusterRole) |
| Server uptime, load, swap | shown | not available |
| Disk | filesystem holding the data folder (`INSIGHTS_DISK_PATH` to change) | the Insights volume |
| Access needed | the Docker socket (GET requests only) | a ServiceAccount: list pods, read pod logs |

The data volume must be block storage. Do not put it on NFS: the SQLite store is not safe there.

## Using the API from your own portal

A portal that signs users in with Keycloak can show Insights as one of its own pages:

* route `/insights/` on the portal's address to this service (see nginx above);
* call the API with the user's access token: `Authorization: Bearer <token>`. The service verifies
  the token with Keycloak (`AUTH_SERVER_URL`) on each call and uses the user's realm as the tenant.

| Call | Returns |
|------|---------|
| `GET /insights/api/services` | every container or workload with its status |
| `GET /insights/api/containers` | Containers tab: server usage, CPU and memory per container now, status table |
| `GET /insights/api/images` | Images tab: every image with tag, digest, id, size, age and the containers using it |
| `GET /insights/api/logs?service=&level=&q=&from=1h&limit=500` | log lines, newest first; `before_ts` + `before_id` page to older lines, `after` returns newer ones |
| `GET /insights/api/histogram` | line counts over time by level |
| `GET /insights/api/overview` | lines / errors / warnings per minute, errors per service, latest errors |

## Logs tab of the standalone page

Above the log stream the page shows log lines, errors and warnings per minute (average of the last
five minutes), log volume by level, errors per service and the latest errors for the chosen period.
These come from `GET /insights/api/overview` (same filters and the same tenant restriction as
`/insights/api/logs`). Selecting a service bar filters the stream to that service's errors. The
stream scrolls inside its own box; older lines load as the box is scrolled.

## How logs are filtered by tenant

**When a line is collected** it is labelled with a tenant, in this order:

1. a marker in the line: `tenant=x`, `tenantId: x`, `realmName="x"`, `/realms/x/`, `X-Tenant-ID: x`;
2. a name from `INSIGHTS_TENANTS` appearing as a whole word;
3. the request id: a line with `request-id=` (or a Spring trace id) but no tenant takes the tenant of
   another line with the same id.

Lines matching none of these have no tenant (start-up messages, database checkpoints).

**When a request is answered** the tenant comes from the verified login, never from the browser:
a portal user's realm, or the tenant of a tenant account. Every query is restricted to it. Users of
the `master` realm and the Insights administrator see all tenants.

## Settings

| Variable | Default | Meaning |
|----------|---------|---------|
| `INSIGHTS_PASSWORD` | required | Password of the Insights administrator (10+ characters) |
| `INSIGHTS_USER` | `insights-admin` | Name of the Insights administrator |
| `AUTH_SERVER_URL` | from `.env` | Keycloak host; only portal logins issued by it are accepted |
| `INSIGHTS_SSO_ROLE` | empty | If set, only portal users holding this role may open Insights |
| `INSIGHTS_ADMIN_REALMS` | `master` | Realms whose users see every tenant |
| `INSIGHTS_AUTH_CONNECT` | empty | Where to reach Keycloak if its public name does not resolve inside the container, e.g. `https://authentication:8443` |
| `INSIGHTS_TENANTS` | empty | Tenant names to recognise as words |
| `INSIGHTS_TENANT_ALIASES` | empty | Map other names to a tenant: `realmname=tenantname,12=tenant-a` |
| `INSIGHTS_SHARED_SERVICES` | empty | Services whose unlabelled lines every tenant may see, e.g. `postgres,nginx,configserver,web_ui` |
| `INSIGHTS_TENANT_USERS` | empty | Standalone tenant accounts: `user:password:tenant;user2:password2:tenant2` |
| `INSIGHTS_LOG_RETENTION_DAYS` | `30` | Days of logs kept |
| `INSIGHTS_MAX_DB_MB` | `2048` | Size cap; the oldest 20 % of lines are removed when exceeded |
| `INSIGHTS_BACKFILL_SECONDS` | `2592000` | On the first start, how far back to read the logs Docker / Kubernetes still hold |
| `INSIGHTS_EXPECTED` | empty | Optional names to report as "Not found" when absent |
| `INSIGHTS_NETWORK` | empty | Docker: show only containers on this network. Empty shows every container on the server |
| `INSIGHTS_HTTP_PORT` | `9420` | Docker: host port for direct access |
| `INSIGHTS_DOCKER_NETWORK` | required | Docker: the network Insights joins so nginx can reach it (`docker network ls`) |
| `INSIGHTS_IMAGE` / `INSIGHTS_TAG` | `insights` / `latest` | Image name (with registry) and tag |
| `INSIGHTS_COOKIE_SECURE` | `auto` | Session cookie is Secure behind https and plain for direct http. `true` / `false` force one |
| `INSIGHTS_UI` | `true` | `false` serves the API only, without the pages |
| `INSIGHTS_PLATFORM` | `auto` | `docker` or `kubernetes` to force one |
| `INSIGHTS_NAMESPACE` | the pod's own | Kubernetes namespaces to watch, comma separated |

Usage readings are stored every 30 seconds and kept 31 days. Data lives in `/data/insights.db`.

## Security notes

* Logs can contain personal data and tokens. Keep the administrator password to the platform team.
* The Containers tab shows platform-wide figures to every user who can open Insights.
* Docker: the socket is mounted so Insights can read state and logs. It sends GET requests only, but
  the mount itself does not enforce that; put a socket proxy in front and set
  `DOCKER_HOST=tcp://<proxy>:2375` to enforce it.
* The container runs with a read-only filesystem and all capabilities dropped. Port 9420 is published
  for direct http access; see Direct access above before exposing it beyond an internal network.
  Five wrong passwords from one address lock that address out for five minutes.

## Testing without Docker or a cluster

```
python3 tests/mock_docker.py /tmp/mock.sock &
DOCKER_SOCK=/tmp/mock.sock INSIGHTS_DATA=/tmp/insights-data INSIGHTS_PASSWORD='Test-Password-123' \
  INSIGHTS_COOKIE_SECURE=false python3 app/insights.py
# http://127.0.0.1:9420/insights/   insights-admin / Test-Password-123

python3 tests/mock_k8s.py 9888 &        # then add: INSIGHTS_PLATFORM=kubernetes INSIGHTS_K8S_API=http://127.0.0.1:9888 INSIGHTS_NAMESPACE=demo
```
