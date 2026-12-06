import math
import json
import hmac
import hashlib
import re
import datetime
import decimal
import statistics
from urllib.parse import urlparse, parse_qs

# Optional: Only import httpx if access_token is present
try:
    import httpx
except ImportError:
    httpx = None

DECIMAL_ZERO = decimal.Decimal('0')
DECIMAL_ONE = decimal.Decimal('1')
DECIMAL_100 = decimal.Decimal('100')

SUPPORTED_ACTIONS = [
    "predict_churn_risk",
    "automate_dunning_process",
    "calculate_mrr_growth"
]

DECLINE_CODE_RETRY_WINDOWS = {
    # Stripe decline codes: https://stripe.com/docs/declines/codes
    "card_declined": [1, 3, 7],  # days
    "insufficient_funds": [1, 2, 5],
    "expired_card": [],
    "processing_error": [1, 2, 4],
    "incorrect_cvc": [0],
    "do_not_honor": [1, 3, 7],
    "generic_decline": [1, 2, 5],
}

BR_TAX_ID_REGEX = {
    "CPF": re.compile(r"^\d{11}$"),
    "CNPJ": re.compile(r"^\d{14}$")
}

def mod11_br_tax_id(number: str) -> bool:
    """
    Validate Brazilian CPF or CNPJ using mod-11 checksum.
    """
    number = re.sub(r'\D', '', number)
    if len(number) == 11:  # CPF
        if number == number[0] * 11:
            return False
        for i in [9, 10]:
            val = sum(int(number[num]) * ((i+1)-num) for num in range(0, i))
            check = ((val * 10) % 11) % 10
            if check != int(number[i]):
                return False
        return True
    elif len(number) == 14:  # CNPJ
        if number == number[0] * 14:
            return False
        weights1 = [5,4,3,2,9,8,7,6,5,4,3,2]
        weights2 = [6] + weights1
        for i, weights in enumerate([weights1, weights2]):
            val = sum(int(number[num]) * weights[num] for num in range(len(weights)))
            check = val % 11
            check = 0 if check < 2 else 11 - check
            if check != int(number[12 + i]):
                return False
        return True
    return False

def crc16_ccitt(data: str) -> str:
    """
    CRC16-CCITT (0x1021) for BRCode PIX validation.
    """
    crc = 0xFFFF
    for ch in data:
        crc ^= ord(ch) << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc <<= 1
            crc &= 0xFFFF
    return f"{crc:04X}"

def hmac_sha256(secret: str, message: str) -> str:
    """
    HMAC-SHA256 hex digest.
    """
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()

def calculate_mrr_growth(current_mrr: float, previous_mrr: float, upgrades: float, downgrades: float, churned: float) -> dict:
    """
    Calculate MRR growth, NRR, and cohort breakdown.
    """
    current = decimal.Decimal(str(current_mrr))
    previous = decimal.Decimal(str(previous_mrr))
    upgrades = decimal.Decimal(str(upgrades))
    downgrades = decimal.Decimal(str(downgrades))
    churned = decimal.Decimal(str(churned))
    new_mrr = current - previous + churned
    nrr = (current - churned + upgrades - downgrades) / previous if previous > 0 else DECIMAL_ZERO
    return {
        "current_mrr": float(current),
        "previous_mrr": float(previous),
        "new_mrr": float(new_mrr),
        "upgrades": float(upgrades),
        "downgrades": float(downgrades),
        "churned": float(churned),
        "nrr": float(round(nrr * DECIMAL_100, 2)),
        "growth_rate_percent": float(round((current - previous) / previous * DECIMAL_100, 2)) if previous > 0 else 0.0,
        "cohort_breakdown": {
            "retained": float(current - upgrades + downgrades),
            "upgrades": float(upgrades),
            "downgrades": float(downgrades),
            "churned": float(churned)
        }
    }

def smart_dunning_schedule(decline_code: str, retry_attempts: int) -> dict:
    """
    Suggest next retry window and dunning strategy based on decline_code and attempts.
    """
    windows = DECLINE_CODE_RETRY_WINDOWS.get(decline_code, [1, 3, 7])
    if retry_attempts < len(windows):
        next_retry_days = windows[retry_attempts]
        status = "retry_scheduled"
    else:
        next_retry_days = None
        status = "final_notice"
    return {
        "decline_code": decline_code,
        "retry_attempts": retry_attempts,
        "next_retry_days": next_retry_days,
        "status": status,
        "recommended_action": "retry" if next_retry_days is not None else "cancel_or_manual_review"
    }

def predict_churn_risk(current_mrr: float, churn_probability: float, retry_attempts: int, decline_code: str) -> dict:
    """
    Predict churn risk using weighted factors.
    """
    base_risk = decimal.Decimal(str(churn_probability))
    risk_score = base_risk
    if retry_attempts > 2:
        risk_score += decimal.Decimal('0.10')
    if decline_code in {"card_declined", "do_not_honor"}:
        risk_score += decimal.Decimal('0.05')
    risk_score = min(risk_score, DECIMAL_ONE)
    risk_level = (
        "high" if risk_score > decimal.Decimal('0.5') else
        "medium" if risk_score > decimal.Decimal('0.2') else
        "low"
    )
    expected_churn_loss = decimal.Decimal(str(current_mrr)) * risk_score
    return {
        "risk_score": float(round(risk_score, 3)),
        "risk_level": risk_level,
        "expected_churn_loss": float(round(expected_churn_loss, 2)),
        "actionable": risk_level != "low"
    }

