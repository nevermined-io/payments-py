"""
The FacilitatorAPI class provides methods to verify and settle AI agent permissions using X402 access tokens.
This allows AI agents to act as facilitators, verifying and settling credits on behalf of subscribers.

Example usage:
    from payments_py import Payments, PaymentOptions
    from payments_py.x402 import X402PaymentRequired, X402Scheme

    # Initialize the Payments instance
    payments = Payments.get_instance(
        PaymentOptions(
            nvm_api_key="your-nvm-api-key",
            environment="sandbox"
        )
    )

    # The server's 402 PaymentRequired response
    payment_required = X402PaymentRequired(
        x402_version=2,
        accepts=[
            X402Scheme(
                scheme="nvm:erc4337",
                network="eip155:84532",
                plan_id="123",
            )
        ],
        extensions={}
    )

    # Get X402 access token from payment-signature header (x402 v2 spec)
    x402_token = request.headers.get("payment-signature")

    # Verify if subscriber has sufficient permissions/credits
    verification = payments.facilitator.verify_permissions(
        payment_required=payment_required,
        x402_access_token=x402_token,
        max_amount="2"  # optional
    )

    if verification.is_valid:
        settlement = payments.facilitator.settle_permissions(
            payment_required=payment_required,
            x402_access_token=x402_token,
            max_amount="2"  # optional
        )

        # Read `billing_model` before the credit fields: on a pay-as-you-go plan
        # there is no balance, so `credits_redeemed` is always the string "0"
        # even on a charge that succeeded. See `SettleResponse`.
        if settlement.success:
            if settlement.billing_model == "pay-as-you-go":
                charge = settlement.order_tx or settlement.transaction
                print(f"Charged, reference: {charge}")
            else:
                print(f"Credits redeemed: {settlement.credits_redeemed}")
"""

import logging
import requests
from typing import Optional
from payments_py.common.payments_error import PaymentsError
from payments_py.common.types import PaymentOptions
from payments_py.api.base_payments import BasePaymentsAPI, IDEMPOTENCY_KEY_HEADER
from payments_py.api.nvm_api import (
    API_URL_VERIFY_PERMISSIONS,
    API_URL_SETTLE_PERMISSIONS,
)
from payments_py.x402.errors import x402_error_from_response
from payments_py.x402.types import VerifyResponse, SettleResponse, X402PaymentRequired

logger = logging.getLogger(__name__)


