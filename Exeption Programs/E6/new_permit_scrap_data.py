import threading
import time
import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException
import psycopg2
import requests
import io
import numpy as np
from ocr_module import extract_text, special_character_remover
from psycopg2 import extras
from typing import Tuple
from config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER, SELENIUM_PROCESSING, SELENIUM_REMOTE_URL
from selenium_grid_manager import assert_grid_ready
from vehicle_number_utils import is_vehicle_number_eligible, normalize_vehicle_number
from PIL import Image

URL = "https://parivahan.gov.in/"
WAIT_TIME = 30
ELEMENT_WAIT = 15

# Temporary switch: set to True to use the checkpostmaster lookup phase.
CHECK_CHECKPOSTMASTER_TABLE = True

CAPTCHA_SELECTOR = "#captcha_image img"        # stable wrapper + img
REFRESH_SELECTOR = "#captcha_image_btn"        # the circular-arrow button

_thread_remote_url = threading.local()

# The E06 worker imports this module through this stable interface when the
# file is installed as web_scrap_for_permit.py.
PERMIT_FIELDS = ["Permit Type", "Permit/Authorization No", "Permit Validity"]
SCRAPE_HEADLESS = True


def apply_scrape_settings(scrape_cfg=None):
    """Apply the Selenium settings passed by E06's website worker."""
    global SELENIUM_PROCESSING, SELENIUM_REMOTE_URL, SCRAPE_HEADLESS
    cfg = scrape_cfg
    if not cfg:
        try:
            from common.selenium_scrape_config import load_selenium_scrape_config

            cfg = load_selenium_scrape_config(program="E6")
        except Exception:
            cfg = {}
    if cfg.get("use_grid") is not None:
        SELENIUM_PROCESSING = bool(cfg["use_grid"])
    if cfg.get("selenium_remote_url"):
        SELENIUM_REMOTE_URL = str(cfg["selenium_remote_url"]).strip()
    if cfg.get("headless") is not None:
        SCRAPE_HEADLESS = bool(cfg["headless"])


def get_db_connection():
    """Create and return a PostgreSQL database connection"""
    try:
        conn = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME,
            user=DB_USER,
            password=DB_PASSWORD
        )
        print("[DB] Connection established")
        return conn
    except psycopg2.Error as e:
        print(f"[DB-ERROR] Error connecting to database: {e}")
        return None

def check_and_restore_db_connection(conn):
    """
    Check if connection is still open. If closed, reconnect.
    
    Args:
        conn: PostgreSQL connection object
        
    Returns:
        conn: Open PostgreSQL connection (new if old one was closed)
    """
    if conn is None:
        print("[DB] Connection is None, creating new connection...")
        return get_db_connection()
    
    try:
        # Try to execute a simple query to check if connection is alive
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
        print("[DB] Connection is healthy")
        return conn
    except (psycopg2.InterfaceError, psycopg2.OperationalError) as e:
        print(f"[DB-WARNING] Connection closed ({e}), reconnecting...")
        try:
            conn.close()
        except:
            pass
        
        # Try to reconnect
        new_conn = get_db_connection()
        if new_conn:
            print("[DB] Successfully reconnected to database")
            return new_conn
        else:
            print("[DB-ERROR] Could not reconnect to database")
            return None
    except Exception as e:
        print(f"[DB-ERROR] Error checking connection: {e}")
        return conn

def setup_driver(remote_url=None):
    if remote_url is None:
        remote_url = getattr(_thread_remote_url, "value", None)
    try:
        options = webdriver.ChromeOptions()

        if SCRAPE_HEADLESS or (
            sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or "").strip()
        ):
            options.add_argument("--headless=new")
        
        # Keep the browser headed and allow the site to load images/popups.
        options.add_argument('--disable-gpu')
        options.page_load_strategy = 'normal'
        
        # Stability and compatibility options
        options.add_argument('--no-sandbox')
        options.add_argument('--disable-dev-shm-usage')
        options.add_argument('--disable-extensions')
        options.add_argument('--disable-software-rasterizer')
        options.add_argument('--disable-background-timer-throttling')
        options.add_argument('--disable-backgrounding-occluded-windows')
        options.add_argument('--disable-renderer-backgrounding')
        options.add_argument('--disable-features=TranslateUI')
        options.add_argument('--remote-allow-origins=*')
        options.add_argument('--disable-web-security')
        options.add_argument('--allow-running-insecure-content')
        options.add_argument('--disable-popup-blocking')
        options.add_argument('--disable-blink-features=AutomationControlled')
        options.add_experimental_option('excludeSwitches', ['enable-automation'])
        options.add_experimental_option('useAutomationExtension', False)
        
        # User agent to avoid detection
        options.add_argument('--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
        
        # Preferences
        prefs = {
            "profile.managed_default_content_settings.images": 1,
            "profile.default_content_setting_values.notifications": 2,
            "profile.default_content_settings.popups": 1
        }
        options.add_experimental_option("prefs", prefs)

        if remote_url:
            assert_grid_ready(remote_url)
            driver = webdriver.Remote(command_executor=remote_url, options=options)
            print(f"Browser connected to Selenium Grid: {remote_url}")
        else:
            # Try to create local driver with service
            try:
                driver = webdriver.Chrome(options=options)
            except Exception as e1:
                print(f"  [WARN] First attempt failed: {e1}")
                print("  [INFO] Retrying with explicit service configuration...")
                try:
                    service = Service()
                    driver = webdriver.Chrome(service=service, options=options)
                except Exception as e2:
                    print(f"  [WARN] Second attempt failed: {e2}")
                    print("  [INFO] Retrying with minimal options...")
                    minimal_options = webdriver.ChromeOptions()
                    minimal_options.add_argument('--no-sandbox')
                    minimal_options.add_argument('--disable-dev-shm-usage')
                    driver = webdriver.Chrome(options=minimal_options)
        
        try:
            driver.maximize_window()
        except Exception as e:
            print(f"  [WARNING] Could not maximize window: {e}")
            # Continue anyway - window might already be maximized
        
        # Verify driver is responsive (without JavaScript test to avoid Runtime.evaluate issues)
        try:
            _ = driver.current_url
            print("Browser launched successfully - Driver is responsive")
        except Exception as url_error:
            print(f"  [ERROR] Driver is not responsive: {url_error}")
            try:
                driver.quit()
            except:
                pass
            return None
        
        return driver
        
    except WebDriverException as e:
        print(f"Browser setup failed: {e}")
        import traceback
        print(f"Full error traceback:\n{traceback.format_exc()}")
        return None
    except Exception as e:
        print(f"Unexpected error during browser setup: {e}")
        import traceback
        print(f"Full error traceback:\n{traceback.format_exc()}")
        return None

def wait_for_page_load(driver, wait, timeout=30):
    """Wait for page to completely load."""
    try:
        print("Waiting for page to load completely...")
        wait.until(lambda driver: driver.execute_script("return document.readyState") == "complete")
        print("Page loaded completely")
        return True
    except Exception as e:
        print(f"Page load timeout: {e}")
        return False

def close_mobile_popup(driver, wait):
    """Close the mobile number update popup if it appears."""
    try:
        popup_text_xpath = "//span[contains(@class, 'english') and contains(text(), 'Update Your Mobile Number')]"
        popup_text = WebDriverWait(driver, 10).until(EC.visibility_of_element_located((By.XPATH, popup_text_xpath)))
        if popup_text:
            close_button_xpath = "//button[contains(@class, 'btn-close') and contains(@class, 'position-absolute')]"
            close_button = WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.XPATH, close_button_xpath)))
            close_button.click()
            print("Mobile number popup closed")
            time.sleep(2)
            return True
    except TimeoutException:
        return False
    except Exception as e:
        print(f"Error handling mobile popup: {e}")
        return False

