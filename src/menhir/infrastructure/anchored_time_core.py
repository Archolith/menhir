"""Shared constants for the anchored-time modules.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import logging
import re

_log = logging.getLogger("menhir.infrastructure.anchored_time")


PROMPT_VERSION = "a7797891"


_NUM = r"(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|a few|a couple(?: of)?|several|few)"


_UNIT = r"(?:days?|nights?|weeks?|months?|years?|decades?|hours?)"


_WDAY = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"


_SEASON = r"(?:spring|summer|fall|autumn|winter)"


_MONTH = (r"(?:january|february|march|april|may|june|july|august|september|october|november|december|"
          r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)")


CUES = {
    "explicit": re.compile(
        rf"\b(\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?|{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?\b|"
        rf"\d{{1,2}}(?:st|nd|rd|th)? of {_MONTH}|in {_MONTH}\b|(?:19|20)\d{{2}}\b)", re.I),
    "speech_relative": re.compile(
        rf"\b({_NUM} {_UNIT} (?:ago|back|from now)|in {_NUM} {_UNIT}\b|yesterday|today|tonight|tomorrow|"
        rf"(?:last|this|next|this past|this coming) (?:week|weekend|month|year|night|morning|evening|{_WDAY}|{_SEASON})|"
        rf"earlier (?:this|today)|later (?:this|today)|the other day|on {_WDAY}\b)", re.I),
    "event_anchored": re.compile(
        rf"\b({_NUM} {_UNIT} (?:before|after|later|earlier|prior|into|in advance)|in advance|ahead of time|beforehand|"
        rf"afterwards?|prior to|(?:right |just |shortly |soon )?(?:before|after|since|until|following|during) "
        rf"(?:the|my|our|his|her|their|we|i|it|that|this)\b|the (?:day|week|month|year|night|morning) (?:before|after)|"
        rf"by the time|when i (?:was|got|moved|started|left|finished))", re.I),
    "duration": re.compile(
        rf"\b(for (?:about |almost |nearly |over |around |roughly |just over |the (?:past|last) )?{_NUM} {_UNIT}|"
        rf"(?:the )?(?:past|last) {_NUM} {_UNIT})\b", re.I),
    "vague": re.compile(r"\b(recently|lately|a while (?:ago|back)|not long ago|some time ago|for (?:ages|years|a while)|"
                        r"these days|nowadays|back then|at some point|in the past)\b", re.I),
}


SYSTEM = ("You identify WHEN things happened, relative to when they were said. You do not do date arithmetic; "
          "you describe the time expression so code can compute it. Never guess a time that is not stated.")


INSTRUCTIONS = """For each FACT, decide how the TURN locates that fact's event or state in time.

basis:
- "explicit_date": a calendar date, month, day of month, or year is stated, even without the year ("on March 3rd", "in October", "on the 20th", "in 2019"). A fixed-date holiday counts as its calendar date ("around New Year's" = --01-01); a holiday whose date moves each year is "vague" unless dated.
- "speech_relative": measured from when the TURN was said ("two weeks ago", "last Friday", "next month", "yesterday").
- "event_anchored": measured from ANOTHER event ("two days after the outage", "booked it a month before the trip", "since I moved").
- "vague": a time is mentioned but cannot be placed ("recently", "a while back", "lately", "for years").
- "none": no time is stated for this fact (ongoing preferences, questions, requests, general states, recurring schedules like "every Tuesday" or "on Mondays").

