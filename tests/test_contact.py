import ui


def test_contact_takes_a_username_or_a_link():
    assert ui.contact_url("@somebody") == ui.contact_url("somebody") == "https://t.me/somebody"
    assert ui.contact_url("https://example.com/me") == "https://example.com/me"


def test_help_screen_has_the_contact_button():
    assert ui.CONTACT_URL in [b.url for row in ui.help_nav("help_1").inline_keyboard for b in row]
