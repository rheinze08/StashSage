# utils/scrape_dev_utils.py  – “Dawn-ID printer with fetch batches”
from __future__ import annotations

import os, time, json, base64, subprocess
from typing import Set, Tuple, List

import pyautogui
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
)

# ── interval helpers ────────────────────────────────────────────────────────

def _add_block_pattern(lst: list[tuple[int,int]], start: int, stop: int, step: int) -> None:
    ptr = start
    while ptr <= stop:
        if (ptr - 1) % step == step - 1:
            lst.append((ptr, ptr)); ptr += 1
        else:
            end = min(ptr + (step - 2), stop)
            lst.append((ptr, end)); ptr = end + 1

def exalted_intervals() -> list[tuple[int,int]]:
    iv = [(1,1), (2,2)]
    # iv = [(1,1)]
    # _add_block_pattern(iv,   2,  50,  5)
    # _add_block_pattern(iv,  51, 100, 10)
    # _add_block_pattern(iv, 101, 200, 20)
    # _add_block_pattern(iv, 201, 500, 25)
    return iv

def chaos_intervals()  -> list[tuple[int,int]]: return [(i,i) for i in range(1,2)]   # 21
def divine_intervals() -> list[tuple[int,int]]: return [(i,i) for i in range(1,2)]   # 11

# ── UI helpers ─────────────────────────────────────────────────────────────

def ensure_filters_visible(driver):
    """Make sure the 'Advanced Filters' pane is open."""
    try:
        pane = driver.find_element(By.CSS_SELECTOR, "div.search-bar.search-advanced")
        if "search-advanced-hidden" in pane.get_attribute("class"):
            # updated button lookup
            btn = driver.find_element(By.XPATH, "//button[contains(@class,'toggle-search-btn')]")
            driver.execute_script("arguments[0].click();", btn)
            WebDriverWait(driver, 5).until(
                lambda d: "search-advanced-hidden" not in pane.get_attribute("class")
            )
    except (NoSuchElementException, TimeoutException) as e:
        print(f"[WARN] Couldn't ensure filters visible: {e}")

def js_click(driver, elem):
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", elem)
    driver.execute_script("arguments[0].click();", elem)
    time.sleep(0.1)

def toggle_if_off(driver, xpath: str):
    try:
        ensure_filters_visible(driver)
        btn = driver.find_element(By.XPATH, xpath)
        if "off" in btn.get_attribute("class"):
            js_click(driver, btn)
    except Exception:
        pass

def apply_sub_filter(driver, name: str, val: str):
    try:
        ensure_filters_visible(driver)
        title = driver.find_element(
            By.XPATH,
            f"//div[contains(@class,'filter-title') and contains(normalize-space(.), '{name}')]"
        )
        parent = title.find_element(
            By.XPATH,
            "./ancestor::*[contains(@class,'filter-body') or contains(@class,'filter-property')]"
        )
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", parent)

        if name == "Seller Account":
            inp = parent.find_element(By.CSS_SELECTOR, "input.form-control.text")
            inp.clear(); inp.send_keys(val); time.sleep(0.01)
        else:
            if name == "Item Category":
                val = val.replace("_", " ")  # "Body_Armour" → "Body Armour"
            dd = parent.find_element(
                By.CSS_SELECTOR,
                "div.multiselect.filter-select input.multiselect__input"
            )
            js_click(driver, dd)
            dd.clear(); dd.send_keys(val); dd.send_keys(Keys.RETURN); time.sleep(0.01)
    except Exception:
        pass

def find_price_inputs(driver) -> Tuple:
    try:
        ensure_filters_visible(driver)
        title = driver.find_element(
            By.XPATH,
            "//div[contains(@class,'filter-title') and contains(normalize-space(.), 'Buyout Price')]"
        )
        parent = title.find_element(
            By.XPATH,
            "./ancestor::*[contains(@class,'filter-body') or contains(@class,'filter-property')]"
        )
        return parent.find_elements(By.CSS_SELECTOR, "input.form-control.minmax")[:2]
    except Exception:
        return None, None