def select_state_chhattisgarh(driver, wait):
    """Select Chhattisgarh from the state selection interface."""
    for attempt in range(3):
        try:
            print(f"Selecting Chhattisgarh state (attempt {attempt+1})")
            state_selectors = [
                "//div[contains(text(), 'Select State Name')]",
                "//span[contains(text(), 'Select State Name')]",
                "//a[contains(text(), 'Select State Name')]",
                "//button[contains(text(), 'Select State Name')]",
                "//*[contains(text(), 'Select State Name') and contains(@class, 'select')]",
                "//*[contains(text(), 'Select State Name')]"
            ]
            state_element = None
            for selector in state_selectors:
                try:
                    state_element = WebDriverWait(driver, 5).until(
                        EC.element_to_be_clickable((By.XPATH, selector))
                    )
                    print(f"Found state selection element with: {selector}")
                    break
                except:
                    continue

            if not state_element:
                print("Could not find state selection element")
                return False

            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", state_element)
            time.sleep(1)
            print("Clicking state selection element...")
            state_element.click()
            time.sleep(2)

            chhattisgarh_selectors = [
                "//div[contains(text(), 'CHHATTISGARH')]",
                "//span[contains(text(), 'CHHATTISGARH')]",
                "//a[contains(text(), 'CHHATTISGARH')]",
                "//li[contains(text(), 'CHHATTISGARH')]",
                "//option[contains(text(), 'CHHATTISGARH')]",
                "//*[contains(text(), 'CHHATTISGARH') and contains(@class, 'option')]",
                "//*[contains(text(), 'CHHATTISGARH')]"
            ]
            chhattisgarh_element = None
            for selector in chhattisgarh_selectors:
                try:
                    chhattisgarh_element = WebDriverWait(driver, 5).until(
                        EC.element_to_be_clickable((By.XPATH, selector))
                    )
                    print(f"Found Chhattisgarh option with: {selector}")
                    break
                except:
                    continue

            if not chhattisgarh_element:
                print("Could not find Chhattisgarh option")
                return False

            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", chhattisgarh_element)
            time.sleep(1)
            print("Clicking Chhattisgarh...")
            chhattisgarh_element.click()
            time.sleep(3)

            service_heading_xpath = "//h3[@class='top-space' and contains(text(), 'Service Name')]"
            try:
                WebDriverWait(driver, 10).until(EC.visibility_of_element_located((By.XPATH, service_heading_xpath)))
                print("State selection successful - Service Name section found")
                return True
            except:
                print("Service Name section not found yet")
                print("Retrying state selection...")
                time.sleep(2)
        except Exception as e:
            print(f"Error selecting state on attempt {attempt+1}: {e}")
            time.sleep(2)

    print("Failed to select Chhattisgarh after all attempts")
    return False

def select_service(driver, wait):
    """Select service on the service selection page."""
    for attempt in range(3):
        try:
            print(f"\nSelecting service (attempt {attempt+1})")
            print("Waiting for service dropdown...")
            service_dropdown_xpath = "//span[contains(@class,'ui-selectonemenu-label') and contains(text(),'---Select Service Name---')]"
            service_dropdown = wait.until(EC.element_to_be_clickable((By.XPATH, service_dropdown_xpath)))
            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", service_dropdown)
            time.sleep(1)
            print("Clicking service dropdown...")
            service_dropdown.click()
            time.sleep(2)

            print("Waiting for ADVANCE PAYMENT OF ODC EXEMPTION FEE option...")
            service_option_xpath = "//li[contains(@data-label, 'ADVANCE PAYMENT OF ODC EXEMPTION FEE')]"
            service_option = wait.until(EC.element_to_be_clickable((By.XPATH, service_option_xpath)))
            print("Selecting ADVANCE PAYMENT OF ODC EXEMPTION FEE...")
            service_option.click()
            time.sleep(2)

            print("Selected service: ADVANCE PAYMENT OF ODC EXEMPTION FEE")
            print("Waiting for Go button...")
            go_button_xpath = "//button[.//span[contains(text(), 'Go')]]"
            go_button = wait.until(EC.element_to_be_clickable((By.XPATH, go_button_xpath)))
            print("Clicking Go button...")
            go_button.click()

            print("Waiting for vehicle entry page...")
            time.sleep(5)

            vehicle_input_xpath = "//input[@type='text' and @maxlength='10']"
            try:
                WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.XPATH, vehicle_input_xpath)))
                print("Successfully loaded vehicle entry page")
                return True
            except:
                print("Vehicle entry page not loaded, retrying...")
                driver.execute_script("location.reload()")
                time.sleep(3)
        except Exception as e:
            print(f"Error selecting service: {e}")
            driver.execute_script("location.reload()")
            time.sleep(3)

    print("Failed to select service after multiple attempts")
    return False

def navigate_to_tax_page(driver, wait):
    """Navigate from parivahan.gov.in to the tax collection page."""
    try:
        print("Opening parivahan.gov.in...")
        driver.get(URL)

        if not wait_for_page_load(driver, wait):
            return False

        popup_closed = close_mobile_popup(driver, wait)
        if popup_closed:
            print("Mobile number popup closed")
        else:
            print("No mobile number popup found")

        print("Hovering over Online Services...")
        online_services_xpath = "//a[@id='Online' and contains(@class, 'parent-link-with-submenu')]"
        online_services = wait.until(EC.element_to_be_clickable((By.XPATH, online_services_xpath)))
        ActionChains(driver).move_to_element(online_services).pause(2).perform()
        time.sleep(3)

        print("Clicking Checkpost Tax...")
        checkpost_tax_xpath = "//a[@href='/en/node/579' and contains(@class, 'second-child-menu')]"
        checkpost_tax = wait.until(EC.element_to_be_clickable((By.XPATH, checkpost_tax_xpath)))
        checkpost_tax.click()

        print("Waiting for Checkpost Tax page to load...")
        checkpost_title_xpath = "//span[@class='field field--name-title field--type-string field--label-hidden' and contains(text(), 'Checkpost Tax')]"
        wait.until(EC.visibility_of_element_located((By.XPATH, checkpost_title_xpath)))
        print("Checkpost Tax page loaded successfully")

        if not select_state_chhattisgarh(driver, wait):
            print("Failed to select Chhattisgarh state")
            return False

        print("Waiting for Service Name section...")
        service_heading_xpath = "//h3[@class='top-space' and contains(text(), 'Service Name')]"
        wait.until(EC.visibility_of_element_located((By.XPATH, service_heading_xpath)))
        print("Service Name section is visible")

        if not select_service(driver, wait):
            print("Failed to select service")
            return False

        print("Successfully navigated to vehicle entry page")
        return True

    except Exception as e:
        print(f"Error navigating to tax page: {e}")
        return False

