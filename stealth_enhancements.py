"""
Additional stealth enhancements to avoid Google detection.
These are aggressive anti-detection measures beyond basic human behavior.
"""
import random
import time


def add_canvas_fingerprint_randomization(driver):
    """
    Randomize canvas fingerprint to avoid tracking.
    Canvas fingerprinting is used by Google to identify bots.
    """
    script = """
    // Override canvas fingerprinting
    const originalToDataURL = HTMLCanvasElement.prototype.toDataURL;
    const originalToBlob = HTMLCanvasElement.prototype.toBlob;
    const originalGetImageData = CanvasRenderingContext2D.prototype.getImageData;
    
    // Add tiny noise to canvas operations
    const noise = () => Math.random() * 0.0001;
    
    HTMLCanvasElement.prototype.toDataURL = function() {
        const context = this.getContext('2d');
        if (context) {
            const imageData = context.getImageData(0, 0, this.width, this.height);
            for (let i = 0; i < imageData.data.length; i += 4) {
                imageData.data[i] += noise();
            }
            context.putImageData(imageData, 0, 0);
        }
        return originalToDataURL.apply(this, arguments);
    };
    
    CanvasRenderingContext2D.prototype.getImageData = function() {
        const imageData = originalGetImageData.apply(this, arguments);
        for (let i = 0; i < imageData.data.length; i += 4) {
            imageData.data[i] += noise();
        }
        return imageData;
    };
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_webrtc_leak_protection(driver):
    """
    Prevent WebRTC from leaking real IP address.
    Even through proxy, WebRTC can expose your real IP.
    """
    script = """
    // Block WebRTC IP leak
    Object.defineProperty(RTCPeerConnection.prototype, 'createDataChannel', {
        value: function() { return null; }
    });
    Object.defineProperty(RTCPeerConnection.prototype, 'createOffer', {
        value: function() { return Promise.resolve(null); }
    });
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_plugin_masking(driver):
    """
    Add realistic plugin array for mobile device.
    Bots often have empty or suspicious plugin arrays.
    """
    script = """
    // Mobile devices typically have these plugins
    Object.defineProperty(navigator, 'plugins', {
        get: () => [
            {
                name: 'Chrome PDF Plugin',
                filename: 'internal-pdf-viewer',
                description: 'Portable Document Format'
            },
            {
                name: 'Chrome PDF Viewer',
                filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai',
                description: ''
            },
            {
                name: 'Native Client',
                filename: 'internal-nacl-plugin',
                description: ''
            }
        ]
    });
    
    Object.defineProperty(navigator, 'mimeTypes', {
        get: () => [
            {
                type: 'application/pdf',
                suffixes: 'pdf',
                description: 'Portable Document Format'
            }
        ]
    });
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_battery_api_masking(driver):
    """
    Add realistic battery API for mobile device.
    Desktops without battery API can be suspicious for mobile UA.
    """
    script = """
    // Mobile device battery simulation
    if (!navigator.getBattery) {
        navigator.getBattery = function() {
            return Promise.resolve({
                charging: Math.random() > 0.5,
                chargingTime: Infinity,
                dischargingTime: Math.random() * 20000 + 10000,
                level: Math.random() * 0.5 + 0.4,
                addEventListener: function() {},
                removeEventListener: function() {},
                dispatchEvent: function() { return true; }
            });
        };
    }
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_connection_api_masking(driver):
    """
    Add network information API for mobile device.
    Shows realistic mobile connection type.
    """
    connection_types = ['4g', '5g', 'wifi']
    connection_type = random.choice(connection_types)
    
    script = f"""
    // Mobile network information
    Object.defineProperty(navigator, 'connection', {{
        get: () => ({{
            effectiveType: '{connection_type}',
            downlink: {random.uniform(1.5, 10.0):.1f},
            rtt: {random.randint(20, 100)},
            saveData: false,
            addEventListener: function() {{}},
            removeEventListener: function() {{}}
        }})
    }});
    
    Object.defineProperty(navigator, 'onLine', {{
        get: () => true
    }});
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_screen_masking(driver, device_model):
    """
    Ensure screen dimensions match the mobile device perfectly.
    Mismatched screen size is a bot signal.
    """
    # Pixel device screen dimensions
    screen_configs = {
        "Pixel 7": {"width": 1080, "height": 2400, "depth": 24},
        "Pixel 8": {"width": 1080, "height": 2400, "depth": 24},
        "Pixel 7 Pro": {"width": 1440, "height": 3120, "depth": 24},
        "Pixel 8 Pro": {"width": 1344, "height": 2992, "depth": 24},
        "Pixel 6": {"width": 1080, "height": 2400, "depth": 24},
        "Pixel 6 Pro": {"width": 1440, "height": 3120, "depth": 24},
        "Pixel 5": {"width": 1080, "height": 2340, "depth": 24},
        "Pixel 4a (5G)": {"width": 1080, "height": 2340, "depth": 24},
        "Pixel 9": {"width": 1080, "height": 2424, "depth": 24},
        "Pixel 9 Pro": {"width": 1280, "height": 2856, "depth": 24},
    }
    
    config = screen_configs.get(device_model, screen_configs["Pixel 7"])
    
    script = f"""
    Object.defineProperty(screen, 'width', {{
        get: () => {config['width']}
    }});
    Object.defineProperty(screen, 'height', {{
        get: () => {config['height']}
    }});
    Object.defineProperty(screen, 'availWidth', {{
        get: () => {config['width']}
    }});
    Object.defineProperty(screen, 'availHeight', {{
        get: () => {config['height']}
    }});
    Object.defineProperty(screen, 'colorDepth', {{
        get: () => {config['depth']}
    }});
    Object.defineProperty(screen, 'pixelDepth', {{
        get: () => {config['depth']}
    }});
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_permissions_masking(driver):
    """
    Override permissions API to look like normal mobile browser.
    """
    script = """
    const originalQuery = navigator.permissions.query;
    navigator.permissions.query = function(parameters) {
        // Mobile browsers typically grant these
        if (parameters.name === 'notifications') {
            return Promise.resolve({ state: 'denied' });
        }
        if (parameters.name === 'geolocation') {
            return Promise.resolve({ state: 'granted' });
        }
        return originalQuery.apply(this, arguments);
    };
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def add_iframe_masking(driver):
    """
    Prevent iframe-based bot detection.
    Some detection scripts check for suspicious iframe behavior.
    """
    script = """
    // Make iframes behave naturally
    Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow', {
        get: function() {
            const win = Object.getOwnPropertyDescriptor(
                HTMLIFrameElement.prototype, 
                'contentWindow'
            ).get.call(this);
            
            if (win) {
                try {
                    win.navigator = window.navigator;
                } catch (e) {}
            }
            return win;
        }
    });
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    except Exception:
        pass


