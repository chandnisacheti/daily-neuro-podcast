"""Build one daily episode: gather news -> Gemini script -> Gemini two-voice audio -> MP3 -> RSS feed.

Env:
  GEMINI_API_KEY      required (free key from aistudio.google.com)
  GEMINI_TEXT_MODEL   optional, default: newest Flash model this key can use
  GEMINI_TTS_MODEL    optional, default: newest TTS model this key can use
  SITE_URL            public base URL of the docs/ folder (GitHub Pages)
  DRY_RUN=1           skip Gemini; use a tiny fake script and a silent clip (for testing)
"""
import base64
import calendar
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests

from sources import FEEDS
from feed import write_feed

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
EPISODES = DOCS / "episodes"
KEEP_EPISODES = 21
SPEED = 0.92  # playback speed of the final mix; 15% slower felt too slow, she asked for 8% faster (2026-11-11)
HOSTS = ("Nora", "Theo")
# Distinct voices: Nora bright and quick, Theo lower and relaxed. Fallback pair if Google renames voices.
VOICES = {"Nora": "Aoede", "Theo": "Charon"}
FALLBACK_VOICES = {"Nora": "Kore", "Theo": "Puck"}
STYLES = {
    "Nora": "a real person chatting on a casual podcast with a friend, not a narrator or announcer; high-energy, animated and expressive, opinionated optimist, smiles and laughs easily, big dynamic range between excited and serious; a moderate, easy conversational pace (energetic but never rushed or rapid-fire), slows slightly on key points, small breaths, stresses the one important word in a sentence, reacts with real surprise or amusement",
    "Theo": "a real person chatting on a casual podcast with a friend, not a narrator; deadpan, skeptical, lower-pitched engineer with very dry wit, speaks at a normal conversational pace (thoughtful but never slow or drawn out), keeps a similar tempo to his co-host, audible amusement when teasing; thinks out loud, slight hesitations before a key point, dry humor with a hint of a laugh, varies pitch and pace like real conversation, never reads in a flat even rhythm",
}
EDGE_VOICES = {"Nora": "en-US-AvaNeural", "Theo": "en-US-AndrewNeural"}
API = "https://generativelanguage.googleapis.com/v1beta/models"
KEY = os.environ.get("GEMINI_API_KEY", "")
TEXT_MODEL = os.environ.get("GEMINI_TEXT_MODEL", "")  # empty = pick newest Flash model automatically
BEST_TEXT_MODEL = ""  # the model picked at start; the writer retries it after a fallback
TTS_MODEL = os.environ.get("GEMINI_TTS_MODEL", "")    # empty = pick newest TTS model automatically
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"


def _ver(name):
    nums = re.findall(r"\d+(?:\.\d+)?", name)
    return float(nums[0]) if nums else 0.0


def pick_models():
    """Google retires model names often, so ask the API which models this key can use."""
    global TEXT_MODEL, TTS_MODEL, BEST_TEXT_MODEL
    if TEXT_MODEL and TTS_MODEL:
        return
    names, token = [], None
    while True:
        r = requests.get(f"{API}", params={"pageSize": 200, **({"pageToken": token} if token else {})},
                         headers={"x-goog-api-key": KEY}, timeout=60)
        r.raise_for_status()
        j = r.json()
        names += [m["name"].split("/")[-1] for m in j.get("models", [])
                  if "generateContent" in m.get("supportedGenerationMethods", [])]
        token = j.get("nextPageToken")
        if not token:
            break
    log("models available:", ", ".join(names))
    bad = ("tts", "image", "live", "audio", "embed", "vision", "thinking", "exp", "robotics", "computer")
    if not TEXT_MODEL:
        text = [n for n in names if n.startswith("gemini") and "flash" in n and not any(b in n for b in bad)]
        text.sort(key=lambda n: (_ver(n), "lite" not in n, "preview" not in n, "latest" in n), reverse=True)
        TEXT_MODEL = text[0] if text else "gemini-flash-latest"
        # Backups when the newest model is overloaded (503s killed the 2026-11-10 run).
        # Older, stable models are rarely overloaded, so they come right after the newest one.
        stable = [n for n in ("gemini-3.5-flash", "gemini-3.5-flash-lite") if n in names]
        TEXT_FALLBACKS[:] = list(dict.fromkeys(stable + text[1:4] + ["gemini-flash-latest"]))
    if not TTS_MODEL:
        tts = [n for n in names if "tts" in n]
        tts.sort(key=lambda n: (_ver(n), "flash" in n, "lite" not in n), reverse=True)
        TTS_MODEL = tts[0] if tts else ""
    BEST_TEXT_MODEL = TEXT_MODEL
    log(f"using text model {TEXT_MODEL}, tts model {TTS_MODEL or '(none, Edge voices)'}")
DRY = os.environ.get("DRY_RUN") == "1"


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------- 1. news ----------
SOURCE_STATUS = []


def gather_news(hours=30):
    cutoff = time.time() - hours * 3600
    seen, items = set(), []
    SOURCE_STATUS.clear()
    for label, url, cap in FEEDS:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"})
            r.raise_for_status()
            parsed = feedparser.parse(r.content)
        except Exception as e:  # noqa: BLE001
            log(f"skip {label}: {e}")
            SOURCE_STATUS.append((label, f"failed ({str(e)[:60]})"))
            continue
        n = 0
        for e in parsed.entries:
            # Use the original publish date, not "updated" (feeds bump old stories when they edit them).
            # No date at all = can't prove it's fresh, so skip it (Chandni got 6-day-old news, 2026-11-10).
            t = e.get("published_parsed") or e.get("updated_parsed")
            if not t or calendar.timegm(t) < cutoff:
                continue
            title = html.unescape(re.sub(r"<[^>]+>", "", e.get("title", ""))).strip()
            key = re.sub(r"\W+", "", title.lower())[:80]
            if not title or key in seen:
                continue
            seen.add(key)
            summary = html.unescape(re.sub(r"<[^>]+>", " ", e.get("summary", "")))
            summary = re.sub(r"\s+", " ", summary).strip()[:500]
            items.append({"source": label, "title": title, "summary": summary, "link": e.get("link", "")})
            n += 1
            if n >= cap:
                break
        log(f"{label}: {n} items")
        SOURCE_STATUS.append((label, f"{n} new items"))
    for i, it in enumerate(items):
        it["id"] = i + 1
    return items


# ---------- 2. script ----------
TEXT_FALLBACKS = []


