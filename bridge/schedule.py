"""The thermostat's weekly program: comfort settings and when each one starts.

The config's <program> holds <climates> (comfort settings, each with a heat and
a cool setpoint) and <periods>. A period says "from onTimeMinutes on these
days, use this climateRef". The device writes one period per (time, comfort
setting) pair, with every day that shares it marked true, and always has an
entry at midnight for each day.

Edits work on a flat view of the week: a mapping from minute-of-week
(0 = Monday 00:00) to climateRef, read circularly (Sunday night runs into
Monday morning). After an edit, a day left without a midnight entry gets one
that continues the evening before, entries that change nothing are dropped,
and the result is grouped back into periods the way the device writes them.
A midnight entry that merely continues the evening before is not shown in
Home Assistant.
"""
import re

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_MIN = 1440
WEEK_MIN = 7 * DAY_MIN
STEP_MIN = 30                       # ecobee schedules work in half hours

# Day choices offered in Home Assistant, and the days each one covers.
DAY_CHOICES = {
    "Every day": range(7), "Weekdays": range(5), "Weekends": range(5, 7),
    **{name.capitalize(): [i] for i, name in enumerate(DAYS)},
}

CLIMATES_RE = re.compile(r"<climates>.*?</climates>", re.S)
CLIMATE_RE = re.compile(r"<climate>.*?</climate>", re.S)
PERIODS_RE = re.compile(r"(?P<indent>[ \t]*)<periods>.*?</periods>", re.S)
PERIOD_RE = re.compile(r"<period>.*?</period>", re.S)


def _field(block, tag):
    m = re.search(rf"<{tag}>([^<]*)</{tag}>", block)
    return m.group(1) if m else None


def _set_field(block, tag, value):
    new, n = re.subn(rf"<{tag}>[^<]*</{tag}>", f"<{tag}>{value}</{tag}>", block, count=1)
    if n != 1:
        raise ValueError(f"no <{tag}> to set")
    return new


# ---------------------------------------------------------------- comfort settings
def comfort_settings(cfg):
    """[{ref, name, heat, cool, occupied}] in the device's order; temps in tenths of °F."""
    m = CLIMATES_RE.search(cfg or "")
    out = []
    for b in CLIMATE_RE.findall(m.group(0) if m else ""):
        ref, name = _field(b, "climateRef"), _field(b, "name")
        heat, cool = _field(b, "heatTemp"), _field(b, "coolTemp")
        if ref and name and heat and cool:
            out.append({"ref": ref, "name": name, "heat": int(heat), "cool": int(cool),
                        "occupied": _field(b, "isOccupied") or "true"})
    return out


def set_comfort_temps(cfg, ref, heat, cool):
    """Change one comfort setting's heat and cool setpoints (tenths of °F)."""
    m = CLIMATES_RE.search(cfg)
    if not m:
        raise ValueError("no <climates> in config")
    block = m.group(0)
    for c in CLIMATE_RE.finditer(block):
        if _field(c.group(0), "climateRef") == ref:
            new = _set_field(_set_field(c.group(0), "heatTemp", heat), "coolTemp", cool)
            block = block[:c.start()] + new + block[c.end():]
            return cfg[:m.start()] + block + cfg[m.end():]
    raise ValueError(f"no comfort setting {ref!r}")


# ---------------------------------------------------------------- schedule
def parse_periods(cfg):
    """[(minute_of_day, frozenset(day indexes), climateRef)] as stored."""
    m = PERIODS_RE.search(cfg or "")
    out = []
    for b in PERIOD_RE.findall(m.group(0) if m else ""):
        days = frozenset(i for i, d in enumerate(DAYS) if _field(b, d) == "true")
        out.append((int(_field(b, "onTimeMinutes") or 0), days, _field(b, "climateRef")))
    return out


def week(periods):
    """Flat view: {minute_of_week: climateRef}."""
    return {d * DAY_MIN + minute: ref for minute, days, ref in periods for d in days}


def in_effect(wk, t):
    """The climateRef in effect at minute-of-week t (circular)."""
    if not wk:
        return None
    t %= WEEK_MIN
    before = [k for k in wk if k <= t]
    return wk[max(before)] if before else wk[max(wk)]