def fetch_stripe_subscription(subscription_id: str, access_token: str) -> dict:
    """
    Fetch subscription details from Stripe API.
    """
    if not httpx or not access_token:
        return {}
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Stripe-Version": "2023-08-16"
    }
    url = f"https://api.stripe.com/v1/subscriptions/{subscription_id}"
    with httpx.Client(timeout=5.0) as client:
        resp = client.get(url, headers=headers)
        if resp.status_code == 200:
            return resp.json()
    return {}

def validate_br_tax_id(tax_id: str) -> dict:
    """
    Validate BR CPF/CNPJ and return type and validity.
    """
    typ = None
    if BR_TAX_ID_REGEX["CPF"].match(tax_id):
        typ = "CPF"
    elif BR_TAX_ID_REGEX["CNPJ"].match(tax_id):
        typ = "CNPJ"
    valid = mod11_br_tax_id(tax_id) if typ else False
    return {"type": typ, "valid": valid}

def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Main entrypoint for all supported actions.
    """
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dict")
    action = action.lower()
    result = {"action": action, "status": "ok"}
    access_token = tenant_ctx.get("access_token")
    if action == "predict_churn_risk":
        try:
            current_mrr = float(payload["current_mrr"])
            churn_probability = float(payload.get("churn_probability", 0.0))
            retry_attempts = int(payload.get("retry_attempts", 0))
            decline_code = str(payload.get("decline_code", ""))
        except (KeyError, ValueError, TypeError):
            raise ValueError("Invalid payload for predict_churn_risk")
        risk = predict_churn_risk(current_mrr, churn_probability, retry_attempts, decline_code)
        result.update(risk)
        result["breakdown"] = {
            "current_mrr": current_mrr,
            "churn_probability": churn_probability,
            "retry_attempts": retry_attempts,
            "decline_code": decline_code
        }
    elif action == "automate_dunning_process":
        try:
            decline_code = str(payload["decline_code"])
            retry_attempts = int(payload.get("retry_attempts", 0))
            subscription_id = str(payload.get("subscription_id", ""))
        except (KeyError, ValueError, TypeError):
            raise ValueError("Invalid payload for automate_dunning_process")
        dunning = smart_dunning_schedule(decline_code, retry_attempts)
        result.update(dunning)
        if access_token and subscription_id:
            sub = fetch_stripe_subscription(subscription_id, access_token)
            result["subscription_status"] = sub.get("status", "unknown")
        result["breakdown"] = {
            "decline_code": decline_code,
            "retry_attempts": retry_attempts
        }
    elif action == "calculate_mrr_growth":
        try:
            current_mrr = float(payload["current_mrr"])
            previous_mrr = float(payload.get("previous_mrr", 0.0))
            upgrades = float(payload.get("upgrades", 0.0))
            downgrades = float(payload.get("downgrades", 0.0))
            churned = float(payload.get("churned", 0.0))
        except (KeyError, ValueError, TypeError):
            raise ValueError("Invalid payload for calculate_mrr_growth")
        mrr = calculate_mrr_growth(current_mrr, previous_mrr, upgrades, downgrades, churned)
        result.update(mrr)
    else:
        result.update({
            "status": "unknown_action",
            "supported_actions": SUPPORTED_ACTIONS
        })
    # Example: Validate BR tax ID if present
    tax_id = payload.get("tax_id")
    if tax_id:
        result["br_tax_id_validation"] = validate_br_tax_id(str(tax_id))
    return result

def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Handle Stripe webhook events and trigger domain logic.
    """
    handled = False
    output = {"handled": False, "event_type": event_type}
    if event_type == "invoice.payment_failed":
        sub_id = payload.get("subscription") or payload.get("subscription_id")
        customer_id = payload.get("customer") or payload.get("customer_id")
        decline_code = payload.get("charge", {}).get("failure_code") or payload.get("decline_code", "card_declined")
        retry_attempts = int(payload.get("attempt_count", 1))
        action_payload = {
            "subscription_id": sub_id,
            "customer_id": customer_id,
            "decline_code": decline_code,
            "retry_attempts": retry_attempts
        }
        action_result = execute_action("automate_dunning_process", action_payload, tenant_ctx)
        output.update(action_result)
        handled = True
    elif event_type in {"customer.subscription.deleted", "customer.subscription.updated"}:
        sub_id = payload.get("id") or payload.get("subscription_id")
        customer_id = payload.get("customer") or payload.get("customer_id")
        current_mrr = float(payload.get("plan", {}).get("amount", 0.0)) / 100.0 if "plan" in payload else float(payload.get("current_mrr", 0.0))
        churn_probability = float(payload.get("churn_probability", 0.0))
        retry_attempts = int(payload.get("retry_attempts", 0))
        decline_code = payload.get("decline_code", "")
        action_payload = {
            "subscription_id": sub_id,
            "customer_id": customer_id,
            "current_mrr": current_mrr,
            "churn_probability": churn_probability,
            "retry_attempts": retry_attempts,
            "decline_code": decline_code
        }
        action_result = execute_action("predict_churn_risk", action_payload, tenant_ctx)
        output.update(action_result)
        handled = True
    elif event_type in {"order.paid", "order.created"}:
        # Could trigger MRR growth calculation
        current_mrr = float(payload.get("current_mrr", 0.0))
        previous_mrr = float(payload.get("previous_mrr", 0.0))
        upgrades = float(payload.get("upgrades", 0.0))
        downgrades = float(payload.get("downgrades", 0.0))
        churned = float(payload.get("churned", 0.0))
        action_payload = {
            "current_mrr": current_mrr,
            "previous_mrr": previous_mrr,
            "upgrades": upgrades,
            "downgrades": downgrades,
            "churned": churned
        }
        action_result = execute_action("calculate_mrr_growth", action_payload, tenant_ctx)
        output.update(action_result)
        handled = True
    output["handled"] = handled
    return output