Rules:
- The time phrase is often in the TURN even when the FACT text omits it. Attach it when it describes the fact's own event or state; do not borrow a time that belongs to a different event in the turn.
- If the FACT text itself states a time ("In early May, the user ..."), use it, even when the TURN is vaguer; the fact may summarize an earlier conversation.
- "since" or "as" meaning "because" ("since I have a big dog, ...") is not a time expression.
- Requests, questions, wishes, and interests ("wants ideas for next month's trip", "asks about events this fall") get "none": the time belongs to the topic, not to the asking. A user's own plan or intended action ("plans to repaint the kitchen next month") does get the time.
- A duration that runs up to now places the START of a state: "I've lived here for three years" / "subscribed for about six months now" = speech_relative offset {amount: 3, unit: year, direction: before}. A duration of a finished activity ("it took me two weeks") does not place the activity.
- "expression" is copied verbatim from the TURN (or from the FACT when the time comes from the fact text); null for "none".
- kind: "point_event" (happened once), "state" (holds over a period), or "plan" (intended/future).
- For speech_relative and event_anchored give EITHER "offset" {amount, unit: day|week|month|year, direction: before|after, approx: true if "about/a few/a couple/several"} OR "calendar" {which: last|this|next|past|upcoming, unit: day|week|weekend|month|quarter|year|weekday|season, name: weekday or season name or null, count: 1 unless stated}. "past"/"upcoming" = a bare weekday or season with no last/next, placed by tense ("on Saturday" in past tense = past). "two summers ago" = {which: last, unit: season, name: summer, count: 2}. Use calendar, not offset, whenever a weekday or season is named. "a few"/"a couple" -> amount 3 or 2 with approx true. "yesterday" = calendar {which: last, unit: day}; "today"/"tonight" = {which: this, unit: day}; "tomorrow" = {which: next, unit: day}.
- For event_anchored, "anchor" = {"fact": index of the anchor event in FACTS, or null; "event": short description if it is not in FACTS}. offset/direction are relative to the anchor. "since X" = offset 0 after X. If no amount is given ("before the trip"), offset {amount: null, direction: before|after}. A calendar unit relative to the anchor uses "calendar" instead of offset, with "later": true when the phrase says later/afterwards: "later that week" = {which: this, unit: week, later: true}; "the following month" = {which: next, unit: month}; "that same evening" = {which: this, unit: day}.
- For explicit_date give "date" exactly as stated, never adding a missing year: YYYY-MM-DD, YYYY-MM, YYYY, --MM-DD (month and day), --MM (month only), or ---DD (day of month only).
- "missing_events": dated events or states in the TURN that no FACT covers, each {"event", "expression"}. Empty list if none.

Return JSON only: {"facts": [{"i", "expression", "basis", "kind", "offset", "calendar", "date", "anchor"}], "missing_events": [...]}

Example A
SPEECH_TIME: 2024-02-14 (Wednesday)
TURN: We finally shipped the billing migration two days after the outage last Thursday, and I've been on call ever since. I still prefer Postgres for this kind of thing.
FACTS:
0. The team shipped the billing migration.
1. There was a production outage.
2. The user has been on call.
3. The user prefers Postgres.
OUTPUT: {"facts": [
 {"i": 0, "expression": "two days after the outage", "basis": "event_anchored", "kind": "point_event", "offset": {"amount": 2, "unit": "day", "direction": "after", "approx": false}, "calendar": null, "date": null, "anchor": {"fact": 1, "event": null}},
 {"i": 1, "expression": "last Thursday", "basis": "speech_relative", "kind": "point_event", "offset": null, "calendar": {"which": "last", "unit": "weekday", "name": "thursday"}, "date": null, "anchor": null},
 {"i": 2, "expression": "ever since", "basis": "event_anchored", "kind": "state", "offset": {"amount": 0, "unit": "day", "direction": "after", "approx": false}, "calendar": null, "date": null, "anchor": {"fact": 0, "event": null}},
 {"i": 3, "expression": null, "basis": "none", "kind": "state", "offset": null, "calendar": null, "date": null, "anchor": null}],
 "missing_events": []}

Example B
SPEECH_TIME: 2023-09-03 (Sunday)
TURN: My knee started hurting about three weeks ago, right after the half-marathon, and the physio appointment is next Friday. I renewed my gym membership on August 1st.
FACTS:
0. The user's knee hurts.
1. The user has a physio appointment.
OUTPUT: {"facts": [
 {"i": 0, "expression": "about three weeks ago", "basis": "speech_relative", "kind": "state", "offset": {"amount": 3, "unit": "week", "direction": "before", "approx": true}, "calendar": null, "date": null, "anchor": null},
 {"i": 1, "expression": "next Friday", "basis": "speech_relative", "kind": "plan", "offset": null, "calendar": {"which": "next", "unit": "weekday", "name": "friday"}, "date": null, "anchor": null}],
 "missing_events": [{"event": "user ran a half-marathon", "expression": "about three weeks ago"}, {"event": "user renewed gym membership", "expression": "on August 1st"}]}
