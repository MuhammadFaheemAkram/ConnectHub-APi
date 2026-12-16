# ☁️ Deployment: ConnectHub API on AWS EC2 (next to the other APIs)

> **Goal:** run this API and its worker on the same EC2 instance as SpendWise and the other APIs, at its own path:
> **`https://<domain>/connecthub/`** (SpendWise: `/spendwise/`, Movie Explorer: `/movieexplorer/`, …).
>
> **Stack:** git pull + Python venv + systemd + Nginx + HTTPS, the same scripts-over-SSH setup as the other APIs, plus Redis on the server and an AWS S3 bucket for photos. The instance itself and every concept are explained in SpendWise-APi's [docs/DEPLOY_EC2.md](https://github.com/MuhammadFaheemAkram/SpendWise-APi/blob/main/docs/DEPLOY_EC2.md). This page covers what's different for ConnectHub.

---

## 🏗 The picture

```
 phone ──HTTPS──► Nginx :443  (one site, one certificate: /etc/nginx/sites-available/apis)
   │                ├─ /spendwise/...   ──► spendwise-api.service    127.0.0.1:8000
   │                ├─ ...
   │                └─ /connecthub/...  ──► connecthub-api.service   127.0.0.1:8006 ──┬─► Neon (ConnectHub DB)
   │                   (REST + Socket.IO)    connecthub-worker.service (arq jobs) ────┼─► Redis 127.0.0.1:6379, database 2
   │                                                                                   └─► S3 bucket
   └──photos (upload + view)──────────────────────────────────────────────────────────────► S3 bucket
```

| File | Role |
|---|---|
| `deploy/ec2/setup_server.sh` | **Once per server:** packages (with **Redis**, localhost only), swap and uv (skipped if another API already did them), the `connecthub` user, clone + venv in `/opt/connecthub/connecthub-api`, secrets file, both systemd units, this API's Nginx path, first deploy. Safe to run again |
| `deploy/ec2/deploy.sh` | **Every deploy:** `git pull --ff-only` → `uv pip install -r requirements.txt` → `alembic upgrade head` → restart the API **and** the worker → wait for `/health` |
| `deploy/ec2/run.sh` | **One-off commands** with the server's settings, as the `connecthub` user: set up the bucket, make a moderator, seed demo data, `alembic current` |
| `deploy/ec2/connecthub-api.service` | systemd unit: `uvicorn app.main:app` on `127.0.0.1:8006 --root-path /connecthub`, one process, restart on crash, sandboxed |
| `deploy/ec2/connecthub-worker.service` | systemd unit: `arq app.jobs.worker.WorkerSettings` (image sizes, feed fan-out, pushes, clean-up); 40 s to stop so running jobs can finish |
| `deploy/ec2/nginx-apis.conf` | The shared Nginx site (same file as in the other repos; whichever API is set up first creates it) |
| `deploy/ec2/nginx-location-connecthub.conf` | This API's path: `/connecthub/` → `127.0.0.1:8006`, passing WebSocket upgrades on for chat |
| `deploy/ec2/connecthub.env.example` | Template for `/etc/connecthub/connecthub.env` (database, Redis, secrets, S3) |

(`deploy/nginx.conf` and `deploy/prometheus.yml` are Docker Compose's, not the server's.)

**How the path works:** Nginx strips `/connecthub` before passing the request on, so the API's routes don't change. `--root-path /connecthub` makes the URLs the app builds itself include the prefix (Swagger at `/connecthub/docs` loads `/connecthub/openapi.json`). Uvicorn adds the prefix back to each request's path; `app/main.py` takes it off again for Socket.IO, which only answers `/socket.io/`.

**Chat from the apps:** Socket.IO clients use the path `/socket.io/` at the host's root by default. On EC2 the apps must use **`/connecthub/socket.io/`**:

- Android (socket.io-client-java): `IO.Options().apply { path = "/connecthub/socket.io/" }` with the URL `https://<domain>`
- iOS (Socket.IO-Client-Swift): `.path("/connecthub/socket.io/")` in the manager's config

**What runs, compared with docker-compose.yml:** the API (one process instead of two replicas, for memory) and the worker. Neon replaces `db`, the server's Redis replaces `redis`, `migrate` is a step of `deploy.sh`, `storage-setup` is `run.sh scripts.setup_storage`, an S3 bucket replaces RustFS, and the shared Nginx site replaces `proxy`. Prometheus doesn't run; `/connecthub/metrics` needs the `METRICS_TOKEN`. Pushes are only logged (`PUSH_PROVIDER=log`) until you add Firebase.

---

## 🖼 Media storage (once): an S3 bucket

Phones upload photos straight to the bucket (a presigned POST form from the API) and load them from it, so the bytes never pass through this small server. The code is the same S3 code that talks to RustFS in Docker.

