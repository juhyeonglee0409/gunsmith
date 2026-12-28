# Gunsmith roadmap

Updated 28 December 2026 · [Try Core](README.md#try-the-source-checkout) · [First-use review](https://github.com/juhyeonglee0409/gunsmith/milestone/1)

**How do you know you collected the right records?** Suppose a catalog
returns 100 rows. `sku-042` appears twice and `sku-073` is missing.
Counting rows gives the expected total. Comparing IDs catches the error.

You can [run that comparison](README.md#check-the-files-yourself) with Core
today. The next questions are how to define the job in the first place and
what evidence would show that the result covers the intended catalog.

## Available today

[Core 0.2.0a4](https://github.com/juhyeonglee0409/gunsmith/tree/1d894ff6d6b8ed02bc680161f2d7b2126a9b286f)
is available from source. You define the job and request limits. Core saves
progress and writes results to your project. You choose what to retain.
The included local demo retries page seven and recovers 100 distinct IDs
in 11 requests.

The [verification record](docs/verification.md) covers macOS and Linux.
The base install on Apple silicon is the verified alpha path. Linux and
the optional web connector are experimental. PyPI distribution has no
scheduled date.

## Review calendar

These dates are review targets. Only Core is public. Release dates for
other tools depend on the results of these reviews.

| When | What we will review | Possible outcome |
|---|---|---|
| 30 Dec 2026 | First 48 hours | Check installation, links and support channels. Prioritize reproducible problems. |
| 11 Jan 2027 | First runs | Summarize where people stopped, what they needed help with and how they interpreted the retry. |
| [27 Jan 2027](https://github.com/juhyeonglee0409/gunsmith/issues/2) | First follow-up decision | Choose Charles or Susan for evaluation, improve Core first or defer the choice. |
| February 2027 | Alpha readiness | If we select a candidate, test it against a specific Core version and decide whether to publish an alpha. |
| March 2027 | Job design and coverage | Revisit any unmet need and test which evidence Susan would need from Pearson. |
| Q2 2027 | Storage and compatibility | Assess Pearson and Arthur separately. A small migration example may cover the legacy use case. |
| Open | Bridge and Hosea | Keep changes under human control. Neither has a target release date. |

## What would change for users?

We have yet to verify the internal tools against the public alpha. Each
proposed connection is optional. A project with a known job can continue
to use Core directly.

```text
Available today
  Your job → Core → your results

Connections under consideration
  Charles draft → your review → Core
  Older job → Arthur conversion → your review → Core
  Eligible results → Pearson archive → Susan review
```

### Charles · Define a job

For an unfamiliar catalog, which rows represent products? Which field
identifies each product? Charles investigates a source. An internal
experiment tested a handoff on a synthetic list.

**Proposed test.** Give Charles an unfamiliar local example. Inspect a
draft that identifies the rows, fields, limits and stopping rule. Compare
it with known records. The user decides whether to run the job.

### Susan · Assess coverage

The [optional web example](docs/catalog.md#what-if-a-field-is-missing)
already distinguishes a missing field from a verified empty list. Susan
would address a wider question. Did the run cover the population the
user originally asked for?

**Proposed test.** Omit one expected item and include one valid exclusion.
Explain why one item is unresolved and the other can be excluded.
The internal check reads a Pearson receipt and the observed results.
It can also check the original criteria when available. Direct review of
Core output is a proposal. We need to establish which conclusions require
a retained history.

### Pearson · Preserve eligible evidence

Pearson keeps a history of evidence that can be retained. A project owns
its working data, deletion policy and Core recovery state.

**Proposed test.** Trace a result to its source and version, verify the
stored copy and exclude material subject to deletion before writing.
Recovery must still work without an archive.

### Arthur · Bring an older job forward

Arthur runs older collection instructions. The question for public use is
whether a small compatibility tool would help people move existing jobs
to Core.

**Proposed test.** Translate a supported example while preserving its IDs,
permissions and limits. Stop before sending any requests when an instruction
cannot be represented safely.

### Bridge and Hosea · Review a change

Bridge previews a change and checks that it matches the exact proposal
a person approved. A changed proposal would need a fresh decision.
Hosea describes how people coordinate the review. There is no standalone
Hosea package planned.

## How we choose

- Address installation problems, incorrect recovery or missing records first.
- Favor **Charles** if users repeatedly get stuck defining the job.
- Favor **Susan** if users can run the job but cannot tell what the results prove.
- If reports are sparse, improve the examples and keep the choice open.

Before proposing another public alpha, we want a clean installation,
a documented Core version, a reproducible example, a failure case and
tests on the stated platforms. Each candidate also needs a review of
redistribution rights and sensitive data. Source and package publication
are separate decisions.

[Share a first run](https://github.com/juhyeonglee0409/gunsmith/issues/1)
using only the synthetic catalog, or follow the
[maintainer decision](https://github.com/juhyeonglee0409/gunsmith/issues/2).
Keep real targets and logs private. Use the [security policy](SECURITY.md)
for sensitive reports.