"""


_WD = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


_SEASONS = {"spring": (3, 5), "summer": (6, 8), "fall": (9, 11), "autumn": (9, 11), "winter": (12, 2)}


_TOL = {"day": 0, "week": 3, "month": 10, "year": 60}


_TOL_APPROX = {"day": 1, "week": 7, "month": 30, "year": 365}


_MAX_YEARS = 10_000


_MAX_AMOUNT = {"day": 3_652_425, "week": 521_775, "month": 12 * _MAX_YEARS, "year": _MAX_YEARS}


_MAX_COUNT = {**_MAX_AMOUNT, "weekend": 521_775, "quarter": 4 * _MAX_YEARS, "season": _MAX_YEARS}


_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august",
                "september", "october", "november", "december")


_MONTH_WORD = re.compile(r"\b(" + "|".join(_MONTH_NAMES) + r"|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\b",
                         re.I)  # re.I folds "ſ" (U+017F) to "s": _checked_date skips matches that are not a month


_HOLIDAY_NAMES = {
    # holidays.US name -> normalized event texts that mean it (see _norm_event)
    "Christmas Day": ("christmas", "christmas day", "xmas"),
    "Christmas Eve": ("christmas eve", "xmas eve"),
    "New Year's Day": ("new years", "new years day"),
    "New Year's Eve": ("new years eve",),
    "Independence Day": ("independence day", "4th of july", "fourth of july", "july 4th", "july fourth"),
    "Thanksgiving Day": ("thanksgiving", "thanksgiving day"),
    "Easter Sunday": ("easter", "easter sunday"),
    "Good Friday": ("good friday",),
    "Memorial Day": ("memorial day",),
    "Labor Day": ("labor day",),
    "Mother's Day": ("mothers day",),
    "Father's Day": ("fathers day",),
    "Valentine's Day": ("valentines day", "valentines"),
    "Saint Patrick's Day": ("st patricks day", "saint patricks day", "st paddys day"),
    "Halloween": ("halloween",),
    "Martin Luther King Jr. Day": ("mlk day", "martin luther king day", "martin luther king jr day"),
    "Washington's Birthday": ("presidents day", "washingtons birthday"),
    "Juneteenth National Independence Day": ("juneteenth",),
    "Veterans Day": ("veterans day",),
    "Columbus Day": ("columbus day",),
    "Groundhog Day": ("groundhog day",),
}


_HOLIDAY_ALIASES = {alias: (name, 0) for name, aliases in _HOLIDAY_NAMES.items() for alias in aliases}


_HOLIDAY_ALIASES.update({"black friday": ("Thanksgiving Day", 1), "cyber monday": ("Thanksgiving Day", 4)})


_NEAR_OTHER_DAYS = 31


_HOLIDAY_WHICH = {"last": "last", "this past": "last", "next": "next", "this coming": "next", "this": "this"}


_WHICH_RX = "this past|this coming|last|next|this"


_STOP = set("""a an the and or but so if of to in on at by for from with without into onto about over under after
before since until during while as than then that this these those there here it its it's i i'm i've i'd me my
mine we we're we've we'd us our you your he him his she her they them their is am are was were be been being
have has had do does did done will would can could should may might must just also too very really still now
not no yes up out off one ones some any all each every both other another which who whom whose where when what
how why user user's users team""".split())


_TIME = set("""day days week weeks weekend weekends month months year years decade decades hour hours night nights
morning evening afternoon ago later earlier early late mid last next past this coming previous following
monday tuesday wednesday thursday friday saturday sunday spring summer fall autumn winter january february
march april june july august september october november december yesterday today tonight tomorrow
few couple several two three four five six seven eight nine ten twelve""".split())


_REL = r"(?:which|who|whom|where|when|whose)"


_LEAD = {"so", "and", "but", "well", "oh", "also", "then", "anyway", "actually", "plus"}


_ABBR = r"(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bDr)(?<!\bSt)(?<!\bJr)(?<!\bSr)(?<!\bvs)(?<!\bMt)(?<!\bNo)"


_SINCE = re.compile(r"\b(?:ever\s+)?since\b", re.I)


_EVER_SINCE = re.compile(r"\bever\s+since\b", re.I)


