# Saved workflows

Every step an agent takes in a tab (open, click, fill, choose, press, log in) is kept as a stable description:
"the button named Save", not "ref r12". Saving turns that into a script that replays with no model.

```bash
paddock save t3 expenses                 # → .paddock/workflows/expenses.py in this repository
paddock workflows                        # what is saved, with parameters
paddock run expenses amount=42 description="Taxi"
paddock record expenses-by-hand https://expenses.example.com   # the person does it once; paddock watches
```

From a script: `save_workflow("expenses")`, `run_workflow("expenses", amount="42")`, `workflows()`.

The file is plain Python you can read and edit:

```python
from paddock.workflow import params, step

p = params(amount="12.50", description="Taxi")     # typed values become parameters

step.goto("https://expenses.example.com/new")
step.fill("textbox", "Amount", p.amount)
step.select("combobox", "Category", "Travel")
step.fill_secret("textbox", "Password", "expenses.password")   # logins stay in .paddock/.env
step.click("button", "Save expense")
```

Each step finds its element again by role and name (exact, then case-insensitive, then by prefix), waiting
up to 8 s for it. When one cannot be done, the run stops with `workflow-step-failed: NAME step N (...)` and leaves
the tab as it is: finish the task from there by hand, then `paddock save t3 NAME` to update the workflow.
Add loops, conditions or checks freely; `step.wait(2)`, `step.press("Enter")`, `step.type(text)`, `step.login("x")`.
