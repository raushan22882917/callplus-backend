"""Credit prices: India and a workspace's own line. CallPlus places calls to Indian numbers only."""

from app.services.credits import is_outside_india, price_card, quote_call
from app.services.wallet import OWN_LINE_PAISE, credit_prices


def _quote(**over):
    base = dict(
        direction="outbound",
        duration_seconds=60,
        cost_multiplier=1,
        from_number="+14155550100",
        to_number="+919876543210",
        exotel_numbers=set(),
        inbound_rate=450,
        outbound_rate=800,
        own_line_paise=OWN_LINE_PAISE,
    )
    base.update(over)
    return quote_call(**base)


def test_one_credit_is_one_rupee_and_india_keeps_the_top_up_rate():
    cost, text = _quote(duration_seconds=61, direction="inbound", to_number="+912233445566", from_number="+919800000000")
    assert cost == 900 and text == "Inbound call, 2 min"
    cost, text = _quote()
    assert cost == 800 and text == "Outbound call, 1 min"


def test_browser_and_exotel_use_the_speech_rate_only():
    cost, text = _quote(direction="outbound", from_number="web", to_number="web", duration_seconds=120)
    assert cost == OWN_LINE_PAISE * 2 and text == "Browser call, 2 min"
    cost, text = _quote(
        from_number="+912233445566", to_number="+14155550100", exotel_numbers={"+912233445566"}
    )
    assert cost == OWN_LINE_PAISE and text == "Own-line call, 1 min"


def test_only_numbers_clearly_outside_india_are_flagged():
    for number in ("+919876543210", "9876543210", "09876543210", "919876543210", "00919876543210", "web", "", None):
        assert not is_outside_india(number), number
    for number in ("+14155550123", "+971501234567", "+447911123456", "0014155550123", "14155550123"):
        assert is_outside_india(number), number


def test_there_is_no_rate_for_calls_outside_india():
    import app.services.credits as credits

    assert not hasattr(credits, "destination") and not hasattr(credits, "is_india")
    # Old ledger rows written for abroad calls are still read as outbound calls.
    assert credits.service_key("call", "Call to another country, 1 min") == "outbound"


def test_premium_voice_multiplies_speech_and_leaves_the_phone_line_once():
    cost, text = _quote(cost_multiplier=2.2, duration_seconds=60)
    assert cost == round(800 * 2.2)
    assert "x 2.2" in text
    cost, text = _quote(direction="inbound", cost_multiplier=2.5, duration_seconds=120)
    assert cost == round(2 * 450 * 2.5) and "x 2.5" in text


def test_the_price_card_the_page_shows_matches_what_a_call_is_charged():
    card = credit_prices(450, 800)
    assert card["credit_paise"] == 100
    assert "international" not in card
    assert set(card) == {"credit_paise", "india", "messages"}
    india_out = next(row for row in card["india"] if row["id"] == "outbound")
    assert india_out["paise"] == 800
    assert price_card(
        inbound_paise=450, outbound_paise=800, own_line_paise=250,
        whatsapp_paise=150, sms_paise=75, email_paise=20,
    )["messages"][0]["paise"] == 150