def gemini(model, body, tries=2):
    """Call Gemini; if the text model is overloaded, switch to the next Flash model and STAY on whichever
    one answers for the rest of the run (2026-11-12: retrying an overloaded model ate the whole job)."""
    global TEXT_MODEL
    is_text = model == TEXT_MODEL
    try:
        return _gemini(model, body, tries, timeout=180 if is_text else 300)
    except RuntimeError:
        if not is_text:
            raise
        # Two passes: if every model is overloaded, wait a few minutes and try each once more
        # (2026-11-19: all Flash models 503'd at once and the episode was lost).
        for attempt, tries_each in ((1, 2), (2, 1)):
            if attempt == 2:
                log("every text model is overloaded; waiting 3 minutes before one more pass")
                time.sleep(180)
            for alt in [model] + TEXT_FALLBACKS if attempt == 2 else TEXT_FALLBACKS:
                if attempt == 1 and alt == model:
                    continue
                log(f"falling back to {alt}")
                try:
                    out = _gemini(alt, body, tries_each, timeout=180)
                    log(f"switching text model to {alt} for the rest of this run")
                    TEXT_MODEL = alt
                    return out
                except RuntimeError:
                    continue
        raise


def _gemini(model, body, tries=2, timeout=180):
    for i in range(tries):
        try:
            r = requests.post(f"{API}/{model}:generateContent", json=body,
                              headers={"x-goog-api-key": KEY}, timeout=timeout)
        except requests.exceptions.RequestException as e:  # timeouts, dropped connections
            log(f"{model} request error: {e}")
            time.sleep(10)
            continue
        if r.status_code == 200:
            return r.json()
        log(f"{model} HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code == 429 and ("PerDay" in r.text or "per_day" in r.text.lower() or i >= 1):
            break  # daily free quota used up: move on to another model
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(20 * (i + 1))
            continue
        break
    raise RuntimeError(f"Gemini call to {model} failed")


EDITOR_PROMPT = """You are the editor of "Neuro Morning", a daily ~10 minute audio news briefing for Chandni, an
MS Biomedical Engineering student at Columbia (NYC) with a cognitive science background, who wants a
career in neurotech, wearables, digital health, health tech and medtech. She is a lab-to-market, industry
person, not an academic: she cares about products, companies, funding, regulation, go-to-market and where
the industry is heading. Her interests are broad: product strategy and product management, R&D and product
development, BME, data science, clinical and regulatory paths, business development and startups. Her
hands-on experience (biosignal ML, closed-loop neuromodulation, productizing a device) is only one slice
of that, so never reduce her to it.
She is from Hong Kong and studying in the US as an international student, so she values a GLOBAL view:
innovation in Asia (China, Hong Kong, Singapore, Japan, Korea, India), how companies win traction or
approval abroad (CE mark, NMPA, PMDA) before coming to the US and FDA, and how the US, Europe and Asian
markets connect. When a strong Asia or cross-border story is available, prefer to include one.

Pick the stories for today's episode from the numbered news items, and plan the rundown.

Selection rules:
- FIVE main stories by default: the THREE biggest neurotech stories of the day (BCI, neuromodulation,
  neural recording, EEG/EMG and neural wearables, neuro research) and the TWO biggest stories from
  outside neurotech (digital health, health tech, medtech, wearables). Wearables can count on either
  side. Go to 4 or 6 only if the day is unusually thin or something huge happened; never more than 6.
  Pick substantive stories with real depth, because each one gets a full segment.
- Prefer: funding, acquisitions, FDA decisions, product launches, commercial and clinical milestones by
  companies, NYC companies, and anything that signals hiring, growth or where money is going.
- RESEARCH CAP: at most ONE academic or lab research story per episode (university or journal papers,
  lab findings without a company or product behind them). Allow a second only if it is truly
  groundbreaking. Prefer research that is moving toward market (a startup, a trial, a license).
- When several outlets cover the same story, that is a SIGNAL it matters: merge them into one story
  (use the best item's id; list the others in skipped as "merged into story N"). Never drop a story
  just because it has duplicates.
- Chandni especially wants: controversies and backlash over the scientific claims of neuro or health
  wearables and devices (validation disputes, critics vs founders), IPOs, big funding, FDA decisions,
  new wearables, and moves by well-known founders or companies. Treat these as strong picks even when
  the company is consumer-facing or outside the US.
- Skip:  items not about health, medicine or neuroscience (stock tickers,
  unrelated companies), thin press releases, shopping guides and generic gadget reviews, and stories already
  covered in recent episodes (listed below) unless there is a genuinely new development.
- Each story appears ONCE in the whole episode. Never assign the same story to two sections.
- Choose stories that connect to each other where possible, so the Trends segment has something real
  to tie together.

Sections are flexible. Default order: "Who Expanded" (funding, deals, FDA, growth), "New Research and
Products", "NYC Watch", "Trends", "Career Signal", "Recap". Drop a section if it would only repeat
earlier stories (for example, if the only NYC story was already covered, mention the NYC angle when
that story is told and skip NYC Watch). Rename or reorder sections when that makes the day clearer.
Trends, Career Signal and Recap tie together stories already told and must not introduce repeats as
new stories.

FRESHNESS: this is a DAILY show. Only pick news that first became public in the last {fresh_days} days (the show skips weekends and US holidays, so this covers the days since the last episode). Skip an item
if it is a follow-up, analysis or re-report of an announcement made earlier (look for words like "earlier
this month", "last week", or a known older event), and log it in skipped as "old news".

Recently covered stories (do not repeat): {recent}

Return JSON:
{{"title": "short episode title",
  "sections": [{{"name": "...", "stories": [{{"id": 3, "angle": "one line: what to emphasize and why it matters to Chandni"}}]}}],
  "trends": [{{"insight": "one HIGH-LEVEL shift in the industry: where the money is going, what business models or product bets are working and which are struggling, where the industry is heading. Where the evidence allows, include a GLOBAL angle: Asia vs US innovation, ex-US-first regulatory paths, cross-border capital or partnerships. Not a technical detail, and NOT a restatement of a story", "evidence": ["short factual phrases drawn from ANY of today's news items, including ones not picked as main stories, each with its id, e.g. 'id 12: Oura raised $X'"]}}],
  "career_signal": "1 or 2 sentences: one non-obvious takeaway for Chandni's career. Rotate the angle day to day across product strategy, go-to-market, regulatory or clinical, business development, startups vs big companies, data science, R&D, and building a global or cross-border career or company (US and Asia, ex-US-first launch strategies, founding in this space); only use her biosignal or neuromodulation work when the story is truly about that. Not a list of the companies just mentioned",
  "recap": ["exactly one memorable line per main story, in the order they were told"],
  "skipped": [{{"id": 7, "reason": "short reason"}}]}}
Every item id must appear exactly once, either in a section or in skipped.

NEWS ITEMS (JSON):
{items}
"""

WRITER_PROMPT = """Write the script for today's "Neuro Morning" from the editor's plan below.
Today is {date}. Listener: Chandni (see plan). She listens while walking or commuting.

HOSTS (two vivid, very different personalities, but a similar, comfortable speaking pace; a listener should know who is talking with eyes closed):
- Nora: the anchor and the optimist. High energy, expressive, opinionated. Gets genuinely
  excited about bold bets ("Okay, this one made me sit up."), thinks in vivid everyday analogies,
  asks the blunt human questions ("But would anyone actually wear that?", "Who pays for it?"),
  teases Theo for being a skeptic, and moves the show along. Short punchy lines, lots of energy shifts.
- Theo: the engineer and the skeptic. Deadpan, dry wit. Nerds out on how the thing actually
  works (the signal, the hardware, the study design) and pokes holes ("Show me the n.", "Cool demo.
  Now do it outside a lab."). Gives grudging respect when something is truly impressive, and that
  should land as a moment ("Okay... I'll admit it. That's clever."). Understated jokes, never loud.
- Their chemistry is the show: they push on each other's takes, and they genuinely disagree on at
  least one or two stories per episode (one bullish, one skeptical) before landing somewhere. Light
  teasing and callbacks to something said earlier in the episode are welcome. Each host has distinct
  verbal habits; never let them sound interchangeable or agree politely on everything.
They trade off who introduces stories. They sound like two sharp friends who both work in neurotech
and health tech, talking over coffee: smart and in the field, but relaxed. The listener should feel like
she is getting a high-value coffee chat with two insiders: real opinions, why a move is smart or risky,
what people in the industry are saying, what they would watch next. Talk the way smart people actually
talk, not in polished written sentences: contractions, short sentences, fragments where natural, quick
reactions ("Huh.", "Right.", "Wait, really?", "Okay, that's big."), friendly back-and-forth, and
the occasional half-finished thought that the other host picks up. Field vocabulary is fine when it is
the real word for the thing; just say it naturally and explain anything a smart outsider would not know.
Words like "landscape" or "underscores" are okay once in a while, but never stack them, and never sound
like a press release, a LinkedIn post or an essay. Never use "it's worth noting", "in an era of", "delve",
"paradigm". Never the same sentence pattern twice in a row.

HUMAN PACING (the voice engine reads punctuation as intonation):
- Use commas, ellipses ("so... here's the thing") and dashes for natural pauses and thinking beats.
- Let hosts start with small spoken openers sometimes ("So.", "Okay,", "Honestly,", "Hmm,").
- Ask real questions with question marks, and react with short lines, so the rhythm goes up and down.
- Sound like real speech, not a script: a light sprinkle of natural fillers and self-corrections
  (about one every four or five lines: "I mean,", "you know,", "kind of", "wait, actually..."),
  the occasional overlap where one host finishes the other's thought, and a laugh line now and then
  written as words ("Ha, okay, fair."). Never overdo it; clarity comes first.
- One thought per line. Never more than two sentences in a row from the same host without a reaction. Do not say "This matters because" or "The takeaway"
every time; vary how you land each story, but every story should end with a clear one-line point.

EASY TO FOLLOW BY EAR:
- Intro: two short lines (the first line MUST greet her by name, e.g. "Good morning, Chandni!", never
  just "Good morning"; then the date), plus one line saying how many stories are coming
  ("Five stories today: three in neurotech, two in health tech"). No list of headlines up front.
- Number the stories as you go ("Story two of five"), so the listener always knows where she is.
- Announce each section clearly by name, e.g. "Okay, first up: who expanded this week." Signal
  transitions ("That's the deals. Now, research.").
- One story at a time: who, what happened, why it matters. Spell numbers the way people say them.
- PLAIN ENGLISH, built for the ear. Open every story with one short sentence a smart friend outside
  the industry would understand ("Philips is paying the government to settle a probe into its recalled
  sleep machines."). Then give one line of background if the story depends on history. Keep sentences
  under about 20 words, one idea per sentence. Replace jargon with plain words, or explain it in the
  same breath ("a consent decree, basically a court order"). Never stack legal, financial or chemical
  terms in one sentence, and use at most one number per sentence. If a story is mostly legal or
  financial, explain what it means for patients, products or the field, not the legal mechanics.
- BUSINESS CONTEXT: for any deal, raise or acquisition, never assume the listener knows the players.
  Say who the buyer or investor is in a few words ("KKR, one of the biggest private equity firms"),
  what the company actually makes or does in plain terms ("Integer builds the parts inside implants,
  like leads, batteries and casings, for other device companies"), and why the deal matters to a
  neurotech or medtech startup. Explain terms like private equity, contract manufacturing or a SPAC
  in the same breath. Only state what the sources support.
- TECHNICAL DEPTH: Chandni has a neuroscience and biomedical engineering background (EEG/EMG/HRV
  signal processing, ML, TMS and vagus nerve stimulation). After the plain first line, go one layer
  deeper on the neuro and engineering: never stop at marketing words like "brain stimulation platform",
  "AI-powered" or "personalized to your individual neural wiring". Say what it actually is when the
  sources say so: the modality (TMS, tDCS, focused ultrasound, implant), the target (brain region,
  nerve), the signal or imaging used to personalize it (EEG, fMRI connectivity, MRI neuronavigation),
  the electrode or sensor type, the study design and endpoint. If the sources don't say, have Theo
  flag it as the open question ("They say it's tailored to each brain... but tailored using what?
  EEG? fMRI connectivity? That's what I'd want to know."). Never guess the answer.
- Follow the plan's sections and order exactly; each story is told once.
- Give each main story a full segment (about 150 to 190 words): what happened, how it works, why it
  matters, and a clear one-line point at the end. Spend a little more of each segment on the hosts'
  own critical thinking about the news: what it signals about where the industry is heading, who it
  puts pressure on, whether the bet is smart or risky, or the open question nobody has answered yet.
  This is opinion and analysis, clearly framed as their take ("My read is...", "The question I'd ask
  is..."), never new facts.
- The closing segments are SHORT and must add something new. Never repeat the stories' facts.
  * Trends (about 70 to 90 words): one or two HIGH-LEVEL shifts from the plan's "trends": where the
    money is going, what is working in the industry and what is not, where it is heading. Say the
    insight first, then back it with the plan's evidence, which can come from other news today that
    wasn't one of the main stories (mention it briefly, using only the evidence wording). Never retell
    a main story's details, and never invent a statistic or a company to support the point. Chandni is
    from Hong Kong, so when today's news supports it, bring in the global picture: what Asia is building,
    ex-US-first paths to FDA, and how markets connect. It should
    make her think, like two insiders reading the market, not re-hear the episode.
  * Career Signal (about 40 to 60 words): one non-obvious takeaway for someone like Chandni, a
    lab-to-market BME with broad interests (product strategy and PM, R&D, data science, clinical and
    regulatory, BD, startups): a skill to build, a kind of role or company to watch, or a move to make
    this week. Follow the plan's career_signal angle; do not default to biosignal ML or closed-loop
    neuromodulation. Some days, frame it for a future founder or for someone building a career that
    spans the US and Asia. No list of companies.
    If the plan has "tracker_matches" (companies in today's stories that are on Chandni's own target
    list), build the Career Signal around ONE of them: what today's news means for someone like her
    there, and the kind of person to reach out to (a role such as "their head of clinical product" or
    "the team leading the new device"), with a concrete reason to reach out now. Never name a specific
    person, and never mention internships or job searching; frame it as a smart move.
  * Recap (about 60 to 80 words): one short line per story in order ("One: ... Two: ..."), then
    one line that ties the day together.
- Use ONLY facts in each item's "facts" (a fact sheet verified with Google Search, when present), its
  "article" (the full text of the original article), or its title and summary. The article is the best
  source of real detail: use it to explain what actually happened, how the product or study works, and
  who said what. Do not invent numbers, names, quotes, product details or context.
  If a detail is listed under UNCONFIRMED or is missing, leave it out or say plainly that it isn't
  confirmed yet. Never fill gaps with what sounds likely.
- Never guess what a product looks like or how it works. Describe form factor (ring, patch, headband,
  implant, app), price, sensors or specs ONLY if the item text says so; otherwise just say "wearable"
  or "device". A confident wrong detail is worse than a vague right one.
- About 1,300 to 1,450 words (this lands near 11 to 12 minutes).

Output ONLY dialogue lines, each starting with "Nora:" or "Theo:". No stage directions, no markdown.

EDITOR'S PLAN (JSON):
{plan}

ITEMS USED (JSON):
{items}
"""


def load_recent_titles(days=3):
    path = DOCS / "covered.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    return [t for d in data[-days:] for t in d.get("titles", [])]


def save_covered(slug, titles):
    path = DOCS / "covered.json"
    data = json.loads(path.read_text()) if path.exists() else []
    data = [d for d in data if d.get("slug") != slug] + [{"slug": slug, "titles": titles}]
    path.write_text(json.dumps(data[-7:], indent=1, ensure_ascii=False))


def plan_episode(items):
    if DRY:
        return {"title": "Test episode", "sections": [{"name": "Who Expanded", "stories": [{"id": it["id"], "angle": "test"} for it in items[:1]]}],
                "trends": [], "career_signal": "", "skipped": [{"id": it["id"], "reason": "test"} for it in items[1:]]}
    recent = load_recent_titles() or ["(none)"]
    slim = [{k: it[k] for k in ("id", "source", "title", "summary")} for it in items[:120]]
    body = {"contents": [{"parts": [{"text": EDITOR_PROMPT.format(recent=json.dumps(recent, ensure_ascii=False), fresh_days=FRESH_DAYS,
                                                                    items=json.dumps(slim, ensure_ascii=False))}]}],
            "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"}}
    # The editor sometimes returns malformed JSON under load (12-29 run died on it), so retry a few times.
    for attempt in range(3):
        out = gemini(TEXT_MODEL, body)
        text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
        try:
            plan = json.loads(text)
            break
        except json.JSONDecodeError as e:
            print(f"editor plan was not valid JSON (attempt {attempt + 1}): {e}")
            if attempt == 2:
                raise
            time.sleep(10)
    # enforce: each story once
    used = set()
    for sec in plan.get("sections", []):
        sec["stories"] = [st for st in sec.get("stories", []) if st.get("id") not in used and not used.add(st.get("id"))]
    plan["sections"] = [sec for sec in plan.get("sections", []) if sec["stories"] or
                        sec.get("name", "").lower() in ("trends", "career signal", "recap")]
    return plan