def safe_click(driver, wait, xpath, description="element", timeout=15):
    """Safely click element with proper waits."""
    try:
        print(f"Waiting for {description} to be clickable...")
        elem = WebDriverWait(driver, timeout).until(EC.element_to_be_clickable((By.XPATH, xpath)))
        print(f"Clicking {description}...")
        elem.click()
        time.sleep(1)
        print(f"Successfully clicked {description}")
        return True
    except TimeoutException:
        print(f"Timeout: could not find or click {description}")
        return False
    except Exception as e:
        print(f"Error clicking {description}: {e}")
        return False


def fill_input_with_events(driver, element, value):
    """Fill an input and notify the page's JavaScript listeners."""
    element.click()
    element.clear()
    element.send_keys(value)
    driver.execute_script(
        """
        const element = arguments[0];
        for (const eventName of ['input', 'change', 'keyup', 'blur']) {
            element.dispatchEvent(new Event(eventName, {bubbles: true}));
        }
        """,
        element,
    )


def get_captcha_element(driver, timeout=10):
    """Wait for and return the captcha <img> element."""
    return WebDriverWait(driver, timeout).until(
        EC.presence_of_element_located((By.CSS_SELECTOR, CAPTCHA_SELECTOR))
    )

def refresh_captcha(driver, timeout=10):
    """Click the refresh button and wait for a new captcha image."""
    old_src = get_captcha_element(driver).get_attribute("src")
    driver.find_element(By.CSS_SELECTOR, REFRESH_SELECTOR).click()

    def src_changed(d):
        try:
            return get_captcha_element(d).get_attribute("src") != old_src
        except Exception:
            return False

    WebDriverWait(driver, timeout).until(src_changed)
    time.sleep(0.5)  # let the glyphs finish rendering
    return get_captcha_element(driver)

def grab_captcha(driver):
    """Convenience wrapper: locate element, then extract pixels."""
    element = get_captcha_element(driver)
    return get_captcha_image(driver, element)

def get_captcha_from_screenshot(driver, captcha_element):
    """Take screenshot of captcha element and convert to numpy array"""
    try:
        # Take screenshot of the element
        import os
        temp_file = "temp_captcha.png"
        captcha_element.screenshot(temp_file)
        
        # Read the image and convert to numpy array
        img = Image.open(temp_file)
        # Convert to RGB if needed (screenshots might be RGBA)
        if img.mode != 'RGB':
            img = img.convert('RGB')
        img_array = np.array(img)
        
        # Clean up temp file
        if os.path.exists(temp_file):
            os.remove(temp_file)
        
        return img_array
    except Exception as e:
        print(f"Error taking screenshot: {e}")
        raise


def _wait_captcha_loaded(driver, img_el, timeout=10):
    """Wait until the <img> is fully decoded and has real size."""
    WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script(
            "var i=arguments[0];return i.complete && i.naturalWidth>0;", img_el
        )
    )
    time.sleep(0.3)  # let rendering settle


def get_captcha_image(driver, captcha_element):
    """Return the captcha exactly as displayed (no re-download)."""
    _wait_captcha_loaded(driver, captcha_element)
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center'});", captcha_element
    )
    png = captcha_element.screenshot_as_png
    img = Image.open(io.BytesIO(png)).convert("RGB")
    return np.array(img)


def solve_captcha(driver, captcha_locator, input_locator, submit=False,
                  max_attempts=3, refresh_locator=None):
    for attempt in range(1, max_attempts + 1):
        print(f"[CAPTCHA] Attempt {attempt}/{max_attempts}")

        img_el = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located(captcha_locator)
        )
        src_before = img_el.get_attribute("src")
        array = get_captcha_image(driver, img_el)
        text = special_character_remover(" ".join(extract_text(array))).strip()
        print(f"[CAPTCHA] OCR guess: {text!r}")

        if not text:
            _refresh_captcha(driver, refresh_locator, captcha_locator)
            continue

        # captcha changed while we were reading it -> discard and retry
        img_el = driver.find_element(*captcha_locator)
        if img_el.get_attribute("src") != src_before:
            print("[CAPTCHA] Image changed during OCR, retrying")
            continue

        field = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable(input_locator)
        )
        fill_input_with_events(driver, field, text)

        if not submit:
            return True

        try:
            driver.find_element(By.CSS_SELECTOR, "input.btnSubmit").click()
        except Exception:
            pass
        time.sleep(2)
        if not _captcha_failed(driver):
            return True
        _refresh_captcha(driver, refresh_locator, captcha_locator)

    return False


def _refresh_captcha(driver, refresh_locator, captcha_locator=None):
    if not refresh_locator:
        return
    try:
        old_src = None
        if captcha_locator:
            old_src = driver.find_element(*captcha_locator).get_attribute("src")
        driver.find_element(*refresh_locator).click()
        if captcha_locator:
            WebDriverWait(driver, 10).until(
                lambda d: d.find_element(*captcha_locator).get_attribute("src") != old_src
            )
        time.sleep(0.5)
    except Exception:
        pass

def _captcha_failed(driver):
    try:
        el = driver.find_element(By.ID, "WrongCaptchaError")
        return "display: inline" in (el.get_attribute("style") or "")
    except Exception:
        return False

def navigate_and_solve_captcha(driver, plaza_name, max_attempts=5):
    """Navigate to website and solve captcha. Returns True if successful."""
    try:
        # Navigate to the initial URL
        print("Navigating to IHMCL FASTag portal...")
        driver.get("https://ihmcl.co.in/fastag-user/")
        time.sleep(2)  # Wait for page to load
        
        # Click on "Buy Monthly FASTag Pass" button
        print("Clicking on 'Buy Monthly FASTag Pass' button...")
        buy_button = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.LINK_TEXT, "Buy Monthly FASTag Pass"))
        )
        buy_button.click()
        time.sleep(3)  # Wait for new page to load
        
        # Retry loop for captcha solving
        captcha_solved = False
        for attempt in range(1, max_attempts + 1):
            print(f"\n=== Captcha Attempt {attempt} of {max_attempts} ===")
            
            try:
                # Select plaza from dropdown
                # select_plaza_from_dropdown(driver, plaza_name)
                
                # Solve captcha and submit
                success = solve_captcha(driver)
                
                if success:
                    print("Successfully solved captcha and submitted form!")
                    captcha_solved = True
                    # Wait for next page to load
                    time.sleep(2)
                    return True
                else:
                    if attempt < max_attempts:
                        print(f"Captcha failed. Reloading page for retry {attempt + 1}...")
                        # Reload the page
                        driver.refresh()
                        time.sleep(3)  # Wait for page to reload
                    else:
                        print("Max attempts reached. Failed to solve captcha.")
                        return False
                        
            except Exception as e:
                print(f"Error in attempt {attempt}: {str(e)}")
                if attempt < max_attempts:
                    print("Reloading page and retrying...")
                    driver.refresh()
                    time.sleep(3)
                else:
                    raise
        
        return captcha_solved
        
    except Exception as e:
        print(f"Error navigating and solving captcha: {str(e)}")
        import traceback
        traceback.print_exc()
        return False