_IRREGULAR = (r"been|had|done|gone|gotten|known|seen|made|taken|given|kept|felt|left|lost|met|paid|said|"
              r"sent|spent|told|won|begun|become|come|held|led|meant|sat|slept|taught|brought|bought|"
              r"built|caught|found|heard|stood|thought|understood|driven|eaten|ridden|spoken|chosen|fallen|"
              r"forgotten|shown|thrown|drawn|flown|swum|sung")


_AFTER_VERB = (r"the|a|an|my|our|your|his|her|their|its|this|that|these|those|it|them|him|me|us|you|to|in|"
               r"on|at|for|with|about|from|of|by|out|over|into|every|each|all|since|here|there|back|again|"
               r"lately|recently|together|a\s+lot")


_PERFECT = re.compile(
    rf"(?:\b(?:have|has|had)(?:n't)?|'ve)(?:\s+(?:not|just|always|never|already|also|still|ever|hardly|"
    rf"barely|only|really|finally|actually|definitely|recently)){{0,2}}\s+(?:(?:{_IRREGULAR})\b|"
    rf"[a-z]{{2,}}ed(?=\s*(?:[.;:!?)]|$)|\s+(?:{_AFTER_VERB})\b))|'s\s+been\b|'d\s+been\b", re.I)


_STARTED = re.compile(r"\b(?:start|starts|started|starting|begin|begins|began|begun|beginning)\b", re.I)


_QTY = (r"(?:\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|"
        r"eighteen|twenty|thirty|several|many|(?:a\s+)?few|(?:a\s+)?couple(?:\s+of)?|half\s+a|a\s+good\s+few)"
        r"(?:\s+and\s+a\s+half)?")


_RUNS_TO_NOW = re.compile(
    rf"\bnow\b|^\s*for\s+(?:(?:about|almost|nearly|over|around|roughly|just\s+over|more\s+than|"
    rf"the\s+(?:past|last)|quite)\s+)?(?:(?:{_QTY})\s+(?:long\s+|good\s+)?)?"
    rf"(?:years?|months?|weeks?|days?|decades?|hours?|while|ages|long\s+time)\b|^\s*for\s+so\s+long\b", re.I)


_FROM_NOW = re.compile(r"\bfrom\s+now\b", re.I)


_COORD = re.compile(r",|;|\s[-\u2013\u2014]+\s|\s(?:and|but|so)\s", re.I)


_SUBORDINATE = re.compile(rf"\s*(?:{_REL}|as|because|although|though|while|if|that|like)\b", re.I)


_SIDE_CLAUSE = re.compile(rf"\s*(?:{_REL}|as|because|although|though|while|if|that|like|and|but|so|or)\b",
                          re.I)


_AND = re.compile(r"(?:^|\s)(?:and|but|so|or|yet|plus)\s|\s[-\u2013\u2014]+\s", re.I)


_TRAIL_CUT = re.compile(rf"(?:^|\s)(?:and|but|so|or|yet|plus|{_REL}|as|because|although|though|while|if|that|"
                        rf"like)\s|\s[-\u2013\u2014]+\s", re.I)


_SUBJECT = re.compile(r"\s*(?:[a-z]+|(?:my|our|his|her|their|your|the)(?:\s+[a-z]+){1,2})?\s*", re.I)


_MAX_OCCURRENCES = 8


_SINCE_CLAUSE = re.compile(r"(?:ever\s+)?since\s+(?:i|we|you|he|she|they|it|my|our|his|her|their|the|a|an)\b")


DATED_BASES = frozenset({"explicit_date", "speech_relative", "event_anchored"})


_GRANULARITY = {"day": "day", "weekday": "day", "week": "week", "weekend": "week", "month": "month",
                "quarter": "quarter", "season": "season", "year": "year"}


_ITEM_STR_FIELDS = ("basis", "kind", "expression", "date", "guard")


_ITEM_DICT_FIELDS = ("offset", "calendar", "anchor")


_NON_SCALAR = ["?"]


ATTACH_AGREE = "agree"


ATTACH_REJECTED = "attach_rejected"


ATTACH_UNVERIFIED = "attach_unverified"


PLANNING_ERROR = "planning_error"


GUARD_ERROR = "guard_error"
