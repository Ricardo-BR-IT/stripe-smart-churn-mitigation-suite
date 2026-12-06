import pytest
from handler import execute_action, handle_webhook

def test_predict_churn_risk_primary_sample():
    payload = {
        "subscription_id": "sub_123456789",
        "customer_id": "cus_987654321",
        "current_mrr": 5000,
        "churn_probability": 0.15,
        "decline_code": "card_declined",
        "retry_attempts": 3,
        "currency": "USD"
    }
    tenant_ctx = {}
    result = execute_action("predict_churn_risk", payload, tenant_ctx)
    # Risk score: 0.15 + 0.10 (retry_attempts>2) + 0.05 (decline_code) = 0.3
    assert result["action"] == "predict_churn_risk"
    assert result["status"] == "ok"
    assert abs(result["risk_score"] - 0.3) < 1e-6
    assert result["risk_level"] == "medium"
    assert abs(result["expected_churn_loss"] - 1500.0) < 1e-2
    assert result["actionable"] is True
    assert result["breakdown"] == {
        "current_mrr": 5000.0,
        "churn_probability": 0.15,
        "retry_attempts": 3,
        "decline_code": "card_declined"
    }
    assert "br_tax_id_validation" not in result

def test_automate_dunning_and_mrr_growth_edge_cases():
    # automate_dunning_process with unknown decline_code, high retry_attempts, and Stripe fetch skipped
    payload = {
        "decline_code": "processing_error",
        "retry_attempts": 5,
        "subscription_id": "sub_x"
    }
    tenant_ctx = {}  # No access_token, so no Stripe fetch
    result = execute_action("automate_dunning_process", payload, tenant_ctx)
    # For processing_error, retry windows: [1,2,4], retry_attempts=5 -> final_notice
    assert result["action"] == "automate_dunning_process"
    assert result["decline_code"] == "processing_error"
    assert result["retry_attempts"] == 5
    assert result["next_retry_days"] is None
    assert result["status"] == "final_notice"
    assert result["recommended_action"] == "cancel_or_manual_review"
    assert "subscription_status" not in result or result["subscription_status"] == "unknown"
    assert result["breakdown"] == {
        "decline_code": "processing_error",
        "retry_attempts": 5
    }

    # calculate_mrr_growth with negative downgrades and churned, zero previous_mrr (edge)
    payload2 = {
        "current_mrr": 10000,
        "previous_mrr": 0,
        "upgrades": 500,
        "downgrades": -200,
        "churned": -100
    }
    result2 = execute_action("calculate_mrr_growth", payload2, tenant_ctx)
    assert result2["action"] == "calculate_mrr_growth"
    assert result2["current_mrr"] == 10000.0
    assert result2["previous_mrr"] == 0.0
    assert result2["upgrades"] == 500.0
    assert result2["downgrades"] == -200.0
    assert result2["churned"] == -100.0
    assert result2["nrr"] == 0.0
    assert result2["growth_rate_percent"] == 0.0
    assert isinstance(result2["cohort_breakdown"], dict)
    # cohort_breakdown: retained = 10000 - 500 + (-200) = 9300
    assert abs(result2["cohort_breakdown"]["retained"] - 9300.0) < 1e-2

def test_handle_webhook_invoice_payment_failed():
    payload = {
        "subscription": "sub_abc123",
        "customer": "cus_xyz789",
        "charge": {"failure_code": "insufficient_funds"},
        "attempt_count": 2
    }
    tenant_ctx = {}
    result = handle_webhook("invoice.payment_failed", payload, tenant_ctx)
    assert result["handled"] is True
    assert result["event_type"] == "invoice.payment_failed"
    assert result["action"] == "automate_dunning_process"
    assert result["decline_code"] == "insufficient_funds"
    assert result["retry_attempts"] == 2
    # For insufficient_funds: [1,2,5], retry_attempts=2 -> next_retry_days=5
    assert result["next_retry_days"] == 5
    assert result["status"] == "retry_scheduled"
    assert result["recommended_action"] == "retry"
    assert result["breakdown"] == {
        "decline_code": "insufficient_funds",
        "retry_attempts": 2
    }

def test_boundary_and_invalid_payloads():
    tenant_ctx = {}

    # Boundary: retry_attempts exactly at window length
    payload = {"decline_code": "card_declined", "retry_attempts": 3}
    result = execute_action("automate_dunning_process", payload, tenant_ctx)
    # card_declined windows: [1,3,7], retry_attempts=3 -> final_notice
    assert result["next_retry_days"] is None
    assert result["status"] == "final_notice"
    assert result["recommended_action"] == "cancel_or_manual_review"

    # Zero/empty values for calculate_mrr_growth
    payload2 = {"current_mrr": 0, "previous_mrr": 0, "upgrades": 0, "downgrades": 0, "churned": 0}
    result2 = execute_action("calculate_mrr_growth", payload2, tenant_ctx)
    assert result2["growth_rate_percent"] == 0.0
    assert result2["nrr"] == 0.0
    assert result2["cohort_breakdown"]["retained"] == 0.0

    # Invalid payload: missing required key
    with pytest.raises(ValueError):
        execute_action("predict_churn_risk", {"churn_probability": 0.2}, tenant_ctx)

    # Invalid action
    payload3 = {"foo": "bar"}
    result3 = execute_action("unknown_action", payload3, tenant_ctx)
    assert result3["status"] == "unknown_action"
    assert "supported_actions" in result3

    # BR tax ID validation present
    payload4 = {
        "current_mrr": 1000,
        "previous_mrr": 900,
        "upgrades": 100,
        "downgrades": 0,
        "churned": 0,
        "tax_id": "12345678909"  # Valid CPF
    }
    result4 = execute_action("calculate_mrr_growth", payload4, tenant_ctx)
    assert "br_tax_id_validation" in result4
    assert result4["br_tax_id_validation"]["type"] == "CPF"
    assert isinstance(result4["br_tax_id_validation"]["valid"], bool)