def get_vehicle_weight(driver):
    """Extract vehicle weight (GVW) from txt_laden_wt element."""
    weight = "0"
    try:
        print("Getting GVW (Laden Weight)...")
        try:
            weight_element = driver.find_element(By.ID, "txt_laden_wt")
            weight = weight_element.get_attribute('value') or "0"
            print(f"GVW (Laden Weight): {weight}")
        except Exception as e:
            print(f"Could not find laden weight by ID: {e}")
            weight_selectors = [
                "//input[contains(@id, 'laden') and contains(@class, 'ui-state-filled')]",
                "//input[contains(@name, 'laden') and contains(@class, 'ui-state-filled')]",
                "//input[contains(@id, 'weight') and contains(@class, 'ui-state-filled')]",
                "//input[contains(@name, 'weight') and contains(@class, 'ui-state-filled')]"
            ]
            for selector in weight_selectors:
                try:
                    weight_element = driver.find_element(By.XPATH, selector)
                    weight = weight_element.get_attribute('value') or "0"
                    if weight != "0":
                        print(f"Found weight via fallback: {weight}")
                        break
                except:
                    continue

            if weight == "0" or not weight:
                print("Weight is 0 or empty, checking for any weight input...")
                try:
                    all_inputs = driver.find_elements(By.XPATH, "//input[contains(@class, 'ui-state-filled')]")
                    for inp in all_inputs:
                        value = inp.get_attribute('value') or ''
                        if value and value.isdigit() and int(value) > 0:
                            try:
                                parent_text = inp.find_element(By.XPATH, "./ancestor::tr[1] | ./ancestor::div[1]").text.lower()
                                if 'weight' in parent_text or 'laden' in parent_text or 'gvw' in parent_text:
                                    weight = value
                                    print(f"Found weight via text analysis: {weight}")
                                    break
                            except:
                                continue
                except Exception as e:
                    print(f"Error in final weight search: {e}")

    except Exception as e:
        print(f"Error in get_vehicle_weight: {e}")

    return weight


def get_vehicle_permit_details(driver):
    """Extract the three permit fields consumed by E06 from the loaded page."""
    def read_value(selectors, *, text=False):
        for by, selector in selectors:
            try:
                element = driver.find_element(by, selector)
                value = element.text if text else element.get_attribute("value")
                value = " ".join(str(value or "").split()).strip()
                if value:
                    return value
            except Exception:
                continue
        return "none"

    return {
        "Permit Type": read_value(
            [
                (By.ID, "permit_type_label"),
                (By.XPATH, "//span[@id='permit_type_label']"),
                (
                    By.XPATH,
                    "//div[.//span[normalize-space()='Permit Type']]"
                    "//span[contains(@class, 'ui-selectonemenu-label')]",
                ),
            ],
            text=True,
        ),
        "Permit/Authorization No": read_value(
            [
                (By.ID, "txt_permit_no"),
                (By.NAME, "txt_permit_no"),
                (By.XPATH, "//input[@id='txt_permit_no']"),
            ]
        ),
        "Permit Validity": read_value(
            [
                (
                    By.XPATH,
                    "//div[.//span[normalize-space()='Permit Validity']]"
                    "//input[contains(@class, 'hasDatepicker')]",
                ),
                (
                    By.XPATH,
                    "//label[.//span[normalize-space()='Permit Validity']]"
                    "/following::input[contains(@class, 'hasDatepicker')][1]",
                ),
                (By.ID, "j_idt540_input"),
            ]
        ),
    }


def _is_populated_detail_value(value):
    """Return True when a vehicle detail field contains an actual response."""
    if value is None:
        return False

    value = " ".join(str(value).split()).strip()
    if not value:
        return False

    normalized = value.casefold()
    return not (
        normalized.startswith("---")
        or "select" in normalized
        or normalized in {"none", "n/a", "na"}
    )


def get_loaded_detail_fields(driver):
    """Read GVW and permit fields to detect a successful detail response."""
    field_locators = {
        "GVW (In Kg.)": [
            (By.ID, "txt_laden_wt"),
            (
                By.XPATH,
                "//span[normalize-space()='GVW (In Kg.)']"
                "/ancestor::div[contains(@class, 'ui-grid-col-3')][1]//input",
            ),
        ],
    }

    loaded_fields = {}
    for field_name, locators in field_locators.items():
        for locator in locators:
            try:
                element = driver.find_element(*locator)
                value = element.get_attribute("value") or element.text
                if _is_populated_detail_value(value):
                    loaded_fields[field_name] = " ".join(str(value).split()).strip()
                    break
            except Exception:
                continue

    for field_name, value in get_vehicle_permit_details(driver).items():
        if _is_populated_detail_value(value):
            loaded_fields[field_name] = value

    return loaded_fields


def details_popup_is_visible(driver):
    """Return True when the site's visible response dialog is present."""
    try:
        return any(
            element.is_displayed()
            for element in driver.find_elements(
                By.XPATH,
                "//div[contains(@class, 'ui-dialog')]",
            )
        )
    except Exception:
        return False


def verification_code_mismatch_popup_is_visible(driver):
    """Return True for the specific Verification Code mismatch popup."""
    try:
        popups = driver.find_elements(By.ID, "popup_content")
        return any(
            popup.is_displayed()
            and "verification code mismatch" in popup.text.casefold()
            for popup in popups
        )
    except Exception:
        return False


def wait_for_details_response(driver, timeout=3):
    """Wait for a popup, a populated GVW field, or a verification mismatch."""
    response_deadline = time.monotonic() + timeout
    while time.monotonic() < response_deadline:
        if verification_code_mismatch_popup_is_visible(driver):
            return "verification_mismatch", {}

        if details_popup_is_visible(driver):
            return "popup", {}

        loaded_fields = get_loaded_detail_fields(driver)
        if loaded_fields:
            return "data", loaded_fields

        time.sleep(0.5)

    return None, {}


def handle_verification_code_mismatch(
    driver, wait, vehicle_no, retry_count, max_retries, df, idx
):
    """Dismiss a verification mismatch and return the next retry count."""
    print(f"[WARNING] Verification Code mismatch for {vehicle_no}; clicking Ok")
    ok_button_xpath = (
        "//div[@id='popup_content']//button["
        ".//span[normalize-space()='Ok' or normalize-space()='OK']"
        "]"
    )
    if not safe_click(driver, wait, ok_button_xpath, "Verification mismatch Ok button"):
        print("[WARNING] Could not click the verification mismatch Ok button")

    if retry_count < max_retries:
        next_retry_count = retry_count + 1
        print(
            f"[RETRY] Retrying vehicle {vehicle_no} after verification mismatch "
            f"({next_retry_count}/{max_retries})..."
        )
        return next_retry_count

    print(f"[SKIP] Verification mismatch persisted for {vehicle_no}; skipping vehicle")
    df.at[idx, "Weight"] = "N/A"
    return None


