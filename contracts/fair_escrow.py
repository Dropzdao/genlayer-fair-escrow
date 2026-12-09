# v0.2.17
# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""
FairEscrow — freelance escrow with AI adjudication (GenLayer Intelligent Contract).

Problem
-------
Freelance work paid in crypto usually trusts one side: the client pays first
and hopes, or the freelancer works first and hopes. Centralised escrow
platforms fix this by holding the money, but their human arbitrators are
slow, expensive, and opaque.

What this contract does
-----------------------
1. The client creates an escrow for one freelancer: a natural-language job
   description, a work deadline, and a review window.
2. The client funds the escrow with GEN (payable). The money sits in the
   contract — neither side can touch it while the job is in progress.
3. The freelancer submits proof of work (text, or a URL to the deliverable).
4. Happy path: the client approves and the GEN is released to the freelancer.
5. Dispute path: either side raises a dispute. Anyone can then call
   `adjudicate()`, and GenLayer validators settle it:
   - the leader fetches the evidence (if it is a URL), asks an LLM whether
     the delivered work matches the job description, and returns a canonical
     JSON decision;
   - every validator independently re-runs the same prompt and must produce
     the byte-identical decision string (`gl.eq_principle.strict_eq`).
     Only the decision fields (verdict, freelancer_pct, reason_code) are
     compared — free-text reasoning is deliberately excluded from consensus,
     because two LLMs never word the same reasoning identically (see the
     Equivalence Principle docs, "Partial Field Matching").
   - the verdict settles the money: PAY_FREELANCER (100%), REFUND_CLIENT
     (0%), or SPLIT (25/50/75% to the freelancer, the rest back to the client).
6. Liveness (nobody can stall forever):
   - if the freelancer never submits before the work deadline, the client
     can claim a full refund (`claim_refund_after_deadline`);
   - if the client neither approves nor disputes before the review window
     closes, the freelancer can claim the release
     (`claim_release_after_review_timeout`).

Money movement
--------------
Payouts go to plain wallet addresses (EOAs). Sending GEN to an EOA is an
*external message*: it travels through the contract's ghost contract on the
GenLayer Chain, so it uses the EVM contract-interface mechanism even though
the recipient holds no code (see the GenLayer "Value Transfers" docs).
Payouts execute on finalization and are deducted from the contract balance
as soon as they are emitted.

Time
----
Deadlines compare against the deterministic per-transaction timestamp:
`datetime.now(timezone.utc)`, which the GenVM pins to the transaction
datetime (the same value on every validator), with `gl.message_raw["datetime"]`
as fallback. Deadline checks are therefore consensus-safe.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from genlayer import *


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STATUS_CREATED = "CREATED"
STATUS_FUNDED = "FUNDED"
STATUS_SUBMITTED = "SUBMITTED"
STATUS_DISPUTED = "DISPUTED"
STATUS_RELEASED = "RELEASED"
STATUS_REFUNDED = "REFUNDED"
STATUS_SPLIT = "SPLIT"

VERDICT_PAY = "PAY_FREELANCER"
VERDICT_REFUND = "REFUND_CLIENT"
VERDICT_SPLIT = "SPLIT"
VERDICTS = (VERDICT_PAY, VERDICT_REFUND, VERDICT_SPLIT)

# Reason codes are a closed set on purpose: the LLM must pick one of these,
# so the adjudication decision stays a small, canonical, consensus-safe value.
REASON_CODES = (
    "WORK_MATCHES_DESCRIPTION",
    "WORK_PARTIAL",
    "WORK_MISSING",
    "EVIDENCE_UNRELATED",
    "EVIDENCE_UNCLEAR",
)

MIN_DEADLINE_SECONDS = u256(3600)  # 1 hour
MAX_DEADLINE_SECONDS = u256(90 * 24 * 3600)  # 90 days
MIN_REVIEW_SECONDS = u256(3600)  # 1 hour
MAX_REVIEW_SECONDS = u256(30 * 24 * 3600)  # 30 days