class FacilitatorAPI(BasePaymentsAPI):
    """
    The FacilitatorAPI class provides methods to verify and settle AI agent permissions.
    It enables AI agents to act as facilitators, managing credit verification and settlement
    for subscribers using X402 access tokens.
    """

    @classmethod
    def get_instance(cls, options: PaymentOptions) -> "FacilitatorAPI":
        """
        Get a singleton instance of the FacilitatorAPI class.

        Args:
            options: The options to initialize the payments class

        Returns:
            The instance of the FacilitatorAPI class
        """
        return cls(options)

    def verify_permissions(
        self,
        payment_required: X402PaymentRequired,
        x402_access_token: str,
        max_amount: Optional[str] = None,
    ) -> VerifyResponse:
        """
        Verify if a subscriber has permission to use credits from a payment plan.
        This method simulates the credit usage without actually burning credits,
        checking if the subscriber has sufficient balance and permissions.

        The planId and subscriberAddress are extracted from the x402AccessToken.

        Args:
            payment_required: x402 PaymentRequired from 402 response (required, for validation)
            x402_access_token: The X402 access token (contains planId, subscriberAddress, agentId)
            max_amount: The maximum number of credits to verify (as string, optional)

        Returns:
            VerifyResponse with is_valid boolean and optional error details

        Raises:
            PaymentsError: If verification fails
        """
        url = f"{self.environment.backend}{API_URL_VERIFY_PERMISSIONS}"

        body: dict = {
            "paymentRequired": payment_required.model_dump(by_alias=True),
            "x402AccessToken": x402_access_token,
        }

        if max_amount is not None:
            body["maxAmount"] = max_amount

        # Send the NVM API-key auth header (Authorization: Bearer <nvm_api_key>).
        # The backend /verify endpoint runs an OPTIONAL guard that tolerates the
        # header's absence today, so this is non-breaking; it pre-positions for
        # the later strict-guard flip. See nevermined-io/nvm-monorepo#1570.
        options = self.get_backend_http_options("POST", body)

        try:
            response = requests.post(url, **options)
            response.raise_for_status()
            return VerifyResponse.model_validate(response.json())
        except requests.HTTPError as err:
            raise x402_error_from_response(
                response, "Permission verification failed"
            ) from err
        except Exception as err:
            raise PaymentsError.from_backend(
                "Network error during permission verification",
                {"code": "network_error", "message": str(err)},
            ) from err

    def settle_permissions(
        self,
        payment_required: X402PaymentRequired,
        x402_access_token: str,
        max_amount: Optional[str] = None,
        agent_request_id: Optional[str] = None,
        batch: Optional[bool] = None,
        margin_percent: Optional[int] = None,
        idempotency_key: Optional[str] = None,
    ) -> SettleResponse:
        """
        Settle (burn) credits from a subscriber's payment plan.
        This method executes the actual credit consumption, burning the specified
        number of credits from the subscriber's balance. If the subscriber doesn't
        have enough credits, it will attempt to order more before settling.

        The planId and subscriberAddress are extracted from the x402AccessToken.

        Args:
            payment_required: x402 PaymentRequired from 402 response (required, for validation)
            x402_access_token: The X402 access token (contains planId, subscriberAddress, agentId)
            max_amount: The number of credits to burn (as string, optional)
            agent_request_id: Agent request ID for observability tracking (optional)
            batch: Whether this is a batch request (multiple LLM calls under one
                ``agent_request_id``). Optional; omitted from the request when None.
            margin_percent: Margin percentage (0-10) for credit calculation. Mutually
                exclusive with ``max_amount`` when ``agent_request_id`` is provided.
                Optional; omitted from the request when None.
            idempotency_key: Makes a card settle (``nvm:card-delegation``) safe to
                retry: repeat the call with the same key and the first result comes
                back, with no second charge. Use a new value (a UUID) for each paid
                operation, at most 256 characters. Defaults to ``agent_request_id``
                unless ``batch`` is true.

        Returns:
            SettleResponse with success boolean and transaction details

        Raises:
            PaymentsError: If settlement fails
        """
        url = f"{self.environment.backend}{API_URL_SETTLE_PERMISSIONS}"

        body: dict = {
            "paymentRequired": payment_required.model_dump(by_alias=True),
            "x402AccessToken": x402_access_token,
        }

        if max_amount is not None:
            body["maxAmount"] = max_amount

        if agent_request_id is not None:
            body["agentRequestId"] = agent_request_id

        if batch is not None:
            body["batch"] = batch

        if margin_percent is not None:
            body["marginPercent"] = margin_percent

        # Send the NVM API-key auth header (Authorization: Bearer <nvm_api_key>).
        # The backend /settle endpoint runs an OPTIONAL guard that tolerates the
        # header's absence today, so this is non-breaking; it pre-positions for
        # the later strict-guard flip. See nevermined-io/nvm-monorepo#1570.
        extra_headers = None
        if idempotency_key is not None:
            # A quoted string (RFC 9651), so a key holding a comma is not read as
            # two headers.
            escaped = idempotency_key.replace("\\", "\\\\").replace('"', '\\"')
            extra_headers = {IDEMPOTENCY_KEY_HEADER: f'"{escaped}"'}
        options = self.get_backend_http_options("POST", body, extra_headers)

        try:
            response = requests.post(url, **options)
            response.raise_for_status()
            result = SettleResponse.model_validate(response.json())
            # Settlement failure has two shapes. A refused settle (a spent v3
            # token, a forged one) arrives as a non-2xx and is raised below. A
            # settle the backend accepted but could not complete — no credits
            # available and the auto-order reverting, say — arrives as 200 with
            # ``success: false`` and an ``error_reason``, and is returned verbatim
            # because the reason, the billing model and the credit fields are what
            # the caller needs to react. But not unremarked: of the in-tree
            # consumers only the MCP paywall branches on ``success``, so a caller
            # that forgets to check it would serve a request it was never paid for
            # with nothing in the log. ``is not True`` rather than ``== False``: a
            # 200 whose body carries no ``success`` is not a settlement either, and
            # reading an absent field as success is the failure this warns against.
            if result.success is not True:
                # Deliberately claims nothing about what was charged: this layer
                # reads ``success`` and nothing else, and on a card rail an
                # auto-order can have charged the buyer before the burn failed.
                logger.warning(
                    "[x402] settle_permissions did not settle (%s). Do not treat "
                    "the request as paid. credits_redeemed=%s, order_tx=%s, "
                    "billing_model=%s — read those before assuming nothing was "
                    "charged.",
                    result.error_reason or "no reason given",
                    (
                        result.credits_redeemed
                        if result.credits_redeemed is not None
                        else "unset"
                    ),
                    result.order_tx or "none",
                    result.billing_model or "unset",
                )
            return result
        except requests.HTTPError as err:
            # A v3 token is single-use: the FIRST settle consumes it, and a
            # replay comes back as BCK.X402.0059. x402_error_from_response
            # promotes that one code to AccessTokenAlreadyUsedError so the
            # caller's remedy ("mint a new token") is not buried in the same
            # generic PaymentsError as a declined plan or a forged envelope.
            raise x402_error_from_response(
                response, "Permission settlement failed"
            ) from err
        except Exception as err:
            raise PaymentsError.from_backend(
                "Network error during permission settlement",
                {"code": "network_error", "message": str(err)},
            ) from err
