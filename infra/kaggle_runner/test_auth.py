import json
from playwright.sync_api import sync_playwright

COOKIES_PATH = "/home/oasis/.kaggle_session/cookies_playwright.json"
URL = "https://www.kaggle.com/code/oasisapplications/sd-wan/edit"

with open(COOKIES_PATH) as f:
    cookies = json.load(f)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    context = browser.new_context()
    context.add_cookies(cookies)
    page = context.new_page()
    page.goto(URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(10000)

    body_text = page.inner_text("body")
    idx = body_text.lower().find("queue")
    if idx == -1:
        idx = body_text.lower().find("waiting")
    if idx != -1:
        print("--- найдено ---")
        print(body_text[max(0, idx-100): idx+200])
    else:
        print("Не найдено. Первые 500 символов:")
        print(body_text[:500])

    browser.close()