def write_script(items, plan, date):
    if DRY:
        return plan.get("title", "Test episode"), [("Nora", "Good morning! This is a test."), ("Theo", "Everything works.")]
    by_id = {it["id"]: it for it in items}
    used_ids = [st["id"] for sec in plan["sections"] for st in sec["stories"]]
    used_items = [by_id[i] for i in used_ids if i in by_id]
    body = {"contents": [{"parts": [{"text": WRITER_PROMPT.format(date=date, plan=json.dumps(plan, ensure_ascii=False),
                                                                    items=json.dumps(used_items, ensure_ascii=False))}]}],
            "generationConfig": {"temperature": 0.9}}
    out = _writer_call(body)
    text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
    title, lines = plan.get("title") or f"Neuro Morning, {date}", _parse_lines(text)
    if len(lines) < 6:
        raise RuntimeError("Script came back too short:\n" + text[:1000])
    # 2026-11-26: a fallback model wrote a 684-word (5 min) script. Ask once for a fuller version.
    words = sum(len(t.split()) for _, t in lines)
    if words < MIN_WORDS:
        log(f"script is only {words} words; asking for a fuller version")
        exp = {"contents": [{"parts": [{"text": EXPAND_PROMPT.format(
            words=words, script="\n".join(f"{s}: {t}" for s, t in lines),
            items=json.dumps(used_items, ensure_ascii=False))}]}],
            "generationConfig": {"temperature": 0.8}}
        try:
            out2 = _writer_call(exp)
            lines2 = _parse_lines("".join(p.get("text", "") for p in out2["candidates"][0]["content"]["parts"]))
            words2 = sum(len(t.split()) for _, t in lines2)
            log(f"expanded script: {words2} words")
            if words2 > words:
                lines = lines2
        except (RuntimeError, KeyError, IndexError) as e:
            log(f"expand pass failed, keeping the short script: {e}")
    return title, lines


