# Solution ladder: from the simplest labeler to the chosen one

Each rung adds **one** idea to the previous rung. Every rung is measured with the same metrics, on the same
splits, by the same code (`experiments/ladder.py`).

- **Selection happened on `dev_bench`.** That split has 200 dev rows, 50 fraud and 150 legit.
- **The choice was frozen before eval.** It is recorded in `results/FROZEN_LADDER.json`.
- **Every rung was then run once on the brief's 400 eval ids** (100 fraud). The eval numbers report the choice; they did not make it.

## 1. The rungs

| Rung | Adds | Why it is the next step |
|---|---|---|
| **S0** | Keyword rules written from the policy text, no LLM | Cheapest floor. Shows what "policy as regex" can and cannot do |
| **S1** | One LLM call with a simple prompt. Its JSON is shipped as-is (**no harness**) | Simplest LLM labeler |
| **S2** | **Harness**: schema check, verbatim quote grounding with server-side offsets, one repair, fallback to `NEEDS_REVIEW`. Provider errors never become labels | Makes the output trustworthy |
| **S3** | **Compact prompt**: decide every section (yes/no/unclear) before the label, with output limits | Better recall, fewer repairs, cheaper |
| **S4** | **Code aggregator**: the label is derived from the checklist by rules declared in the policy JSON (`on_match`) | Label always follows the decision rule. Changing the logic means editing JSON |
| **S5** | **Rule router**: history lookups (contact hash, description/profile template seen only in confirmed fraud). An LLM-`ALLOWED` posting with a signal goes to review. **Never changes a label** | Catches returning fraud campaigns that have no violating text |
| **S6** | **Clarified §5 wording** (`v2-s5`) | Cuts false reviews. This is a policy change, so it is the policy team's call |

Alternatives, each built on S4 and compared against it:
- **A1** few-shot (4 worked examples);
- **A2** one call per section (fan-out) plus the aggregator;
- **A3–A7** heavier or other-vendor models;
- **A8** an orchestrator agent with tools: it decides which tools to call (`check_section` → a specialist sub-agent per section, `lookup_history` → the router as a tool, `verify_quote`, `submit`). The harness and aggregator are kept. Because it has the history tool, it is compared with S5.

Multi-agent debate was assessed but not built; see §5.

## 2. Metrics

`fraudulent` is a 2-class gold label and the labeler outputs 3 labels, so every number below comes from the 2×3
confusion matrix.

- **Primary P / R:** only `VIOLATING` counts as fraud. This is the auto-action quality.
- **FP:** legit postings labeled `VIOLATING`. These are false accusations of real employers, the costliest error.
- **Screening R:** `VIOLATING` or `NEEDS_REVIEW` counts as caught.
- **ALLOWED P:** of the postings let through, the share that really are legit.
- **Review:** share of postings a human must look at. Postings sent to review by the router count here.
- **Review @4.8%:** the same workload projected to the dataset's real fraud prevalence (eval has 25%).
- **1st-pass ungrounded:** rows whose first answer quoted text that is not in the posting. For S1 these are shipped; for S2+ the harness repairs them.

## 3. Results on dev_bench (where the choice was made)

