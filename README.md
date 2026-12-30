<h1 align="center">Cosmogenesis</h1>

<p align="center">Cosmogenesis is the first general-purpose agent harness in which <strong>a swarm can emerge naturally from a single loop</strong>, driven solely by changes in the environment and the state of independent exploration&mdash;no agent has to assemble a team.</p>

<p align="center">
  <a href="https://raw.githubusercontent.com/qianli-wang/Cosmogenesis/main/assets/cosmogenesis.mp4" title="Download the film with sound"><img src="assets/cosmogenesis.png" width="54%" alt="Cosmogenesis poster with a golden ring and a fleet of spacecraft above Earth"></a>
  <a href="https://raw.githubusercontent.com/qianli-wang/Cosmogenesis/main/assets/cosmogenesis.mp4" title="Download the film with sound"><img src="assets/cosmogenesis-preview.webp" width="43.2%" alt="Animated preview showing how agents find a new route to Earth after the Moon blocks a signal"></a>
</p>

<p align="center">
  <strong><a href="https://raw.githubusercontent.com/qianli-wang/Cosmogenesis/main/assets/cosmogenesis.mp4">Download video with sound (MP4, 1:30)</a></strong>
  &nbsp; &middot; &nbsp;
  <a href="https://raw.githubusercontent.com/qianli-wang/Cosmogenesis/main/assets/cosmogenesis.png">Full-size poster</a>
  &nbsp; &middot; &nbsp;
  <a href="#quick-start">Quick start</a>
</p>

Cosmogenesis is a general-purpose agent harness that revisits conclusions when the evidence behind them changes. Each interaction starts with a goal, one Pi loop, and a SQLite database. Every loop has the same capabilities. The runtime uses local rules to decide when to reuse prior work, request an independent review, or leave a conclusion alone.

For example, if a report corrects one figure, the runtime can flag conclusions that relied on that figure and preserve unrelated work. A loop can reuse a calculation if its inputs are still valid. If the correction undermines the calculation, a new loop can examine the evidence independently.

## Quick start

Install Python 3.12 or later, `uv`, and the Pi CLI. Make sure `pi` is on your `PATH`, or set `EMERGENT_PI_BINARY` to the executable path.

Configure the model in your environment before starting a run.

| Variable | Purpose |
| --- | --- |
| `EMERGENT_BASE_URL` | Required. The model provider's API endpoint. |
| `EMERGENT_API_KEY` | A single API key. For multiple keys, set `EMERGENT_API_KEYS` to a comma-separated list instead. |
| `EMERGENT_MODEL` | Model name. Defaults to `deepseek-flash`. |

Save a UTF-8 report as `materials/report.md` and create `materials/manifest.json` with the following contents. File paths in the manifest are relative to the manifest's directory.

```json
{
  "materials": [
    {
      "id": "report",
      "version": "v1",
      "path": "report.md",
      "change_kind": "original",
      "affects": ["root"]
    }
  ]
}
```

Run this command from the repository root.

```bash
uv run emergent run \
  --goal "Check the report's conclusions against the evidence and explain your findings" \
  --constraint "Cite each source and state when each conclusion applies" \
  --workspace ./materials \
  --material-manifest ./materials/manifest.json
```

The runtime registers the original report without starting a separate review. If the report changes during the run, update the file and its manifest entry. For example, set `version` to `v2` and `change_kind` to `correction`. The `affects` field identifies the judgments to revisit.

To resume an interaction, replace `INTERACTION_ID` with the directory name under `emergent-records/`. Use the same records directory and pass the manifest again to keep polling for changes.

```bash
uv run emergent run --resume INTERACTION_ID \
  --workspace ./materials \
  --material-manifest ./materials/manifest.json
```

## How loops coordinate

Loops share results and cite one another's work. Any loop can deliver a final answer. The first loop has no special authority, and the runtime assigns no fixed roles. A single loop can follow a ReAct cycle, several loops can work independently as a swarm, or an interaction can stay open for new evidence.

| Event | Runtime response |
| --- | --- |
| A duplicate arrives or a change needs no review | Record the event and skip another model call. |
| A running loop can handle the change | Deliver the new material on its next normal activation. |
| A paused loop has useful intermediate work | Resume it under the same ID if reuse saves work after review costs. |
| No suitable context exists | Start a new Pi loop if resources permit. |
| A loop builds on another loop's result | Record the contribution without automatically waking the author. |

Waiting and paused loops release their execution slots. If no loop is ready, the runtime can wait for new material until the idle timeout expires. A single event can require no action while the interaction remains open.

### Independent exploration

One independent probe has a budget of **Q**, which defaults to 4,000 weighted cost units. The default interaction budget is **16Q**. When a loop spends **4Q** working alone, the runtime can launch a probe if at least **2Q** remains. Adopting another loop's work or triggering a probe resets the solo cost counter.

New evidence can trigger an independent review before the loop reaches **4Q**. Both paths respect the total budget, the limit on new loops, and the concurrency limit.

### What the runtime tracks

- **Results.** The store keeps each conclusion, its supporting material versions, its scope, and its citations. Corrections, retractions, and conflicts can change a result's validity while preserving earlier versions.
- **Review opportunities.** The runtime checks whether a change could affect a conclusion, its scope, confidence, or an open evidence gap. It processes each judgment and change pair once.
- **Reusable context.** A workpaper records intermediate results and their dependencies. The runtime estimates how much valid work remains reusable after subtracting the cost of review and unfinished work. Authorship, start order, and citation counts carry no extra weight.

## Components

| Module | Responsibility |
| --- | --- |
| [runtime.py](emergent/runtime.py) | Loop lifecycle, resource limits, wakeups, and final validation |
| [store.py](emergent/store.py) | SQLite transactions, recovery, events, and memory |
| [materials.py](emergent/materials.py) | Material versions, invalidation, review opportunities, and context selection |
| [evidence.py](emergent/evidence.py) | Change classification and estimates of work saved by reuse |
| [reactions.py](emergent/reactions.py) | Apply reactions and track whether each action has already run |
| [context.py](emergent/context.py) | Limit context size and isolate independent reviews |
| [pi_loop.py](emergent/pi_loop.py) | Pi CLI integration, usage accounting, session recovery, and process termination |
| [emergent_compaction.ts](emergent/pi/emergent_compaction.ts) | Structured context compaction and usage reporting during a session |
| [memory.py](emergent/memory.py) | Incremental updates to long-term memory after each interaction |
| [offline.py](emergent/offline.py) | Poll local manifests for changes |

## Storage and recovery

SQLite is the source of truth. By default, `emergent-records/emergent.db` stores interactions, loops, runs, results, evidence dependencies, workpapers, gaps, material changes, review opportunities, reactions, events, and memories. Use `--records` to choose a different directory.

Each interaction has its own export directory. The runtime can regenerate `state.json`, `events.json`, `result.json`, `memory.json`, and `MEMORY.md` from SQLite. Large raw outputs stay in separate files.