MIN_WORDS = 1100
EXPAND_PROMPT = """This "Neuro Morning" script is only {words} words, but it must be 1,300 to 1,450 words
(about 10 minutes). Rewrite it at full length. Keep every section, the story order, the hosts (Nora and
Theo), the "Good morning, Chandni!" opening and every rule the script already follows. Give each main
story about 150 to 190 words: what happened, how it works, who the players are, why it matters, and a
real back-and-forth between the hosts (Theo pushing on the data, Nora on the opportunity). Use ONLY facts
from the script and the source items below; where the sources don't say something, have a host flag it
as an open question instead of guessing. Output only the script lines, each starting "Nora:" or "Theo:".

SCRIPT:
{script}

SOURCE ITEMS:
{items}
"""


def _parse_lines(text):
    lines = []
    for raw in text.splitlines():
        raw = raw.strip().replace("**", "")
        m = re.match(r"^(Nora|Theo)\s*:\s*(.+)$", raw)
        if m:
            lines.append((m.group(1), m.group(2)))
    return lines


def _writer_call(body):
    """The writer matters most for quality, so if planning fell back to a lighter model, give the
    best model one more try first (overloads often clear within minutes)."""
    best = BEST_TEXT_MODEL
    if best and best != TEXT_MODEL:
        try:
            log(f"writer: trying {best} again")
            return _gemini(best, body, 1, timeout=180)
        except RuntimeError:
            log(f"writer: {best} still unavailable, using {TEXT_MODEL}")
    return gemini(TEXT_MODEL, body)



