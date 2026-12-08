# Pace

By default paddock acts at once: a click lands on the middle of its element the moment it is asked for, and
`fill()` puts the whole text in with one insert. A person cannot do that, and some sites watch for it. At human pace
a tab's input arrives the way a person's does.

```python
new_tab("https://example.com", pace="human")   # this tab, from the start
pace("human")                                  # the tab you are in, from now on
pace()                                         # what it is now: "human" or "fast"
pace(None)                                     # back to the default (PD_PACE)
```

Use it when the person says go slow, be careful or act like a person, or a site rejects or flags fast input.

## What changes

- **Before each action** a pause of about half a second, as a person looks before they act.
- **Clicks**: the pointer travels from where it last was, along a slightly curved path that slows as it arrives
  (longer moves take longer, small targets too), sometimes overshoots a little and comes back. It lands near the
  middle of the element, not on its exact center, rests there, and holds the button down for a moment.
- **Scrolling** an element into view goes by wheel notches where the pointer is, in flicks; `scroll()` too.
- **Typing**: `fill()`, `type_text()`, `fill_input()`, `fill_secret()` and `login()` click into the field, clear it
  with select-all and Backspace, then type every character as a real key, held and spaced like a typist of about 70
  words a minute, Shift going down for capitals. What is typed is always exactly the text: no typos.
- **Keys and shortcuts** (`press_key`) are held a moment, their modifiers pressed as keys of their own.
- `select()` moves the pointer to the dropdown and rests there; the choice itself is still made directly, since
  Chrome's own dropdown popup cannot be driven.

Reading the page (`snapshot()`, `read()`, `responses()`, `js()`) is unchanged: the page cannot see it.

## Cost

About 1 s a click and 6 characters a second. Keep each script to a few actions so it ends well inside your
command's time limit, and reach for human pace only where it matters.

## For every tab

`PD_PACE=human` in the agent's environment, or in `<PD_HOME>/agent-workspace/.env` for every agent, makes human pace
the default. A tab set with `pace("fast")` stays fast. `list_tabs()` shows each tab's pace when it has its own.

## Limits

- It removes the obvious signs of automated input. It does not make paddock indistinguishable from a person to a
  detector trained on how real people move.
- Agent tabs still report themselves visible and focused (focus emulation, `PD_KEEP_ACTIVE`). At human pace that is
  what you want: a tab that receives clicks and keys while it says it is hidden is a stronger sign than one that says
  it is focused.
- In a cross-site iframe (refs like `f1:r3`) the pointer travels over the page to the frame, but the frame is
  scrolled into view at once.