def click_get_details(driver, wait):
    """Click the page's Get Details button."""
    def enabled_button(d):
        button = d.find_element(By.ID, "getdetails")
        disabled = button.get_attribute("disabled")
        classes = button.get_attribute("class") or ""
        if button.is_displayed() and button.is_enabled() and not disabled and "ui-state-disabled" not in classes:
            return button
        return False

    print("Waiting for Get Details button to be enabled...")
    get_details_btn = WebDriverWait(driver, 15).until(enabled_button)
    driver.execute_script(
        "arguments[0].scrollIntoView({block: 'center'});", get_details_btn
    )
    try:
        get_details_btn.click()
    except Exception as click_error:
        print(f"[WARN] Native Get Details click failed: {click_error}; using JS fallback")
        driver.execute_script("arguments[0].click();", get_details_btn)
    print("[OK] Get Details clicked")

def restart_browser_and_continue(driver):
    """Restart browser and continue."""
    print(f"\n[RESTART] RESTARTING BROWSER...")
    try:
        driver.quit()
        print("Closed current browser session")
    except:
        print("Could not properly close browser")

    time.sleep(3)

    new_driver = setup_driver()
    if not new_driver:
        print("Could not restart browser — aborting")
        return None, None

    new_wait = WebDriverWait(new_driver, WAIT_TIME)

    print("Re-navigating to tax page...")
    if not navigate_to_tax_page(new_driver, new_wait):
        print("Could not navigate to tax page after restart — aborting")
        new_driver.quit()
        return None, None

    print("[OK] Browser restarted successfully")
    return new_driver, new_wait

def insert_vehicle_to_checkpost(cursor, veh_reg_no, weight):
    """Insert or update a single vehicle record into appropriate table based on weight.
    
    - If weight is zero: skip the capacity_vehicle_numbers table
    - For other weights < 100: Insert/Update into capacity_vehicle_numbers table
    - If weight >= 100: Insert/Update into checkpostmaster table
    
    If vehicle exists in checkpostmaster, update its weight.
    If vehicle exists in the target table, update its weight.
    Otherwise, insert new record.
    
    Returns: (success: bool, message: str, table_name: str)
    """
    try:
        # Convert weight to float and validate
        try:
            weight_value = float(weight)
        except (TypeError, ValueError):
            return False, f"Invalid weight: {weight}", None

        # First, check if vehicle exists in checkpostmaster (regardless of target table)
        check_checkpost_query = """
        SELECT COUNT(*) as count
        FROM checkpostmaster
        WHERE "Unique Vehicle Number" = %s
        """
        cursor.execute(check_checkpost_query, (veh_reg_no,))
        checkpost_result = cursor.fetchone()
        exists_in_checkpost = checkpost_result[0] > 0

        # Determine which table to use based on weight
        if weight_value < 100:
            table_name = "capacity_vehicle_numbers"
        else:
            table_name = "checkpostmaster"

        # If vehicle exists in checkpostmaster, always update checkpostmaster
        if exists_in_checkpost:
            update_query = """
            UPDATE checkpostmaster
            SET weight = %s
            WHERE "Unique Vehicle Number" = %s
            """
            cursor.execute(update_query, (weight_value, veh_reg_no))
            return True, f"Updated weight in checkpostmaster", "checkpostmaster"

        if weight_value == 0:
            return False, "Skipped capacity_vehicle_numbers because weight is zero", None

        # Check if vehicle already exists in the target table
        check_query = f"""
        SELECT COUNT(*) as count
        FROM {table_name}
        WHERE "Unique Vehicle Number" = %s
        """
        cursor.execute(check_query, (veh_reg_no,))
        result = cursor.fetchone()

        if result[0] > 0:
            # Update existing record
            update_query = f"""
            UPDATE {table_name}
            SET weight = %s
            WHERE "Unique Vehicle Number" = %s
            """
            cursor.execute(update_query, (weight_value, veh_reg_no))
            return True, f"Updated weight in {table_name}", table_name
        else:
            # Insert new vehicle into the appropriate table
            insert_query = f"""
            INSERT INTO {table_name}
            ("Unique Vehicle Number", "weight")
            VALUES (%s, %s)
            """
            cursor.execute(insert_query, (veh_reg_no, weight_value))
            return True, f"Added successfully to {table_name}", table_name

    except psycopg2.Error as e:
        return False, f"Database error: {e}", None
    except Exception as e:
        return False, f"Error: {e}", None

