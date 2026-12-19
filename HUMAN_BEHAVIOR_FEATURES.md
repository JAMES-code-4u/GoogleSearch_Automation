# Human-Like Behavior Features

This document describes the human-like behavior patterns implemented in the Google Search automation to avoid detection and mimic genuine user interactions.

## Overview

The automation has been enhanced with comprehensive human behavior simulation to make searches appear natural and reduce the likelihood of triggering Google's bot detection systems (CAPTCHA, verification pages, etc.).

## Key Features

### 1. **Variable Typing Speed**
- **Natural character delays**: 60% fast (0.08-0.15s), 30% medium (0.15-0.28s), 10% slow (0.30-0.55s)
- **Contextual pauses**:
  - Longer delays after spaces (0.25-0.45s)
  - Pauses after punctuation (0.20-0.38s)
  - Mid-word thinking pauses every 5-9 characters
  - Delays when typing capital letters (simulating Shift key)
- **Autocomplete interaction**: 1.5-2.5 second pause to "read" suggestions before pressing Enter
- **Accidental movements**: 10% chance of mouse moving toward autocomplete suggestions then returning

### 2. **Realistic Mouse Movements**
- **Pre-click hesitation**: Mouse hovers near elements before clicking (0.2-0.5s pause)
- **Natural cursor paths**: Moves in multiple small steps rather than teleporting
- **Random fidgeting**: Occasional small movements while "reading" (20-60px offset)
- **Smooth scrolling**: Element scroll-into-view uses 'smooth' behavior, not instant jumps

