# Attaching a debugger

<!-- quillet -->

`up --development` runs `skaffold dev`, which forwards exactly the ports listed under
`portForward` in the `dev` profile of `skaffold.yaml` — nothing is discovered automatically. Each
forwarded port matches an attach configuration in `.vscode/launch.json`, so a component whose
listener moves needs both lists edited.

| Component | Port | Listener declared in |
| --------- | ---- | -------------------- |
| api | 4401 | `charts/values-development.yaml` (`api.command`) |
| worker | 5500 | `charts/values-development.yaml` (`worker.command`) |
| reaper | 5501 | `charts/values-development.yaml` (`reaper.command`) |
| persister | 5502 | `charts/values-development.yaml` (`persister.command`) |
| beat | 5503 | `charts/values-development.yaml` (`beat.command`) |
| crawler | 6601 | `backend/crawler/Dockerfile` (dev stage `CMD`) |

The images declare a listener too — `backend/api/Dockerfile`'s dev stage `CMD` for api — but the
development profile's `command` supersedes it wherever `charts/values-development.yaml` sets one.
`.vscode/launch.json` also carries an attach configuration nothing currently forwards, so an entry
there is not by itself evidence that a listener exists.

## When a debugger will not attach

- **`localPort` is a request, not a reservation.** If anything already holds the port — a leftover
  `kubectl port-forward` is the usual culprit — skaffold forwards on the next free one and says so.
  Read its `Port forwarding ... -> 127.0.0.1:<port>` lines.
- **Only one pod per workload is forwarded.** Scale a component past one replica and the other
  replicas have no forward at all.

A pod paused on a breakpoint would normally be restarted by its probes;
`charts/values-debug-probes.yaml` prevents that, and `--development` applies it automatically.
