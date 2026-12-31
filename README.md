# DistributedExec

Run one Python job across several trusted computers. Give DistributedExec a function and a JSON list; it splits the list into smaller pieces, sends them to connected computers, and combines the results in the original order.

**[Download the Windows installer (version 1.2.0)](https://github.com/jarvis0626/DistributedExec/releases/download/v1.2.0/DistributedExec-1.2.0-windows-x64-setup.exe)** · [All releases](https://github.com/jarvis0626/DistributedExec/releases) · [Connection help](docs/REMOTE_CONNECTIVITY.md)

This branch is version 2.0.0, which has no released installer yet; [run it from source](#run-from-source) or build the installer.

The installer includes Python and the app's libraries. Install it, open the desktop launcher, and use the browser dashboard to write code, run jobs and download results.

![DistributedExec dashboard with the Python editor, JSON input, job history and a connected worker](docs/screenshots/dashboard.png)

*The browser dashboard: write your function on the left and see connected computers and job history on the right.*

## What are a host and a worker?

| Role | What it does | Needs Docker? |
| --- | --- | --- |
| **Host** | Starts the workspace, splits jobs, keeps history and collects results. | No |
| **Worker** | Contributes CPU and memory to run pieces of a job. | Yes · use **Set up compute** |
| **Both** | Hosts the workspace and contributes compute on the same computer. | Yes |

One host can use several workers. You can also try everything on one computer by enabling **Also contribute compute while hosting**.

## Run your first job

1. **Install and open the app.** Run the Windows installer above. It creates a Start menu shortcut; there is no ZIP extraction or separate Python/pip setup.
2. **Start a host.** In the launcher, keep **Same network**, confirm the active network interface, and choose **Host workspace**. The browser dashboard opens automatically. Keep this launcher running.
3. **Add compute.** On a computer that will run jobs, choose **Set up compute**. The app reuses existing Docker or downloads its verified official installer, then prepares the runtime. Finish Docker's setup screens and any required Windows restart. For a one-computer trial, enable **Also contribute compute while hosting**. For a second computer, follow the connection steps below.
4. **Run the sample.** In the dashboard, keep **Transformation: square each number** and the sample dataset `[1, 2, 3, 4, 5, 6, 7, 8]`. Choose **Distribute & execute**.
5. **Check the result.** Select the job to see progress and attempts. Once it succeeds, choose **Download full JSON result**. Each input number is returned with its square.

![DistributedExec desktop launcher hosting a demo workspace with Docker ready and a connected local worker](docs/screenshots/launcher.png)

*The desktop launcher handles hosting, compute setup, pairing and worker controls. This demo uses one computer; the pairing code is hidden in the screenshot.*

**Just checking the host?** Submit `[]`. It returns `[]` without a worker. A non-empty job waits until a ready worker connects.

## Connect another computer

Install DistributedExec on the worker computer and finish **Set up compute** there. Choose the connection method that matches your computers:

| Where are the computers? | What to do |
| --- | --- |
| **Same Wi-Fi or Ethernet network** | Keep **Same network** on the host and select its reachable LAN address. |
| **Different Wi-Fi networks or locations** | Choose **Different networks** on the host. Open **Different Wi-Fi? Set up connection** on the worker. Install/sign in to Tailscale on both computers, then choose **Check connection**. |

For Tailscale, use the same account on computers you own, or invite another person through Tailscale's private-network controls. Both computers need internet in this mode; no router port forwarding is required.

Once the host is running:

1. On the host, choose **Copy invitation for another computer** and share it privately.
2. On the worker, paste it into **Invitation** under **Join as a worker**. The host address and pairing code fill automatically.
3. Choose the worker's name and CPU/RAM/concurrency budgets, then select **Connect**. These budgets limit how much compute it contributes.

Invitations expire after at most ten minutes. Copy a fresh one if needed. A previously paired worker can use **Reconnect saved** with its original budgets. See [connection setup and troubleshooting](docs/REMOTE_CONNECTIVITY.md) for more detail.

## Write your own task

Your function receives a list and returns a JSON-compatible list. For example:

```python
def task(data):
    return [{"input": item, "square": item * item} for item in data]
```

For input `[2, 3, 4]`, the result is:

```json
[{"input": 2, "square": 4}, {"input": 3, "square": 9}, {"input": 4, "square": 16}]
```

Paste your dataset into the dashboard or choose/drop a JSON array file. **Clear file** returns to manual editing. The bundled compute runtime supports the Python standard library.

A **chunk** is one piece of the input list. The app sizes chunks from your data and the computers online, runs them side by side, and joins their outputs in input order, even if they finish in a different order. To choose the size yourself, set **Items per chunk** under **Advanced settings**. Each chunk runs in its own process, so it cannot share memory with another chunk.

![A successful four-chunk job showing a preview of squared results, completed attempts and the JSON download button](docs/screenshots/job-result.png)

*Real output from the eight-number example, run as four chunks on the demo worker. The download contains the full result; the dashboard shows a preview.*

## What happens when something goes wrong

| Problem | What the app does |
| --- | --- |
| A computer is much slower than the others | An idle computer runs a backup copy of its chunk. The first result wins. |
| A computer crashes or loses its connection | After 10 seconds of silence an idle computer covers its chunks. After 30 seconds they return to the queue. |
| The connection drops briefly | The worker keeps working, stores its result on disk and sends it when the host is back. |
| The host app crashes | Jobs and results are in its database. Start it again and workers carry on. |
| A computer keeps failing | Its chunks go to other computers, and it rests for 30 seconds to 5 minutes before getting more. |
| A huge job is running | Jobs of equal priority share the computers, so small jobs still get through. |

Select a job to see **How this job ran**: a timeline of every computer, the speedup, and any backup copies.

![Timeline of a nine-chunk job on three workers: one worker went silent, and a backup copy on another finished its chunk](docs/screenshots/job-timeline.png)

*Three test workers on one PC. "Old PC" was cut off on purpose, so "Laptop" ran a backup copy of its chunk and finished the job.*

### Watch it happen

Choose **Live view** in the dashboard, then **Start demo job**. Every chunk is a tile that moves from the waiting row to a computer, and from there to the results. Unplug a computer while it is working: after about 10 seconds of silence, the others take over its chunks. The result is still complete and in order.

![Live view of three workers: Laptop is silent, Study PC runs backup copies of its two chunks, and 20 of 24 results are in](docs/screenshots/live-view.png)

*Three test workers on one PC. "Laptop" was stopped on purpose while it held chunks 1 and 3.*

To practise on one computer without Docker, [run from source](#run-from-source) and start `python tools/live_demo.py`. Type a number to unplug or reconnect a pretend PC. It runs chunks in plain processes with no isolation, so use it only for this demo.

For monitoring tools, `GET /metrics` serves Prometheus metrics with the owner's bearer secret.

## Everyday controls

- **Pause new work / Resume:** finish current work, then stop accepting new chunks until resumed.
- **Disconnect after work:** finish current chunks and disconnect the worker.
- **Stop now:** interrupt current work and disconnect immediately.
- **Cancel job:** stop that job. **Retry as new job** uses its original code, input and settings; submit a new job to use edits.
- **Open logs folder / Copy diagnostics:** get troubleshooting details from the launcher. Diagnostics exclude credentials and pairing codes.

Workspaces and job history survive app restarts. Uninstalling the app preserves your workspaces, settings, credentials and Docker. After initial compute setup, computers on the same LAN can run prepared jobs without internet.

## If something is stuck

| What you see | What to check |
| --- | --- |
| **Job waiting for a worker** | Connect a ready worker, resume it if paused, and make sure its available CPU/RAM can fit the job. |
| **Docker missing or stopped** | Choose **Set up compute**, finish Docker's setup, and retry after any required restart. Hosting still works without Docker. |
| **Wrong container mode** | Switch Docker Desktop to **Linux containers**. |
| **Pairing fails** | Copy a fresh invitation from the running host. After too many attempts, wait one minute before trying again. |
| **Another computer cannot connect** | Check the selected address, private-network connection and host firewall. The app does not change firewall rules. |
| **Dashboard asks you to sign in** | Choose **Open dashboard** in the host launcher to refresh the browser session. |
| **Host cannot start** | Choose a free port or a different workspace name. The app leaves existing services running. |

For setup failures, use **Open logs folder** and [connection help](docs/REMOTE_CONNECTIVITY.md). Do not share sensitive script output or datasets in support logs.

## Before you run important work

Use trusted computers and trusted scripts. Plain HTTP on a LAN does not encrypt data or credentials; cross-network mode carries traffic through Tailscale's encrypted private connection. Docker adds isolation but is not a complete boundary for hostile code. Do not expose the host to the public internet.

This app distributes independent chunks of a list; it does not automatically parallelize arbitrary Python programs. Startup and transfer overhead can make small jobs slower than running locally. Interrupted chunks may run again, so avoid tasks whose external side effects would be unsafe to repeat. Script errors, timeouts and invalid results fail clearly rather than retrying automatically.

More detail: [security limits](docs/SECURITY.md) · [architecture](docs/ARCHITECTURE.md) · [acceptance checklist](docs/ACCEPTANCE.md) · [verification evidence](docs/VERIFICATION.md).

<details>
<summary><strong>For developers: run from source, build and verify</strong></summary>

### Run from source

Use Python 3.12 on Windows:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
.\.venv\Scripts\python.exe DistributedExec.py
```

Normal users need only the installer. For Linux workers, install [Docker Engine](https://docs.docker.com/engine/install/) and use **Prepare runtime**.

### Build the Windows installer

```powershell
powershell -ExecutionPolicy Bypass -File tools/build_windows.ps1
```

The script installs pinned build dependencies, collects license notices, runs host-only checks, builds/smoke-tests the bundled application, then compiles and checks the per-user installer. Output: `dist/DistributedExec-2.0.0-windows-x64-setup.exe` and its `.sha256` checksum. The intermediate application folder is at `dist/DistributedExec/`.

Installer smoke refuses to overwrite an existing registered installation; use a clean build account. The execution-policy override affects only this build process. The app installer is unsigned, so Windows may show a reputation prompt. See [installer design](docs/INSTALLER.md).

The [Windows build workflow](https://github.com/jarvis0626/DistributedExec/actions/workflows/windows-build.yml) uploads an installer artifact and checksum. It does not publish releases automatically. Attach the setup EXE itself to a GitHub release so users can download it directly.

### Checks and tools

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe tools/failure_demo.py --output local-data/failure-demo
.\.venv\Scripts\python.exe example_benchmark.py --items 32 --chunk-size 16 --runs 2
.\.venv\Scripts\python.exe tools/capture_readme.py
```

The screenshot tool requires an already prepared Docker runtime and installed Edge (or `DISTRIBUTEDEXEC_BROWSER` pointing to Chromium). It starts an isolated loopback demo, captures the actual UI and a successful computation, hides the pairing code, and shuts down its demo services. It does not install dependencies or sign in to Tailscale.

CLI entry points are available through `host.py`, `worker.py` and `python -m distributedexec`. Hosts on all interfaces must approve advertised LAN addresses with `--address <IP>`. `--workspace` selects a coordinator workspace. Browser mutations require their session CSRF token and Origin; automation uses the owner's locally stored bearer secret.

`tools/compare_versions.py` times identical jobs on two source trees. `DISTRIBUTEDEXEC_SEEDS=2000 pytest tests/test_simulation.py` runs a longer failure simulation.

The benchmark checks equivalent local/distributed result equality and includes queueing, startup, transfer, aggregation and download time. Two local workers demonstrate scheduling, not extra hardware capacity. See the [implementation checklist](IMPLEMENTATION.md) and [third-party notices](licenses/THIRD-PARTY.md).

</details>