# ---------------------------------------------------------------------------
# Payout helper: sending GEN to a plain wallet address (EOA).
# See GenLayer docs, "Value Transfers" -> "Sending Value to an EOA or EVM
# Contract". The empty EVM interface routes the transfer over the chain
# layer as an external message, which delivers to any address.
# ---------------------------------------------------------------------------
@gl.evm.contract_interface
class _EOA:
    class View:
        pass

    class Write:
        pass


# Events are plain classes with a positional-only __init__ (see the
# py-genlayer Event API: parameters before `/` become the indexed fields).
class EscrowCreated(gl.Event):
    def __init__(self, escrow_id: u256, client: Address, freelancer: Address, /): ...


class EscrowFunded(gl.Event):
    def __init__(self, escrow_id: u256, amount: u256, /): ...


class WorkSubmitted(gl.Event):
    def __init__(self, escrow_id: u256, /): ...


class DisputeRaised(gl.Event):
    def __init__(self, escrow_id: u256, /): ...


class EscrowSettled(gl.Event):
    def __init__(self, escrow_id: u256, verdict: str, freelancer_pct: u256, /): ...


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
@allow_storage
@dataclass
class Escrow:
    id: u256
    client: Address
    freelancer: Address
    amount: u256  # GEN locked, in wei (1 GEN = 10**18 wei)
    description: str  # natural-language job description
    evidence: str  # freelancer's proof of work (text or URL)
    dispute_reason: str
    status: str
    deadline: u256  # unix seconds: last moment to submit work
    review_deadline: u256  # unix seconds: last moment to approve/dispute
    review_seconds: u256  # review window granted at creation
    created_at: u256
    verdict: str
    verdict_reason: str
    freelancer_pct: u256  # 0-100, share of the escrow the freelancer keeps