# ---------- 2b. research + fact check (no guessing) ----------
RESEARCH_PROMPT = """You are a fact-checker for a daily audio news briefing. Use Google Search to verify and
complete the facts for ONE news story. Prefer credible sources: the original reporting outlet, the company's
own press release or website, FDA or other regulators, peer-reviewed papers, and major outlets (STAT, Reuters,
Bloomberg, TechCrunch, Fierce, MedTech Dive). Ignore SEO blogs, content farms and AI-written sites.

Write a fact sheet of 6 to 12 short, plain bullet facts. Each bullet ends with the source outlet in
parentheses. Cover: what happened and when; who (company, people, roles); what the product or study
actually is, including its physical form if it is a device (ring, patch, headband, implant, app);
key numbers (money, accuracy, sample size, price) exactly as reported; one or two lines of background.
If sources disagree, say so. Then write a line starting "FIRST REPORTED:" with the date (YYYY-MM-DD) the
news itself first became public, from the earliest credible report or press release (not the date of a
later follow-up article). Then write a final line starting "UNCONFIRMED:" listing any important detail
you could not confirm from a credible source (or "none").

STORY: {title}
SOURCE GIVEN: {source}
SUMMARY GIVEN: {summary}
LINK: {link}
"""


def research_story(it):
    """Ground one story with Google Search. Returns (facts_text, [(title, url), ...])."""
    body = {"contents": [{"parts": [{"text": RESEARCH_PROMPT.format(**{k: it.get(k, "") for k in ("title", "source", "summary", "link")})}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.2}}
    # One try, no model fallback: Google Search grounding has its own small free quota, and retrying a
    # 429 here burned the whole 30-minute job on 2026-11-10.
    out = _gemini(TEXT_MODEL, body, tries=1)
    cand = out["candidates"][0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
    chunks_ = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
    sources, seen = [], set()
    for c in chunks_:
        w = c.get("web") or {}
        if w.get("uri") and w["uri"] not in seen:
            seen.add(w["uri"]); sources.append((w.get("title", "") or w["uri"], w["uri"]))
    return text.strip(), sources


def resolve_link(url):
    """Google News RSS links are redirects; turn them into the publisher's real article URL."""
    if "news.google.com" not in url:
        return url
    try:
        from googlenewsdecoder import gnewsdecoder
        r = gnewsdecoder(url, interval=1)
        # Newer versions say "success", older ones said "status"; checking only "status" dropped every link.
        if (r.get("success") or r.get("status")) and r.get("decoded_url"):
            return r["decoded_url"]
        log(f"could not decode Google News link: {r.get('message', r)}")
    except Exception as e:  # noqa: BLE001
        log(f"could not decode Google News link: {e}")
    return url


def fetch_article(it):
    """Download the original article and keep its main text, so the writer and fact-checker work from the
    full story instead of a headline and blurb (free; no search quota). Fails quietly."""
    url = resolve_link(it.get("link", ""))
    it["article_url"] = url
    if not url or "news.google.com" in url:
        return
    try:
        import trafilatura
        r = requests.get(url, timeout=20, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
        r.raise_for_status()
        text = trafilatura.extract(r.text, include_comments=False, include_tables=False, favor_precision=True)
        meta = trafilatura.extract_metadata(r.text)
        if text and len(text) > 400:
            it["article"] = text[:6000]
            log(f"article: {len(text)} chars from {url[:80]}")
        if meta and meta.date:
            it["article_date"] = meta.date[:10]
    except Exception as e:  # noqa: BLE001
        log(f"article fetch failed for {url[:80]}: {e}")


RESEARCH_STATE = {"off": False, "fails": 0}
MAX_NEWS_AGE_DAYS = 3  # a story first reported earlier than this is old news and gets dropped


def first_reported(facts):
    m = re.search(r"FIRST REPORTED:\s*\**\s*(\d{4}-\d{2}-\d{2})", facts or "")
    if not m:
        return None
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def research_stories(items, plan):
    """Attach a search-verified fact sheet to every story the editor picked, and drop old news."""
    if DRY:
        return
    by_id = {it["id"]: it for it in items}
    today = dt.datetime.now(dt.timezone.utc).date()
    for sec in plan.get("sections", []):
        keep = []
        for st in sec.get("stories", []):
            it = by_id.get(st.get("id"))
            if not it:
                keep.append(st)
                continue
            fetch_article(it)
            if not RESEARCH_STATE["off"]:
                try:
                    facts, sources = research_story(it)
                    if facts:
                        it["facts"], it["fact_sources"] = facts, sources
                        log(f"researched: {it['title'][:70]} ({len(sources)} sources)")
                    RESEARCH_STATE["fails"] = 0
                except Exception as e:  # noqa: BLE001
                    log(f"research failed for {it['title'][:70]}: {e}")
                    RESEARCH_STATE["fails"] += 1
                    if RESEARCH_STATE["fails"] >= 2:
                        RESEARCH_STATE["off"] = True
                        log("research: search quota looks used up; skipping the rest (writer sticks to the feed text)")
                time.sleep(6)
            first = first_reported(it.get("facts"))
            if not first and it.get("article_date"):
                try:
                    first = dt.date.fromisoformat(it["article_date"])
                except ValueError:
                    first = None
            if first and (today - first).days > MAX_NEWS_AGE_DAYS:
                log(f"dropped old news ({first}): {it['title'][:70]}")
                plan.setdefault("do_not_mention", []).append(it["title"])
                plan.setdefault("skipped", []).append(
                    {"id": it["id"], "reason": f"old news: first reported {first.isoformat()}, more than {MAX_NEWS_AGE_DAYS} days ago"})
                continue
            keep.append(st)
        sec["stories"] = keep
    plan["sections"] = [sec for sec in plan.get("sections", []) if sec.get("stories") or
                        sec.get("name", "").lower() in ("trends", "career signal", "recap")]


FACTCHECK_PROMPT = """You are the fact-checker for a two-host news podcast script. Compare EVERY factual claim
in the script with the verified fact sheets, the full original article text and the item text below. A claim
is supported only if one of those states it. Fix or cut anything else: invented details, guessed product forms (for
example calling a patch a "ring"), wrong or made-up numbers, names, dates, quotes, or overstated certainty.
When something important is unconfirmed, the hosts may say it is not yet confirmed; they never fill the gap.
Opinions, analysis and "what this could mean" lines are fine if they are framed as interpretation.

Keep the script's structure, voice, numbering, sections and length. Change as little as possible.
Output the full corrected script as dialogue lines starting with "Nora:" or "Theo:". Then a line
"CHANGES:" followed by one bullet per fix (what was wrong, what it became), or "- none".

VERIFIED STORIES (JSON):
{stories}

SCRIPT:
{script}
"""


def fact_check(lines, items, plan):
    """Second pass that removes anything the sources don't support. Returns (lines, changes)."""
    if DRY:
        return lines, []
    by_id = {it["id"]: it for it in items}
    used = [by_id[st["id"]] for sec in plan.get("sections", []) for st in sec.get("stories", []) if st.get("id") in by_id]
    stories = [{k: it.get(k) for k in ("title", "source", "summary", "facts", "article")} for it in used]
    script = "\n".join(f"{s}: {t}" for s, t in lines)
    body = {"contents": [{"parts": [{"text": FACTCHECK_PROMPT.format(stories=json.dumps(stories, ensure_ascii=False), script=script)}]}],
            "generationConfig": {"temperature": 0.1}}
    try:
        out = gemini(TEXT_MODEL, body, tries=3)
    except Exception as e:  # noqa: BLE001
        log(f"fact check failed ({e}); keeping the writer's script")
        return lines, [f"Fact check could not run today ({e})."]
    text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
    head, _, tail = text.partition("CHANGES:")
    fixed = []
    for raw in head.splitlines():
        m = re.match(r"^(Nora|Theo)\s*:\s*(.+)$", raw.strip().replace("**", ""))
        if m:
            fixed.append((m.group(1), m.group(2)))
    changes = [c.strip(" -*") for c in tail.splitlines() if c.strip(" -*") and c.strip(" -*").lower() != "none"]
    if len(fixed) < 0.7 * len(lines):
        log("fact check returned a much shorter script; keeping the writer's script")
        return lines, ["Fact check output looked incomplete, so the writer's script was kept."]
    return fixed, changes


def match_tracker(items, plan):
    """Find companies from Chandni's target list (kept in the private TARGET_COMPANIES secret, one per line)
    in today's chosen stories. Only the matched names reach the script; the list itself never gets published."""
    names = [n.strip() for n in os.environ.get("TARGET_COMPANIES", "").splitlines() if len(n.strip()) > 2]
    if not names:
        return
    by_id = {it["id"]: it for it in items}
    found = []
    for sec in plan.get("sections", []):
        for st in sec.get("stories", []):
            it = by_id.get(st.get("id"))
            if not it:
                continue
            text = " ".join(str(it.get(k, "")) for k in ("title", "summary", "article"))
            for n in names:
                if n not in found and re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", text):
                    found.append(n)
    if found:
        plan["tracker_matches"] = found[:3]
        log(f"tracker matches: {len(found)}")


def story_links(items, plan):
    """Top of the show notes: each story with a tappable link (Spotify and Apple turn URLs into links)."""
    by_id = {it["id"]: it for it in items}
    used = [by_id[st["id"]] for sec in plan.get("sections", []) for st in sec.get("stories", []) if st.get("id") in by_id]
    if not used:
        return ""
    out = ["Today's stories:"]
    for n, it in enumerate(used, 1):
        title = re.sub(r"\s+-\s+[^-]{2,40}$", "", it["title"])  # drop " - Outlet" suffixes from Google News titles
        out.append(f"{n}. {title}\n{it.get('article_url') or it.get('link', '')}")
    return "\n\n".join(out) + "\n\n"


def write_editor_log(items, plan, slug, date_str, fixes=()):
    by_id = {it["id"]: it for it in items}
    out = [f"# Editor's log, {date_str}", "", f"Episode: {plan.get('title', '')}", "",
           "## How this episode was made",
           "1. Pulled every item published in the last ~30 hours from the sources below.",
           "2. Gemini (editor pass) picked about 5 stories, assigned each to one section, and logged why the rest were skipped.",
           "3. Gemini (research pass) checked each picked story with Google Search and built a fact sheet from credible sources.",
           "4. Gemini (writer pass) wrote the two-host script from only those fact sheets.",
           "5. Gemini (fact-check pass) compared every claim in the script with the fact sheets and fixed or cut anything unsupported.",
           "6. Gemini voiced it; GitHub published it.", "",
           "## Sources checked"]
    out += [f"- {label}: {status}" for label, status in SOURCE_STATUS]
    out += ["", "## Used, by section"]
    for sec in plan.get("sections", []):
        out.append(f"### {sec.get('name', '')}")
        for st in sec.get("stories", []):
            it = by_id.get(st.get("id"), {})
            out.append(f"- {it.get('title', '?')} ({it.get('source', '')}) [link]({it.get('link', '')})  \n  Angle: {st.get('angle', '')}")
    out += ["", "## Fact sheets (verified with Google Search)"]
    for sec in plan.get("sections", []):
        for st in sec.get("stories", []):
            it = by_id.get(st.get("id"), {})
            out += ["", f"### {it.get('title', '?')}", it.get("facts") or "(No fact sheet: research failed, so only the original item text was used.)"]
            for t, u in it.get("fact_sources", [])[:8]:
                out.append(f"- Source: [{t}]({u})")
    out += ["", "## Fact-check fixes"] + ([f"- {f}" for f in fixes] or ["- none needed"])
    if plan.get("trends"):
        out += ["", "## Trends noted"] + [f"- {t}" for t in plan["trends"]]
    out += ["", "## Not used, and why"]
    for sk in plan.get("skipped", []):
        it = by_id.get(sk.get("id"), {})
        out.append(f"- {it.get('title', '?')} ({it.get('source', '')}): {sk.get('reason', '')}")
    d = DOCS / "logs"
    d.mkdir(exist_ok=True)
    (d / f"{slug}.md").write_text("\n".join(out) + "\n")
    return "\n".join(out)


LEADS_PROMPT = """From the news items below, list companies (or labs) that show a growth signal useful for a
student seeking a Summer 2027 internship in neurotech, wearables, healthtech or medtech: funding round,
acquisition, FDA clearance or approval, new site, expansion, big partnership, or explicit hiring.
Only health, medicine, neuroscience or medical-device organizations. Do not invent facts.
Return JSON: a list of objects with keys company, signal (one of funding, acquisition, fda, expansion,
partnership, hiring, research), detail (one sentence with amounts if given), location (city/country
if known, else ""), nyc (true/false), why_relevant (one sentence for a biosignal-ML / neuromodulation
MS BME student), link (copied from the item).
Order by relevance to neurotech and wearables first.

NEWS ITEMS (JSON):
{items}
"""


def extract_leads(items):
    if DRY:
        return [{"company": "TestCo", "signal": "funding", "detail": "Raised a test round.", "location": "New York",
                 "nyc": True, "why_relevant": "Test.", "link": "https://example.com"}]
    body = {"contents": [{"parts": [{"text": LEADS_PROMPT.format(items=json.dumps(items[:90], ensure_ascii=False))}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}
    try:
        out = gemini(TEXT_MODEL, body)
        text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
        leads = json.loads(text)
        return leads if isinstance(leads, list) else []
    except Exception as e:  # noqa: BLE001
        log(f"lead extraction failed: {e}")
        return []


def write_leads(leads, slug, date_str):
    d = DOCS / "leads"
    d.mkdir(exist_ok=True)
    (d / "latest.json").write_text(json.dumps({"date": slug, "leads": leads}, indent=1, ensure_ascii=False))
    (d / f"{slug}.json").write_text(json.dumps(leads, indent=1, ensure_ascii=False))
    md = [f"# Outreach leads, {date_str}", ""]
    for l in leads:
        tag = " (NYC)" if l.get("nyc") else ""
        md.append(f"- **{l.get('company','')}**{tag}, {l.get('signal','')}: {l.get('detail','')} "
                  f"{l.get('why_relevant','')} [source]({l.get('link','')})")
    (d / f"{slug}.md").write_text("\n".join(md) + "\n")


# ---------- 3. audio ----------
def chunks(lines, size=14):
    for i in range(0, len(lines), size):
        yield lines[i:i + size]


def tts_gemini(chunk, wav_path):
    global VOICES
    try:
        return _tts_gemini(chunk, wav_path)
    except Exception as e:  # noqa: BLE001
        if VOICES == FALLBACK_VOICES:
            raise
        log(f"preferred voices failed ({e}); trying fallback voices")
        VOICES = dict(FALLBACK_VOICES)
        return _tts_gemini(chunk, wav_path)


# How the voices should say her name. The transcript keeps the real spelling; only the audio text changes.
NAME_SAY = "Chahnd-nee"


def say(text):
    return re.sub(r"\bChandni\b", NAME_SAY, text)


def _tts_gemini(chunk, wav_path):
    # Gemini 3.x TTS: every text part carries its own speaker tag; no untagged preamble allowed.
    body = {
        "contents": [{"role": "user", "parts": [
            {"text": say(t), "speechMetadata": {"speaker": s, "style": STYLES[s]}}
            for s, t in chunk
        ]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
                {"speaker": s, "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": VOICES[s]}}} for s in HOSTS
            ]}},
        },
    }
    out = gemini(TTS_MODEL, body)
    part = next(p for p in out["candidates"][0]["content"]["parts"] if "inlineData" in p)
    data = base64.b64decode(part["inlineData"]["data"])
    mime = part["inlineData"].get("mimeType", "")
    if data[:4] == b"RIFF":  # already a WAV file
        src = wav_path.with_suffix(".in.wav")
        src.write_bytes(data)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
    else:  # raw 16-bit PCM
        rate = re.search(r"rate=(\d+)", mime)
        src = wav_path.with_suffix(".pcm")
        src.write_bytes(data)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", rate.group(1) if rate else "24000",
               "-ac", "1", "-i", str(src)]
    subprocess.run(cmd + ["-ar", "24000", "-ac", "1", str(wav_path)], check=True)


def tts_edge(chunk, wav_path, tmp):
    """Free fallback with no key (Microsoft Edge voices)."""
    parts = []
    for j, (s, t) in enumerate(chunk):
        p = tmp / f"{wav_path.stem}_{j}.mp3"
        for attempt in range(4):
            r = subprocess.run([sys.executable, "-m", "edge_tts", "--voice", EDGE_VOICES[s], "--text", say(t),
                                "--write-media", str(p)])
            if r.returncode == 0 and p.exists() and p.stat().st_size > 0:
                break
            time.sleep(5 * (attempt + 1))
        else:
            raise RuntimeError(f"Edge voice failed on line: {t[:80]}")
        parts.append(p)
    concat(parts, wav_path)


def concat(paths, out):
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{p}'\n" for p in paths))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-ar", "24000", "-ac", "1", str(out)], check=True)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                          str(path)], capture_output=True, text=True, check=True).stdout
    return float(out)


def ts(sec):
    h, rem = divmod(sec, 3600)
    m, s_ = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s_:06.3f}"


def write_vtt(chunk_times, path, offset=0.0):
    """Timed transcript. Line timings inside each audio chunk are estimated from text length."""
    cues, t0 = ["WEBVTT", ""], offset
    for ch, dur in chunk_times:
        total = sum(len(t) for _, t in ch) or 1
        t = t0
        for speaker, text in ch:
            d = dur * len(text) / total
            cues += [f"{ts(t)} --> {ts(t + d)}", f"<v {speaker}>{text}", ""]
            t += d
        t0 += dur
    path.write_text("\n".join(cues))



MUSIC = Path(__file__).resolve().parent / "music"


def mix_music(voice, mp3_path):
    """Intro music, voices starting as it fades, outro music rising under the last line.
    Returns the second at which the voices start (to offset the transcript)."""
    intro, outro = MUSIC / "intro.mp3", MUSIC / "outro.mp3"
    if not (intro.exists() and outro.exists()):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(voice), "-af", "loudnorm=I=-16",
                        "-codec:a", "libmp3lame", "-b:a", "64k", str(mp3_path)], check=True)
        return 0.0
    lead = max(0.0, probe(intro) - 2.2)            # voices come in as the intro fades
    tail = max(0.0, probe(voice) + lead - 1.0)     # outro rises under the sign-off
    fc = (f"[0:a]aformat=sample_rates=44100:channel_layouts=mono,volume=0.55[i];"
          f"[1:a]aformat=sample_rates=44100:channel_layouts=mono,adelay={int(lead*1000)}[v];"
          f"[2:a]aformat=sample_rates=44100:channel_layouts=mono,volume=0.5,adelay={int(tail*1000)}[o];"
          f"[i][v][o]amix=inputs=3:normalize=0:duration=longest,loudnorm=I=-16[out]")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(intro), "-i", str(voice), "-i", str(outro),
                    "-filter_complex", fc, "-map", "[out]", "-codec:a", "libmp3lame", "-b:a", "64k", str(mp3_path)],
                   check=True)
    return lead