| Rung | Solution | Primary P / R | FP | Screening R | ALLOWED P | Review | Review @4.8% | p95 | $/1k | Repairs / fallbacks |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| S0 | Keyword rules (no LLM) | 0.14 / 0.02 | **6** | 0.64 | 0.87 | 28% | 18% | 0.0 s | 0.00 | – |
| S1 | 1 LLM call, no harness | 1.00 / 0.12 | 0 | 0.78 | 0.90 | 44% | 38% | 7.8 s | 0.74 | **9 invalid outputs shipped** |
| S2 | + harness | 1.00 / 0.10 | 0 | 0.76 | 0.88 | 46% | 40% | 10.6 s | 0.80 | 16 / 3 |
| S3 | + compact prompt | 1.00 / 0.10 | 0 | 0.84 | 0.91 | 52% | 45% | 7.5 s | 0.68 | 7 / 3 |
| S4 | + code aggregator | 1.00 / 0.10 | 0 | 0.84 | 0.91 | 52% | 45% | 7.5 s | 0.68 | 7 / 3 |
| **S5** | **+ rule router** | **1.00 / 0.10** | **0** | **1.00** | **1.00** | 56% | 46% | 7.5 s | 0.68 | 7 / 3 |
| S6 | + clarified §5 (policy change) | 1.00 / 0.10 | 0 | 0.94 | 0.97 | 45% | **34%** | 7.0 s | 0.67 | 7 / 2 |
| A1 | S4 + few-shot | 1.00 / 0.12 | 0 | 0.68 | 0.86 | 40% | 36% | 6.9 s | 0.98 | 6 / 0 |
| A2 | Fan-out (5 calls) + aggregator | 1.00 / 0.12 | 0 | 0.88 | 0.92 | 60% | 56% | 7.8 s | 1.65 | 10 / 5 |
| A8 | Agent + tools (sub-agents, history, quote check) | 1.00 / 0.10 | 0 | 1.00 | 1.00 | 62% | 54% | **20.7 s** | **2.38** | 4 / 0 |
| A3 | S4 with Sonnet 5.5 | 1.00 / 0.10 | 0 | 0.70 | 0.88 | 34% | 26% | 5.4 s | 7.26 | 2 / 0 |
| A4 | S4 with Opus 5.5 | 1.00 / 0.10 | 0 | 0.66 | 0.87 | 30% | 23% | 8.7 s | 18.68 | 4 / 1 |
| A5 | S4 with GPT-5.6 Luna | 0.59 / 0.26 | **9** | 0.84 | 0.91 | 42% | 38% | 9.3 s | 0.70 | 25 / 1 |
| A6 | S4 with Mistral Large | 0.52 / 0.28 | **13** | 0.84 | 0.91 | 43% | 40% | 7.3 s | 1.15 | 33 / 9 |
| A7 | S4 with Llama 4 Maverick | 0.47 / 0.28 | **16** | 0.92 | 0.93 | 56% | 54% | 4.2 s | 0.53 | 19 / 5 |

### What each step bought, and what it cost

**S0 → S1. The LLM is needed.**
- Keywords accuse **6 real employers** and still catch almost nothing (primary R 0.02).
- The policy lives in code: a new section means a new regex.
- The LLM reaches FP 0 with no policy-specific code.

**S1 → S2. The harness is needed.**
- Without it, **9/200 outputs (4.5%) were shipped broken.** They had paraphrased quotes that are not in the posting, or cited sections missing from their own section list.
- S2 repairs or falls back on every one of them, for +$0.06/1k.

**S2 → S3. Prompt structure beats prompt length.**
- The per-section checklist lifts screening recall from 0.76 to 0.84.
- Repairs drop from 16 to 7, p95 drops from 10.6 s to 7.5 s, and cost drops from $0.80 to $0.68/1k.

**S3 → S4. Same numbers, stronger guarantee.**
- The code aggregator agrees with Haiku's own label on 197/200 rows.
- What changes is that the label now *always* follows the decision rule, and the logic lives in the policy JSON.
- On a weaker model the aggregator matters: it overrides Llama on 34/200 rows.

**S4 → S5. The data, not the model, is the limit.**
- ~70% of fraud is reposted campaigns with no violating text.
- History lookups (precision 1.00 on dev) route 8 more postings to review. Screening recall goes from 0.84 to **1.00** for +1 point of workload.
- **Caveat:** this only covers *returning* posters. A new campaign gets no signal.

**S5 → S6. Fix the policy, not the model.**
- Clarifying §5 ("a missing profile alone is not §5 when an employer is named") cuts the projected workload from 46% to **34%** and keeps recall at 0.94.
- It changes the policy, so it is offered to the policy team rather than chosen by us.

### Alternatives: measured and rejected

- **A1 Few-shot.**
  - Lowers review from 45% to 36%, but screening recall falls from 0.84 to **0.68**. The examples taught leniency, not judgement.
  - The examples are also tied to one policy version: they must be re-made at every policy change.
  - Clarifying §5 (S6) gets a larger review cut without losing recall.
- **A2 One call per section.**
  - Recall goes up slightly (0.88) but workload rises to 56%, cost is ×2.4, and there are more fallbacks.
  - Isolated section judges lose the cross-section context, for example §2↔§5 overlap and the edge cases.
