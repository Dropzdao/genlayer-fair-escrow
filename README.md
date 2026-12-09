# FairEscrow — Freelance Escrow with AI Adjudication

A GenLayer **Intelligent Contract** that holds freelance payments in escrow
and settles disputes with validator LLM consensus — no human arbitrator,
no platform taking a cut.

Built for the [GenLayer Portal](https://portal.genlayer.foundation)
**Intelligent Contracts** contribution track (Builder role).

## The problem

Freelance work paid in crypto trusts one side too much:

- **Client pays first** → the freelancer can disappear.
- **Freelancer works first** → the client can refuse to pay.
- **Centralised escrow** → slow, expensive, opaque human arbitration.

## How FairEscrow works

```
Client                          Contract                         Freelancer
  │  create_escrow()               │                                 │
  │ ──────────────────────────────>│                                 │
  │  fund_escrow()  [GEN locked]   │                                 │
  │ ──────────────────────────────>│                                 │
  │                                │  submit_work(evidence)          │
  │                                │<────────────────────────────────│
  │  approve_work()                │                                 │
  │ ──────────────────────────────>│ ── release GEN ───────────────>│
  │                                │                                 │
  │  raise_dispute()               │                                 │
  │ ──────────────────────────────>│                                 │
  │        adjudicate() — anyone can call it                        │
  │        leader LLM judges description + evidence                │
  │        validators re-run the prompt, must agree byte-for-byte  │
  │        (gl.eq_principle.strict_eq)                             │
  │ ── PAY_FREELANCER 100% / REFUND_CLIENT / SPLIT 25·50·75% ────>│
```

**Liveness — nobody can stall forever:**

| Situation | Escape hatch |
|---|---|
| Freelancer never submits before the work deadline | Client calls `claim_refund_after_deadline()` → full refund |
| Client neither approves nor disputes before the review window closes | Freelancer calls `claim_release_after_review_timeout()` → full release |

## Why the AI verdict is trustworthy

The adjudication follows GenLayer's **Equivalence Principle**:

1. The **leader** fetches the evidence (when it is a URL, via
   `gl.nondet.web.get`), asks an LLM for a settlement decision, and returns
   a **canonical JSON string** (`{"verdict", "freelancer_pct",
   "reason_code"}` — sorted keys, no free text).
2. Every **validator** independently re-runs the same prompt and must
   produce the **byte-identical** decision string (`strict_eq`).
3. If validators disagree, the network rotates leaders and retries; the
   transaction stays **undetermined** rather than settling wrongly.

Only the decision fields are compared. The verdict is one of three values
and the split is snapped to 25/50/75%, so independent LLMs can actually
agree. The `reason_code` is picked from a closed set for the same reason.

Payouts go to plain wallet addresses (EOAs) as **external messages**
through the contract's ghost contract — see `contracts/fair_escrow.py` and
the GenLayer "Value Transfers" docs.

## Contract methods

| Method | Who | What |
|---|---|---|
| `create_escrow(freelancer, description, work_deadline_seconds, review_seconds)` | client | Create an unfunded escrow, returns its id |
| `fund_escrow(escrow_id)` *(payable)* | client | Lock GEN into the escrow |
| `submit_work(escrow_id, evidence)` | freelancer | Submit proof of work (text or URL) |
| `approve_work(escrow_id)` | client | Accept the work → full release |
| `raise_dispute(escrow_id, reason)` | client or freelancer | Open a dispute (inside the review window) |
| `adjudicate(escrow_id)` | anyone | Settle the dispute by LLM consensus → returns the verdict |
| `claim_refund_after_deadline(escrow_id)` | client | Full refund when no work was submitted in time |
| `claim_release_after_review_timeout(escrow_id)` | freelancer | Full release when the client went silent |
| `get_escrow(escrow_id)` / `get_escrows()` / `get_escrow_count()` | anyone | Read state |

Deadlines use the deterministic per-transaction timestamp:
`datetime.now(timezone.utc)`, which the GenVM pins to the transaction
datetime (identical on every validator), with `gl.message_raw["datetime"]`
as fallback.

## Deploy in Studio (no setup, ~2 minutes)

1. Open [GenLayer Studio](https://studio.genlayer.com) (**Studionet**).
   This is the recommended target: the contract deploys there as-is.
2. Make sure your wallet is funded with test GEN — use the **💧 faucet**
   button in the account selector.
3. Create a new contract, paste `contracts/fair_escrow.py`, and deploy.
   The file targets runner
   `py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6`
   (GenVM v0.2.17), which Studionet, Clarke and Bradbury run.
4. Call `create_escrow` with the freelancer's `0x…` address, a job
   description, a work deadline in seconds (3600–7776000), and a review
   window in seconds (3600–2592000). Then fund it with `fund_escrow` and
   attach GEN to that call.

> **Studio Next (chain 61997, GenVM v0.4.0) is a different API.**
> Swapping only the runner hash in the first line does **not** work —
> the v0.4.0 SDK drops `from genlayer import *` / `gl.Contract` /
> top-level `TreeMap` and `allow_storage`. A v0.4 port needs
> `import genlayer as gl`, `gl.contract.Contract`, `gl.chain.Event`,
> `gl.storage.TreeMap` and `gl.storage.allow`
> (`gl.eq_principle.strict_eq`, `gl.nondet`, `gl.vm`, `gl.evm` and
> `gl.public` keep the same names). Deploy on Studionet until that port
> is added.

## Deploy with the CLI (Clarke testnet, chain 4221)

```bash
npm install -g genlayer
genlayer deploy contracts/fair_escrow.py --network testnet-clarke
```

Get test GEN (100 GEN, once a week) from the
[GenLayer testnet faucet](https://testnet-faucet.genlayer.foundation)
— it requires a wallet holding 0.1 ETH on Ethereum, an L2, or Sepolia.

> **Deploy status (2026-12-09):** no CLI deploy was done from this repo.
> The agent wallet used for development holds 0 GEN on Clarke and cannot
> pass the faucet's 0.1 ETH proof, so the contract is not yet deployed on
> any testnet. Deploy it from Studio (Studionet) with a funded wallet —
> see the steps above — and add the address here.

## Test

**Status: 21/21 tests pass** (2026-12-09, direct-mode GenVM simulator),
and `genvm-lint check` passes lint (3 checks) + validation
(11 methods: 3 view, 8 write, 0 constructor args).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pytest tests/ -v
```

Direct-mode tests run the contract in the local GenVM simulator with
mocked web + LLM responses — no chain, no funds needed. Scenarios:

- **Happy path:** create → fund → submit → approve → `RELEASED`, 100% paid.
- **Dispute → pay:** mocked LLM `PAY_FREELANCER` → `RELEASED`.
- **Dispute → refund:** mocked LLM `REFUND_CLIENT` → `REFUNDED`.
- **Dispute → split:** mocked LLM `SPLIT` 50% → status `SPLIT`, 50% kept.
- **URL evidence:** evidence URL is fetched (mocked web) and fed to the judge.
- **Timeouts:** refund after the work deadline; release after the review
  window; dispute after the review window is rejected; late submission is
  rejected.
- **Guards:** only the client funds/approves/refunds; only the freelancer
  submits/claims a timed-out release; only a party can dispute; double
  funding and double approval are rejected.

Lint the contract with:

```bash
.venv/bin/genvm-lint check contracts/fair_escrow.py
```

## Example: a 10 GEN logo job

```python
# 1. Client (Alice) creates the escrow for Bob, 7-day deadline, 3-day review
escrow_id = contract.create_escrow(
    "0xFreelancerAddress…", "Design a logo, 3 variants, SVG + PNG", 604800, 259200
)
# 2. Alice funds it with 10 GEN (payable call, value = 10 * 10**18 wei)
contract.fund_escrow(escrow_id)  # + 10 GEN
# 3. Bob submits his work
contract.submit_work(escrow_id, "https://example.com/logo-delivery")
# 4a. Alice approves -> Bob receives 10 GEN, or
# 4b. Alice disputes -> anyone calls adjudicate(escrow_id) and the
#     validator LLMs settle it: PAY_FREELANCER / REFUND_CLIENT / SPLIT.
```

## Repository layout

```
contracts/fair_escrow.py   The Intelligent Contract
tests/test_fair_escrow.py  Direct-mode tests (mocked web + LLM)
requirements.txt           Test/lint toolchain (genlayer-py, genlayer-test, genvm-linter)
```

## License

MIT — see [LICENSE](LICENSE).