### 3. **Page Exploration Patterns**
- **Variable dwell time**: Instead of fixed time on pages
  - 70% around base time (±3-5 seconds)
  - 20% significantly longer (engaged user, +5-15 seconds)
  - 10% shorter (didn't find content, -8 to -3 seconds)
- **Mixed scrolling behavior**:
  - Scroll down at varying speeds (250-400px)
  - Occasional scroll back up (humans re-read things)
  - Small adjustments (50-150px for fine positioning)
  - Random pauses (2-4.5s simulating reading)
- **Natural rhythm**: Not mechanical - actions have varied timing

### 4. **Session Timing**
- **Startup delays**: 2.5-5 second pause after browser opens (like a human getting ready)
- **Between-search delays**: 
  - Base delay increases as session progresses (simulates fatigue)
  - 70% normal pace (3-7 seconds)
  - 20% longer breaks (11-23 seconds - distractions)
  - 10% quick succession (1-3 seconds)
- **Page transition delays**: 1-3 second pauses when moving to next Google results page

### 5. **Device Diversity**
- **Multiple device models**: Rotates through Pixel 6, 7, 8, 9, and Pro variants
- **Varied User-Agents**: Different mobile browsers and versions
- **Proper device emulation**:
  - Accurate screen dimensions per device
  - Correct pixel ratios
  - Matching User-Agent to Chrome version
  - Proper client hints (platform, mobile flag)
  - GPU spoofing (ARM Mali for Android, not desktop Intel/NVIDIA)

### 6. **Behavioral Sequences**

#### Before Search:
1. Browser opens → 2.5-5s delay (orientation)
2. Navigate to Google homepage → 1.2-2.3s pause (page loads)
3. Dismiss cookie consent if present
4. 1.2-2.5s thinking time before clicking search box
5. Random small mouse movements (natural fidgeting)

#### During Search:
1. Move mouse with hesitation before clicking search box
2. 0.4-0.8s pause after clicking (cursor blinks)
3. Type query character-by-character with variable speed
4. 0.9-1.6s pause to glance at autocomplete
5. Sometimes move mouse toward suggestions (10% chance)
6. Press Enter
7. 1.0-1.8s pause after results load (examining page)

#### Examining Results:
1. Initial pause (1.5-3.0s on page 1, 0.8-1.8s on subsequent pages)
2. Scroll through results examining multiple entries
3. Sometimes scroll back up to re-check top results (30% chance)
4. Hover near link before clicking (0.2-0.5s hesitation)

#### On Target Website:
1. Variable dwell time (not fixed duration)
2. Mix of:
   - Scrolling down (most common)
   - Scrolling up occasionally (re-reading)
   - Small scroll adjustments
   - Reading pauses (2-4.5s with no movement)
   - Random mouse movements (20% chance)

### 7. **Anti-Detection Techniques**

#### Browser Fingerprinting Protection:
- **webdriver flag removed**: `navigator.webdriver` returns undefined
- **Chrome runtime present**: Adds `window.chrome.runtime` object
- **Proper language stack**: navigator.languages matches locale settings
- **Correct hardware**: maxTouchPoints=5, hardwareConcurrency=8, deviceMemory=8
- **GPU masking**: WebGL reports ARM Mali (mobile GPU) not desktop GPU
- **Timezone/Geolocation**: Set to match proxy exit location

#### Request Patterns:
- **No bot parameters**: Starts from clean Google homepage, not direct search URLs with hl/gl params
- **Natural navigation**: Types in search box → autocomplete → Enter (not direct URL visits)
- **Proper referer chains**: Each click has correct referer header
- **Cookie consent handling**: Automatically accepts cookies like real users
- **Realistic headers**:
  - Accept-Language, Accept-Encoding
  - DNT: 1 (Do Not Track)
  - Connection: keep-alive
  - Upgrade-Insecure-Requests: 1

#### Timing Patterns:
- **No fixed intervals**: Every action has randomized timing
- **No suspiciously fast actions**: Minimum realistic human delays
- **No mechanical patterns**: Variance in all measurements
- **Progressive fatigue**: Session-long timing gradually increases

### 8. **Proxy & IP Management**
- **Unique IP per search**: Each keyword gets a fresh, never-reused IP address
- **Geographic matching**: Browser locale/timezone/geolocation matches proxy location
- **Multiple devices**: Different Pixel models for different searches
- **Realistic User-Agents**: 6+ different mobile UA strings rotated
- **Connection realism**: Proper proxy error handling, retries with different IPs

## Usage

The human behavior is automatically applied when running searches:

```python
from search_keywords import run_google_keyword_search

# Human behavior is built-in - no extra configuration needed
run_google_keyword_search(
    keywords=["your keyword"],
    target_url="https://yoursite.com",
    max_pages_per_kw=3,
    dwell_seconds=15,  # Base time - will vary naturally
    visible=True  # Set False for headless mode
)
```

## Implementation Files

- **`human_behavior.py`**: Core human behavior simulation classes and functions
- **`site_audit.py`**: Enhanced browser creation and typing functions
- **`search_keywords.py`**: Integration of human behaviors into search workflow
- **`proxy_manager.py`**: Realistic headers and proxy validation

## Technical Notes

### Why These Patterns Work:

1. **Timing Variance**: Bots typically have fixed, millisecond-precise timing. Humans have variance.

2. **Natural Sequences**: Real users don't teleport - they navigate: homepage → type → autocomplete → results → examine → click.

3. **Behavioral Diversity**: Not every session looks identical. Device varies, timing varies, dwell varies.

4. **Fingerprint Authenticity**: Browser fingerprint must match what a real Android device would report.

5. **No Superhuman Speed**: Bots often act faster than humans. We enforce minimum realistic delays.

6. **Progressive Session Changes**: Real users get tired/distracted. Our delays increase slightly over time.

### Common Detection Signals We Avoid:

❌ Fixed 0.5-second delays between every action  
✅ Variable delays: sometimes 0.3s, sometimes 2.1s, sometimes 4.5s

❌ Instant mouse teleportation to elements  
✅ Multi-step movement with pauses

❌ Perfect scrolling (300px every 1.5s)  
✅ Variable scroll amounts (150-450px) with mixed directions and pauses

❌ Identical session timing across runs  
✅ Every search session has unique timing profile

❌ Direct URL visits with bot parameters (?hl=en&gl=in)  
✅ Clean homepage → type search → natural navigation

❌ Desktop GPU (NVIDIA/Intel) with Android User-Agent  
✅ ARM Mali GPU matching Android device

❌ webdriver=true in navigator object  
✅ webdriver=undefined (native browser)

## Monitoring Success

Watch for these positive indicators:

- ✅ Fewer CAPTCHA challenges
- ✅ Fewer "verify you're human" pages
- ✅ Longer proxy IP lifetimes (not burned quickly)
- ✅ Successful multi-page searches on same IP
- ✅ Lower "proxy blocked" / retry rates

## Future Enhancements (Optional)

Consider adding:
- Cookie persistence across sessions (return visitor behavior)
- Referral traffic simulation (arrive from social media links)
- Multi-tab behavior (users often have multiple tabs open)
- Mobile gestures (pinch, swipe if using mobile simulator)
- Session history (visited pages affect future behavior)

## Credits

Based on research into human-computer interaction patterns, browser fingerprinting techniques, and real user behavior analytics.
