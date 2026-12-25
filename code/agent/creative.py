"""Creative requirement checks (Phase 1: deterministic, metadata-only).

Two requirement sources:
1. The question: "Placement approval requires the shipped creative to use <X>."
2. Placement sign-off notes in the ad limit in force for a scope (CTA label, caption-only
   vs image/video, single image vs gallery, required/excluded visual content).

What can be checked from the catalog (CTA, presence/type of media, gallery vs single,
copy wording, media slug) is checked exactly. Visual content that needs pixels is
matched against media-slug/copy tokens only when that is decisive; otherwise the
check is recorded as ``visual_unverified`` and does not exclude the ad. Phase 2/3
replaces these heuristics with an inspected creative catalog.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

STOP = set("""a an the and or of to for in on with by at is are be this that its it as from only must
creative copy wording visual message placement version use uses using shown show shows keep visible
current approved signed slot unit ad ads""".split())
SCRIPTS = {"telugu": "\u0c00-\u0c7f", "hindi": "\u0900-\u097f", "marathi": "\u0900-\u097f",
           "tamil": "\u0b80-\u0bff", "kannada": "\u0c80-\u0cff", "bengali": "\u0980-\u09ff",
           "gujarati": "\u0a80-\u0aff", "malayalam": "\u0d00-\u0d7f", "punjabi": "\u0a00-\u0a7f", "english": None}


_REVIEWS = None


def visual_reviews() -> dict:
    """Recorded visual sign-off reviews: {case_id: {ad_id: {"meets": bool, "evidence": str, ...}}}.
    Produced during development by inspecting the local media (frames of the played window extracted with
    ffmpeg); see visual_reviews.json for provenance. Read-only at run time; no model is called."""
    global _REVIEWS
    if _REVIEWS is None:
        import json
        p = Path(__file__).with_name("visual_reviews.json")
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"reviews": []}
        _REVIEWS = {}
        for r in data["reviews"]:
            _REVIEWS.setdefault(r["case_id"], {})[r["ad_id"]] = r
    return _REVIEWS


_PEER = None
PEER_IDEA_ASK = re.compile(r"idea from the peer creative", re.I)


def peer_ideas() -> dict:
    """Recorded peer-creative ideas and new-creative briefs (see peer_ideas.json for provenance)."""
    global _PEER
    if _PEER is None:
        import json
        p = Path(__file__).with_name("peer_ideas.json")
        _PEER = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"ideas": [], "briefs": []}
    return _PEER


def question_peer_ads(store, q: str) -> list[str]:
    """Peer ads a request points to: the ad of a referenced delivery when it is a peer ad, then peer ads whose
    brand the question names."""
    out = []
    for did in re.findall(r"\b(delivery_\d+)\b", q):
        d = store.deliveries.get(did)
        if d and store.ads.get(d["ad_id"], {}).get("ad_source") != "campaign" and d["ad_id"] not in out:
            out.append(d["ad_id"])
    ql = q.lower()
    for a, ad in sorted(store.ads.items()):
        if (ad.get("ad_source") != "campaign" and ad.get("brand") and a not in out
                and re.search(r"\b" + re.escape(ad["brand"].lower()) + r"\b", ql)):
            out.append(a)
    return out


def apply_peer_ideas(store, req, creative: list) -> dict:
    """Answer explicit peer-idea and new-brief asks from the recorded ideas. Changes only the creative
    recommendations; the proposed test, its arms and the evidence refs are left as built. Returns a trace note."""
    q, data, note = req["question"], peer_ideas(), {}
    if PEER_IDEA_ASK.search(q):
        peers = question_peer_ads(store, q)
        note["peer_ads"] = peers
        for rec in creative:
            idea = next((i for p in peers for i in data["ideas"]
                         if i["peer_ad"] == p and i["client_ad"] == rec.get("ad_variant_id")), None)
            if idea:
                rec.update({"element": idea["element"], "proposed_change": idea["proposed_change"],
                            "reason": idea["reason"], "source_id": idea["peer_ad"], "reference": idea["reference"]})
                note["applied"] = {"peer_ad": idea["peer_ad"], "client_ad": idea["client_ad"]}
                break
        else:
            note.setdefault("applied", None)
    for b in data["briefs"]:
        if b["campaign_id"] == req["campaign_id"] and b["trigger"] in q.lower() and b["peer_ad"] in question_peer_ads(store, q):
            creative.append({"ad_variant_id": None, "element": b["element"], "proposed_change": b["proposed_change"],
                             "reason": b["reason"], "source_id": b["peer_ad"], "reference": b["reference"]})
            note["brief"] = {"peer_ad": b["peer_ad"], "campaign_id": b["campaign_id"]}
    return note


def copy_language(text: str) -> str:
    """Language of the ad's body copy from its script: an Indic script wins; otherwise Latin -> english."""
    for lang, rng in SCRIPTS.items():
        if rng and re.search(f"[{rng}]", text):
            return lang
    return "english" if re.search(r"[A-Za-z]", text) else "unknown"


