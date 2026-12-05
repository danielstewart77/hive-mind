"""An administrator narrows the minds list to one person (feature 980, story 972).

The second approved behaviour: an administrator who narrows the settings list
to one person sees that person's minds and nobody else's. The narrowing is
done by the page, so it is driven in a real Chromium served by the app itself
(`browser_page`, which needs playwright and its Chromium). Only the gateway,
where the process stops being ours, is replaced.
"""

from unittest.mock import patch

import main as main_mod
from browser_page import ORIGIN, browser, signed_in_client

_MINDS = [
    {"name": "ada", "id": "id-ada", "owner": "daniel", "gateway_url": "http://ada:8420"},
    {"name": "bilby", "id": "id-bilby", "owner": "Sloan", "gateway_url": "http://bilby:8420"},
    {"name": "bob", "id": "id-bob", "owner": "daniel", "gateway_url": "http://bob:8420"},
    {"name": "cleo", "id": "id-cleo", "owner": "sloan", "gateway_url": "http://cleo:8420"},
    {"name": "dex", "id": "id-dex", "owner": "", "gateway_url": "http://dex:8420"},
]

_NAMES = """() => Array.from(document.querySelectorAll('#minds-table tr[data-row-href] .entity-copy a'))
  .map(a => a.textContent).sort()"""


async def _gateway(path, *args, **kwargs):
    return _MINDS if path == "/broker/minds" else []


def _narrowed_to(page, who):
    page.locator("#mind-owner").select_option(who)
    return page.evaluate(_NAMES)


def test_an_administrator_who_narrows_the_list_to_one_person_sees_that_persons_minds_and_nobody_elses(monkeypatch):
    client = signed_in_client(monkeypatch, "narrowing")
    with patch.object(main_mod, "_gateway_json", new=_gateway), browser(client) as context:
        page = context(1280, 900).new_page()
        page.goto(ORIGIN + "/minds")
        page.wait_for_selector("#minds-table tr[data-row-href]")
        everyone = page.evaluate(_NAMES)
        daniels = _narrowed_to(page, "daniel")
        sloans = _narrowed_to(page, "sloan")

    assert everyone == ["ada", "bilby", "bob", "cleo", "dex"]
    assert daniels == ["ada", "bob"]
    # Two spellings of one person are one person.
    assert sloans == ["bilby", "cleo"]