def process_single_vehicle(driver, wait, vehicle_no, idx, df):
    """Process a single vehicle - extract weight only."""
    max_retries = 5
    retry_count = 0

    while retry_count <= max_retries:
        try:
            print(f"\n{'='*50}")
            print(f"Processing {idx+1}/{len(df)} — Vehicle: {vehicle_no} (Attempt {retry_count + 1})")
            print(f"{'='*50}")

            print("Quick refreshing page...")
            driver.execute_script("location.reload()")
            time.sleep(2)

            vehicle_input_xpath = "//input[@type='text' and @maxlength='10']"

            print("Waiting for Vehicle Number input to be interactable...")
            try:
                input_element = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((By.XPATH, vehicle_input_xpath)))
                print("[OK] Vehicle Number input found and ready")
            except TimeoutException:
                print("[ERROR] Timeout: could not find Vehicle Number input")
                if retry_count < max_retries:
                    retry_count += 1
                    print(f"[RETRY] Attempting browser restart ({retry_count}/{max_retries})...")
                    new_driver, new_wait = restart_browser_and_continue(driver)
                    if new_driver:
                        driver = new_driver
                        wait = new_wait
                        continue
                    else:
                        break
                else:
                    print("[ERROR] Max retries reached")
                    df.at[idx, "Weight"] = "Error - Input Not Found"
                    return driver, wait, False

            try:
                popup_xpath = "//div[contains(@class,'ui-dialog') and contains(@style,'display: block')]"
                popup = WebDriverWait(driver, 2).until(EC.visibility_of_element_located((By.XPATH, popup_xpath)))
                if popup:
                    ok_button_xpath = "//div[contains(@class,'ui-dialog')]//button[.//span[contains(text(),'OK') or contains(text(),'Ok')]]"
                    safe_click(driver, wait, ok_button_xpath, "OK button on popup")
            except TimeoutException:
                pass

            try:
                input_element = WebDriverWait(driver, 5).until(EC.element_to_be_clickable((By.XPATH, vehicle_input_xpath)))
                fill_input_with_events(driver, input_element, vehicle_no)
                print("[OK] Vehicle number entered")
            except:
                input_element.clear()
                input_element.send_keys(vehicle_no)
                print("[OK] Vehicle number entered")

            if not solve_captcha(
                driver,
                captcha_locator=(By.CSS_SELECTOR, "img[src*='DispplayCaptcha']"),
                input_locator=(
                    By.XPATH,
                    "//img[contains(@src,'DispplayCaptcha')]/following::input[1]",
                ),
                submit=False,
                max_attempts=3,
                refresh_locator=(By.ID, "captcha_image_btn"),
            ):
                raise RuntimeError("Could not solve CAPTCHA")

            click_get_details(driver, wait)

            print("Waiting 3 seconds for vehicle details...")
            response_status, loaded_fields = wait_for_details_response(driver, timeout=3)

            if response_status == "verification_mismatch":
                next_retry_count = handle_verification_code_mismatch(
                    driver, wait, vehicle_no, retry_count, max_retries, df, idx
                )
                if next_retry_count is not None:
                    retry_count = next_retry_count
                    continue
                return driver, wait, True

            popup_appeared = response_status == "popup"
            data_appeared = response_status == "data"

            if popup_appeared:
                print("Popup detected - no data available")
            elif data_appeared:
                print(
                    "[OK] Vehicle details loaded: "
                    + ", ".join(
                        f"{name}={value}" for name, value in loaded_fields.items()
                    )
                )
            else:
                print(
                    "[WARNING] No popup or GVW after first click; "
                    "clicking Get Details again..."
                )
                click_get_details(driver, wait)
                print("Waiting another 3 seconds for vehicle details...")
                response_status, loaded_fields = wait_for_details_response(
                    driver, timeout=3
                )

                if response_status == "verification_mismatch":
                    next_retry_count = handle_verification_code_mismatch(
                        driver, wait, vehicle_no, retry_count, max_retries, df, idx
                    )
                    if next_retry_count is not None:
                        retry_count = next_retry_count
                        continue
                    return driver, wait, True

                popup_appeared = response_status == "popup"
                data_appeared = response_status == "data"

                if popup_appeared:
                    print("Popup detected after second Get Details click")
                elif data_appeared:
                    print(
                        "[OK] Vehicle details loaded after second click: "
                        + ", ".join(
                            f"{name}={value}" for name, value in loaded_fields.items()
                        )
                    )

            if popup_appeared:
                ok_button_xpath = "//div[contains(@class,'ui-dialog')]//button[.//span[contains(text(),'OK') or contains(text(),'Ok')]]"
                safe_click(driver, wait, ok_button_xpath, "OK button on popup")
                df.at[idx, "Weight"] = "N/A"
                print("[OK] Marked as N/A (no data available)")
                return driver, wait, True

            elif data_appeared:
                weight = get_vehicle_weight(driver)
                df.at[idx, "Weight"] = weight
                print(f"[OK] Weight extracted: {weight}")
                return driver, wait, True

            else:
                # Neither a popup nor GVW appeared. Reset the page and run the
                # existing vehicle flow again without closing the browser.
                print(
                    "[WARNING] Get Details returned neither a popup nor GVW "
                    "(In Kg.); clicking Reset All..."
                )
                if retry_count < max_retries:
                    try:
                        safe_click(
                            driver,
                            wait,
                            "//*[@id='getdetails1']",
                            "Reset All button",
                        )
                        retry_count += 1
                        print(
                            f"[RETRY] Running the vehicle flow again for {vehicle_no} "
                            f"({retry_count}/{max_retries})..."
                        )
                        continue
                    except Exception as reset_error:
                        print(f"[ERROR] Could not click Reset All: {reset_error}")

                print(
                    f"[SKIP] GVW (In Kg.) did not load for {vehicle_no} "
                    "after all Reset All retries"
                )
                df.at[idx, "Weight"] = "N/A"
                return driver, wait, True

        except Exception as e:
            print(f"Error processing {vehicle_no}: {e}")
            if retry_count < max_retries:
                retry_count += 1
                print(f"[RETRY] Attempting browser restart ({retry_count}/{max_retries})...")
                new_driver, new_wait = restart_browser_and_continue(driver)
                if new_driver:
                    driver = new_driver
                    wait = new_wait
                    continue
                else:
                    break
            else:
                print("[ERROR] Max retries reached")
                df.at[idx, "Weight"] = "Error"
                return driver, wait, False

    df.at[idx, "Weight"] = "Error - Max Retries"
    return driver, wait, False

def check_vehicle_in_database(cursor, vehicle_no, table_name):
    """Check if vehicle exists in database table and return weight if found."""
    try:
        query = f"""
        SELECT weight
        FROM {table_name}
        WHERE "Unique Vehicle Number" = %s
        """
        cursor.execute(query, (vehicle_no,))
        result = cursor.fetchone()
        if result:
            return result[0]  # Return weight
        return None
    except psycopg2.Error as e:
        print(f"[DB-ERROR] Error checking {table_name} for {vehicle_no}: {e}")
        return None

def scrape_vehicle_weights_chhattisgarh(
    df_input,
    skip_db_phases=False,
    remote_url=SELENIUM_REMOTE_URL if SELENIUM_PROCESSING else None,
    check_checkpostmaster=CHECK_CHECKPOSTMASTER_TABLE,
    ):
    """
    Vehicle weight lookup and scraping (Chhattisgarh web UI only).
    
    DB phases match scrape_vehicle_weights (default): checkpostmaster, then capacity_vehicle_numbers.
    Web scraping uses the Chhattisgarh browser flow (process_single_vehicle / navigate_to_tax_page).
    
    skip_db_phases: if True, skip DB steps (caller already ran parallel_prefetch_vehicle_db_weights).
    remote_url: defaults to the configured browser mode. Pass a URL to select a Grid
    explicitly or None to use local Chrome.
    check_checkpostmaster: if False, skip the checkpostmaster lookup phase.
    """
    print("=" * 80)
    print("STARTING VEHICLE WEIGHT LOOKUP AND SCRAPING (CHHATTISGARH)")
    print("=" * 80)
    if remote_url:
        print(f"Selenium Grid remote URL: {remote_url}")

    _thread_remote_url.value = remote_url
    try:
        return _scrape_vehicle_weights_chhattisgarh_impl(
            df_input,
            skip_db_phases,
            check_checkpostmaster,
        )
    finally:
        _thread_remote_url.value = None

