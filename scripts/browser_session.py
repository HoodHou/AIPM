"""A private Headless Shell and temporary browser context for one UI test run."""

from contextlib import closing, contextmanager

from playwright.sync_api import sync_playwright


@contextmanager
def browser_session():
    # Without a desktop browser channel, Playwright launches its headless-shell binary.
    # The driver owns the process, its private pipe and its temporary profile.
    with sync_playwright() as playwright:
        with closing(playwright.chromium.launch(headless=True)) as browser:
            with closing(browser.new_context(viewport={"width": 1440, "height": 850})) as context:
                yield context
