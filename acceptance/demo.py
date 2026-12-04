"""Record the MVP browser journey on a separately deployed synthetic demo."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

PASSWORD = "synthetic-example-only"


def pause(page):
    page.wait_for_timeout(1700)


def sign_in(page, base, username):
    page.goto(base)
    sign_out = page.get_by_role("button", name="Sign out")
    if sign_out.count():
        sign_out.click()
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(sign_out).to_be_visible()


def send(page, text):
    chat = page.locator("#chat")
    chat.locator("textarea").fill(text)
    with page.expect_response(lambda response: response.url.endswith("/messages") and response.request.method == "POST") as response:
        chat.get_by_role("button", name="Send", exact=True).click()
    assert response.value.ok, response.value.status
    return response.value.json()


def transition(page, label, state):
    with page.expect_response("**/transitions") as response:
        page.get_by_role("button", name=label, exact=True).click()
    assert response.value.ok, response.value.status
    expect(page.get_by_role("heading", name=state, exact=True)).to_be_visible()
    page.get_by_role("heading", name=state, exact=True).scroll_into_view_if_needed()
    pause(page)


def journey(page, base):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    sign_in(page, base, "guest-cedar")
    assert send(page, "What time is breakfast?")["sources"]
    assert send(page, "Where can I park my car?")["sources"]
    assert send(page, "The air conditioner in my room is broken.")["status"] == "draft"
    button = page.get_by_role("button", name="Confirm and send", exact=True)
    button.scroll_into_view_if_needed()
    pause(page)
    with page.expect_response(lambda response: response.url.endswith("/service-requests") and response.request.method == "POST") as sent:
        button.click()
    assert sent.value.status == 201
    item = sent.value.json()
    confirmation = page.get_by_text("Request registered", exact=False)
    expect(confirmation).to_be_visible()
    pause(page)
    sign_in(page, base, "desk-cedar")
    page.get_by_role("link", name=item["number"], exact=True).click()
    page.get_by_label("Assignee").select_option("tech-cedar")
    transition(page, "Assign", "Assigned")
    sign_in(page, base, "tech-cedar")
    page.get_by_role("link", name=item["number"], exact=True).click()
    transition(page, "Accept", "In progress")
    resolution = "Cooling restored and verified at the thermostat."
    page.get_by_label("Resolution visible to guest").fill(resolution)
    transition(page, "Resolve", "Resolved")
    sign_in(page, base, "desk-cedar")
    page.get_by_role("link", name=item["number"], exact=True).click()
    transition(page, "Close", "Closed")
    sign_in(page, base, "guest-cedar")
    page.get_by_role("link", name=item["number"], exact=True).click()
    expect(page.get_by_role("heading", name="Closed", exact=True)).to_be_visible()
    expect(page.get_by_text(resolution, exact=True)).to_be_visible()
    pause(page)
    assert not errors, errors
    return item["number"]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--base-url", default="http://127.0.0.1:18084")
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--channel", default="chrome")
    args = cli.parse_args()
    target = urlparse(args.base_url)
    if target.scheme != "http" or target.hostname not in ("127.0.0.1", "localhost"):
        cli.error("Use a local synthetic demo URL.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel, headless=True)
        size = {"width": 1120, "height": 840}
        context = browser.new_context(viewport=size, record_video_dir=temporary, record_video_size=size)
        page = context.new_page()
        number = journey(page, args.base_url)
        context.close()
        page.video.save_as(args.output)
        browser.close()
    print(json.dumps({"result": "passed", "request": number, "video": str(args.output)}))


if __name__ == "__main__":
    main()
