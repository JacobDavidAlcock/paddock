"""Human pace: where the mouse goes and how long each step takes, so input arrives at a person's speed.

Pure timing and geometry; helpers.py sends the events. A move follows a curved path whose duration grows with
distance and shrinks with target size (Fitts's law), easing in and out (minimum jerk), with a small overshoot on
long moves. Keys are held and spaced the way a typist of about 70 words a minute holds and spaces them.
PD_PACE_SEED makes every choice repeatable (tests)."""
import math, os, random

PACES = ("fast", "human")
RNG = random.Random(os.environ.get("PD_PACE_SEED"))  # None: seeded from the OS


def _lognormal(median, spread, lo, hi):
    return min(hi, max(lo, RNG.lognormvariate(math.log(median), spread)))


def react():
    """Seconds before acting: a person looks at the page before they click or type."""
    return _lognormal(0.45, 0.35, 0.2, 1.5)


def hover():
    """Seconds the pointer rests on its target before the button goes down."""
    return RNG.uniform(0.06, 0.18)


def hold():
    """Seconds a mouse button stays down."""
    return _lognormal(0.085, 0.25, 0.05, 0.16)


def key_hold():
    """Seconds a key stays down."""
    return _lognormal(0.07, 0.25, 0.03, 0.18)


def key_gap(prev):
    """Seconds from releasing the previous key (`prev`, None for the first) to pressing the next."""
    if prev is None:
        return RNG.uniform(0.15, 0.4)  # a hand that just clicked takes a moment to reach the keys
    gap = _lognormal(0.09, 0.4, 0.03, 0.6)
    if prev in " .,;:!?\n":
        gap += _lognormal(0.12, 0.4, 0.03, 0.6)  # a word or clause ends: a beat longer
    if RNG.random() < 0.03:
        gap += RNG.uniform(0.4, 1.2)  # now and then, a hesitation
    return gap


def start(bounds):
    """Where the pointer is when nothing has moved it yet in this tab: somewhere on the page."""
    w, h = bounds or (1280, 800)
    return (round(w * RNG.uniform(0.3, 0.7)), round(h * RNG.uniform(0.4, 0.8)))


def target(x, y, box):
    """A point near (x, y), the middle of the element, as a hand lands: rarely the exact center.
    box: [left, top, width, height]."""
    w, h = box[2], box[3]
    dx, dy = min(w * 0.25, 40), min(h * 0.25, 6)
    return (round(x + max(-dx, min(dx, RNG.gauss(0, dx / 2))), 1),  # as path() ends: the press is where the move stopped
            round(y + max(-dy, min(dy, RNG.gauss(0, dy / 2))), 1))


def _ease(t):
    return t * t * t * (10 - 15 * t + 6 * t * t)  # minimum jerk: slow start, fast middle, slow arrival


def _curve(start, end, n, bend):
    """n points after `start` along a cubic Bezier to `end`, bowed sideways by `bend` px, eased."""
    (x0, y0), (x3, y3) = start, end
    dx, dy = x3 - x0, y3 - y0
    d = math.hypot(dx, dy) or 1
    px, py = -dy / d * bend, dx / d * bend  # perpendicular
    x1, y1 = x0 + dx / 3 + px, y0 + dy / 3 + py
    x2, y2 = x0 + 2 * dx / 3 + px * RNG.uniform(0.3, 1), y0 + 2 * dy / 3 + py * RNG.uniform(0.3, 1)
    out = []
    for i in range(1, n + 1):
        t = _ease(i / n)
        u = 1 - t
        out.append((u ** 3 * x0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t ** 3 * x3,
                    u ** 3 * y0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t ** 3 * y3))
    return out


def path(start, end, size=40, bounds=None):
    """[(x, y, seconds to wait before this point)] from `start` to `end`, ending exactly on `end`.
    size: the target's smaller side in px (Fitts's law). bounds: (width, height) the points stay inside."""
    d = math.hypot(end[0] - start[0], end[1] - start[1])
    if d < 2:
        return []
    seconds = (0.1 + 0.11 * math.log2(d / max(size, 4) + 1)) * _lognormal(1, 0.15, 0.7, 1.4)
    n = max(5, round(seconds * 60))  # about 60 pointer events a second, like a real mouse
    bend = RNG.uniform(-0.2, 0.2) * min(d, 400)
    if d > 250 and RNG.random() < 0.5:  # a long, fast move overshoots a little, then comes back
        over = RNG.uniform(0.02, 0.06) * d
        ux, uy = (end[0] - start[0]) / d, (end[1] - start[1]) / d
        past = (end[0] + ux * over, end[1] + uy * over)
        points = _curve(start, past, n, bend) + _curve(past, end, RNG.randint(4, 7), 0)
    else:
        points = _curve(start, end, n, bend)
    step = seconds / len(points)
    out = []
    for x, y in points[:-1]:
        if bounds:
            x, y = min(max(x, 0), bounds[0] - 1), min(max(y, 0), bounds[1] - 1)
        out.append((round(x), round(y), step * RNG.uniform(0.7, 1.3)))
    out.append((round(end[0], 1), round(end[1], 1), step))
    return out


def wheel(dy):
    """[(delta, seconds to wait before it)] scrolling `dy` px in wheel notches of 100, in flicks of a few notches."""
    out, left, i = [], dy, 0
    while abs(left) >= 1:
        delta = math.copysign(min(100, abs(left)), left)
        pause = RNG.uniform(0.15, 0.4) if i and i % RNG.randint(3, 6) == 0 else _lognormal(0.05, 0.3, 0.02, 0.12)
        out.append((delta, 0.0 if not i else pause))
        left -= delta
        i += 1
    return out
