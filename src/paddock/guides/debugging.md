# Debugging a site

All of it stays on this machine.

```python
network_log()                   # this tab's recent requests: url, method, type, status, bytes, ms, error
network_log("api/", failed=True)  # only failures and 4xx/5xx
responses("api/orders")         # bodies of fetch/XHR responses, JSON parsed
perf()                          # ttfb, DOMContentLoaded, load, LCP (ms), CLS, requests, transfer KB, DOM nodes, JS heap
perf_trace(seconds=5, reload=True)   # a trace file to open in Chrome DevTools > Performance
console_log(start=True)         # capture console messages and uncaught errors from now on
print(console_log())            # what was captured; console_log(stop=True) to end
```

`console_log` needs Chrome's Runtime domain on that tab, which a page can detect: use it on your own sites,
not on sites that watch for automation. The others are invisible to the page.