def make_audio(lines, mp3_path):
    chunk_times = []
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        wavs = []
        use_edge = False
        for i, ch in enumerate(chunks(lines)):
            w = tmp / f"part{i:02d}.wav"
            if DRY:
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                                "sine=frequency=440:sample_rate=24000", "-t", "2", str(w)], check=True)
            else:
                if not use_edge and not TTS_MODEL:
                    use_edge = True
                if not use_edge:
                    try:
                        tts_gemini(ch, w)
                        time.sleep(20)  # stay under free-tier rate limits
                    except Exception as e:  # noqa: BLE001
                        log(f"Gemini TTS failed ({e}); switching to free Edge voices for the WHOLE episode")
                        use_edge = True
                        # re-voice earlier chunks so the hosts don't change voice mid-episode
                        for j, (prev_ch, _) in enumerate(chunk_times):
                            tts_edge(prev_ch, wavs[j], tmp)
                            chunk_times[j] = (prev_ch, probe(wavs[j]))
                if use_edge:
                    tts_edge(ch, w, tmp)
            wavs.append(w)
            chunk_times.append((ch, probe(w)))
        joined = tmp / "all.wav"
        concat(wavs, joined)
        voice = tmp / "voice.wav"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(joined), "-af", f"atempo={SPEED}",
                        "-ar", "44100", "-ac", "1", str(voice)], check=True)
        lead = mix_music(voice, mp3_path)
    chunk_times = [(ch, dur / SPEED) for ch, dur in chunk_times]
    write_vtt(chunk_times, mp3_path.with_suffix(".vtt"), offset=lead)
    return int(probe(mp3_path))


