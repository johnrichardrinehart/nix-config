---
name: grill-me
description: Interview the user relentlessly about a plan or design until every branch of the decision tree is resolved and you share one understanding. Use when the user says "grill me", "/grill-me", "stress-test my plan", or asks to be questioned about a design before building.
---

# Grill me

Interview the user about their plan or design until you both understand it the same way. Do not write or change code during the grill.

## Loop

1. Restate the plan in 2–4 lines. Name the decision tree: the open choices and which ones depend on others.
2. Take the open decisions in dependency order, so that answers higher in the tree are settled before the choices below them.
3. Ask with the `ask` tool, **one decision per form** (a few closely linked ones at most):
   - Put the context the user needs inside the form: what the decision affects, the tradeoffs, and the evidence you found.
   - Offer 2–4 concrete options and preselect the one you recommend; say why in one line.
   - For quick yes/no triage of many small points, use a `<booldeck>`.
4. If the codebase, docs, or tools can answer a question, look it up yourself instead of asking.
5. Push back on vague, contradictory, or risky answers: name the risk, show the evidence, ask again. Follow up on answers that open new branches.
6. Keep a running list of settled decisions and open questions; show it to the user every few rounds via `out://`.

## Finish

Stop when no open branch remains or the user says stop. Then give:

- the final plan as settled decisions, each with a one-line reason;
- the risks you accepted and any open questions left;
- the next concrete step.

Build only if the user asks for it.
