# Offline verification: no outbound traffic from installed OpenNav (#80)

OpenNav's everyday workflows run on local data and make no network requests. CI checks this
on every pull request. It installs the wheel, runs each workflow with egress blocked, and
records every network system call the processes make. Any attempt to reach a non-loopback
address fails the build, and so does any DNS lookup, even an unsuccessful one.

## What is tested

The workflow is `.github/workflows/offline-egress.yml`, on Linux x86-64 with CPython 3.10 and 3.12.

1. **Build and install.** It builds the wheel from the checkout with `pip wheel .` and installs
   it into a fresh venv outside the checkout. This is the only stage with network access. It is
   the same command the bundled-extension build (#97) uses. CI requires the Rust extension
   and checks that it loads from the installed package.
2. **Workflows with egress blocked** (`scripts/egress/workflows.py`). Each step checks the
   real result, so a step can't pass by failing quietly:

   | Step | What runs |
   |---|---|
   | import | every `opennav` module; `opennav --help` and each subcommand's `--help` |
   | missing maps | with an empty data dir, `route` (coordinates and addresses), `sweep`, `batch`, `isochrone`, `nav.open` and `region list/inspect` stop with setup instructions. Nothing is downloaded. |
   | online opt-in | `--provider google` without a key refuses before it sends any request |
   | build | a generated region is written (roads and address points), and the first route builds its graph from those local files |
   | route | CLI text and JSON output, `--json/--geojson/--map` files, and the Python API, which gives the same answer |
   | geocode | local address lookups through the CLI and `Region.geocode`. An unknown address is not resolved. |
   | batch | a 76-row CSV, both streaming and with `--group-window`. The two answers are identical. |
   | maps | the `--map` page and `Trip.map()` contain no remote URL, and their CSP is `default-src 'none'` |
   | sweep, isochrone | departure sweep, and drive-time bands written to GeoJSON |
   | region | `region list/inspect` see the generated region |
   | viewer | `opennav serve` on 127.0.0.1: the bundled page and assets, `/api/health`, `/api/cases` and an isochrone request, all over loopback |
   | native | the bundled Rust extension routes a two-edge graph and returns the expected cost |
   | remove | `region remove --yes`, after which routing asks for data again |

3. **Viewer in a real browser.** `web/scripts/check-offline.mjs` runs headless Chrome on the
   installed wheel's `viewer/static`, inside the same blocked namespace. It drives the compare
   and isochrone views and fails on any request that leaves loopback. Its built-in control
   selects an online basemap and must catch that request.
4. **Negative control** (`scripts/egress/control.py`). This step tries to go online on purpose:
   a DNS lookup of a `.invalid` name, TCP to `192.0.2.1`, UDP to `2001:db8::1`, an HTTP GET,
   and `opennav region download atlanta`. The checker must flag DNS, IPv4/IPv6 and HTTP
   attempts, or the job fails. A clean result therefore means "nothing tried", not "the
   detector saw nothing". The download must also fail cleanly and leave no data behind.

### How egress is blocked and detected

`scripts/egress/run-isolated.sh` runs the command in a private Linux network namespace. Its
only interface is loopback, so 127.0.0.1 works and no other address is reachable. A private
mount namespace pins name resolution: `/etc/nsswitch.conf` is `hosts: files dns` and
`/etc/resolv.conf` points at 127.0.0.1. Any DNS query therefore shows up as traffic to port
53. It can't slip out through a resolver daemon's Unix socket (systemd-resolved, nscd,
Avahi), which a network namespace alone would not stop. The host's network configuration is
untouched. The namespace exists only for the command. GitHub runners need `sudo` to create it,
and the code under test then runs as the normal user. On machines that allow unprivileged user
namespaces, no privileges are needed.

The script uses two detectors:

- **OS level:** `strace -f` records `connect`, `sendto`, `sendmsg` and `bind` for every process
  and thread, including native code and the Rust extension.
- **Python level:** an audit hook (`scripts/egress/hook/sitecustomize.py`) records name
  lookups, connects, `urllib`/`http.client` requests and `webbrowser.open` with the host
  names involved. The hook only observes and never blocks anything.

`scripts/egress/check_egress.py` reads both records. It reports a violation for:

- a connect or send to any non-loopback IPv4 or IPv6 address, whether it succeeded or not;
- anything sent to port 53, a connect to a resolver socket, or a Python lookup of any name
  other than `localhost` or a loopback literal;
- a bind beyond loopback;
- a raw or packet socket.

Only the browser trace uses `--browser`. It counts two local Chrome operations separately
in the report. Linux route and device notifications use raw AF_NETLINK sockets. Chrome
also checks IPv6 reachability with a UDP connect to `[2001:4860:4860::8888]:443`.
Only an ENETUNREACH result qualifies. That route check sends no datagram. Any send,
successful connection, DNS attempt or remote page request still fails the offline check.
The installed-wheel and control traces use the strict rules above without exceptions.

The checker also fails if the trace is empty or the audit hook did not load. For the workflows
run, it also fails if no loopback traffic was seen, which proves the viewer requests were traced.
`tests/test_egress_check.py` pins these rules on recorded strace lines and runs in the normal
test suite on every OS.

### Run it yourself (Linux)

```bash
pip install dist/opennav-*.whl            # into a venv, outside the checkout
scripts/egress/run-isolated.sh out/main -- python scripts/egress/workflows.py out/work --results out/results.json
python scripts/egress/check_egress.py out/main/trace --audit-dir out/main/audit --require-loopback
scripts/egress/run-isolated.sh out/control -- python scripts/egress/control.py out/cwork
python scripts/egress/check_egress.py out/control/trace --audit-dir out/control/audit --expect dns,inet,http
```

This needs `strace`, `util-linux` and `iproute2`, plus either unprivileged user namespaces or
passwordless `sudo`. WSL2 works.

## Guarantees (tested)

With the default provider and a region already installed, these make **no network attempt of
any kind**, including DNS:

- `import opennav` and every submodule; `opennav --help`
- `opennav route`, `sweep`, `batch` (with or without `--group-window`), `isochrone`, and
  `region list | inspect | remove`; `nav.open`, `Region.route`, `Region.geocode` and `Trip.map`
- local geocoding of street addresses: the text you route never leaves the machine
- the `--map` HTML and `Trip.map()` pages. They also carry a CSP that blocks network loads
  when opened.
- `opennav serve`, which listens on 127.0.0.1 only, together with its bundled app in its
  default offline map mode
- building a region's graph from local segments, which happens on the first route after an
  install or an engine update
- the missing-data paths: they print the command to run and never download anything

## Exceptions: network use by design

Each of these uses the network only when you ask for it by name:

| Command or setting | Talks to | Why |
|---|---|---|
| `opennav region download/update NAME`, `opennav data build` | `overturemaps-us-west-2.s3.us-west-2.amazonaws.com` (anonymous HTTPS) | fetch road and address data; the control run shows offline it fails cleanly and leaves nothing behind |
| `--provider google` (`route`, `case run --refresh`) | `routes.googleapis.com` (paid, needs `GOOGLE_MAPS_API_KEY`) | developer tool for capturing ground truth; prints where the request goes first |
| `--provider osrm` | the configured OSRM URL (default `http://localhost:5000`) | developer tool; a non-local URL sends the origin and destination there |
| viewer **Layers / Map → online basemap** | OpenFreeMap or `tile.openstreetmap.org` | opt-in street basemaps, labelled "online"; a reload resets the viewer to offline |
| `opennav serve` without `--no-browser` | none (opens `http://localhost:PORT/` in your browser) | local only, but your browser may do its own lookups |
| `pip install` / building from source | PyPI, and crates.io for the Rust extension | installation, before OpenNav runs |

There is no telemetry, update check or crash reporting.

## Limitations

- CI runs on Linux x86-64 only. The code paths are the same on macOS, Windows and ARM, but the
  check is not run there. The bundled-extension wheels from #97 get the same check only where
  this workflow runs.
- The data is synthetic: a generated 6 × 4.5 km street grid with "Synthetic …" names. It lies
  inside the configured `atlanta` box because the CLI picks a region by coordinates. It shows
  how the code behaves, not how well it routes. Accuracy is covered by the scoring suite and
  #52.
- Developer commands are not exercised: `score`, `calibrate`, `evaluate`, `case run`, and
  `python -m opennav.tiles`. They read stored local files, but this suite does not prove that
  for them.
- The Jupyter notebook path is covered by `tests/test_quickstart.py` (sockets denied in-process),
  not by this OS-level run.
- The headless-Chrome check covers the viewer's compare and isochrone views on a fixture API,
  as in `tests/test_viewer_offline.py`. The real API server is exercised separately over HTTP.
- A clean run proves what these workflows did on this input. It doesn't prove that every input
  or every future code path behaves the same. Rerun the check whenever a workflow changes.