def _scrape_vehicle_weights_chhattisgarh_impl(
    df_input,
    skip_db_phases=False,
    check_checkpostmaster=CHECK_CHECKPOSTMASTER_TABLE,
    ):
    # Make a copy to avoid modifying the original
    df = df_input.copy()

    # Find vehicle number column (flexible naming)
    veh_col = None
    for col in df.columns:
        if 'veh' in col.lower() and 'reg' in col.lower():
            veh_col = col
            break
    
    if veh_col is None:
        print("[ERROR] Could not find vehicle number column in dataframe")
        return df

    if "Weight" not in df.columns:
        df["Weight"] = ""

    df[veh_col] = df[veh_col].apply(normalize_vehicle_number)
    invalid_vehicle_mask = ~df[veh_col].apply(is_vehicle_number_eligible)
    invalid_vehicle_count = int(invalid_vehicle_mask.sum())
    if invalid_vehicle_count:
        print(
            f"[INFO] Skipping {invalid_vehicle_count} vehicle numbers outside eligible length range "
            f"after cleanup (allowed lengths: 8, 9, 10)"
        )

    print(f"Total vehicles to process: {len(df)}")

    if len(df) == 0:
        print("No vehicles to process.")
        return df

    # Connect to database
    conn = get_db_connection()
    if not conn:
        print("[ERROR] Could not connect to database")
        return df

    def _cell_is_checkpostmaster_weight(w):
        if pd.isna(w):
            return False
        s = str(w).strip()
        return bool(s) and s.lower() != "nan" and s != "-"

    checkpostmaster_total = 0
    capacity_total = 0

    if not skip_db_phases:
        cursor = conn.cursor()

        if check_checkpostmaster:
            print("\n" + "="*80)
            print("STEP 1: Checking checkpostmaster table...")
            print("="*80)

            for idx, row in df.iterrows():
                vehicle_no = normalize_vehicle_number(row[veh_col])
                if not vehicle_no or not is_vehicle_number_eligible(vehicle_no):
                    continue
                current_weight = df.at[idx, "Weight"]
                if current_weight and str(current_weight).strip() and str(current_weight) != 'nan':
                    continue

                weight = check_vehicle_in_database(cursor, vehicle_no, "checkpostmaster")
                if weight is not None:
                    df.at[idx, "Weight"] = str(weight)
                    print(f"  [FOUND] {vehicle_no}: Weight = {weight} (from checkpostmaster)")

            checkpostmaster_total = sum(
                1 for idx in df.index if _cell_is_checkpostmaster_weight(df.at[idx, "Weight"])
            )
            print(f"Found {checkpostmaster_total} vehicles in checkpostmaster table")
        else:
            print("\n" + "="*80)
            print("STEP 1: Skipping checkpostmaster table lookup (disabled by boolean)")
            print("="*80)

        print("\n" + "="*80)
        print("STEP 2: Checking capacity_vehicle_numbers table for remaining vehicles...")
        print("="*80)

        for idx, row in df.iterrows():
            current_weight = df.at[idx, "Weight"]
            if current_weight and str(current_weight).strip() and str(current_weight) != 'nan':
                continue

            vehicle_no = normalize_vehicle_number(row[veh_col])
            if not vehicle_no or not is_vehicle_number_eligible(vehicle_no):
                continue

            exists = check_vehicle_in_database(cursor, vehicle_no, "capacity_vehicle_numbers")
            if exists is not None:
                df.at[idx, "Weight"] = "-"
                print(f"  [FOUND] {vehicle_no}: Marked as '-' (found in capacity_vehicle_numbers)")

        capacity_total = sum(
            1 for idx in df.index if str(df.at[idx, "Weight"]).strip() == "-"
        )
        print(f"Found {capacity_total} vehicles in capacity_vehicle_numbers table")
    else:
        print("\n" + "="*80)
        print("STEP 1–2: Skipped (DB phases already done by caller)")
        print("="*80)
        checkpostmaster_total = sum(
            1 for idx in df.index if _cell_is_checkpostmaster_weight(df.at[idx, "Weight"])
        )
        print(f"Found {checkpostmaster_total} vehicles in checkpostmaster table (pre-filled)")
        capacity_total = sum(
            1 for idx in df.index if str(df.at[idx, "Weight"]).strip() == "-"
        )
        print(f"Found {capacity_total} vehicles in capacity_vehicle_numbers table (pre-filled)")

    # STEP 3: Web scrape remaining vehicles (those without weight; excludes capacity "-")
    def is_empty_weight(weight):
        if pd.isna(weight):
            return True
        weight_str = str(weight).strip()
        return weight_str == "" or weight_str == "nan"
    
    # Filter vehicles that need scraping (empty weight)
    remaining_mask = df["Weight"].apply(is_empty_weight)
    remaining_df = df[remaining_mask].copy()
    remaining_count = len(remaining_df)
    
    # Also filter out rows with invalid vehicle numbers
    if remaining_count > 0:
        valid_vehicle_mask = remaining_df[veh_col].apply(
            lambda x: is_vehicle_number_eligible(x)
        )
        remaining_df = remaining_df[valid_vehicle_mask].copy()
        remaining_count = len(remaining_df)
    
    # Debug: Print info if no vehicles to scrape
    if remaining_count == 0:
        print(f"\n[DEBUG] No vehicles to scrape. Checking Weight column values...")
        weight_values = df["Weight"].value_counts()
        print(f"  Weight column value counts:\n{weight_values}")
        print(f"  Total rows in df: {len(df)}")
        print(f"  Weight column sample (first 5): {df['Weight'].head().tolist()}")
        print(f"  Vehicles with empty weight (should be scraped): {df['Weight'].apply(is_empty_weight).sum()}")
    
    # Initialize counters for summary (outside if block)
    scraped_count = 0
    db_added_count = 0
    db_updated_count = 0
    checkpostmaster_added = 0
    checkpostmaster_updated = 0
    capacity_added = 0
    
    print("\n" + "="*80)
    print(f"STEP 3: Web scraping {remaining_count} remaining vehicles...")
    print("="*80)
    
    if remaining_count > 0:
        # Start browser
        driver = setup_driver()
        if not driver:
            print("[ERROR] Could not start browser — skipping web scraping")
            conn.close()
            return df

        wait = WebDriverWait(driver, WAIT_TIME)

        # Navigate to tax page with retry logic
        print("Navigating to tax page...")
        max_nav_attempts = 5
        nav_success = False

        for nav_attempt in range(1, max_nav_attempts + 1):
            print(f"[Attempt {nav_attempt}/{max_nav_attempts}] Navigating to tax page...")
            
            if navigate_to_tax_page(driver, wait):
                nav_success = True
                print("[OK] Navigation successful")
                break

            if nav_attempt < max_nav_attempts:
                print("Restarting browser and retrying...")
                try:
                    driver.quit()
                except:
                    pass
                time.sleep(5)
                driver = setup_driver()
                if not driver:
                    break
                wait = WebDriverWait(driver, WAIT_TIME)

        if not nav_success:
            print("[ERROR] Could not navigate to tax page — skipping web scraping")
            driver.quit()
            conn.close()
            return df

        # Process remaining vehicles
        start_time = time.perf_counter()

        for remaining_idx, row in remaining_df.iterrows():
            vehicle_no = normalize_vehicle_number(row[veh_col])
            if not vehicle_no or not is_vehicle_number_eligible(vehicle_no):
                continue

            # Process single vehicle (use remaining_df index)
            driver, wait, success = process_single_vehicle(driver, wait, vehicle_no, remaining_idx, remaining_df)

            weight = remaining_df.at[remaining_idx, "Weight"]
            # Always copy into main df (weights, N/A, errors) for result file / S3 output
            df.at[remaining_idx, "Weight"] = weight

            if success:
                scraped_count += 1

                # Store in database if weight is valid
                if weight and weight not in ["N/A", "Error", "Error - Input Not Found",
                                             "Error - Browser Restart Failed", "Error - Max Retries", "-"]:
                    try:
                        # Check and restore connection if needed
                        conn = check_and_restore_db_connection(conn)
                        if conn is None:
                            continue
                        
                        cursor = conn.cursor()
                        success_insert, message, table_name = insert_vehicle_to_checkpost(cursor, vehicle_no, weight)
                        conn.commit()
                        
                        if success_insert:
                            # Check if it was an update or insert based on message
                            if "Updated" in message:
                                db_updated_count += 1
                                if table_name == "checkpostmaster":
                                    checkpostmaster_updated += 1
                            else:
                                db_added_count += 1
                                if table_name == "checkpostmaster":
                                    checkpostmaster_added += 1
                                elif table_name == "capacity_vehicle_numbers":
                                    capacity_added += 1
                            print(f"[DB-OK] {vehicle_no}: {message}")
                        else:
                            # Even if insert failed (e.g., already exists), log it
                            print(f"[DB-INFO] {vehicle_no}: {message}")
                    except Exception as e:
                        print(f"[DB-ERROR] {vehicle_no}: {e}")
                        try:
                            conn.rollback()
                        except:
                            pass

                print(f"Progress: {scraped_count}/{remaining_count} scraped | {db_added_count} added, {db_updated_count} updated in DB")
            
            time.sleep(1)

        driver.quit()
        
        # Calculate execution time
        elapsed = time.perf_counter() - start_time
        hrs = int(elapsed // 3600)
        mins = int((elapsed % 3600) // 60)
        secs = int(elapsed % 60)
        print(f"\nWeb scraping completed in {hrs:02d}:{mins:02d}:{secs:02d}")

    # Close database connection
    if conn:
        try:
            conn.close()
            print("[DB] Database connection closed")
        except:
            pass

    # Summary
    print("\n" + "="*80)
    print("PROCESSING COMPLETE")
    print("="*80)
    print(f"Total vehicles processed: {len(df)}")
    print(f"Found in checkpostmaster: {checkpostmaster_total}")
    print(f"Found in capacity_vehicle_numbers: {capacity_total}")
    print(f"Web scraped: {scraped_count}")
    print(f"Added to checkpostmaster: {checkpostmaster_added}")
    print(f"Updated in checkpostmaster: {checkpostmaster_updated}")
    print(f"Added to capacity_vehicle_numbers: {capacity_added}")
    print("="*80)

    return df


def _resolve_permit_vehicle_column(df, vehicle_column=None):
    if vehicle_column and vehicle_column in df.columns:
        return vehicle_column
    aliases = {
        "veh reg no.", "veh reg no", "vehicle reg no", "vehicle number",
        "vehicle no", "vehicle registration number", "vrn", "licence plate no",
    }
    for column in df.columns:
        normalized = " ".join(str(column).strip().casefold().split())
        if normalized in aliases:
            return column
    return None


def scrape_vehicle_details_for_permit(
    df_input,
    scrape_cfg=None,
    vehicle_column=None,
    plaza_name=None,
):
    """E06-compatible permit scraper entry point.

    E06 supplies a DataFrame of vehicle numbers and expects the same rows back
    with Permit Type, Permit/Authorization No, and Permit Validity populated.
    The selected plaza remains part of the E06 job/rates context; Parivahan's
    Checkpost Tax lookup itself is state/service based and has no plaza field.
    """
    apply_scrape_settings(scrape_cfg)
    if df_input is None:
        return pd.DataFrame(columns=[*(PERMIT_FIELDS)])

    df = df_input.copy()
    vehicle_col = _resolve_permit_vehicle_column(df, vehicle_column)
    if vehicle_col is None:
        raise RuntimeError(
            "Could not find a vehicle-number column for E06 permit scraping. "
            f"Requested={vehicle_column!r}; available={list(df.columns)!r}"
        )

    for field in PERMIT_FIELDS:
        if field not in df.columns:
            df[field] = ""
    had_weight_column = "Weight" in df.columns
    if not had_weight_column:
        df["Weight"] = ""

    df[vehicle_col] = df[vehicle_col].map(normalize_vehicle_number)
    invalid = ~df[vehicle_col].map(is_vehicle_number_eligible)
    for index in df.index[invalid]:
        for field in PERMIT_FIELDS:
            df.at[index, field] = "none"
    valid_indexes = list(df.index[~invalid])
    if not valid_indexes:
        return df.drop(columns=["Weight"], errors="ignore")

    remote_url = SELENIUM_REMOTE_URL if SELENIUM_PROCESSING else None
    _thread_remote_url.value = remote_url
    driver = None
    try:
        driver = setup_driver(remote_url=remote_url)
        if not driver:
            raise RuntimeError("Could not start Chrome for E06 permit scraping.")
        wait = WebDriverWait(driver, WAIT_TIME)

        nav_success = False
        for attempt in range(1, 6):
            print(f"[E06 permit] Portal navigation attempt {attempt}/5")
            if navigate_to_tax_page(driver, wait):
                nav_success = True
                break
            if attempt < 5:
                try:
                    driver.quit()
                except Exception:
                    pass
                time.sleep(2)
                driver = setup_driver(remote_url=remote_url)
                if not driver:
                    break
                wait = WebDriverWait(driver, WAIT_TIME)
        if not nav_success:
            raise RuntimeError(
                "Could not navigate to Parivahan Checkpost Tax permit lookup."
            )

        print(
            f"[E06 permit] Scraping {len(valid_indexes):,} vehicle(s); "
            f"selected E06 plaza context={plaza_name or '(not supplied)'}"
        )
        for position, index in enumerate(valid_indexes, start=1):
            vehicle_no = df.at[index, vehicle_col]
            driver, wait, succeeded = process_single_vehicle(
                driver, wait, vehicle_no, position - 1, df
            )
            if driver is None and position < len(valid_indexes):
                raise RuntimeError(
                    "The E06 permit browser stopped before all vehicles were processed."
                )
            if succeeded and driver is not None:
                details = get_vehicle_permit_details(driver)
            else:
                details = {field: "none" for field in PERMIT_FIELDS}
            for field in PERMIT_FIELDS:
                df.at[index, field] = details.get(field, "none") or "none"
            print(f"[E06 permit] {position}/{len(valid_indexes)}: {vehicle_no}")
            time.sleep(1)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        _thread_remote_url.value = None

    if not had_weight_column:
        df = df.drop(columns=["Weight"], errors="ignore")
    return df

# Example usage when running standalone
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Look up vehicle weights and update a CSV or Excel input in place.")
    parser.add_argument("workbook", nargs="?", default="CHeckpost Aroli jul to nov.csv", help="CSV or Excel file to update")
    parser.add_argument("--sheet", default="Sheet1", help="Worksheet containing vehicle registration numbers")
    args = parser.parse_args()
    EXCEL_PATH = args.workbook
    SHEET_NAME = args.sheet

    is_csv_input = EXCEL_PATH.lower().endswith(".csv")
    if is_csv_input:
        df_not_found = pd.read_csv(EXCEL_PATH, dtype=str)
        print(f"Loaded {len(df_not_found)} vehicles from CSV")
    else:
        df_not_found = pd.read_excel(EXCEL_PATH, sheet_name=SHEET_NAME, dtype=str)
        print(f"Loaded {len(df_not_found)} vehicles from Excel sheet '{SHEET_NAME}'")

    # Scrape weights and update database immediately
    df_updated = scrape_vehicle_weights_chhattisgarh(df_not_found)

    if is_csv_input:
        df_updated.to_csv(EXCEL_PATH, index=False)
    else:
        # Preserve all Excel sheets and update only the selected sheet.
        with pd.ExcelFile(EXCEL_PATH) as xls:
            sheets_dict = {
                sheet: pd.read_excel(xls, sheet_name=sheet)
                for sheet in xls.sheet_names
            }

        sheets_dict[SHEET_NAME] = df_updated

        with pd.ExcelWriter(EXCEL_PATH, engine='openpyxl') as writer:
            for sheet, data in sheets_dict.items():
                data.to_excel(writer, sheet_name=sheet, index=False)

    print(f"[OK] Results saved back to '{EXCEL_PATH}'")