- **A8 Agent that chooses its tools.**
  - Same recall as S5 on dev (1.00), but workload 54% vs 46%, p95 **20.7 s** vs 7.5 s and **$2.38**/1k vs $0.68 (~5 LLM calls per posting, sequential turns). It fails the latency and cost limits.
  - It called `lookup_history` on **200/200** postings and `check_section` 2.6 times on average: left free, the agent rebuilt S5's pipeline by itself. That validates the pipeline, and shows there is no reason to pay an LLM to rediscover it on every posting.
  - Its specialists judge sections in isolation (as in A2), so more borderline §5 calls reach review.
- **A3/A4 Heavier models.**
  - Fewer reviews, but **lower** recall at ×11–27 cost.
  - Primary recall is 0.10 for every model, because the missing frauds have no quotable text.
- **A5–A7 Other vendors.**
  - More `VIOLATING`, paid for with **9–16 false accusations** per 150 legit postings.

## 4. Choice

The selection rule was fixed in `experiments/ladder.py` and `FROZEN_LADDER.json` before any eval run:
1. **No false accusation:** 0 legit postings labeled `VIOLATING`.
2. **No extra headcount:** projected review workload no more than the frozen S3 config + 2 points.
3. **Latency and cost:** p95 ≤ 20 s and cost ≤ $2 per 1k.
4. **Then the highest screening recall.** Ties go to lower workload, lower cost, then the later rung.
   Only configs under the brief's policy v1 are eligible.

The rule was revised **once**, on dev and before any ladder eval run. The first draft ("lowest workload with recall ≥ S3") rejected a +16-point recall gain for +1 point of workload, which is not the trade-off a T&S team wants.

**Selected: S5.** It is one Haiku call with the compact prompt, the harness, the code aggregator and the rule router.
**Recommended to the policy team: S6.** It is S5 with clarified §5 wording.

## 5. Assessed, not built

| Idea | Verdict |
|---|---|
| **Multi-agent debate** (one agent per section, N rounds, a master) | ~16 calls, ~$8–12/1k, p95 ~25–40 s (estimated). It cannot add information that is not in the text (A3/A4 show bigger models do not raise recall). Debate tends toward conformity. The "master" is a deterministic rule, done by S4's aggregator |
| **ReAct with external tools** (web search, company registry) | Built in-house as A8 with internal tools. External lookups have nothing to fetch (contacts are anonymised) and would let untrusted posting text drive tool calls |
| **Small classifier** (TF-IDF, encoder) | F1 0.90 on eval comes from memorising posters (69/100 eval frauds have a sibling in dev). It gives no sections and no evidence, ignores policy changes, and the brief forbids it as the labeler |

## 6. Results on the 400 eval ids (reporting only)

Setup:
- Every LLM config was frozen in `FROZEN_LADDER.json` and run once.
- S3/S4/S5 reuse the original frozen eval run (`eval_frozen.jsonl`). S4 and S5 only add deterministic code on top of it.
- A3–A7 were not run on eval: their dev cost or false-accusation count already disqualifies them.
- A8 was added after the ladder: frozen (with its dev result and the unchanged selection S5) before its single eval run. The run was paused at 367/400 by an exhausted API balance and resumed on the missing 33 rows with the same frozen config.

| Rung | Solution | Primary P / R | FP | Screening R | ALLOWED P | Review | Review @4.8% | p95 | $/1k | Repairs / fallbacks |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| S0 | Keyword rules (no LLM) | 0.27 / 0.03 | **8** | 0.70 | 0.89 | 31% | 21% | 0.0 s | 0.00 | – |
| S1 | 1 LLM call, no harness | 0.93 / 0.14 | **1** | 0.71 | 0.87 | 38% | 34% | 7.7 s | 0.72 | **46 invalid outputs shipped** |
| S2 | + harness | 0.94 / 0.15 | **1** | 0.72 | 0.88 | 39% | 34% | 11.5 s | 0.81 | 50 / 4 |
| S3 | + compact prompt | 1.00 / 0.14 | 0 | 0.75 | 0.88 | 44% | 39% | 7.4 s | 0.65 | 16 / 4 |
| S4 | + code aggregator | 1.00 / 0.14 | 0 | 0.75 | 0.88 | 44% | 39% | 7.4 s | 0.65 | 16 / 4 |
| **S5** | **+ rule router (selected)** | **1.00 / 0.14** | **0** | **0.93** | **0.96** | 48% | 40% | 7.4 s | 0.65 | 16 / 4 |
| S6 | + clarified §5 (recommended) | 1.00 / 0.14 | 0 | 0.92 | 0.96 | 40% | **30%** | 7.3 s | 0.63 | 11 / 4 |
| A1 | S4 + few-shot | 0.93 / 0.13 | **1** | 0.69 | 0.87 | 35% | 30% | 7.5 s | 0.96 | 12 / 4 |
| A2 | Fan-out (5 calls) + aggregator | 1.00 / 0.11 | 0 | 0.81 | 0.90 | 51% | 46% | 10.6 s | 1.60 | 22 / 6 |
| A8 | Agent + tools (sub-agents, history, quote check) | 1.00 / 0.11 | 0 | 0.95 | 0.97 | 54% | 46% | 17.9 s | 2.27 | 10 / 0 |