def normalize(wk):
    """Give every day a midnight entry (continuing the evening before, if it has
    none) and drop daytime entries that change nothing."""
    out = dict(wk)
    if not out:
        return out
    for d in range(7):
        if d * DAY_MIN not in out:
            out[d * DAY_MIN] = in_effect(out, d * DAY_MIN)
    prev = in_effect(out, -1)        # what runs at the end of Sunday
    for k in sorted(out):
        if k % DAY_MIN and out[k] == prev:
            del out[k]
        else:
            prev = out[k]
    return out


def group(wk):
    """Back to periods: one per (time, comfort setting), sorted by time then first day."""
    by = {}
    for k, ref in wk.items():
        by.setdefault((k % DAY_MIN, ref), set()).add(k // DAY_MIN)
    return sorted(((minute, frozenset(days), ref) for (minute, ref), days in by.items()),
                  key=lambda p: (p[0], min(p[1])))


def paint(wk, days, start, end, ref):
    """Run `ref` from `start` to `end` (minutes of the day; an end at or before the start
    runs past midnight) on each of `days`; afterwards the schedule resumes whatever it
    was going to run. With end=None, only switch to `ref` at `start`."""
    out = dict(wk)
    spans = []
    for d in days:
        a = d * DAY_MIN + start
        if end is None:
            spans.append((a, None, None))
            continue
        length = (end - start) % DAY_MIN or DAY_MIN
        b = a + length
        spans.append((a, b, in_effect(wk, b)))     # what was due to run at the end
    for a, b, _ in spans:
        if b is not None:
            for k in list(out):
                if a <= k < b or (b > WEEK_MIN and k < b - WEEK_MIN):
                    del out[k]
    for a, b, after in spans:
        out[a % WEEK_MIN] = ref
        if b is not None and (b % WEEK_MIN) not in out:
            out[b % WEEK_MIN] = after
    return normalize(out)


def remove(wk, minute, days):
    """Drop the entries at `minute` on `days`; the comfort setting before them carries on."""
    out = {k: v for k, v in wk.items() if not (k % DAY_MIN == minute and k // DAY_MIN in days)}
    return normalize(out)


def render(periods, indent):
    """Periods as XML, in the device's layout."""
    i1, i2 = indent + "  ", indent + "    "
    lines = [f"{indent}<periods>"]
    for minute, days, ref in periods:
        lines.append(f"{i1}<period>")
        lines.append(f"{i2}<onTimeMinutes>{minute}</onTimeMinutes>")
        lines += [f"{i2}<{d}>{'true' if i in days else 'false'}</{d}>"
                  for i, d in enumerate(DAYS)]
        lines.append(f"{i2}<climateRef>{ref}</climateRef>")
        lines.append(f"{i1}</period>")
    lines.append(f"{indent}</periods>")
    return "\n".join(lines)


def replace_periods(cfg, wk):
    m = PERIODS_RE.search(cfg)
    if not m:
        raise ValueError("no <periods> in config")
    return cfg[:m.start()] + render(group(wk), m.group("indent")) + cfg[m.end():]


# ---------------------------------------------------------------- labels
def days_label(days):
    days = sorted(days)
    named = {(0, 1, 2, 3, 4, 5, 6): "Every day", (0, 1, 2, 3, 4): "Mon–Fri",
             (5, 6): "Sat–Sun"}
    if tuple(days) in named:
        return named[tuple(days)]
    runs, run = [], [days[0]]
    for d in days[1:]:
        if d == run[-1] + 1:
            run.append(d)
        else:
            runs.append(run)
            run = [d]
    runs.append(run)
    return ", ".join(DAY_ABBR[r[0]] if len(r) == 1 else
                     f"{DAY_ABBR[r[0]]}–{DAY_ABBR[r[-1]]}" if len(r) > 2 else
                     f"{DAY_ABBR[r[0]]}, {DAY_ABBR[r[1]]}" for r in runs)


def time_label(minute):
    h, m = divmod(minute, 60)
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def entries(cfg):
    """The schedule as shown in Home Assistant: every change, leaving out midnight
    entries that just continue the evening before."""
    wk = normalize(week(parse_periods(cfg)))
    shown = {k: v for k, v in wk.items() if k % DAY_MIN or v != in_effect(wk, k - 1)}
    return [{"minute": minute, "days": sorted(days), "ref": ref,
             "label": f"{days_label(days)}, {time_label(minute)}"}
            for minute, days, ref in group(shown)]
