# Notes & parked ideas

A shared notepad for ideas we want to come back to. Add to it any time.

---

## 1. Harmony AI data analyst (parked 2026-11-03)

**The question:** once every Harmony mine has a system like this one, can we build an AI agent (a
"data analyst") that has access to all the data, answers any question a data analyst would be asked,
and uses these programs to answer and compare results across mines?

**Answer: yes.** Plan when we pick it up:

- **How it works:** a chat box (a dashboard tab or Microsoft Teams) backed by Claude. It answers by
  calling each mine's *verified* calculations (KPIs, bonus analysis, gang detail, simulator, policy
  checks, Audit Pack SQL), so its numbers match the dashboards. Writing its own SQL is only a guarded,
  read-only fallback.
- **What it could answer:** figures and trends, comparisons (sections, gang types, months, mines),
  "why was July high?" drill-downs, simulator what-ifs, policy-vs-system questions, and "show me how
  you got that" (an Audit Pack-style trace).
- **Needed first:**
  1. Every mine's program exposes the same standard measures (bonus, m², R/m², gang counts …) with
     their definitions, so mines can be compared fairly and policy differences are stated.
  2. Harmony IT / legal approval for sending data to the AI (e.g. Claude via AWS Bedrock or Google
     Cloud in an approved region, no data retention, only the figures a question needs).
  3. Access control (who sees which mines / sections) and a log of every question and answer.
  4. A test set of 50–100 real analyst questions with known answers, checked before go-live.
- **Limits:** it can misread a question (so it shows its workings and asks when unclear), and it does
  not replace sign-off on official reports.
- **Effort:** about 2–4 weeks once each mine's system is clean; security approval usually takes longer.
- **To bring when we start:** typical questions people ask, which mines/databases are in scope,
  where Harmony allows it to be hosted, and who may see what.
