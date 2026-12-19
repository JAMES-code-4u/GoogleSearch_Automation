"""
Human-like behavior patterns for search automation to avoid detection.

This module adds realistic delays, mouse movements, and scrolling patterns
that mimic genuine human users browsing on mobile devices.
"""
import random
import time
from selenium.webdriver.common.action_chains import ActionChains


class HumanBehavior:
    """Simulates realistic human browsing patterns."""
    
    def __init__(self, driver):
        self.driver = driver
        self.last_action_time = time.time()
        
    def _human_delay(self, min_seconds=0.5, max_seconds=2.5):
        """Add realistic delays between actions."""
        delay = random.uniform(min_seconds, max_seconds)
        time.sleep(delay)
        self.last_action_time = time.time()
        
    def random_mouse_movement(self):
        """Perform random mouse movements like a real user."""
        try:
            # Small natural movements
            for _ in range(random.randint(1, 3)):
                x_offset = random.randint(-50, 50)
                y_offset = random.randint(-30, 30)
                ActionChains(self.driver).move_by_offset(
                    x_offset, y_offset
                ).pause(random.uniform(0.1, 0.3)).perform()
                time.sleep(random.uniform(0.05, 0.15))
        except Exception:
            pass
            
    def human_scroll_page(self, scroll_times=None):
        """
        Scroll page like a human - variable speeds, pauses, and sometimes scrolls back up.
        """
        if scroll_times is None:
            scroll_times = random.randint(3, 7)
            
        for i in range(scroll_times):
            # Variable scroll amounts
            scroll_amount = random.randint(200, 450)
            
            # Occasionally scroll back up (humans do this)
            if i > 0 and random.random() < 0.15:
                scroll_amount = -random.randint(100, 250)
                
            self.driver.execute_script(
                f"window.scrollBy({{top: {scroll_amount}, behavior: 'smooth'}});"
            )
            
            # Variable pause times - sometimes longer (reading)
            if random.random() < 0.3:
                # Longer pause (reading something)
                time.sleep(random.uniform(1.5, 3.5))
            else:
                # Normal scrolling pause
                time.sleep(random.uniform(0.5, 1.2))
                
        # Sometimes scroll back to top
        if random.random() < 0.2:
            self.driver.execute_script(
                "window.scrollTo({top: 0, behavior: 'smooth'});"
            )
            time.sleep(random.uniform(0.8, 1.5))
            
    def pause_reading(self, min_seconds=1.0, max_seconds=4.0):
        """Simulate user reading content."""
        reading_time = random.uniform(min_seconds, max_seconds)
        
        # Occasionally move mouse while "reading"
        if random.random() < 0.4:
            mid_point = reading_time / 2
            time.sleep(mid_point)
            self.random_mouse_movement()
            time.sleep(reading_time - mid_point)
        else:
            time.sleep(reading_time)
            
    def human_typing_delay(self):
        """Return realistic typing delay between characters."""
        # Most characters: fast typing
        if random.random() < 0.7:
            return random.uniform(0.08, 0.15)
        # Occasional slower (thinking/looking at keyboard)
        elif random.random() < 0.9:
            return random.uniform(0.15, 0.30)
        # Very occasional pause (typo correction or thinking)
        else:
            return random.uniform(0.35, 0.75)
            
    def pre_search_behavior(self):
        """Actions before starting a search - looks more human."""
        # Brief pause like user is thinking
        time.sleep(random.uniform(1.2, 2.5))
        
        # Small random mouse movement (natural fidgeting)
        if random.random() < 0.6:
            self.random_mouse_movement()
            
    def post_search_behavior(self):
        """Actions after search loads - simulate examining results."""
        # Initial pause (user looking at results)
        time.sleep(random.uniform(1.5, 3.0))
        
        # Scroll through results a bit
        scroll_count = random.randint(1, 3)
        for _ in range(scroll_count):
            scroll_amt = random.randint(150, 350)
            self.driver.execute_script(
                f"window.scrollBy({{top: {scroll_amt}, behavior: 'smooth'}});"
            )
            time.sleep(random.uniform(0.6, 1.4))
            
        # Sometimes scroll back to see top results again
        if random.random() < 0.3:
            self.driver.execute_script(
                "window.scrollTo({top: 0, behavior: 'smooth'});"
            )
            time.sleep(random.uniform(0.5, 1.0))
            
    def before_click(self, element):
        """Natural behavior before clicking a link."""
        try:
            # Scroll element into view naturally
            self.driver.execute_script(
                "arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});",
                element
            )
            time.sleep(random.uniform(0.4, 0.8))
            
            # Hover near the element first (hesitation)
            if random.random() < 0.5:
                ActionChains(self.driver).move_to_element(element).pause(
                    random.uniform(0.2, 0.5)
                ).perform()
                time.sleep(random.uniform(0.15, 0.4))
                
        except Exception:
            pass
            
    def vary_dwell_time(self, base_seconds=15):
        """
        Return varied dwell time on page - humans don't spend exactly the same time.
        """
        # 70% around base time
        if random.random() < 0.7:
            return base_seconds + random.uniform(-3, 5)
        # 20% significantly longer (engaged user)
        elif random.random() < 0.9:
            return base_seconds + random.uniform(5, 15)
        # 10% shorter (didn't find what they wanted)
        else:
            return max(5, base_seconds + random.uniform(-8, -3))
            
    def natural_page_exploration(self, duration_seconds):
        """
        Explore a page naturally for the given duration.
        Mix of scrolling, pausing, and occasional backscrolling.
        """
        end_time = time.time() + duration_seconds
        
        while time.time() < end_time:
            remaining = end_time - time.time()
            if remaining <= 0:
                break
                
            # Random action
            action = random.choice(['scroll_down', 'scroll_down', 'scroll_down', 
                                   'pause', 'scroll_up', 'small_scroll'])
            
            if action == 'scroll_down':
                scroll_amt = random.randint(250, 400)
                self.driver.execute_script(
                    f"window.scrollBy({{top: {scroll_amt}, behavior: 'smooth'}});"
                )
                time.sleep(random.uniform(0.8, 2.0))
                
            elif action == 'scroll_up':
                scroll_amt = random.randint(150, 300)
                self.driver.execute_script(
                    f"window.scrollBy({{top: -{scroll_amt}, behavior: 'smooth'}});"
                )
                time.sleep(random.uniform(0.6, 1.2))
                
            elif action == 'small_scroll':
                scroll_amt = random.randint(50, 150)
                self.driver.execute_script(
                    f"window.scrollBy({{top: {scroll_amt}, behavior: 'smooth'}});"
                )
                time.sleep(random.uniform(0.4, 0.8))
                
            elif action == 'pause':
                # Reading something interesting
                pause_duration = min(random.uniform(2.0, 4.5), remaining)
                time.sleep(pause_duration)
                
            # Occasionally move mouse
            if random.random() < 0.2:
                self.random_mouse_movement()


def add_random_delays_between_searches(search_number, total_searches):
    """
    Add realistic delays between searches.
    Humans don't search one after another instantly.
    """
    # First search - no delay
    if search_number == 1:
        return
        
    # Base delay increases slightly as session progresses (fatigue)
    base_delay = 3.0 + (search_number / total_searches) * 2.0
    
    # 70% normal pace
    if random.random() < 0.7:
        delay = base_delay + random.uniform(0, 4)
    # 20% longer break (distraction)
    elif random.random() < 0.9:
        delay = base_delay + random.uniform(8, 20)
    # 10% quick succession
    else:
        delay = random.uniform(1, 3)
        
    print(f"  ⏱️ Natural pause between searches: {delay:.1f}s")
    time.sleep(delay)


def add_session_startup_delay():
    """
    Realistic delay when starting a new browser session.
    Humans don't instantly start typing after browser opens.
    """
    delay = random.uniform(2.5, 5.0)
    print(f"  ⏱️ Session startup delay: {delay:.1f}s")
    time.sleep(delay)
