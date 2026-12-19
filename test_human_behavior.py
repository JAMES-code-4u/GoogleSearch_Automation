"""
Quick test to verify human-like behavior is working.
This creates a browser instance and demonstrates the natural timing patterns.
"""
import time
from human_behavior import HumanBehavior, add_session_startup_delay, add_random_delays_between_searches
from site_audit import create_chrome_driver
from selenium.webdriver.common.by import By


def test_human_behavior():
    """Demonstrate human-like behavior patterns."""
    print("=" * 70)
    print("🧪 HUMAN BEHAVIOR TEST")
    print("=" * 70)
    
    print("\n📊 Testing timing patterns...")
    print("-" * 70)
    
    # Test session startup
    print("\n1. Session Startup Delay (like opening browser and getting ready):")
    add_session_startup_delay()
    
    # Test between-search delays
    print("\n2. Between-Search Delays (simulating multiple searches):")
    for i in range(1, 4):
        add_random_delays_between_searches(i, 5)
    
    # Test dwell time variance
    print("\n3. Dwell Time Variance (how long users stay on pages):")
    from human_behavior import HumanBehavior
    
    base_time = 15
    for i in range(5):
        # Create dummy driver object for the method
        class DummyDriver:
            pass
        human = HumanBehavior(DummyDriver())
        varied_time = human.vary_dwell_time(base_time)
        difference = varied_time - base_time
        print(f"   Attempt {i+1}: {varied_time:.1f}s (base: {base_time}s, diff: {difference:+.1f}s)")
    
    # Test typing delays
    print("\n4. Typing Speed Variance (character-by-character delays):")
    human = HumanBehavior(DummyDriver())
    sample_text = "corporate actions india"
    total_time = 0
    for char in sample_text:
        delay = human.human_typing_delay()
        total_time += delay
        char_display = "SPACE" if char == " " else char
        print(f"   '{char_display}': {delay:.3f}s", end="")
        if char == " ":
            print(" (space - longer pause)")
        else:
            print()
    print(f"\n   Total typing time for '{sample_text}': {total_time:.2f}s")
    print(f"   Average per character: {total_time/len(sample_text):.3f}s")
    
    print("\n" + "=" * 70)
    print("✅ TIMING TESTS COMPLETE")
    print("=" * 70)
    
    # Optional: Create actual browser and show behavior
    print("\n🌐 Would you like to see the behavior in a real browser?")
    print("   This will open Chrome and demonstrate human-like movements.")
    response = input("   Open browser test? (y/n): ").strip().lower()
    
    if response == 'y':
        print("\n🚀 Launching browser test...")
        driver = None
        try:
            driver = create_chrome_driver(
                model_name="Pixel 8",
                headless=False,
                page_load_timeout=30
            )
            
            human = HumanBehavior(driver)
            
            print("   ✓ Browser opened")
            time.sleep(2)
            
            print("   ➤ Navigating to Google...")
            driver.get("https://www.google.com")
            time.sleep(1)
            
            print("   ➤ Demonstrating pre-search behavior...")
            human.pre_search_behavior()
            
            print("   ➤ Simulating random mouse movements...")
            human.random_mouse_movement()
            time.sleep(1)
            
            print("   ➤ Finding search box...")
            try:
                search_box = driver.find_element(By.CSS_SELECTOR, "textarea[name='q'], input[name='q']")
                
                print("   ➤ Demonstrating natural click with hesitation...")
                human.before_click(search_box)
                search_box.click()
                
                print("   ➤ Typing with human-like delays...")
                test_query = "test query"
                for char in test_query:
                    search_box.send_keys(char)
                    delay = human.human_typing_delay()
                    time.sleep(delay)
                
                print("   ➤ Pausing to 'read' autocomplete suggestions...")
                time.sleep(2)
                
                print("   ➤ Demonstrating scrolling behavior...")
                human.human_scroll_page(scroll_times=3)
                
                print("\n✅ Browser test complete! You can close the window.")
                input("   Press Enter to close browser...")
                
            except Exception as e:
                print(f"   ⚠️ Could not interact with search box: {e}")
                input("   Press Enter to close browser...")
                
        except Exception as e:
            print(f"   ❌ Error during browser test: {e}")
        finally:
            if driver:
                try:
                    driver.quit()
                    print("   ✓ Browser closed")
                except:
                    pass
    else:
        print("   Skipped browser test.")
    
    print("\n" + "=" * 70)
    print("🎉 ALL TESTS COMPLETE")
    print("=" * 70)
    print("\nℹ️  The human behavior is automatically applied when you run:")
    print("   python search_keywords.py --keywords 'your keyword'")
    print("   or use the GUI: python app.py")
    print("\n📚 See HUMAN_BEHAVIOR_FEATURES.md for complete documentation.")


if __name__ == "__main__":
    try:
        test_human_behavior()
    except KeyboardInterrupt:
        print("\n\n⚠️  Test interrupted by user.")
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        import traceback
        traceback.print_exc()
