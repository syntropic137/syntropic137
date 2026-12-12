# dreamship-gauntlet-closed-loop

One DreamShip rendering-gauntlet gap, carried from a frozen hypothesis to an
ADMIT/HOLD merge-admission verdict in one closed workflow. Source: KMS
`handoffs/20261209-handoff_syn137-gauntlet-and-build-service-integration.md`
(s4B phases, s7 do's and don'ts). Tools are shared with
[container-validate](../container-validate/README.md).

| Gauntlet phase (handoff) | syn phase | Kind | Model | Writes |
|---|---|---|---|---|
| 1 Commit-1 freeze | `freeze` | agent | Opus, <= $4 | `docs/gauntlet/<bead>/{HYPOTHESIS,RUBRIC}.md` as Commit 1; refuses without bead, runtime caller, visible outcome |
| 2 implement | `implement` | agent | Opus, <= $15 | the slice, wired from the named caller |
| 2 bs + 3 capture | `validate` | command, 0 tokens | none | bs clippy native + wasm32 and engine tests (not-tower, <=2 jobs, `syn:<execution>`); before (merge base) and after walkthrough PNG + WebM; `validation.json` |
| 3 clarity veto | `clarity` | agent | Opus, <= $4 | `clarity.json` (`veto`), judged by the frozen rubric only |
| 4 integrate | `integrate` | agent | Opus, <= $10 | merge origin/main (merge commit, never rebase), `pnpm install --frozen-lockfile`, WASM size gate (ratchet never raised) |
| 4 one review | `review` | agent | Codex (cross-model) | `review.json` (`reviews: 1`, approve/block); cannot change code |
| 5 admission | `admit` | command, 0 tokens | none | `admission.json`: ADMIT only with no `refs/hatc/p0-merge-in-flight`, inside the :00/:30 window, and passing validate/clarity/review evidence. Fail-closed. Never merges |

`tests/` checks every rule above through the platform's own
`WorkflowDefinition` (the registration path), plus the tool pins.

## Differences from the handoff, on purpose

- **No tower GPU capture.** Workspaces have no GPU; DreamShip's engine panics on
  a software WebGPU adapter (bead q6j4). The capture is the in-container
  walkthrough of a DreamShip web surface. A GPU capture phase belongs on a
  tower executor pool (pilot design, option B).
- **The clarity veto is a judged before/after comparison, not the blind
  pairwise scorer.** `harness/render-metrics/scene-clarity-winner.ts`
  (PLAN/BITS blinding) needs the bits withheld from the judge, which one
  phase cannot do to itself. Wiring the scorer is the next slice.
- **Admission never merges.** ADMIT hands the change to the merge train.
- **Fable is not routed.** A fixed phase cannot pick a model per gap; a visual
  gap runs on a Fable variant of `implement`.