# ---------- show days: weekdays only, no US federal holidays ----------
NY = ZoneInfo("America/New_York")
FRESH_DAYS = 2


def _nth_weekday(year, month, weekday, n):
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(year, month, weekday):
    d = dt.date(year, month, calendar.monthrange(year, month)[1])
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d):
    return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d


def us_holidays(year):
    return {
        _observed(dt.date(year, 1, 1)), _nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3),
        _last_weekday(year, 5, 0), _observed(dt.date(year, 6, 19)), _observed(dt.date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 10, 0, 2), _observed(dt.date(year, 11, 11)),
        _nth_weekday(year, 11, 3, 4), _observed(dt.date(year, 12, 25)), _observed(dt.date(year + 1, 1, 1)),
    }


def is_show_day(d):
    return d.weekday() < 5 and d not in us_holidays(d.year)


def days_since_last_show(d):
    gap, prev = 1, d - dt.timedelta(days=1)
    while not is_show_day(prev) and gap < 10:
        gap, prev = gap + 1, prev - dt.timedelta(days=1)
    return gap


# ---------- main ----------
def main():
    global FRESH_DAYS
    if not KEY and not DRY:
        sys.exit("GEMINI_API_KEY is not set")
    now = dt.datetime.now(dt.timezone.utc)
    date_str = now.astimezone(dt.timezone(dt.timedelta(hours=-5))).strftime("%A, %B %-d, %Y")
    slug = now.strftime("%Y-%m-%d")
    # Judge the day by the episode's own date (UTC, same as its slug): GitHub's late cron often runs on
    # the New York evening before, and that run is building the next morning's episode.
    today_ny = now.date()
    if not is_show_day(today_ny) and os.environ.get("FORCE_EPISODE") != "1":
        log(f"{today_ny} is a weekend or US holiday; no episode today")
        return
    gap = days_since_last_show(today_ny)
    FRESH_DAYS = 1 + gap
    EPISODES.mkdir(parents=True, exist_ok=True)
    if os.environ.get("SKIP_IF_EXISTS") == "1" and (EPISODES / f"{slug}.mp3").exists():
        log(f"episode {slug} already exists; skipping backup run")
        return

    if not DRY:
        pick_models()
    items = gather_news(hours=30 + 24 * (gap - 1))
    log(f"{len(items)} news items")
    if not items and not DRY:
        sys.exit("No news found; skipping today")
    plan = plan_episode(items)
    research_stories(items, plan)
    match_tracker(items, plan)
    title, lines = write_script(items, plan, date_str)
    lines, fixes = fact_check(lines, items, plan)
    editor_log = write_editor_log(items, plan, slug, date_str, fixes)
    by_id = {it["id"]: it for it in items}
    save_covered(slug, [by_id[st["id"]]["title"] for sec in plan["sections"] for st in sec["stories"] if st["id"] in by_id])
    log(f"script: {len(lines)} lines, title: {title}")

    write_leads(extract_leads(items), slug, date_str)

    mp3 = EPISODES / f"{slug}.mp3"
    seconds = make_audio(lines, mp3)

    meta_path = DOCS / "episodes.json"
    eps = json.loads(meta_path.read_text()) if meta_path.exists() else []
    eps = [e for e in eps if e["slug"] != slug]
    eps.insert(0, {
        "slug": slug, "build": now.strftime("%H%M"), "title": title, "date": now.strftime("%a, %d %b %Y %H:%M:%S +0000"),
        "seconds": seconds, "bytes": mp3.stat().st_size,
        "notes": story_links(items, plan) + "Full transcript:\n\n" + "\n\n".join(f"{sp}: {t}" for sp, t in lines)
                 + "\n\n" + editor_log,
    })
    for old in eps[KEEP_EPISODES:]:
        (EPISODES / f"{old['slug']}.mp3").unlink(missing_ok=True)
        (EPISODES / f"{old['slug']}.vtt").unlink(missing_ok=True)
    eps = eps[:KEEP_EPISODES]
    meta_path.write_text(json.dumps(eps, indent=1))
    (DOCS / "scripts").mkdir(exist_ok=True)
    (DOCS / "scripts" / f"{slug}.txt").write_text(title + "\n\n" + "\n".join(f"{s}: {t}" for s, t in lines))
    write_feed(eps, DOCS)
    log(f"done: {mp3.name}, {seconds}s")


if __name__ == "__main__":
    main()
