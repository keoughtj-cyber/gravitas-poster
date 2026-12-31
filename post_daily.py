#!/usr/bin/env python3
"""GRAVITAS daily poster.

Looks up the day's Base practice in the published schedule, draws a dark
1080x1350 card, and schedules it on every connected Buffer channel.

  python post_daily.py render     # writes cards/YYYY-MM-DD.jpg and cards/YYYY-MM-DD.json
  python post_daily.py publish    # schedules that card on Buffer, writes posted/YYYY-MM-DD.json
  python post_daily.py preview    # prints the practice and every caption, sends nothing

Settings come from environment variables (see README.md).
"""
import csv
import hashlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
CARDS = ROOT / "cards"
POSTED = ROOT / "posted"
FONTS = ROOT / "fonts"

TZ = ZoneInfo(os.environ.get("POST_TZ", "America/New_York"))
POST_TIME = os.environ.get("POST_TIME", "07:00")
# How many days past today to line up on Buffer. The scheduled run uses 1, because GitHub can start it
# many hours late. More than 1 would pass Buffer's free limit of 10 waiting posts per channel.
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD") or "0")
BUFFER_URL = os.environ.get("BUFFER_URL", "https://api.buffer.com")

# Base rotation settings, copied from DailyPlanner.swift.
PILLARS = [p.strip() for p in os.environ.get("BASE_PILLAR_ORDER", "Confidence,Character,Respect").split(",")]
BASE_EPOCH = dt.date.fromisoformat(os.environ.get("BASE_EPOCH", "2026-01-01"))
BASE_SEED = int(os.environ.get("BASE_SEED", "0x6761766974617321"), 0)

# The sheet tab that says which practice belongs to each date. The app reads the same tab.
SCHEDULE_GID = os.environ.get("SCHEDULE_GID", "900010")
# The noon and evening posts skip anything posted this many days back, or scheduled this many days ahead,
# as long as the library has enough practices.
REPEAT_DAYS = int(os.environ.get("REPEAT_DAYS", "60"))

# Focus areas, used by the reel and the carousel.
AREA_ORDER = [a.strip() for a in os.environ.get(
    "AREA_ORDER",
    "Habits and Discipline,Relationships and Friendships,Career and Leadership,Calm and Mindset,Fitness and Health",
).split(",") if a.strip()]
# A daily Instagram reel of one focus post, rotating through the areas by day.
REEL_POST = os.environ.get("REEL_POST", "true").lower() != "false"
REEL_TIME = os.environ.get("REEL_TIME", "19:00")
REEL_SECONDS = int(os.environ.get("REEL_SECONDS", "7"))

# Also post the main practice to the Instagram Story at the same time.
STORY_POST = os.environ.get("STORY_POST", "true").lower() != "false"
# Instagram feed posts go out as videos with music: the 10:00 post becomes a reel, and the
# 15:00 reel uses a different clip. The Story stays a still image. Other networks keep the card.
INSTAGRAM_AUDIO = os.environ.get("INSTAGRAM_AUDIO", "true").lower() != "false"
# Instagram look (ig_design.py): practice-first motion reels, a restyled Story card, and a daily
# carousel. IG_DESIGN=false brings back the plain card on Instagram. LinkedIn never changes.
IG_DESIGN = os.environ.get("IG_DESIGN", "true").lower() != "false"
CAROUSEL_POST = os.environ.get("CAROUSEL_POST", "true").lower() != "false"
CAROUSEL_TIME = os.environ.get("CAROUSEL_TIME", "12:00")
# Short focus names for the card, as the app shows them.
AREA_SHORT = {
    "habits and discipline": "Habits",
    "relationships and friendships": "Relationships",
    "career and leadership": "Career",
    "calm and mindset": "Calm",
    "fitness and health": "Fitness",
}



# ---------- library ----------

def load_library():
    url = os.environ.get("LIBRARY_CSV_URL", "").strip()
    path = os.environ.get("LIBRARY_CSV_PATH", "").strip()
    if url:
        req = urllib.request.Request(url, headers={"User-Agent": "gravitas-poster"})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8-sig")
    elif path:
        text = Path(path).read_text(encoding="utf-8-sig")
    else:
        sys.exit("Set LIBRARY_CSV_URL (published library_publish CSV) or LIBRARY_CSV_PATH.")
    # Keep a copy of what was read, so a mismatch with the app can be checked later.
    CARDS.mkdir(parents=True, exist_ok=True)
    (CARDS / "library_latest.csv").write_text(text, encoding="utf-8")
    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        if row.get("status") and row["status"].lower() != "approved":
            continue
        if row.get("practice") and row.get("pillar"):
            rows.append(row)
    if not rows:
        sys.exit("Library is empty. Check the CSV link and that rows are approved.")
    counts = {}
    for r in rows:
        counts[r["pillar"]] = counts.get(r["pillar"], 0) + 1
    print(f"Library: {len(rows)} rows, by pillar {counts}")
    return rows