def select_currency_via_keyboard(downs: int):
    pyautogui.hotkey("shift", "tab"); time.sleep(0.1)
    for _ in range(downs):
        pyautogui.press("down"); time.sleep(0.1)
    pyautogui.press("enter"); time.sleep(0.5)

def set_buyout_range(mi, ma, lo: int, hi: int):
    mi.clear(); ma.clear()
    mi.send_keys(str(lo)); ma.send_keys(str(hi)); time.sleep(0.1)

def set_item_description(driver, text: str = ""):
    if not text:
        return
    try:
        inp = driver.find_element(
            By.XPATH,
            "/html/body/div[1]/div/div[1]/div[5]/div[4]/div/div[1]/div[1]/div/div[2]/input"
        )
        inp.clear(); inp.send_keys(text); inp.send_keys(Keys.ENTER); time.sleep(1)
    except Exception:
        pass

# ── DevTools capture ────────────────────────────────────────────────────────

def _extract_dawn_payloads(driver, seen: Set[str]) -> List[dict]:
    payloads: List[dict] = []
    for entry in driver.get_log("performance"):
        try:
            msg = json.loads(entry["message"])["message"]
            if msg.get("method") != "Network.responseReceived":
                continue
            url = msg["params"]["response"]["url"]
            if "Dawn%20" not in url:
                continue

            rid = msg["params"]["requestId"]
            if rid in seen:
                continue
            seen.add(rid)

            body_raw = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": rid})
            body     = body_raw["body"]
            if body_raw.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", "ignore")
            blob = json.loads(body)

            ids = blob.get("result", [])
            sid = blob.get("id")
            if isinstance(sid, str) and isinstance(ids, list) and ids:
                payloads.append({"search_id": sid, "ids": [str(x) for x in ids if isinstance(x, str)]})
        except Exception:
            continue
    return payloads

# ── Main scraper ────────────────────────────────────────────────────────────

