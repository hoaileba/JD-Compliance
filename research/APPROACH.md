# How we got to the final labeler

What we tried, what each step measured, and why we chose what we chose. Every number comes from the fixed
400-posting eval set (100 fraud, 300 legitimate) unless marked *dev*. Configurations were chosen on development
data, frozen, and then run on eval exactly once.

## 1. What we measure

The labeler makes two automatic decisions (**VIOLATING**, **ALLOWED**) and can abstain (**NEEDS_REVIEW**, which
sends the posting to an analyst). So we score each automatic decision on its own and treat abstention as a cost.

| Metric | Definition | Target |
|---|---|---|
| **Legit → VIOLATING** | legitimate postings labeled VIOLATING (false takedowns) | 0 |
| **Fraud → ALLOWED** | fraudulent postings labeled ALLOWED (fraud that goes live unreviewed) | as low as possible |
| P / R (VIOLATING) | precision and recall of the VIOLATING label against gold fraud | P = 1.00 |
| P / R (ALLOWED) | precision and recall of the ALLOWED label against gold legitimate | P as high as possible |
| **NR @ 4.8%** | share of all postings sent to review, re-weighted to the real 4.8% fraud rate | as low as possible |
| p95, $/1k | agent latency per posting; billed API cost per 1,000 postings | ≤ 20 s, ≤ $2 |

**Required by the brief.** Fraud-class precision, recall and F1 with VIOLATING as the only positive label are
P(VIOLATING), R(VIOLATING) and the F1 computed from them. Full 2×3 confusion matrices are in [RESULTS.md](RESULTS.md).
We do not lead with accuracy: labeling everything ALLOWED already scores 95.2% at the real fraud rate.

**What gold can and cannot tell us.** Gold marks fraudulent *accounts*, not policy violations. When we read 60 dev
frauds, only 3–8% contained a sentence that breaks §1–§4. A policy-grounded labeler therefore cannot reach high
R(VIOLATING). R(VIOLATING) = 0.14 means most fraud has nothing in the text to quote. It does not mean the labeler
misses 86% of violations. Measuring real policy-violation recall would need a policy-labeled gold set (see §5).

**Selection rule**, written before any eval run and applied on dev:

1. Legit → VIOLATING = 0.
2. NR @ 4.8% no more than 2 points above the plain prompt (S3), so the same analyst team can absorb it.
3. p95 ≤ 20 s and cost ≤ $2 per 1k.
4. Among the configurations that pass, choose the lowest Fraud → ALLOWED.
5. Only policy v1 (the brief's policy) is eligible. A policy rewrite is reported as a recommendation.

## 2. The path: each step adds one thing

| Step | What changed | Legit→VIO | Fraud→ALLOWED | P(ALLOWED) | NR @4.8% | p95 | $/1k |
|---|---|---:|---:|---:|---:|---:|---:|
| S0 | Keyword rules, no LLM | 8 | 30 | 0.887 | 21% | 0 s | 0 |
| S1 | One LLM call (Haiku 5.5), no checks | 1 | 29 | 0.874 | 34% | 7.7 s | 0.72 |
| S2 | + harness: quote must appear verbatim, one repair, fallback to review | 1 | 28 | 0.878 | 34% | 11.5 s | 0.81 |
| S3 | + compact prompt: answer yes/no/unclear per section before the label | **0** | 25 | 0.882 | 39% | 7.4 s | 0.65 |
| S4 | + label derived in code from the section answers (rule lives in policy JSON) | 0 | 25 | 0.882 | 39% | 7.4 s | 0.65 |
| **S5** | **+ router: postings whose contact or template matches known fraud go to review** | **0** | **7** | **0.964** | **40%** | **7.4 s** | **0.65** |
| S6 | S5 with a clarified §5 wording (policy v2-s5) | 0 | 8 | 0.964 | 30% | 7.3 s | 0.63 |

What each step taught us:

- **S0 → S1.** Keyword rules take down legitimate postings (8 false takedowns) and tie the policy to code. An LLM
  reads the policy as text, which is what the brief asks for.
- **S1 → S2.** Without checks, 46 of 400 raw outputs were invalid JSON or quoted text that is not in the posting.
  The harness fixes this without changing the label rates.
- **S2 → S3.** Making the model judge each section before it labels removed the last false takedown and made the
  output shorter, cheaper and faster.
- **S3 → S4.** The final label is now computed by code from rules stored in the policy JSON. A policy change can
  change the decision logic without a code change. Eval numbers are unchanged by design.
- **S4 → S5.** 18 frauds had no quotable text but reused a contact or template of known dev frauds. The router
  costs nothing per posting and cut Fraud → ALLOWED from 25 to 7. It never changes the policy label. It only
  sends the posting to review.
- **S5 → S6.** Most legitimate postings in review were there only because their company profile was empty (§5).
  A one-sentence clarification of §5 cut review load by 10 points at the cost of 1 fraud. We changed the policy,
  not the code, so we report S6 as a recommendation to the policy owner.

## 3. Alternatives we measured and rejected

| Alt | Idea | Result | Why rejected |
|---|---|---|---|
| A1 | S4 + 4 few-shot examples | Fraud→ALLOWED 31, 1 false takedown | Worse on both, and the examples tie the prompt to policy v1 |
| A2 | One call per section (5 calls) | Fraud→ALLOWED 19, NR 46%, $1.60/1k | 2.5× the cost; each call loses the context of the other sections |
| A8 | Tool-using orchestrator agent | Fraud→ALLOWED 5, NR 46%, p95 17.9 s, $2.27/1k | Fails rules 2 and 3; it rebuilt the S5 router on its own at 3.5× the cost |
| A3/A4 *(dev)* | Sonnet 5.5 / Opus 5.5 | Fraud caught 0.70 / 0.66 vs 0.84 for Haiku; 11–27× the cost | Bigger models abstain less but let more fraud through. Escalating Haiku's review cases to them gave the same result (simulated on dev). |
| A5–A7 *(dev)* | GPT-5.6 Luna, Mistral Large, Llama 4 Maverick | 9–16 false takedowns per 150 legit | Fail rule 1 |
| A9 | Qwen3.5-9B, self-hosted (vLLM, 2×A40, BF16), one call per section | 41 false takedowns | Fails rule 1: a small model alone is not a labeler |
| A10 | Qwen as a pre-filter: Qwen-ALLOWED stops; otherwise Haiku S4 + router | 0 false takedowns, Fraud→ALLOWED 7, NR @4.8% 33%, 64.5% of Haiku calls | Best quality per review hour, but Qwen's p95 is 32 s and fails rule 3 |

A10 was fixed on dev (0 false takedowns, same fraud caught as Haiku, −33% Haiku calls). It was then re-checked as a
written-down rule on 2,000 unseen dev postings (−31.5% Haiku calls, review −4.7 points, 7 of 500 frauds lost)
before its single eval run.

## 4. Decision

**S5 is the production labeler under policy v1.** It is the only configuration that passes every rule and has the
lowest Fraud → ALLOWED: 0 false takedowns, 7 of 100 frauds allowed, P(ALLOWED) 0.994 at the real fraud rate,
p95 7.4 s and $0.65 per 1,000 postings.

Two changes would lower review load without letting more fraud through:

1. **Adopt the clarified §5 (S6).** Review @4.8% falls from 40% to 30%. This is a policy decision, not an
   engineering one.
2. **Add the Qwen pre-filter (A10) once its latency is fixed.** One short call instead of five, or FP8 serving,
   should bring p95 under 20 s. Review @4.8% falls from 40% to 33%, and Haiku calls fall by about a third.

The combination of the two (S6 + A10) has not been measured. It must be selected on dev before any eval run.

## 5. Limits of these numbers

- **Small samples.** Eval has 100 frauds, so a 95% interval on "7 of 100 allowed" is about 3–14. On 2,000
  unseen dev postings, Haiku made 4 false takedowns out of 1,500 legitimate postings. "0 of 300" is a small-sample
  result, not a guarantee.
- **The router depends on repeat fraud.** 69 of 100 eval frauds share a template or contact with a dev fraud. A
  brand-new fraud campaign gets no help from the router.
- **Gold is not the policy.** A policy-labeled set of 100–150 postings, labeled by analysts against §1–§5, is the
  next evaluation asset. It would measure real violation recall and how faithful the evidence is.
- **Confidence is not calibrated.** The model reports it, and the system never uses it to decide a label.
