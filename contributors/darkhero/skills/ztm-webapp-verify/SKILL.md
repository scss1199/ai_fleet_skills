---
name: ztm-webapp-verify
description: Verify local web UIs and portal :7821. Use before claiming frontend done. Prefer Cursor MCP browser; reconnaissance-then-action.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: low
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

<!-- fleet-import: anthropics/skills/webapp-testing · vetted 2026-07-05 · scripts/ NOT imported -->

# ZCT webapp verify（fleet 改編）

> 來源：anthropics/skills/webapp-testing（SKILL.md only，2026-07-05 vet）。**未 import scripts/**。

## Fleet 優先序

1. **Portal** — `http://127.0.0.1:7821/api/health` + `ai_darkhero.html` tab smoke
2. **Cursor MCP browser** — snapshot → act（本 hub 已啟用）
3. **Playwright** — 僅 seat 已裝且需 headless CI 時；`page.wait_for_load_state('networkidle')` 必做

## 禁止

- 無 evidence 宣稱 UI 完成

---

# Web Application Testing

To test local web applications, write native Python Playwright scripts.


## Decision Tree: Choosing Your Approach

```
User task → Is it static HTML?
    ├─ Yes → Read HTML file directly to identify selectors
    │         ├─ Success → Write Playwright script using selectors
    │         └─ Fails/Incomplete → Treat as dynamic (below)
    │
    └─ No (dynamic webapp) → Is the server already running?
        ├─ No → Run the server in the background (no bundled helper scripts)
        │        Then write a simplified Playwright script
        │
        └─ Yes → Reconnaissance-then-action:
            1. Navigate and wait for networkidle
            2. Take screenshot or inspect DOM
            3. Identify selectors from rendered state
            4. Execute actions with discovered selectors
```


To create an automation script, include only Playwright logic (the server is already running):
```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True) # Always launch chromium in headless mode
    page = browser.new_page()
    page.goto('http://localhost:5173') # Server already running and ready
    page.wait_for_load_state('networkidle') # CRITICAL: Wait for JS to execute
    # ... your automation logic
    browser.close()
```

## Reconnaissance-Then-Action Pattern

1. **Inspect rendered DOM**:
   ```python
   page.screenshot(path='/tmp/inspect.png', full_page=True)
   content = page.content()
   page.locator('button').all()
   ```

2. **Identify selectors** from inspection results

3. **Execute actions** using discovered selectors

## Common Pitfall

❌ **Don't** inspect the DOM before waiting for `networkidle` on dynamic apps
✅ **Do** wait for `page.wait_for_load_state('networkidle')` before inspection

## Best Practices

- Use `sync_playwright()` for synchronous scripts
- Use descriptive selectors: `text=`, `role=`, CSS selectors, or IDs
- Add appropriate waits: `page.wait_for_selector()` or `page.wait_for_timeout()`