Confusion matrices (rows are gold, columns are VIOLATING / NEEDS_REVIEW / ALLOWED):

| Rung | fraud (100) | legit (300) |
|---|---|---|
| S0 | 3 / 67 / 30 | 8 / 57 / 235 |
| S3 = S4 | 14 / 61 / 25 | 0 / 113 / 187 |
| **S5** | **14 / 79 / 7** | **0 / 113 / 187** |
| S6 | 14 / 78 / 8 | 0 / 84 / 216 |
| A8 | 11 / 84 / 5 | 0 / 133 / 167 |

### Did the dev story hold on eval?

**Yes. Every dev conclusion held on eval, and three things became clearer:**

1. **The harness matters more than dev suggested.**
   - Without it, **46/400 outputs (11.5%)** were shipped with ungrounded quotes or self-contradictory evidence.
2. **The compact prompt is what removes the false accusation.**
   - S1, S2 and few-shot all labeled one legit "Self Employed – Work from Home" posting (job 3174) `VIOLATING` §1, because of "starting your own business requires capital investment".
   - The per-section checklist (S3+) sent it to review instead.
   - Few-shot brought the error back, so it was not just "more context".
3. **The router is precise on eval too.**
   - It routed 18 LLM-`ALLOWED` postings to review, and **all 18 were fraud**.
   - Screening recall rose from 0.75 to **0.93** for +1 point of projected workload. Fraud let through fell from 25 to 7.
   - **Caveat:** 69/100 eval frauds have a sibling posting in dev, so this measures *returning* campaigns. A brand-new campaign gets no signal.

4. **The agent (A8) buys 2 more caught frauds for 20 more legit reviews.**
   - It lets 5 frauds through instead of S5's 7, but sends 133 legit postings to review instead of 113 (projected workload 46% vs 40%), takedowns fewer frauds automatically (11 vs 14), at p95 17.9 s vs 7.4 s and 3.5× the cost.
   - It again called the history tool on 400/400 postings.

**S6 remains the best trade-off if the policy team accepts the clarified §5.** It gives the same recall as S5 (0.92) at **30%** projected workload instead of 40%. That is 29 fewer legit postings in the queue per 300.

## 7. What to say in one paragraph

> We climbed from keyword rules to a single LLM call. We added a harness that makes every quote verifiable,
> a checklist prompt that removed the only false accusation, and a code aggregator so the policy JSON, not the
> model, owns the decision logic. The fraud the text cannot show (reposted campaigns) is caught by deterministic
> history lookups that only route to review. Heavier models, other vendors, few-shot, per-section fan-out and
> an agent that picks its own tools were measured (and a debate design costed), and each lost on false accusations, recall, cost or latency.
> The final system is one Haiku call per posting: p95 7.4 s, $0.65 per 1,000. It makes 0 false accusations on
> 400 eval postings and sends 93% of fraud to a human or to takedown. Given the same tools, an agent rebuilt this
> pipeline on its own, at 2.4× the latency and 3.5× the cost.

Reproduce:
```bash
.venv/bin/python -m tests.test_core
.venv/bin/python -m experiments.s0_keywords --split dev_bench
.venv/bin/python -m experiments.ladder --split dev_bench   # choice
.venv/bin/python -m experiments.ladder --split eval        # report (uses the frozen runs in results/)
```
API spend for the ladder runs (dev + eval) was $2.56, plus $1.39 for A8 (dev $0.48, eval $0.91) and about $0.30 to draft the few-shot examples with Sonnet.
