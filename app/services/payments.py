"""Mock payment gateway.

STATED ASSUMPTION (BUILD_PLAN "Hold-to-booking"): this mock has no external side effect.
It is a pure function called INSIDE the confirm transaction, so if the transaction rolls
back (seat taken, crash, lease lost) no money has moved. That is what makes the
single-transaction confirm safe. A real gateway (the Razorpay extra) must NOT be used
this way: it needs a PENDING booking, a webhook, a provider-side idempotency key and an
automatic refund if the confirm fails.
"""

from decimal import Decimal

DECLINE_TOKEN = "tok_fail"  # like a payment provider's test card that always declines


async def charge(amount: Decimal, token: str) -> bool:
    """Return True if the payment succeeds. Async, like a real gateway call would be."""
    return token != DECLINE_TOKEN


async def refund(amount: Decimal) -> None:
    """Mock refund of a cancelled booking. Same assumption as `charge`: no external side
    effect, so it can run inside the cancel transaction and roll back with it."""
