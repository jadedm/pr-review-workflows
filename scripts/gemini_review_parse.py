#!/usr/bin/env python3
"""Turns a Gemini generateContent response into the review JSON.

Gemini is asked for a JSON review, and when it quotes code from the diff it
copies backslashes as they appear: `\\d`, `\\w`, `\\s`, `C:\\Users`. Those are not
valid JSON escapes, so a plain json.loads raised and the job failed after the
review had already been written. This repairs exactly those escapes and keeps
every valid one. It also escapes a stray quote inside a string, such as
`only "not taken" rows`, when its place is clear. A reply that still cannot be read, or that is JSON of the wrong
shape, is reported as unreadable: the raw text goes to the job log only, never to
the pull request, because the model read untrusted PR text and its output could
carry mentions, links or Markdown that would be posted under the bot's name.

    python3 gemini_review_parse.py <api-response.json> <review-out.json>

Exit 0 with a validated review written. Exit 2 with {"unparsed": true} written
when the reply is unreadable (the caller posts a fixed notice and fails the job).
Exit 1 when the API returned an error or no reply at all. Standard library only.
"""
import json
import re
import sys

# A valid JSON escape is \" \\ \/ \b \f \n \r \t or \u plus four hex digits.
# Matched first, so an escaped backslash ("\\\\") is consumed as one unit and
# the letter after it is never mistaken for the start of an escape.
_ESCAPE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|\\')


def repair_escapes(text):
    """Double every backslash that does not begin a valid JSON escape."""
    return _ESCAPE.sub(lambda m: m.group(0) if len(m.group(0)) > 1 else "\\\\", text)


_STRING_PART = re.compile(r'\\.|"|[^"\\]+|\\', re.S)
_AFTER_STRING = re.compile(r"\s*(?:[,:}\]]|$)")
REVIEW_FIELDS = {"summary", "issues", "positives", "overall_assessment"}
ISSUE_FIELDS = {"file", "line", "severity", "category", "description", "suggestion"}


def repair_quotes(text):
    """Escape each quote inside a string that JSON could not end the string at:
    a closing quote is followed by a comma, colon, bracket or the end."""
    out, inside = [], False
    for m in _STRING_PART.finditer(text):
        part = m.group(0)
        if part == '"' and inside and not _AFTER_STRING.match(text, m.end()):
            part = '\\"'
        elif part == '"':
            inside = not inside
        out.append(part)
    return "".join(out)


def no_repeats(pairs):
    """Refuse an object that names a field twice."""
    if len({name for name, _ in pairs}) != len(pairs):
        raise ValueError("a repeated field")
    return dict(pairs)


def cut_by_repair(review):
    """Whether a quote repair may have ended a string inside quoted text, which
    would post a finding with its end missing or in another field. Such a string
    holds the opening quote without its partner, or adds a field of its own."""
    issues = review.get("issues", [])
    if not REVIEW_FIELDS.issuperset(review) or not all(ISSUE_FIELDS.issuperset(i) for i in issues):
        return True
    texts = [review["summary"], review.get("overall_assessment", ""), *review.get("positives", []), *(v for i in issues for v in i.values())]
    return any(isinstance(t, str) and t.count('"') % 2 for t in texts)


def strip_fence(text):
    """Remove a surrounding Markdown code fence, if the model added one."""
    t = text.strip()
    m = re.match(r"^```(?:json)?\s*\n(.*)\n```\s*$", t, re.S)
    return m.group(1) if m else t


def text_or_number(value):
    """A string or an integer. JSON true/false load as bool, a subclass of int,
    and would be posted as "True" or "False", so they are refused."""
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def well_formed(review):
    """Whether `review` has the shape the comment builder reads.

    Types only, not values. Gemini sometimes answers with a severity outside the
    prompt's list ("minor"), and the comment builder has always shown those with
    a neutral icon; rejecting them would suppress reviews that used to post."""
    if not isinstance(review, dict) or not isinstance(review.get("summary"), str):
        return False  # a reply with no summary, such as {}, is not a review
    if not isinstance(review.get("overall_assessment", "comment"), str):
        return False
    issues = review.get("issues", [])
    positives = review.get("positives", [])
    if not isinstance(issues, list) or not isinstance(positives, list):
        return False
    if not all(isinstance(p, str) for p in positives):
        return False
    for issue in issues:
        if not isinstance(issue, dict) or not isinstance(issue.get("severity", "low"), str):
            return False
        if not all(text_or_number(issue.get(k, "")) for k in ("file", "line", "category", "description", "suggestion")):
            return False
    return True


def parse_review(text):
    """The review as a dict, or None if it is not readable JSON of the right shape.

    Each repair is tried only after the one before fails to parse. A lone backslash just
    before a closing quote reads as an escaped quote either way, so that reply
    stays unreadable rather than being guessed at."""
    if not isinstance(text, str):
        return None
    body = strip_fence(text)
    escaped = repair_escapes(body)
    for candidate in (body, escaped):
        try:
            value = json.loads(candidate)
        except (ValueError, RecursionError):  # ValueError covers JSONDecodeError and, on 3.11+, oversized integers
            continue
        return value if well_formed(value) else None
    try:
        value = json.loads(repair_quotes(escaped), object_pairs_hook=no_repeats)
    except (ValueError, RecursionError):
        return None
    return value if well_formed(value) and not cut_by_repair(value) else None


def reply_text(envelope):
    """The model's text from an API response, or raise ValueError."""
    if "error" in envelope:
        raise ValueError(f"Gemini API error: {envelope['error'].get('message', envelope['error'])}")
    try:
        text = envelope["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError):
        reason = (envelope.get("candidates") or [{}])[0].get("finishReason", "no candidates")
        raise ValueError(f"Gemini returned no review text ({reason})")
    if not isinstance(text, str):
        raise ValueError("Gemini returned no review text (the reply was not text)")
    return text


def main(src, dst):
    try:
        with open(src) as f:
            envelope = json.load(f)
        text = reply_text(envelope)
    except ValueError as e:
        print(f"ERROR: {e}")
        return 1
    except (TypeError, AttributeError, KeyError, IndexError, RecursionError):
        print("ERROR: Gemini's API response was not in the expected format")
        return 1
    review = parse_review(text)
    if review is None:
        print("WARNING: Gemini's reply is not a readable review. Raw reply, for the log only:")
        print(text)
        with open(dst, "w") as f:
            json.dump({"unparsed": True}, f)
        return 2
    with open(dst, "w") as f:
        json.dump(review, f)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