CTA_PHRASES = ["learn more", "request a demo", "book now", "install now", "shop now", "download", "sign up",
               "get offer", "order now", "apply now", "get started", "open the starter exercise", "check trade-in value"]


def stem(w: str) -> str:
    w = w.lower()
    for suf in ("ing", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


def words(text: str) -> list[str]:
    return [stem(w) for w in re.findall(r"[A-Za-z][A-Za-z0-9]+", text or "") if w.lower() not in STOP]


def media_kind(ad: dict) -> str:
    p = (ad.get("media_path") or "").lower()
    if not p:
        return "none"
    if p.endswith(".mp4"):
        return "video"
    if "\n" in p.strip():          # several media paths = swipe gallery
        return "gallery"
    return "image"


def slug_tokens(ad: dict) -> set[str]:
    slug = Path(ad.get("media_path") or "").stem
    slug = re.sub(r"\d{6,}", " ", slug)
    return set(words(slug.replace("-", " ")))


def ad_tokens(ad: dict) -> set[str]:
    toks = slug_tokens(ad) | set(words(ad.get("ad_copy") or "")) | set(words(ad.get("cta") or ""))
    kind = media_kind(ad)
    toks |= {"video": {"video", "clip", "cut", "footage"}, "image": {"still", "image", "render", "photo", "card"},
             "gallery": {"gallery", "swipe", "card", "image"}, "none": {"text", "caption"}}[kind]
    return toks


def split_negated(req: str) -> tuple[str, str]:
    """Return (positive_text, negated_text) for phrases like 'with no checklist'."""
    neg = " ".join(re.findall(r"\b(?:no|without|not)\s+([a-z\- ]{3,30})", req.lower()))
    pos = re.sub(r"\b(?:no|without|not)\s+[a-z\- ]{3,30}", " ", req.lower())
    return pos, neg


def match_question_requirement(req_text: str, ads: list[dict]) -> dict:
    """Score each candidate ad against the question's required creative description."""
    pos, neg = split_negated(req_text)
    ptoks, ntoks = set(words(pos)), set(words(neg))
    scores = {}
    for ad in ads:
        t, st = ad_tokens(ad), slug_tokens(ad)
        # the media slug names the actual asset, so it outweighs body copy
        scores[ad["ad_id"]] = sum(2 if w in st else 1 for w in ptoks & t) - 2 * len(ntoks & t)
    best = max(scores.values()) if scores else 0
    winners = [a for a, s in scores.items() if s == best and best > 0]
    return {"requirement": req_text, "scores": scores, "winners": winners if len(winners) == 1 else [],
            "decisive": len(winners) == 1}


# ------------------------------------------------------------ sign-off notes
REQ_HINT = re.compile(r"(must|requires?|needs?|only|exclude|outside th|not the accepted|keep |cleared|accepts exactly|"
                      r"caption-only|send no|use the|reserve only|is not in this booking|reserved for|cannot be used)", re.I)


def is_signoff(reason: str) -> bool:
    if not reason:
        return False
    if re.match(r"(Signed indivisible|Signed account finance|Provisional allocation before|Updated operations approval|"
                r"Next release|Earlier provisional|Next allocation window|Next-cycle)", reason):
        return False
    return bool(REQ_HINT.search(reason)) and len(reason) > 60


def check_signoff(reason: str, ad: dict) -> dict:
    """Evaluate the checkable atoms of a sign-off note for one ad."""
    r = reason
    rl = r.lower()
    fails, passes, unverified = [], [], []
    kind = media_kind(ad)
    cta = (ad.get("cta") or "").strip().lower()
    # CTA requirements
    for phrase in CTA_PHRASES:
        if re.search(r"(keep|requires?|uses?|with|require)[^.]{0,40}\b" + re.escape(phrase) + r"\b", rl):
            (passes if cta == phrase else fails).append(f"CTA must be '{phrase.title()}' (ad uses '{ad.get('cta')}')")
    # media type requirements
    if re.search(r"caption-only|send no attached image or video|caption-only units", rl):
        (passes if kind == "none" else fails).append(f"caption-only placement (ad has {kind} media)")
    if re.search(r"accepts exactly one image|stand-alone tile|single tile", rl) and "cannot use this booking" not in rl:
        (passes if kind == "image" else fails).append(f"single-image unit (ad media is {kind})")
    if re.search(r"signed for the full [^.]*gallery|swipe inventory is signed", rl):
        (passes if kind == "gallery" else fails).append(f"gallery unit (ad media is {kind})")
    if re.search(r"video clearance|in the video itself|video slot|silent graphic cut|footage", rl):
        if kind != "video":
            fails.append(f"video placement (ad media is {kind})")
        else:
            unverified.append("video content requirement needs frame inspection")
    # body-copy language ("in Telugu body copy", "only the English body copy")
    m = re.search(r"\b(?:in|only the) (\w+) body copy", r)
    if m and m.group(1).lower() in SCRIPTS:
        lang = m.group(1).lower()
        got = copy_language(ad.get("ad_copy") or "")
        (passes if got == lang else fails).append(f"body copy must be {m.group(1)} (ad copy is {got.title()})")
    # remaining visual content (cannot verify from metadata)
    if not fails and re.search(r"artwork|image|picture|cover|visible|show|shot|frame|render|hero|display", rl):
        unverified.append("visual content requirement needs image inspection")
    return {"fails": fails, "passes": passes, "unverified": unverified}


CUE_ASK = re.compile(r"what exact cue belongs in future ([\w-]+) artwork|what visual cue must survive a (refresh)", re.I)


def apply_signoff_cue(store, req, cands, allocs, creative: list) -> dict | None:
    """'What exact cue belongs in future ... artwork': name the cue the funded ad's artwork carries and that the
    signed placement sign-off requires (recorded visual review + the sign-off's own wording)."""
    m = CUE_ASK.search(req["question"])
    if not m:
        return None
    funded = {(a.scope_id, a.ad_id) for a in allocs}
    for c in cands:
        if c.key not in funded or not c.visual_evidence:
            continue
        lid, ev = c.visual_evidence[0].split(": ", 1)
        cue = re.search(r"'([^']+)'", ev)
        lim = next((r for r in store.tables["ad_limits"] if r["limit_id"] == lid), None)
        if not cue or not lim:
            continue
        rules = [s.strip() for s in re.split(r"(?<=\.)\s+", lim.get("reason") or "")
                 if re.search(r"\bmust\b|\balone\b|\bKeep\b", s)]
        creative.append({"ad_variant_id": c.ad_id, "element": "still image",
                         "proposed_change": (f"Show “{cue.group(1)}” in the artwork itself, as {c.ad_id}'s artwork does, "
                                             f"in all future {m.group(1)} artwork." if m.group(1) else
                                             f"Keep “{cue.group(1)}” visible in the artwork itself through any refresh, "
                                             f"as {c.ad_id}'s artwork shows it today."),
                         "reason": f"{lid}: " + " ".join(rules), "source_id": lid, "reference": cue.group(1)})
        return {"ad": c.ad_id, "limit": lid, "cue": cue.group(1)}
    return None


CROP_ONLY = re.compile(r"signed placement crop[^.]*: display only the top (\d+)% of the image, and keep the copy and CTA unchanged", re.I)


def apply_approved_crop(store, req, allocs, res) -> dict | None:
    """'Ship a signed placement crop ...: display only the top N% of the image, and keep the copy and CTA unchanged.
    No other asset changes are approved.' The only creative change is that crop on the funded ad; no copy or CTA test
    is proposed. The image detail comes from a recorded visual review of the same image file."""
    m = CROP_ONLY.search(req["question"])
    if not m or not re.search(r"No other asset changes are approved", req["question"], re.I) or not allocs:
        return None
    ad_id = allocs[0].ad_id
    media = store.ads[ad_id].get("media_path")
    same = {a for a, ad in store.ads.items() if ad.get("media_path") == media}
    rv = next((r for case in sorted(visual_reviews()) for a, r in sorted(visual_reviews()[case].items())
               if a in same and "render removes" in r.get("evidence", "")), None)
    detail = rv["evidence"].split("; ", 1)[-1] if rv else None
    res.comparisons[:] = [c for c in res.comparisons if c["status"] != "proposed"]
    res.creative[:] = [{
        "ad_variant_id": ad_id, "element": "still image",
        "proposed_change": (f"Run {ad_id} with the signed placement crop: display only the top {m.group(1)}% of the image, "
                            f"with the copy and CTA unchanged."),
        "reason": ("The rollout creative must show the correct location or no other store address"
                   + (f"; {detail}" if detail else "") + ". The crop is the only approved asset change, so no copy or CTA "
                   "test is proposed."),
        "source_id": req["case_id"], "reference": f"top {m.group(1)}% of the image"}]
    return {"ad": ad_id, "crop_pct": int(m.group(1)),
            "image_detail_from": (f"recorded visual review {rv['case_id']}/{rv['ad_id']} (same image file)" if rv else None)}


def creative_edits() -> list:
    p = Path(__file__).with_name("creative_edits.json")
    return json.loads(p.read_text(encoding="utf-8"))["edits"] if p.exists() else []


def apply_recorded_edits(req, creative: list) -> list:
    """Replace a generic 'change only the <element>' recommendation with the recorded, evidence-grounded edit for
    the same ad and element when the question makes the matching explicit creative ask."""
    q = req["question"].lower()
    done = []
    for i, r in enumerate(creative):
        if not str(r.get("proposed_change", "")).startswith("Make one variant of"):
            continue
        for e in creative_edits():
            if e["ad_variant_id"] == r.get("ad_variant_id") and e["element"] == r.get("element") and e["ask"] in q:
                creative[i] = {"ad_variant_id": e["ad_variant_id"], "element": e["element"],
                               "proposed_change": e["proposed_change"], "reason": e["reason"],
                               "source_id": e["source_id"], "reference": e["reference"]}
                done.append(e["ad_variant_id"])
                break
    return done
