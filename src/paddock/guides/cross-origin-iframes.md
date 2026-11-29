# Cross-Origin Iframes

Focus on `iframe_target(...)`, target attachment, and when compositor-level coordinate clicks are lower-friction than cross-target DOM work.

```python
frame = iframe_target("pay.example")       # only iframes inside this script's tab
print(js("document.title", target_id=frame))
```

An iframe outside this script's tab fails with `frame-not-yours`; `use_tab()` its tab first.