# ---------- schedule ----------

def schedule_url():
    """The schedule tab is published from the same sheet as the library, so only the gid differs."""
    url = os.environ.get("SCHEDULE_CSV_URL", "").strip()
    library = os.environ.get("LIBRARY_CSV_URL", "").strip()
    if url or not library:
        return url
    parts = urllib.parse.urlsplit(library)
    query = dict(urllib.parse.parse_qsl(parts.query))
    query["gid"] = SCHEDULE_GID
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query), fragment=""))


def parse_schedule(text):
    """{date: practice id}. Raises ValueError when the text is not the schedule tab."""
    reader = csv.DictReader(io.StringIO(text))
    names = {(n or "").strip().lower(): n for n in reader.fieldnames or []}
    if "date" not in names or "practice_id" not in names:
        # Google answers a wrong or unpublished gid with a web page, not an error.
        raise ValueError("no date and practice_id columns")
    schedule = {}
    for row in reader:
        try:
            day = dt.date.fromisoformat((row[names["date"]] or "").strip())
        except ValueError:
            continue
        practice_id = (row[names["practice_id"]] or "").strip()
        if practice_id:
            schedule[day] = practice_id
    return schedule


def load_schedule(tries=3, wait=10):
    """The published schedule, or {} when it cannot be read, so the day still gets a post."""
    url = schedule_url()
    path = os.environ.get("SCHEDULE_CSV_PATH", "").strip()
    if not url and not path:
        print("WARNING: no schedule link, using the old rule for the Base practice.")
        return {}
    problem = ""
    for attempt in range(tries):
        try:
            if url:
                req = urllib.request.Request(url, headers={"User-Agent": "gravitas-poster"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    text = r.read().decode("utf-8-sig")
            else:
                text = Path(path).read_text(encoding="utf-8-sig")
            schedule = parse_schedule(text)
            print(f"Schedule: {len(schedule)} days" + (f", through {max(schedule)}" if schedule else ""))
            return schedule
        except (OSError, ValueError) as e:
            problem = str(e)
            if attempt + 1 < tries:
                time.sleep(wait)
    print(f"WARNING: could not read the schedule ({problem}), using the old rule for the Base practice.")
    return {}


# ---------- Base pick ----------

MASK = (1 << 64) - 1


class SplitMix64:
    def __init__(self, seed):
        self.state = seed & MASK

    def next(self):
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
        return z ^ (z >> 31)


def stable_hash(text):
    """FNV-1a 64-bit over UTF-8, same as DailyPlanner.stableHash."""
    h = 0xCBF29CE484222325
    for b in text.encode("utf-8"):
        h = ((h ^ b) * 0x100000001B3) & MASK
    return h


def day_index(day):
    return max(0, (day - BASE_EPOCH).days)


def random_below(rng, upper):
    """Swift's RandomNumberGenerator.next(upperBound:) (Lemire's method)."""
    product = rng.next() * upper
    if (product & MASK) < upper:
        t = ((1 << 64) - upper) % upper
        while (product & MASK) < t:
            product = rng.next() * upper
    return product >> 64


def swift_shuffle(items, rng):
    """Swift's MutableCollection.shuffle(using:), a forward Fisher-Yates."""
    amount, i = len(items), 0
    while amount > 1:
        j = i + random_below(rng, amount)
        amount -= 1
        items[i], items[j] = items[j], items[i]
        i += 1


def pick_base(rows, day, schedule):
    """The scheduled practice for the day, or the old rule when the date or its practice is missing.
    Returns the practice, the day index, and which of the two picked it."""
    practice_id = schedule.get(day)
    if practice_id:
        found = next((r for r in rows if r.get("id") == practice_id), None)
        if found:
            return found, day_index(day), "schedule"
        print(f"WARNING: {practice_id}, scheduled for {day}, is not in the library. Using the old rule.")
    elif schedule:
        print(f"WARNING: {day} is not in the schedule. Using the old rule.")
    return (*pick_base_by_rule(rows, day), "rule")


def pick_base_by_rule(rows, day):
    """Port of the app's rule from before the schedule (DailyPlanner.computeBaseItem(for:)).
    It reshuffles whenever a practice is added or removed."""
    idx = day_index(day)
    pillar = PILLARS[idx % len(PILLARS)]
    pool = [r for r in rows if r["pillar"].lower() == pillar.lower()]
    fallback = not pool
    if fallback:
        pool = list(rows)
    pool.sort(key=lambda r: r.get("id", ""))
    swift_shuffle(pool, SplitMix64(BASE_SEED ^ stable_hash("fallback" if fallback else pillar)))
    step = idx if fallback else idx // 3
    return pool[step % len(pool)], idx


def nearby_uses(day, schedule):
    """{id: days away} for everything posted in the last REPEAT_DAYS days (from cards/) or
    scheduled for the next REPEAT_DAYS. The nearest use counts."""
    near = {}
    for n in range(1, REPEAT_DAYS + 1):
        near.setdefault(schedule.get(day + dt.timedelta(days=n), ""), n)
        card = CARDS / f"{day - dt.timedelta(days=n)}.json"
        if card.exists():
            for slot in json.loads(card.read_text())["slots"]:
                near.setdefault(slot["practice"].get("id", ""), n)
    return near


def pick_area(rows, day, area, pillar, near=None):
    """The old Base rule run inside one area, for the given pillar, moving on in the shuffle past
    anything in near (see nearby_uses). When the pillar has nothing left, the area's other pillars
    are tried, and then whichever of the area's practices was used longest from this day."""
    near = near or {}
    idx = day_index(day)
    in_area = [r for r in rows if r.get("area", "").lower() == area.lower()]
    if not in_area:
        return None
    pool = [r for r in in_area if r["pillar"].lower() == pillar.lower()] or in_area
    pool.sort(key=lambda r: r.get("id", ""))
    swift_shuffle(pool, SplitMix64(BASE_SEED ^ stable_hash(f"{pillar}|{area}")))
    turn = [pool[(idx // 3 + k) % len(pool)] for k in range(len(pool))]
    turn += [r for r in in_area if r not in turn]
    return next((r for r in turn if r.get("id") not in near), None) or max(turn, key=lambda r: near[r.get("id")])


def day_slots(rows, day, schedule):
    """Every post for the day: the main Base post, then one per area."""
    base, idx, picked_by = pick_base(rows, day, schedule)
    near = {**nearby_uses(day, schedule), base.get("id"): 0}
    slots = [{"key": "base", "area": "", "offset_hours": 0, "practice": base, "picked_by": picked_by}]
    if STORY_POST:
        slots.append({"key": "story", "area": "", "offset_hours": 0, "practice": base, "story": True})
    if REEL_POST and AREA_ORDER:
        # One focus area a day, rotating through AREA_ORDER.
        n = idx % len(AREA_ORDER) + 1
        area = AREA_ORDER[n - 1]
        practice = pick_area(rows, day, area, PILLARS[(idx + n) % len(PILLARS)], near)
        if practice:
            near[practice.get("id")] = 0
            slots.append({"key": "reel", "area": area, "offset_hours": hours_after_post(REEL_TIME),
                          "practice": practice, "tall": True})
    if IG_DESIGN and CAROUSEL_POST and AREA_ORDER:
        # A different area from the reel and the Base post.
        taken = {s["area"].lower() for s in slots if s["key"] == "reel"} | {base.get("area", "").lower()}
        order = [(idx + 2 + k) % len(AREA_ORDER) + 1 for k in range(len(AREA_ORDER))]
        n = next((m for m in order if AREA_ORDER[m - 1].lower() not in taken), order[0])
        area = AREA_ORDER[n - 1]
        practice = pick_area(rows, day, area, PILLARS[(idx + n) % len(PILLARS)], near)
        if practice:
            slots.append({"key": "carousel", "area": area, "offset_hours": hours_after_post(CAROUSEL_TIME),
                          "practice": practice})
    return slots, idx


def hours_after_post(clock):
    hh, mm = (int(x) for x in clock.split(":"))
    ph, pm = (int(x) for x in POST_TIME.split(":"))
    return (hh * 60 + mm - ph * 60 - pm) / 60


# ---------- captions ----------

def sentence(text):
    text = text.strip()
    return text if text.endswith((".", "!", "?")) else text + "."


def build_captions(practice, day_no, area_post=False):
    templates = json.loads((ROOT / "captions.json").read_text())
    link = os.environ.get("APP_LINK", "").strip()
    fields = {
        "practice": practice["practice"].rstrip(". "),
        "why": sentence(practice.get("why", "")),
        "area": practice.get("area", ""),
        "pillar": practice.get("pillar", "").upper(),
        "link": f"\n\n{link}" if link else "",
    }
    out = {}
    for service, variants in templates.items():
        if (service.startswith("_") and service != "_default") or service.endswith("_area"):
            continue
        if area_post and f"{service}_area" in templates:
            variants = templates[f"{service}_area"]
        text = variants[day_no % len(variants)].format(**fields)
        out[service] = text.strip()
    return out


# ---------- card ----------

def font(name, size):
    return ImageFont.truetype(str(FONTS / name), size)


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def wrap(draw, text, fnt, width):
    words, lines, line = text.split(), [], ""
    for w in words:
        trial = f"{line} {w}".strip()
        if draw.textlength(trial, font=fnt) <= width:
            line = trial
        else:
            lines.append(line)
            line = w
    if line:
        lines.append(line)
    return lines


def spaced(draw, xy, text, fnt, fill, tracking):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=fnt, fill=fill)
        x += draw.textlength(ch, font=fnt) + tracking
    return x


def spaced_width(draw, text, fnt, tracking):
    return sum(draw.textlength(c, font=fnt) for c in text) + tracking * (len(text) - 1)


def render_card(practice, day, out_path, subtitle="", story=False):
    """Black 4:5 card in the gravitas_ccr Instagram style."""
    # Feed cards are 4:5. Story cards are 9:16 with the brand kept clear of the Story bar.
    W, H = (1080, 1920) if story else (1080, 1350)
    white, grey, dim = (255, 255, 255), (150, 150, 150), (140, 140, 140)

    img = Image.new("RGB", (W, H), (0, 0, 0))
    draw = ImageDraw.Draw(img)

    brand_f = font("Inter-Bold.otf", 22)
    date_f = font("Inter-Medium.otf", 20)
    pillar_f = font("Inter-Bold.otf", 38)
    practice_f = font("Inter-SemiBold.otf", 46)
    why_f = font("Inter-Italic.otf", 31)

    max_w = 940
    # Focus cards show the practice without a closing period, like the app's share card.
    text = practice["practice"].rstrip(". ") if subtitle else sentence(practice["practice"])
    lines = wrap(draw, text, practice_f, max_w)
    why_lines = wrap(draw, sentence(practice.get("why", "")), why_f, max_w) if practice.get("why") else []
    date = day.strftime("%B %-d, %Y").upper()
    pillar = f"BUILD {practice['pillar'].upper()}"
    if subtitle:
        pillar = f"{pillar} \u00b7 {subtitle.upper()}"

    # The block is left-aligned text, centered as a whole on the card.
    widths = [draw.textlength(l, font=practice_f) for l in lines]
    widths += [draw.textlength(l, font=why_f) for l in why_lines]
    widths += [spaced_width(draw, pillar, pillar_f, 4), spaced_width(draw, date, date_f, 3)]
    x = (W - max(widths)) // 2

    line_h, why_h = 70, 40
    block_h = 26 + 22 + 48 + 24 + len(lines) * line_h + (14 + len(why_lines) * why_h if why_lines else 0)
    y = int(H * (0.5 if story else 0.53) - block_h / 2)

    spaced(draw, (x, 250 if story else 70), "GRAVITAS", brand_f, white, 5)
    spaced(draw, (x, y), date, date_f, dim, 3)
    y += 26 + 22
    spaced(draw, (x, y), pillar, pillar_f, white, 4)
    y += 48 + 24
    for line in lines:
        draw.text((x, y), line, font=practice_f, fill=white)
        y += line_h
    if why_lines:
        y += 14
        for line in why_lines:
            draw.text((x, y), line, font=why_f, fill=grey)
            y += why_h

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92, optimize=True, progressive=False)


MUSIC_USED = CARDS / "music_used.json"
# A manual run can skip the daily AI clips and compose fresh tracks instead.
MUSIC_FRESH = os.environ.get("MUSIC_FRESH", "").lower() == "true"


def reel_track(day, track_id="a", use=""):
    """A daily AI clip that has never been posted (music/reel_audio.py), or a track composed
    for this date (music.py) when none is left. music_used.json maps each clip's seed to the
    post that used it, so a re-run of the same post gets the same clip and no other post does."""
    use = use or f"{day}:{track_id}"
    if not MUSIC_FRESH and os.environ.get("REEL_MUSIC_FROM_LATEST", "true").lower() != "false":
        sys.path.insert(0, str(ROOT / "music"))
        import reel_audio
        used = json.loads(MUSIC_USED.read_text()) if MUSIC_USED.exists() else {}
        mine = next((k for k, v in used.items() if v == use), None)
        found = reel_audio.clip_with_seed(int(mine.split(":")[1])) if mine else None
        if not found:
            found = reel_audio.unused_clip({int(k.split(":")[1]) for k in used}, track_id)
        if found:
            path, label, seed = found
            used[f"seed:{seed}"] = use
            MUSIC_USED.write_text(json.dumps(used, indent=2, sort_keys=True))
            print(f"Music for {use}: daily clip {label}")
            return path
        print(f"No unposted daily music clip left for {use}, composing a track instead.")
    import music
    track = CARDS / f"_music_{track_id}.wav"
    # Each track letter composes from a shifted date so the day's videos never match.
    seed_day = day + dt.timedelta(days=500 * "ab".index(track_id))
    print(f"Composed track for {use}: {music.compose(seed_day, REEL_SECONDS, track)}")
    return track


def ffmpeg_exe():
    try:
        import imageio_ffmpeg  # bundled ffmpeg, since GitHub's runner has none
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return "ffmpeg"


def make_motion_reel(practice, day, out_path, focus, track_id="a", use=""):
    """The Instagram reel: the practice from the first frame, then the why, then a share prompt (ig_design.py)."""
    import ig_design
    track = reel_track(day, track_id, use)
    ig_design.motion_reel(practice, day, out_path, track, REEL_SECONDS, ffmpeg_exe(), focus)
    if track.parent == CARDS:
        track.unlink(missing_ok=True)


def make_reel(image_path, out_path, day, track_id="a", use=""):
    """A short still-card video with the day's music."""
    track = reel_track(day, track_id, use)
    audio = ["-i", str(track)]
    exe = ffmpeg_exe()
    cmd = [exe, "-y", "-loglevel", "error", "-loop", "1", "-framerate", "30", "-i", str(image_path), *audio,
           "-t", str(REEL_SECONDS), "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "medium",
           "-crf", "20", "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", str(out_path)]
    subprocess.run(cmd, check=True)
    if track.parent == CARDS:
        track.unlink(missing_ok=True)


# ---------- Buffer ----------

def buffer_call(query, variables=None):
    key = os.environ.get("BUFFER_API_KEY", "").strip()
    if not key:
        sys.exit("Set BUFFER_API_KEY.")
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(BUFFER_URL, data=body, headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": "gravitas-poster",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"Buffer HTTP {e.code}: {e.read().decode(errors='replace')[:500]}")
    if data.get("errors"):
        raise RuntimeError(json.dumps(data["errors"])[:800])
    return data["data"]


def buffer_channels():
    org = os.environ.get("BUFFER_ORG_ID", "").strip()
    if not org:
        orgs = buffer_call("query { account { organizations { id name } } }")["account"]["organizations"]
        org = orgs[0]["id"]
    chans = buffer_call(
        "query($org: OrganizationId!) { channels(input: {organizationId: $org}) { id name service } }",
        {"org": org},
    )["channels"]
    only = {s.strip() for s in os.environ.get("BUFFER_SERVICES", "").split(",") if s.strip()}
    # Only GRAVITAS's own channels, by Buffer channel name: the Buffer account also holds other
    # brands (NA Beer Club's Facebook got a post attempt on 2026-11-02).
    names = {n.strip().lower() for n in os.environ.get("BUFFER_CHANNEL_NAMES", "gravitas_ccr").split(",") if n.strip()}
    # X was dropped on 2026-11-01, so it never gets posts even while still connected in Buffer.
    keep = [c for c in chans if c["name"].lower() in names and c["service"] != "twitter"
            and (not only or c["service"] in only)]
    # Records are keyed by service, so a second channel of one service would post unseen. Stop instead.
    services = [c["service"] for c in keep]
    twins = sorted({x for x in services if services.count(x) > 1})
    if twins:
        sys.exit(f"More than one allowed Buffer channel for {', '.join(twins)}: "
                 f"{', '.join(c['name'] for c in keep if c['service'] in twins)}. Fix BUFFER_CHANNEL_NAMES.")
    print("Posting to: " + ", ".join(f"{c['name']} ({c['service']})" for c in keep))
    return keep


CREATE = """
mutation($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess { post { id dueAt } }
    ... on MutationError { message }
  }
}"""


def create_post(channel, text, image_url, due_at, story=False, video_url="", image_urls=None):
    base = {
        "channelId": channel["id"],
        "text": text,
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "dueAt": due_at,
    }
    if image_urls:
        # Several images on one Instagram post make a carousel.
        base["assets"] = [{"image": {"url": u}} for u in image_urls]
        base["metadata"] = {"instagram": {"type": "post", "shouldShareToFeed": True}}
        attempts = [base]
        return send_post(attempts)
    if video_url:
        base["assets"] = [{"video": {"url": video_url}}]
        if story:
            # Stories publish automatically only with no caption, stickers, or links.
            base["text"] = ""
            base["metadata"] = {"instagram": {"type": "story", "shouldShareToFeed": False}}
        else:
            base["metadata"] = {"instagram": {"type": "reel", "shouldShareToFeed": True}}
        attempts = [base]
        if IG_DESIGN and not story:
            # Cover frame one second in, where the practice has settled. Plain video if Buffer refuses it.
            cover = {"video": {"url": video_url, "metadata": {"thumbnailOffset": 1000}}}
            attempts.insert(0, {**base, "assets": [cover]})
        return send_post(attempts)
    base["assets"] = [{"image": {"url": image_url}}]
    if story:
        # Stories publish automatically only with no caption, stickers, or links.
        base["text"] = ""
        base["metadata"] = {"instagram": {"type": "story", "shouldShareToFeed": False}}
        attempts = [base]
    else:
        attempts = [base]
    if channel["service"] == "instagram" and not story:
        attempts.insert(0, {**base, "metadata": {"instagram": {"type": "post", "shouldShareToFeed": True}}})
    return send_post(attempts)


def send_post(attempts):
    last = None
    for payload in attempts:
        try:
            res = buffer_call(CREATE, {"input": payload})["createPost"]
        except RuntimeError as e:
            last = str(e)
            continue
        if res.get("post"):
            return res["post"]
        last = res.get("message", "unknown error")
    raise RuntimeError(last)


def due_at_iso(day, offset_hours=0):
    hh, mm = (int(x) for x in POST_TIME.split(":"))
    local = dt.datetime.combine(day, dt.time(hh, mm), TZ) + dt.timedelta(hours=offset_hours)
    soonest = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    when = max(local.astimezone(dt.timezone.utc), soonest)
    return when.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def video_link(name, base_url):
    """Raw GitHub sends videos as application/octet-stream, so serve them through
    jsDelivr at the exact commit, which sends video/mp4 and never goes stale."""
    override = os.environ.get("VIDEO_BASE_URL", "").rstrip("/")
    if override:
        return f"{override}/{name}"
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if repo:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        if sha:
            return f"https://cdn.jsdelivr.net/gh/{repo}@{sha}/cards/{name}"
    return f"{base_url}/{name}"


def wait_for_url(url, tries=20):
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "gravitas-poster"})
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200 and r.headers.get("Content-Type", "").split("/")[0] in ("image", "video"):
                    return
        except Exception:
            pass
        time.sleep(15)
    raise RuntimeError(f"Card image is not reachable yet: {url}")


# ---------- commands ----------

def target_day():
    # RUN_DATE is the day the run started, so a run that crosses midnight keeps to one day.
    override = os.environ.get("POST_DATE", "").strip() or os.environ.get("RUN_DATE", "").strip()
    return dt.date.fromisoformat(override) if override else dt.datetime.now(TZ).date()


def target_days():
    """The date asked for, or today and the DAYS_AHEAD days after it."""
    first = target_day()
    ahead = 0 if os.environ.get("POST_DATE", "").strip() else DAYS_AHEAD
    return [first + dt.timedelta(days=n) for n in range(ahead + 1)]


def redo():
    return os.environ.get("REDO", "").lower() == "true"


def posted_results(day):
    marker = POSTED / f"{day}.json"
    return json.loads(marker.read_text())["results"] if marker.exists() else {}


def keep_cards(day):
    """True when some of the day's posts are already on Buffer. They point at the files in cards/,
    so those must not be drawn again with new names."""
    on_buffer = any(r.get("post_id") or r.get("skipped") for r in posted_results(day).values())
    return on_buffer and not redo() and (CARDS / f"{day}.json").exists()


def short_area(practice):
    area = practice.get("area", "")
    return AREA_SHORT.get(area.lower(), area)


def cmd_render():
    days = []
    for day in target_days():
        if keep_cards(day):
            print(f"{day} is already on Buffer, keeping its cards.")
        else:
            days.append(day)
    if days:
        rows, schedule = load_library(), load_schedule()
        for day in days:
            render_day(rows, schedule, day)


def render_day(rows, schedule, day):
    stem = day.isoformat()
    slots, idx = day_slots(rows, day, schedule)
    keep = set()
    for slot in slots:
        tmp = CARDS / "_render.jpg"
        tall = slot.get("story", False) or slot.get("tall", False)
        focus = AREA_SHORT.get(slot["area"].lower(), slot["area"])
        if IG_DESIGN and slot["key"] in ("story", "reel"):
            import ig_design
            ig_design.story_card(slot["practice"], day, tmp, short_area(slot["practice"]))
        elif IG_DESIGN and slot["key"] == "carousel":
            import ig_design
            slides = ig_design.carousel(slot["practice"], day, focus)
            slides[0].save(tmp, "JPEG", quality=92, optimize=True)
        else:
            render_card(slot["practice"], day, tmp, focus, tall)
        # A new file name whenever the card changes, so no cached old image gets posted.
        digest = hashlib.sha1(tmp.read_bytes()).hexdigest()[:8]
        suffix = "" if slot["key"] == "base" else f"-{slot['key']}"
        slot["image"] = f"{stem}{suffix}-{digest}.jpg"
        tmp.rename(CARDS / slot["image"])
        keep.add(slot["image"])
        if slot["key"] == "carousel":
            slot["images"] = [slot["image"]]
            for n, img in enumerate(slides[1:], start=2):
                name = f"{stem}-carousel{n}-{digest}.jpg"
                img.save(CARDS / name, "JPEG", quality=92, optimize=True)
                slot["images"].append(name)
                keep.add(name)
        if slot["key"] == "reel":
            slot["video"] = f"{stem}-reel-{digest}.mp4"
            track_id = "b" if INSTAGRAM_AUDIO else "a"
            if IG_DESIGN:
                make_motion_reel(slot["practice"], day, CARDS / slot["video"], focus, track_id, f"{stem}:reel")
            else:
                make_reel(CARDS / slot["image"], CARDS / slot["video"], day, track_id, f"{stem}:reel")
            keep.add(slot["video"])
        slot["captions"] = build_captions(slot["practice"], idx, slot["key"] != "base")
        print(f"Rendered {stem} {slot['key']}: {slot['practice'].get('id', '')} {slot['practice']['practice']}")
    if INSTAGRAM_AUDIO:
        # A tall video of the Base card for the 10:00 Instagram reel (the Story stays a still image).
        base = next(s for s in slots if s["key"] == "base")
        story = next((s for s in slots if s["key"] == "story"), None)
        if story:
            tall_image = CARDS / story["image"]
        else:
            tall_image = CARDS / "_render.jpg"
            render_card(base["practice"], day, tall_image, "", True)
        digest = hashlib.sha1(tall_image.read_bytes()).hexdigest()[:8]
        base["ig_video"] = f"{stem}-ig-{digest}.mp4"
        if IG_DESIGN:
            make_motion_reel(base["practice"], day, CARDS / base["ig_video"], short_area(base["practice"]), "a",
                             f"{stem}:base")
        else:
            make_reel(tall_image, CARDS / base["ig_video"], day, "a", f"{stem}:base")
        keep.add(base["ig_video"])
        tall_image.with_name("_render.jpg").unlink(missing_ok=True)
    for old in [*CARDS.glob(f"{stem}*.jpg"), *CARDS.glob(f"{stem}*.mp4")]:
        if old.name not in keep:
            old.unlink()
    meta = {"date": stem, "day_index": idx, "slots": slots}
    (CARDS / f"{stem}.json").write_text(json.dumps(meta, indent=2))


def cmd_preview():
    day = target_day()
    slots, idx = day_slots(load_library(), day, load_schedule())
    print(f"{day} day {idx}")
    for slot in slots:
        p = slot["practice"]
        print(f"\n=== {slot['key']} +{slot['offset_hours']:g}h {slot['area'] or 'Base'}: {p.get('id', '')} ({p['pillar']})")
        for service, text in build_captions(p, idx, slot["key"] != "base").items():
            if service == "instagram":
                print(f"--- {service} ---\n{text}")
        render_card(p, day, CARDS / f"preview-{slot['key']}.jpg", AREA_SHORT.get(slot["area"].lower(), slot["area"]),
                    slot.get("story", False) or slot.get("tall", False))


def cmd_publish():
    base_url = os.environ.get("IMAGE_BASE_URL", "").rstrip("/")
    if not base_url:
        sys.exit("Set IMAGE_BASE_URL.")
    channels = buffer_channels()
    failed = []
    for day in target_days():
        failed += [f"{day} {key}" for key in publish_day(day, channels, base_url)]
    if failed:
        sys.exit(f"Some posts failed: {', '.join(failed)}")


def publish_day(day, channels, base_url):
    """Schedules the day's posts that are not on Buffer yet. Returns the ones that failed."""
    stem = day.isoformat()
    marker = POSTED / f"{stem}.json"
    previous = posted_results(day)
    done = {} if redo() else previous
    # ONLY_SLOTS limits a manual run to some posts, for example base,story,carousel.
    only = {x.strip() for x in os.environ.get("ONLY_SLOTS", "").split(",") if x.strip()}
    meta = json.loads((CARDS / f"{stem}.json").read_text())
    results, failed = {}, []

    def save():
        # After every post, so a crash cannot forget one. Keeps the records this run did not touch.
        POSTED.mkdir(exist_ok=True)
        marker.write_text(json.dumps({"date": stem, "results": {**previous, **results}}, indent=2))

    for slot in meta["slots"]:
        if only and slot["key"] not in only:
            continue
        todo = []
        for ch in channels:
            if (slot.get("story") or slot["key"] in ("reel", "carousel")) and ch["service"] != "instagram":
                continue
            # The main post keeps the plain service name so older records still count.
            key = ch["service"] if slot["key"] == "base" else f"{slot['key']}:{ch['service']}"
            if done.get(key, {}).get("post_id") or done.get(key, {}).get("skipped"):
                results[key] = done[key]
                print(f"Already scheduled {day} {key}, skipping.")
                continue
            todo.append((key, ch))
        if not todo:
            continue
        image_url = f"{base_url}/{slot['image']}"
        try:
            wait_for_url(image_url)
            for name in {slot.get("video"), slot.get("ig_video")} - {None}:
                wait_for_url(video_link(name, base_url))
            for name in slot.get("images", [])[1:]:
                wait_for_url(f"{base_url}/{name}")
        except RuntimeError as e:
            for key, ch in todo:
                failed.append(key)
                results[key] = {"channel": ch["name"], "error": str(e)}
                print(f"FAILED {day} {key} ({ch['name']}): {e}")
            save()
            continue
        for key, ch in todo:
            due = due_at_iso(day, slot["offset_hours"])
            text = slot["captions"].get(ch["service"]) or slot["captions"]["_default"]
            try:
                video = slot.get("video") or (slot.get("ig_video") if ch["service"] == "instagram" else "")
                video_url = video_link(video, base_url) if video else ""
                image_urls = [f"{base_url}/{n}" for n in slot.get("images", [])]
                post = create_post(ch, text, image_url, due, slot.get("story", False), video_url, image_urls)
                results[key] = {"channel": ch["name"], "post_id": post["id"], "due_at": post.get("dueAt")}
                save()
                print(f"Scheduled {key} ({ch['name']}) for {due}")
            except RuntimeError as e:
                if "already got this one scheduled or posted" in str(e):
                    # Buffer refuses exact repeats, so this one is already queued or out.
                    results[key] = {"channel": ch["name"], "skipped": "duplicate in Buffer"}
                    save()
                    print(f"Already in Buffer {key}, skipping.")
                    continue
                failed.append(key)
                results[key] = {"channel": ch["name"], "error": str(e)}
                save()
                print(f"FAILED {key} ({ch['name']}): {e}")
    return failed


if __name__ == "__main__":
    cmds = {"render": cmd_render, "publish": cmd_publish, "preview": cmd_preview}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]]()