1. **Create the bucket** in the AWS console → S3, in the server's region (`eu-central-1`, Frankfurt), with a globally unique name such as `connecthub-media-<something>`. Create it in the console, not with `setup_storage`: outside `us-east-1` S3 needs a region setting that the script doesn't send.
2. **Allow a public bucket policy:** bucket → Permissions → Block public access → turn off the two "**bucket policies**" checkboxes (keep the two "ACLs" ones on). Only `media/*` becomes public, and only re-encoded images are ever written there; `uploads/*` stays private.
3. **An access key for the app:** IAM → Users → create `connecthub-app` (no console access) with this inline policy (your bucket name in both places), then Security credentials → Create access key ("Application running outside AWS"):

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
        "Resource": "arn:aws:s3:::YOUR-BUCKET/*"},
       {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:PutBucketPolicy", "s3:GetBucketPolicy"],
        "Resource": "arn:aws:s3:::YOUR-BUCKET"}
     ]
   }
   ```

4. Put the bucket name, key id and secret in the env file (step 3 below). `S3_ENDPOINT_URL` and `MEDIA_PUBLIC_BASE_URL` are already `https://s3.eu-central-1.amazonaws.com`; change both if your bucket is in another region.

---

## 🛠 Deploy it (once)

**0. Order matters on the existing server.** SpendWise must be on the shared site first (its `setup_server.sh` moves it from `/` to `/spendwise/`). This script checks and stops with that instruction if SpendWise still has its old site. On a fresh server it doesn't matter.

**1. A Neon database for ConnectHub** (its own project or database, not another API's). Copy its **direct** connection string (the host without `-pooler`).

**2. Log in and run the setup:**

```bash
ssh spendwise-ec2
curl -fsSLO https://raw.githubusercontent.com/MuhammadFaheemAkram/ConnectHub-APi/main/deploy/ec2/setup_server.sh
sudo bash setup_server.sh
```

It installs Redis if it isn't there yet, and reuses the shared site's domain and HTTPS certificate.

**3. Fill in the secrets:**

```bash
sudo nano /etc/connecthub/connecthub.env
```

- `DATABASE_URL`: Neon's URL **changed in two places**, because ConnectHub's async driver (asyncpg) refuses Neon's `?sslmode=require&channel_binding=require`:

  ```
  Neon gives:  postgresql://USER:PASSWORD@ep-xxxx.eu-central-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require
  Use:         postgresql+asyncpg://USER:PASSWORD@ep-xxxx.eu-central-1.aws.neon.tech/neondb
  ```

  Keep `PGSSLMODE=require` (already in the file): asyncpg reads it, so every connection still uses TLS.
- `JWT_SECRET_KEY` and `METRICS_TOKEN`: generate each with the command in the file.
- `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`: from "Media storage" above.

**4. The bucket policy, then the first deploy:**

```bash
sudo bash /opt/connecthub/connecthub-api/deploy/ec2/run.sh scripts.setup_storage
sudo bash /opt/connecthub/connecthub-api/deploy/ec2/deploy.sh
```

→ `bucket ... already there; media/* is public, uploads/* private`, then `Healthy: {"status":"ok","database":"ok"}` and the public URL. From your Mac: `https://<domain>/connecthub/docs`.

Optional: a moderator for the report queue (`run.sh scripts.make_admin you@example.com`, an account that has registered), and demo data (add `DEMO_USER_PASSWORD=...` to the env file, then `run.sh scripts.seed_demo_data`).

---

## 🔁 Every deploy after that

Push to GitHub, then:

```bash
ssh spendwise-ec2 'sudo bash /opt/connecthub/connecthub-api/deploy/ec2/deploy.sh'
```

It only restarts `connecthub-api` and `connecthub-worker`; the other APIs keep running. Open chat sockets reconnect by themselves.

| Task | Command |
|---|---|
| Status | `sudo systemctl status connecthub-api connecthub-worker` |
| Live logs (API / worker) | `sudo journalctl -u connecthub-api -f` / `sudo journalctl -u connecthub-worker -f` |
| Restart without deploying | `sudo systemctl restart connecthub-api connecthub-worker` |
| Ready? (Postgres + Redis) | `curl -s http://127.0.0.1:8006/ready` |
| Jobs waiting in the queue | `redis-cli -n 2 zcard arq:queue` |
| Which migration the database is on | `sudo bash /opt/connecthub/connecthub-api/deploy/ec2/run.sh alembic current` |
| All APIs' paths | `ls /etc/nginx/apis.d/` |
| Memory with all APIs | `free -h` |

**Real pushes later (FCM):** copy the Firebase service-account key to the server (for example `/etc/connecthub/firebase-service-account.json`, owner `root`, group `connecthub`, mode 640), set `PUSH_PROVIDER=fcm` and `FIREBASE_CREDENTIALS_FILE=` that path in the env file, and deploy.

**The apps:** the base URL for the EC2 server is `https://<domain>/connecthub/`, and the Socket.IO path is `/connecthub/socket.io/`.