def scrape_trade(
    sub_filters: dict[str,str] | None = None,
    *, output_path: str | None = None, wait_interval: int = 6,
):
    if sub_filters is None:
        sub_filters = {
            "Item Rarity": "Rare",
            "Listed": "Up to 2 weeks ago",
            "Identified": "Yes",
        }

    currency_passes = [
        ("Exalted Orb", exalted_intervals(), 4),
        ("Chaos Orb",   chaos_intervals(),   6),
        ("Divine Orb",  divine_intervals(),  9),
    ]

    FILTER_TOGGLES = {
        "Type Filters":      "//button[contains(.,'Type Filters')]",
        "Equipment Filters": "//button[contains(.,'Equipment Filters')]",
        "Requirements":      "//button[contains(.,'Requirements')]",
        "Waystone Filters":  "//button[contains(.,'Waystone Filters')]",
        "Miscellaneous":     "//button[contains(.,'Miscellaneous')]",
        "Trade Filters":     "//button[contains(.,'Trade Filters')]",
        "Stat Filters":      "//button[contains(.,'Stat Filters')]",
    }

    # ── launch Chrome
    pyautogui.hotkey("win", "r"); time.sleep(1)
    pyautogui.typewrite(
        'chrome --remote-debugging-port=9222 '
        '--user-data-dir="C:\\selenium\\ChromeProfile" '
        '--disable-popup-blocking\n'
    )
    time.sleep(2)
    pyautogui.hotkey("ctrl", "l"); time.sleep(1)
    pyautogui.write("https://www.pathofexile.com/trade2/", interval=0.01)
    pyautogui.press("enter")
    time.sleep(0.5)
    pyautogui.press("enter")      # Force navigation or reload
    time.sleep(10)

    # ── attach Selenium
    opts = Options()
    opts.add_experimental_option("debuggerAddress", "localhost:9222")
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    opts.add_argument("--disable-popup-blocking")
    driver = webdriver.Chrome(options=opts)

    try:
        # select league
        pyautogui.press("tab"); time.sleep(0.5)
        pyautogui.typewrite("PoE2 - Dawn of the Hunt", interval=0.05)
        pyautogui.press("enter"); time.sleep(1)

        driver.execute_cdp_cmd("Network.enable", {})
        seen_rids: Set[str] = set()

        # prepare incremental JSON file
        results_path = None
        first_entry = False
        if output_path:
            results_path = output_path.replace(".xlsx", ".json")
            os.makedirs(os.path.dirname(results_path) or ".", exist_ok=True)
            with open(results_path, "w", encoding="utf-8") as f:
                f.write("[\n")
            first_entry = True

        main_handle = driver.current_window_handle

        # helper to reload & prep DOM
        def reload_dom_state():
            driver.get("https://www.pathofexile.com/trade2/")
            time.sleep(5)
            ensure_filters_visible(driver)
            for xp in FILTER_TOGGLES.values():
                toggle_if_off(driver, xp)
            for k, v in sub_filters.items():
                apply_sub_filter(driver, k, v)
                time.sleep(1.0)  # give DOM a chance to settle after each filter
            set_item_description(driver, sub_filters.get("Searched Item", ""))

        # ── iterate currencies / price ranges ────────────────────────────────
        for cur, intervals, downs in currency_passes:
            print(f"\n=== {cur} pass ===")

            # (1) full reset once per currency
            reload_dom_state()
            min_inp, max_inp = find_price_inputs(driver)
            if not min_inp or not max_inp:
                print("→ Could not re-find inputs — skipping this currency pass")
                continue

            # (2) choose currency exactly once
            min_inp.click(); time.sleep(0.2)
            select_currency_via_keyboard(downs)

            # (3) run all intervals for this currency without touching the dropdown again
            for lo, hi in intervals:
                print(f"[Search] {cur} {lo}–{hi}")

                # 🔁 Re-acquire fresh references every time
                print('Check 1')
                min_inp, max_inp = find_price_inputs(driver)
                if not min_inp or not max_inp:
                    print("  → Could not find price inputs for interval — skipping")
                    continue

                print('Check 2')
                set_buyout_range(min_inp, max_inp, lo, hi)

                print('Check 3')
                # click Search
                try:
                    WebDriverWait(driver, 5).until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "button.btn.search-btn"))
                    ).click()
                except Exception:
                    print("  → Search click failed; skipping")
                    continue

                time.sleep(wait_interval)

                # gather all fetch JSONs for this interval
                interval_results: List[dict] = []

                for payload in _extract_dawn_payloads(driver, seen_rids):
                    sid, ids = payload["search_id"], payload["ids"]
                    batches = [ids[i:i+10] for i in range(0, len(ids), 10)]
                    for idx, batch in enumerate(batches, start=1):
                        fetch_url = (
                            "https://www.pathofexile.com/api/trade2/fetch/"
                            + ",".join(batch)
                            + f"?query={sid}"
                        )
                        print(f"  → Fetch {idx}/{len(batches)}: {fetch_url}")

                        driver.switch_to.new_window("tab")
                        driver.get(fetch_url)
                        time.sleep(3)

                        try:
                            body = driver.find_element(By.TAG_NAME, "body").text
                            interval_results.append(json.loads(body))
                        except Exception as e:
                            print(f"[ERR] parse fetch JSON: {e}")
                        finally:
                            driver.close()
                            driver.switch_to.window(main_handle)
                            time.sleep(1)

                # ⬇️ write all results from this interval in one go
                if results_path and interval_results:
                    with open(results_path, "a", encoding="utf-8") as f:
                        for parsed in interval_results:
                            if first_entry:
                                f.write("  " + json.dumps(parsed))
                                first_entry = False
                            else:
                                f.write(",\n  " + json.dumps(parsed))

        # ── finalize JSON file ───────────────────────────────────────────────
        if results_path:
            with open(results_path, "a", encoding="utf-8") as f:
                f.write("\n]\n")
            print(f"[INFO] JSON written → {results_path}")

    finally:
        try:
            driver.quit()
        except Exception:
            pass
        subprocess.run("taskkill /F /IM chrome.exe /T", shell=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
