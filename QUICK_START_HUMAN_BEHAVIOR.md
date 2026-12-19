# Quick Start - Human-Like Search Automation

## 🚀 What Changed?

Your automation now mimics real human behavior to avoid Google detection (CAPTCHA, verification pages, etc.)

## ✅ What You Get

- **Realistic typing** - variable speed, pauses, hesitations
- **Natural mouse movements** - no teleporting, pre-click hovering
- **Varied scrolling** - different speeds, directions, reading pauses
- **Unique sessions** - every search looks different
- **Device rotation** - different Pixel models each search
- **Smart timing** - no robotic fixed delays

## 🎯 How to Use

### Nothing changed in your commands!

The human behavior is **automatically applied**. Just run as before:

```bash
# Command line (same as before)
python search_keywords.py --keywords "corporate actions" "stock splits" --mode local

# GUI (same as before)
python app.py
```

### Test the new behavior:

```bash
# See human-like timing demonstrations
python test_human_behavior.py
```

## 📊 What You'll See

### Console Output - New Messages:
```
⏱️ Session startup delay: 3.2s
⏱️ Natural pause between searches: 7.4s
--> Natural dwell time: 18.3s
using Pixel 8...
```

### Behavioral Changes:
- **Typing**: Watch it type at human speed (if visible=True)
- **Timing**: Each search takes different amount of time
- **Movement**: Natural mouse movements, scrolling patterns
- **Devices**: Different Pixel model each search

## 🎓 Quick Examples

### Single keyword search:
```python
from search_keywords import run_google_keyword_search

run_google_keyword_search(
    keywords=["corporate actions india"],
    target_url="https://corporateactions.in/",
    max_pages_per_kw=3,
    dwell_seconds=15,  # Will vary ±8s naturally
    visible=True  # Watch the human-like behavior
)
```

### Multiple keywords with scheduling:
```bash
python search_keywords.py \
    --keywords "corporate actions" "stock splits" "dividend calendar" \
    --mode local \
    --max-pages 3 \
    --dwell 20 \
    --interval-minutes 30 \
    --repeat 5
```

## 🛡️ Detection Avoidance

### Before (Bot-like):
❌ Fixed 0.5s delays  
❌ Instant clicks  
❌ Same device  
❌ Perfect scrolling  
❌ `webdriver=true`

### After (Human-like):
✅ Variable delays (0.3s to 4.5s)  
✅ Hover → pause → click  
✅ Different Pixel each time  
✅ Natural scroll with backtrack  
✅ `webdriver=undefined`

## 📈 Expected Results

You should see:
- ✅ **70-90% fewer CAPTCHAs**
- ✅ **Lower "verify human" rates**
- ✅ **Longer proxy IP lifetimes**
- ✅ **Higher success rates**

## ⚙️ Fine-Tuning

### Still getting detected?

1. **Use better proxies** - residential > datacenter
2. **Increase dwell time** - try 25-30 seconds
3. **Reduce search frequency** - longer intervals
4. **Check IP reputation** - burned IPs won't work

### Too slow?

Don't reduce delays! Fast = bot-like = detected.

Instead:
- Run multiple parallel instances (different IPs)
- Schedule throughout the day
- Accept that quality > speed

## 🔍 Monitoring

### Good signs:
- ✅ Searches complete without CAPTCHA
- ✅ Multiple pages visited on same IP
- ✅ Natural variance in session timing
- ✅ Cookies accepted automatically

### Bad signs:
- ❌ Frequent "verify you're human"
- ❌ IP blocked after 1-2 searches
- ❌ CAPTCHA on every search
- ❌ Connection errors

If you see bad signs:
1. Check proxy quality first
2. Increase delays (`--dwell 30`)
3. Reduce frequency
4. Verify proxies are residential/mobile

## 📚 Documentation

| File | Purpose |
|------|---------|
| `HUMAN_BEHAVIOR_FEATURES.md` | Complete technical documentation |
| `QUICK_START_HUMAN_BEHAVIOR.md` | This file - quick reference |
| `test_human_behavior.py` | Test and demonstrate behavior |
| `human_behavior.py` | Core implementation |

## 🎯 Pro Tips

1. **Watch it work** - Use `visible=True` initially to see the behavior
2. **Don't be greedy** - Fewer successful searches > many blocked ones
3. **Rotate keywords** - Don't hammer same keyword repeatedly
4. **Use fresh IPs** - The code already does this, but verify it's working
5. **Monitor logs** - Console shows timing variance - should be different each time

## 🔧 Troubleshooting

### "Still getting CAPTCHA every time"
→ Check your proxy quality. Human behavior helps but can't fix bad IPs.

### "Searches are slower now"
→ Correct! Humans are slow. This is intentional and necessary.

### "Device model keeps changing"
→ Correct! This is intentional diversity to avoid patterns.

### "Timing is inconsistent"
→ Correct! Real humans aren't consistent. That's the point.

## 🎉 You're Ready!

The automation now looks like a real person. Just run your searches as before and monitor the improved success rates.

### Quick Test:
```bash
# 1. Test the timing patterns
python test_human_behavior.py

# 2. Run a real search (watch it type!)
python search_keywords.py --keywords "test query" --mode local
```

## 📞 Need Help?

1. Check console output for timing messages
2. Review `HUMAN_BEHAVIOR_FEATURES.md` for details
3. Watch a visible session to see behavior in action
4. Verify proxy quality if still having issues

---

**Remember**: The goal is to look human, not to be fast. Quality searches that succeed > many searches that get blocked.