def _now_seconds() -> int:
    """Deterministic per-transaction Unix time (seconds).

    Primary source: the stdlib clock, which GenVM pins to the transaction
    datetime — every validator of the same transaction sees the same
    value (the same pattern used by SubjectiveArbitrator on the GenLayer
    explorer). The direct-mode test VM patches datetime.now() to the
    warped time, so vm.warp() moves this clock in tests too. Fallback:
    the transaction datetime in `gl.message_raw`. Integer-only epoch
    math (no floats) keeps this consensus-safe.
    """
    try:
        now = datetime.now(timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        delta = now - epoch
        return delta.days * 86400 + delta.seconds
    except Exception:
        pass
    raw_dt = None
    try:
        message_raw = getattr(gl, "message_raw", None)
        if isinstance(message_raw, dict):
            raw_dt = message_raw.get("datetime")
    except Exception:
        raw_dt = None
    if raw_dt is None:
        try:
            raw_dt = getattr(gl.message, "datetime", None)
        except Exception:
            raw_dt = None
    if raw_dt is not None:
        text = str(raw_dt).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        delta = parsed - epoch
        return delta.days * 86400 + delta.seconds
    now = datetime.now(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = now - epoch
    return delta.days * 86400 + delta.seconds


class FairEscrow(gl.Contract):
    escrows: TreeMap[u256, Escrow]
    escrow_count: u256

    def __init__(self):
        self.escrow_count = u256(0)

    # -- internal helpers -------------------------------------------------

    def _get_escrow(self, escrow_id: u256) -> Escrow:
        if escrow_id not in self.escrows:
            raise gl.vm.UserError("escrow not found")
        return self.escrows[escrow_id]

    def _pay(self, to: Address, amount: u256) -> None:
        """Send GEN to a wallet. No-op for zero amounts."""
        if amount == u256(0):
            return
        if self.balance < amount:
            raise gl.vm.UserError("insufficient escrow balance")
        _EOA(to).emit_transfer(value=amount)

    def _to_dict(self, escrow: Escrow) -> dict:
        return {
            "id": int(escrow.id),
            "client": escrow.client.as_hex,
            "freelancer": escrow.freelancer.as_hex,
            "amount_wei": int(escrow.amount),
            "description": escrow.description,
            "evidence": escrow.evidence,
            "dispute_reason": escrow.dispute_reason,
            "status": escrow.status,
            "deadline": int(escrow.deadline),
            "review_deadline": int(escrow.review_deadline),
            "review_seconds": int(escrow.review_seconds),
            "created_at": int(escrow.created_at),
            "verdict": escrow.verdict,
            "verdict_reason": escrow.verdict_reason,
            "freelancer_pct": int(escrow.freelancer_pct),
        }

    def _judge(self, escrow: Escrow) -> dict:
        """Ask the validator LLMs to settle a dispute (Equivalence Principle).

        The leader builds one prompt from the job description, the submitted
        evidence (fetched first when it is a URL), and the dispute reason,
        then asks for a canonical JSON decision. `strict_eq` requires every
        validator to independently produce the byte-identical decision
        string; if they disagree, the network rotates leaders and retries,
        and the transaction stays undetermined rather than settling wrongly.
        """
        description = escrow.description
        evidence = escrow.evidence
        reason = escrow.dispute_reason

        def judge() -> str:
            evidence_text = evidence
            if evidence_text.startswith("http://") or evidence_text.startswith(
                "https://"
            ):
                try:
                    response = gl.nondet.web.get(evidence_text)
                    fetched = response.body.decode("utf-8", errors="ignore")[:4000]
                    if len(fetched.strip()) > 0:
                        evidence_text = fetched
                except Exception:
                    pass
            prompt = (
                "You are an impartial freelance-work adjudicator. "
                "Decide how escrowed funds should be settled.\n\n"
                "JOB DESCRIPTION (what was agreed):\n"
                f"{description[:2000]}\n\n"
                "WORK EVIDENCE SUBMITTED BY THE FREELANCER:\n"
                f"{evidence_text[:4000]}\n\n"
                "DISPUTE RAISED:\n"
                f"{reason[:1000]}\n\n"
                "RULES:\n"
                "- PAY_FREELANCER if the evidence shows the work was delivered as described.\n"
                "- REFUND_CLIENT if there is no real work, or the evidence is unrelated to the job.\n"
                "- SPLIT if the work is only partial: set freelancer_pct to 25, 50 or 75 "
                "according to how much of the job was delivered.\n"
                "Respond with ONLY this JSON (no markdown, no extra words):\n"
                '{"verdict": "PAY_FREELANCER" | "REFUND_CLIENT" | "SPLIT", '
                '"freelancer_pct": 0-100, '
                '"reason_code": "WORK_MATCHES_DESCRIPTION" | "WORK_PARTIAL" | '
                '"WORK_MISSING" | "EVIDENCE_UNRELATED" | "EVIDENCE_UNCLEAR"}'
            )
            result = gl.nondet.exec_prompt(prompt, response_format="json")
            if not isinstance(result, dict):
                raise gl.vm.UserError("adjudicator returned non-JSON output")
            verdict = result.get("verdict")
            if verdict not in VERDICTS:
                raise gl.vm.UserError("adjudicator returned an unknown verdict")
            reason_code = result.get("reason_code")
            if reason_code not in REASON_CODES:
                raise gl.vm.UserError("adjudicator returned an unknown reason code")
            try:
                pct = int(result.get("freelancer_pct", 0))
            except Exception:
                raise gl.vm.UserError("adjudicator returned a non-numeric freelancer_pct")
            if verdict == VERDICT_PAY:
                pct = 100
            elif verdict == VERDICT_REFUND:
                pct = 0
            elif pct < 38:
                pct = 25
            elif pct < 63:
                pct = 50
            else:
                pct = 75
            return json.dumps(
                {
                    "verdict": verdict,
                    "freelancer_pct": pct,
                    "reason_code": reason_code,
                },
                sort_keys=True,
            )

        return json.loads(gl.eq_principle.strict_eq(judge))

    # -- lifecycle: create + fund ------------------------------------------

    @gl.public.write
    def create_escrow(
        self,
        freelancer: str,
        description: str,
        work_deadline_seconds: u256,
        review_seconds: u256,
    ) -> u256:
        """Create an unfunded escrow. The caller becomes the client."""
        client = gl.message.sender_address
        worker = Address(freelancer)
        if worker == client:
            raise gl.vm.UserError("freelancer must differ from client")
        if len(description.strip()) == 0:
            raise gl.vm.UserError("description must not be empty")
        if (
            work_deadline_seconds < MIN_DEADLINE_SECONDS
            or work_deadline_seconds > MAX_DEADLINE_SECONDS
        ):
            raise gl.vm.UserError("work deadline must be between 1 hour and 90 days")
        if review_seconds < MIN_REVIEW_SECONDS or review_seconds > MAX_REVIEW_SECONDS:
            raise gl.vm.UserError("review window must be between 1 hour and 30 days")
        now = _now_seconds()
        self.escrow_count = u256(int(self.escrow_count) + 1)
        escrow_id = self.escrow_count
        self.escrows[escrow_id] = Escrow(
            id=escrow_id,
            client=client,
            freelancer=worker,
            amount=u256(0),
            description=description,
            evidence="",
            dispute_reason="",
            status=STATUS_CREATED,
            deadline=u256(now + int(work_deadline_seconds)),
            review_deadline=u256(0),
            review_seconds=review_seconds,
            created_at=u256(now),
            verdict="",
            verdict_reason="",
            freelancer_pct=u256(0),
        )
        EscrowCreated(escrow_id, client, worker).emit()
        return escrow_id

    @gl.public.write.payable
    def fund_escrow(self, escrow_id: u256) -> None:
        """Lock GEN into the escrow. Only the client, only once, any positive amount."""
        escrow = self._get_escrow(escrow_id)
        if gl.message.sender_address != escrow.client:
            raise gl.vm.UserError("only the client can fund this escrow")
        if escrow.status != STATUS_CREATED:
            raise gl.vm.UserError("escrow is not awaiting funding")
        value = gl.message.value
        if value == u256(0):
            raise gl.vm.UserError("fund with a positive GEN amount")
        escrow.amount = value
        escrow.status = STATUS_FUNDED
        EscrowFunded(escrow_id, value).emit()

    # -- lifecycle: work + approval ----------------------------------------

    @gl.public.write
    def submit_work(self, escrow_id: u256, evidence: str) -> None:
        """Freelancer submits proof of work (text, or a URL to the deliverable)."""
        escrow = self._get_escrow(escrow_id)
        if gl.message.sender_address != escrow.freelancer:
            raise gl.vm.UserError("only the freelancer can submit work")
        if escrow.status != STATUS_FUNDED:
            raise gl.vm.UserError("escrow is not awaiting work")
        if _now_seconds() > int(escrow.deadline):
            raise gl.vm.UserError("work deadline has passed")
        if len(evidence.strip()) == 0:
            raise gl.vm.UserError("evidence must not be empty")
        escrow.evidence = evidence
        escrow.review_deadline = u256(_now_seconds() + int(escrow.review_seconds))
        escrow.status = STATUS_SUBMITTED
        WorkSubmitted(escrow_id).emit()

    @gl.public.write
    def approve_work(self, escrow_id: u256) -> None:
        """Client accepts the work: the full escrow is released to the freelancer."""
        escrow = self._get_escrow(escrow_id)
        if gl.message.sender_address != escrow.client:
            raise gl.vm.UserError("only the client can approve the work")
        if escrow.status != STATUS_SUBMITTED:
            raise gl.vm.UserError("no submitted work to approve")
        amount = escrow.amount
        escrow.status = STATUS_RELEASED
        escrow.verdict = VERDICT_PAY
        escrow.verdict_reason = "WORK_MATCHES_DESCRIPTION"
        escrow.freelancer_pct = u256(100)
        self._pay(escrow.freelancer, amount)
        EscrowSettled(escrow_id, VERDICT_PAY, u256(100)).emit()

    # -- lifecycle: dispute + AI adjudication -------------------------------

    @gl.public.write
    def raise_dispute(self, escrow_id: u256, reason: str) -> None:
        """Either party disputes submitted work, inside the review window."""
        escrow = self._get_escrow(escrow_id)
        sender = gl.message.sender_address
        if sender != escrow.client and sender != escrow.freelancer:
            raise gl.vm.UserError("only a party to this escrow can dispute it")
        if escrow.status != STATUS_SUBMITTED:
            raise gl.vm.UserError("only submitted work can be disputed")
        if _now_seconds() > int(escrow.review_deadline):
            raise gl.vm.UserError("review window has closed")
        if len(reason.strip()) == 0:
            raise gl.vm.UserError("dispute reason must not be empty")
        escrow.dispute_reason = reason
        escrow.status = STATUS_DISPUTED
        DisputeRaised(escrow_id).emit()

    @gl.public.write
    def adjudicate(self, escrow_id: u256) -> str:
        """Settle a dispute by validator LLM consensus. Callable by anyone,
        so a disputed escrow can never get stuck waiting for one side."""
        escrow = self._get_escrow(escrow_id)
        if escrow.status != STATUS_DISPUTED:
            raise gl.vm.UserError("escrow is not in dispute")
        decision = self._judge(escrow)
        verdict = decision["verdict"]
        pct = int(decision["freelancer_pct"])
        reason_code = decision["reason_code"]
        amount = escrow.amount
        freelancer_share = u256(int(amount) * pct // 100)
        client_share = u256(int(amount) - int(freelancer_share))
        escrow.verdict = verdict
        escrow.verdict_reason = reason_code
        escrow.freelancer_pct = u256(pct)
        if verdict == VERDICT_PAY:
            escrow.status = STATUS_RELEASED
            self._pay(escrow.freelancer, amount)
        elif verdict == VERDICT_REFUND:
            escrow.status = STATUS_REFUNDED
            self._pay(escrow.client, amount)
        else:
            escrow.status = STATUS_SPLIT
            self._pay(escrow.freelancer, freelancer_share)
            self._pay(escrow.client, client_share)
        EscrowSettled(escrow_id, verdict, u256(pct)).emit()
        return verdict

    # -- lifecycle: liveness / timeouts --------------------------------------

    @gl.public.write
    def claim_refund_after_deadline(self, escrow_id: u256) -> None:
        """Client reclaims the full escrow when the freelancer never submitted
        before the work deadline."""
        escrow = self._get_escrow(escrow_id)
        if gl.message.sender_address != escrow.client:
            raise gl.vm.UserError("only the client can claim a refund")
        if escrow.status != STATUS_FUNDED:
            raise gl.vm.UserError("escrow is not awaiting work")
        if _now_seconds() <= int(escrow.deadline):
            raise gl.vm.UserError("work deadline has not passed yet")
        amount = escrow.amount
        escrow.status = STATUS_REFUNDED
        escrow.verdict = VERDICT_REFUND
        escrow.verdict_reason = "WORK_MISSING"
        escrow.freelancer_pct = u256(0)
        self._pay(escrow.client, amount)
        EscrowSettled(escrow_id, VERDICT_REFUND, u256(0)).emit()

    @gl.public.write
    def claim_release_after_review_timeout(self, escrow_id: u256) -> None:
        """Freelancer claims the full escrow when the client neither approved
        nor disputed before the review window closed."""
        escrow = self._get_escrow(escrow_id)
        if gl.message.sender_address != escrow.freelancer:
            raise gl.vm.UserError("only the freelancer can claim a timed-out release")
        if escrow.status != STATUS_SUBMITTED:
            raise gl.vm.UserError("no submitted work awaiting review")
        if _now_seconds() <= int(escrow.review_deadline):
            raise gl.vm.UserError("review window has not closed yet")
        amount = escrow.amount
        escrow.status = STATUS_RELEASED
        escrow.verdict = VERDICT_PAY
        escrow.verdict_reason = "WORK_MATCHES_DESCRIPTION"
        escrow.freelancer_pct = u256(100)
        self._pay(escrow.freelancer, amount)
        EscrowSettled(escrow_id, VERDICT_PAY, u256(100)).emit()

    # -- views ---------------------------------------------------------------

    @gl.public.view
    def get_escrow(self, escrow_id: u256) -> dict:
        return self._to_dict(self._get_escrow(escrow_id))

    @gl.public.view
    def get_escrows(self) -> dict:
        return {
            str(int(escrow_id)): self._to_dict(escrow)
            for escrow_id, escrow in self.escrows.items()
        }

    @gl.public.view
    def get_escrow_count(self) -> int:
        return int(self.escrow_count)