def apply_all_stealth_enhancements(driver, device_model="Pixel 7"):
    """
    Apply all stealth enhancements to the driver.
    Call this immediately after creating the driver.
    """
    print("   🛡️ Applying stealth enhancements...")
    
    add_canvas_fingerprint_randomization(driver)
    add_webrtc_leak_protection(driver)
    add_plugin_masking(driver)
    add_battery_api_masking(driver)
    add_connection_api_masking(driver)
    add_screen_masking(driver, device_model)
    add_permissions_masking(driver)
    add_iframe_masking(driver)
    
    print("   ✓ Stealth enhancements applied")


def add_request_interception(driver):
    """
    Intercept and modify requests to look more human.
    Adds realistic headers and removes automation markers.
    """
    # This requires Chrome DevTools Protocol
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        
        # Set realistic extra headers
        headers = {
            "sec-ch-ua": '"Chromium";v="128", "Not=A?Brand";v="24", "Google Chrome";v="128"',
            "sec-ch-ua-mobile": "?1",
            "sec-ch-ua-platform": '"Android"',
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "none",
            "sec-fetch-user": "?1",
            "upgrade-insecure-requests": "1",
        }
        
        driver.execute_cdp_cmd("Network.setExtraHTTPHeaders", {"headers": headers})
        print("   ✓ Request headers enhanced")
        
    except Exception as e:
        print(f"   ⚠️ Could not enhance request headers: {e}")


def add_timezone_masking(driver, timezone="Asia/Kolkata"):
    """
    Ensure timezone matches the proxy location.
    Mismatch is a bot signal.
    """
    try:
        driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": timezone})
    except Exception:
        pass


def wait_for_network_idle(driver, timeout=10):
    """
    Wait until network activity settles.
    Humans wait for pages to fully load; bots often don't.
    """
    script = """
    return new Promise((resolve) => {
        let timer;
        const observer = new PerformanceObserver(() => {
            clearTimeout(timer);
            timer = setTimeout(() => {
                observer.disconnect();
                resolve(true);
            }, 500);
        });
        observer.observe({ entryTypes: ['resource'] });
        
        // Fallback timeout
        setTimeout(() => {
            observer.disconnect();
            resolve(true);
        }, arguments[0] * 1000);
    });
    """
    try:
        driver.execute_async_script(script, timeout)
    except Exception:
        time.sleep(2)  # Fallback


def inject_mouse_movements_in_page(driver):
    """
    Inject subtle mouse movements throughout page lifecycle.
    Real users constantly make micro-movements.
    """
    script = """
    // Simulate tiny mouse movements
    setInterval(() => {
        if (Math.random() < 0.3) {
            const event = new MouseEvent('mousemove', {
                clientX: Math.random() * window.innerWidth,
                clientY: Math.random() * window.innerHeight,
                bubbles: true
            });
            document.dispatchEvent(event);
        }
    }, 2000 + Math.random() * 3000);
    """
    try:
        driver.execute_script(script)
    except Exception:
        pass
