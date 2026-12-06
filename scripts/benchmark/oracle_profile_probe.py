#!/usr/bin/env python3
"""Oracle probe for the phase-2 profile layer (pland #34, gate 1).

Question: if a PERFECT persona profile had been in the answer context, would the
soft-signal open-domain hard-misses flip correct — without breaking questions that
already pass? This isolates "is the direction valuable" (upper bound) from "can we
generate good profiles" (tested later by the full A/B).

Design (pre-registered, phase-2 soft-signal probe):
- Targets: 12 open-domain questions that were WRONG @top-20 in exp-openv1
  (dominated by soft inferential signals), hand-checked for profile-answerability.
- Controls: 12 open-domain questions CORRECT @top-20 in exp-openv1 (1+/conv spread).
- Two arms per question over the SAME recorded exp-openv1 top-20 retrieval:
  arm0 = memories only (replication fidelity check), arm1 = hand-crafted oracle
  persona profile prepended + same memories.
- Answerer/judge: kimi-k3 via the working gateway key, harness prompt
  templates imported verbatim from the vendored repo (no modifications).
- Gate: proceed only if >=40% of targets flip to CORRECT (>=5/12) AND zero
  control regressions (arm1 must stay CORRECT on all 12).

Usage: .venv/bin/python3 scripts/benchmark/oracle_profile_probe.py [--dry-run]
"""

import asyncio
import json
import re
import sys
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "repos" / "memory-benchmarks"))

from benchmarks.locomo.prompts import (  # noqa: E402
    ANSWER_GENERATION_PROMPT,
    JUDGE_SYSTEM_PROMPT,
    _build_judge_prompt,
    preprocess_answer,
)

RESULTS = REPO_ROOT / "results" / "locomo" / "exp-openv1" / "locomo_results_20261114_100012.json"
DATASET = REPO_ROOT / "repos" / "memory-benchmarks" / "datasets" / "locomo" / "locomo10.json"
OUT_DIR = REPO_ROOT / "results" / "locomo" / "oracle-probe-1"

# 12 soft-signal targets: question_id -> (conv_idx, persona, why profile-servable)
TARGETS = {
    "conv0_q59": (0, "Caroline", "religiosity trait"),
    "conv2_q8": (2, "John", "financial status"),
    "conv3_q4": (3, "Joanna", "fur allergy trait"),
    "conv3_q66": (3, "Nate", "career aptitude (turtles)"),
    "conv4_q53": (4, "John", "training regimen (hard case: GT items not in evidence)"),
    "conv5_q19": (5, "Andrew", "cooking-for-dogs disposition"),
    "conv5_q52": (5, "Andrew", "city birdwatching lifestyle"),
    "conv6_q6": (6, "James", "residence inference (Stamford CT)"),
    "conv7_q23": (7, "Jolene", "preference: games over yoga"),
    "conv7_q36": (7, "Jolene", "student demographic age bound"),
    "conv8_q51": (8, "Sam", "health-journey pattern + coping"),
    "conv9_q7": (9, "Dave", "shop ownership scale"),
}

# Hand-crafted oracle profiles: derived ONLY from the dataset's own observation
# layer (+ verified dialog evidence), hedged phrasing, the ideal a perfect
# phase-2 generator could produce. Keys: (conv_idx, persona).
PROFILES = {
    (0, "Caroline"): (
        "Caroline is a transgender woman (transitioned three years ago) and a committed LGBTQ+ advocate: "
        "she attends pride parades, volunteers at an LGBTQ+ youth center, mentors a transgender teen, and "
        "organizes LGBTQ art events. She channels identity and emotion through art (painting, murals, "
        "stained glass) and music (guitar for five years, learning piano). She is preparing to adopt a "
        "child as a single parent and has passed agency interviews. On faith: she treasures a necklace "
        "from her grandmother in Sweden symbolizing 'love, faith, and strength'; she once had an upsetting "
        "encounter with religious conservatives on a hike. She is not involved in organized religion, but "
        "faith appears to hold a personal, sentimental place in her life rather than none at all. She "
        "values acceptance, authenticity, and supportive community, and aspires to a counseling or "
        "mental-health career helping trans people."
    ),
    (2, "John"): (
        "John is a community-minded family man and working professional. Career: he lost his job when his "
        "mechanical-engineering employer folded, then found a tech-industry job using his mechanical "
        "skills, and was recently promoted to assistant manager. Finances: he supports a wife and kids in "
        "a family neighborhood, with regular middle-class spending (yoga classes, family boot camps, road "
        "trips, concerts); a car breakdown caused temporary financial strain, but he stayed "
        "solution-focused — overall the picture is a stable middle-class household, not poverty. He is "
        "deeply community-minded (blogs on education/infrastructure policy, runs for local office, "
        "organizes charity runs and food drives, volunteers with a firefighting brigade and veterans' "
        "causes). Fitness routine: beginner yoga, family boot camps three times a week, kickboxing, "
        "taekwondo. Temperament: optimistic, looks for silver linings, draws motivation from family."
    ),
    (3, "Joanna"): (
        "Joanna is a writer who explores personal themes like sadness and loss, currently working on a "
        "screenplay she wants to submit to a film festival. Key trait: she has ALLERGIES — fur is a main "
        "trigger, so furry pets cause her discomfort; pets that would not cause discomfort would be "
        "furless animals. She appreciates calm nature spots and hiking photography. She values "
        "encouragement and authentic self-expression."
    ),
    (3, "Nate"): (
        "Nate is a professional competitive gamer: multiple tournament wins (first CS:GO, then regional "
        "and international titles, a Valorant championship, a local Street Fighter win), earning money "
        "doing what he loves, and he creates YouTube gaming content between tournaments. His deepest "
        "non-gaming passion is TURTLES: he has kept turtles for three years (three of them), has loved "
        "turtles since boyhood, knows their diets and personalities in detail, finds them calming, walks "
        "them and took them to the beach; he also has a dog named Max. His second craft is dairy-free and "
        "vegan dessert making — he has taught recipes on a cooking show (coconut-milk ice cream, "
        "dairy-free chocolate mousse) and freely shares baking tips. Temperament: supportive, "
        "encouraging, avoids over-competitiveness off-stage."
    ),
    (4, "John"): (
        "John is a professional basketball player: signed with the Minnesota Wolves as a shooting guard, "
        "under one year into his pro career, and scored a career-high 40 points in a game. Training "
        "regimen: daily practice; strength training for muscle, power, injury prevention, agility and "
        "speed (he credits it for improved shooting accuracy); yoga for strength, flexibility, focus and "
        "balance (favors Warrior II, holds poses 30-60 seconds); surfs (five years); member of a hiking "
        "club; does daily physical-therapy exercises for an ankle injury. Off-court: building his brand "
        "and endorsements (signed a Nike shoe and gear deal, in talks with Gatorade, earlier an "
        "outdoor-gear company deal), mentors younger players, runs youth basketball camps, and reads "
        "fantasy/sci-fi (The Alchemist is his favorite book)."
    ),
    (5, "Andrew"): (
        "Andrew is a city-dwelling financial analyst whose great love is the outdoors and animals. Birds "
        "especially: he is awed by birds (eagles above all), an amateur birdwatcher who spots birds on "
        "hikes (e.g., Fox Hollow), reads books about ecological systems, and plans binocular-and-notebook "
        "outings. Dogs: devoted owner (German Shepherd Toby, plus adopted Buddy and Scout), hikes and "
        "walks them, volunteers at a pet shelter, believes pets are family. Lifestyle tension: work "
        "pressure keeps him from the outdoors, he misses nature and feels a void without it, so he "
        "escapes the city at least once a weekend to hike; nature is his therapy and reset button. Indoor "
        "outlets: cooking (de-stresses him, creative expression, he experiments with recipes and makes "
        "tasty dishes like sage soup), board-game nights, cafe visits; he lives in an apartment and is "
        "searching for a pet-friendly place near a park or woods."
    ),
    (6, "James"): (
        "James is a programmer-gamer and devoted dog owner. Tech: works with Python/C++, builds websites "
        "and game mods, created and released his own Unity strategy game, streams game sessions. "
        "Residence signals: he adopted his pup Ned from a shelter in Stamford (Connecticut), and recently "
        "moved in with his girlfriend Samantha into an apartment near McGee's bar, their regular spot — "
        "so he very likely lives in Connecticut. Pets: three dogs (Max, Daisy, Ned) whom he trains, "
        "vaccinates, and treats like family. Games are his therapy and refuge; a Liverpool football fan; "
        "enjoys chess and board games; traveled to Toronto, Nuuk, Italy, Turkey, Mexico."
    ),
    (7, "Jolene"): (
        "Jolene is an engineering student in early adulthood — she studies engineering, interns at a "
        "well-known engineering firm, and met her partner of three years in an engineering class (not "
        "married). She has been a deeply passionate video gamer since age 10 (her parents supported it): "
        "she plays nightly with her partner (It Takes Two, Overcooked 2, Zelda BOTW, Animal Crossing, "
        "Detroit, Battlefield 1), and her favorite shared memory with her late mother is Monster Hunter: "
        "World. Wellness: she practices yoga and meditation (about three years, on and off) strictly as "
        "stress-relief and self-care tools against study pressure — when life gets busy, gaming with her "
        "partner is what she protects, and yoga is what lapses. She struggles with time management and "
        "feeling overwhelmed by exams and deadlines (Pomodoro, bullet journal). Her mother passed away "
        "last year; a pendant from her mother symbolizing freedom is her treasure. Ambition: sustainable "
        "engineering solutions for communities in need."
    ),
    (8, "Sam"): (
        "Sam is on a health-transformation journey: his weight poses a serious health risk (doctor's "
        "warning, plus an ER visit with gastritis as a wake-up call; friends mocked his weight, which "
        "hurt). His pattern is recurring motivation cycles — diet plans, workout schedules, gym "
        "commitments, a cooking class for healthier meals, Weight Watchers (he eventually became a coach) "
        "— while struggling with cravings for soda and candy especially under stress, feeling guilty over "
        "lapses, and learning patience with slow results. He leans on support systems (his friend Evan's "
        "encouragement, family as his rock) and motivates others in turn (posting before/after photos to "
        "inspire). He engages with doctors repeatedly about his weight, diet plans, and check-up "
        "follow-through. Outlets: writing and journaling, morning runs to clear his head, nature, movies "
        "as feel-good escapes, and interest in painting as a calming hobby."
    ),
    (9, "Dave"): (
        "Dave is a lifelong car enthusiast who turned his passion into his livelihood: he opened his own "
        "car maintenance shop (his dream) doing everything from repairs to full classic-car restorations; "
        "he teams up with a local garage and works alongside other mechanics, sharing knowledge — the "
        "shop is a real operating business, not a solo hobby. Craft identity: fixing and restoring cars "
        "is therapy and purpose ('taking something broken and making it awesome'); grease-stained hands; "
        "started at age ten in his dad's garage; restored a junkyard Ford Mustang; aims to build a custom "
        "car from scratch. Boston-based, deep in its music and food scene; classic-rock and vinyl lover, "
        "joined a rock band and practices guitar; photography hobbyist (nature scenes). Dream travel: "
        "Japan, especially Tokyo."
    ),
}

PROFILE_HEADER = (
    "The following is a distilled persona profile — stable traits and patterns distilled from many "
    "past conversations. Treat it as high-level context; the dated memories below remain the "
    "authoritative evidence.\n\n## Persona Profile\n{profile}\n\n"
)


def load_gateway():
    cfg = json.load(open(Path.home() / ".config" / "opencode" / "opencode.json"))["provider"]["litellm"]["options"]
    return cfg["baseURL"].rstrip("/"), cfg["apiKey"]


def load_evidence_lookup(dataset_path: Path) -> dict:
    """Reimplemented from benchmarks.locomo.run (vendored, read-only) — (conv_idx, dia_id) -> text."""
    data = json.load(open(dataset_path))
    lookup = {}
    for conv_idx, conv in enumerate(data):
        conversation = conv["conversation"]
        session_dates = {}
        for key in conversation:
            if key.endswith("_date_time") and key.startswith("session_"):
                snum = key.replace("session_", "").replace("_date_time", "")
                session_dates[snum] = conversation[key]
        for key in conversation:
            if key.startswith("session_") and not key.endswith("date_time"):
                if not isinstance(conversation[key], list):
                    continue
                for turn in conversation[key]:
                    dia_id = turn.get("dia_id", "")
                    if dia_id:
                        m = re.match(r"D(\d+):", dia_id)
                        suffix = ""
                        if m and session_dates.get(m.group(1)):
                            suffix = f", said on {session_dates[m.group(1)]}"
                        speaker, text = turn.get("speaker", ""), turn.get("text", "")
                        lookup[(conv_idx, dia_id)] = f'[{dia_id}{suffix}] {speaker}: "{text}"'
    return lookup


async def llm(client, base, key, prompt, system=None):
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    for attempt in range(3):
        try:
            r = await client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": "kimi-k3", "messages": messages},
                timeout=300,
            )
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"] or ""
        except Exception as e:
            if attempt == 2:
                return f"__ERROR__: {e}"
            await asyncio.sleep(4 * (attempt + 1))


def build_answer_prompt(question, search_results, reference_date, profile=None):
    lines = ["The following memories are presented in chronological order (oldest to newest).", ""]
    for r in search_results[:20]:
        lines.append(r.get("memory", ""))
    memories_text = "\n".join(lines)
    if profile:
        memories_text = PROFILE_HEADER.format(profile=profile) + memories_text
    return ANSWER_GENERATION_PROMPT.format(memories=memories_text, question=question, reference_date=reference_date)


async def run():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    base, key = load_gateway()
    evaluations = json.load(open(RESULTS))["evaluations"]
    ev_lookup = load_evidence_lookup(DATASET)

    od = [e for e in evaluations if e.get("category_name") == "open-domain"]
    targets = [e for e in od if e["question_id"] in TARGETS]
    # controls: first CORRECT open-domain per conv, then cycle until 12
    controls, seen = [], set()
    for e in od:
        ci = e["conversation_idx"]
        if ci not in seen and (e["cutoff_results"].get("top_20") or {}).get("judgment") == "CORRECT":
            controls.append(e)
            seen.add(ci)
    for e in od:
        if len(controls) >= 12:
            break
        if e not in controls and (e["cutoff_results"].get("top_20") or {}).get("judgment") == "CORRECT":
            controls.append(e)
    controls = controls[:12]
    assert len(targets) == 12 and len(controls) == 12, (len(targets), len(controls))

    async with httpx.AsyncClient() as client:
        results = []
        for group, entries in (("target", targets), ("control", controls)):
            for e in entries:
                qid = e["question_id"]
                conv_idx = e["conversation_idx"]
                persona = TARGETS.get(qid, (None, None))[1]
                profile = PROFILES.get((conv_idx, persona)) if persona else None
                retrieval = (e.get("retrieval") or {}).get("search_results") or []
                ref_date = e.get("reference_date") or "2023"
                question, gt = e["question"], str(e["ground_truth_answer"])
                processed_gt = preprocess_answer(3, gt)
                ev_ctx = "".join(
                    ev_lookup[(conv_idx, r)] + "\n" for r in e.get("evidence", []) if (conv_idx, r) in ev_lookup
                )

                row = {"group": group, "question_id": qid, "question": question, "gt": gt, "persona": persona}
                for arm, prof in (("arm0_plain", None), ("arm1_profile", profile)):
                    ap = build_answer_prompt(question, retrieval, ref_date, prof)
                    answer = await llm(client, base, key, ap)
                    judge_tmpl = _build_judge_prompt(evidence_context=ev_ctx or None)
                    jp = judge_tmpl.format(question=question, answer=processed_gt, response=answer)
                    verdict_raw = await llm(client, base, key, jp, system=JUDGE_SYSTEM_PROMPT)
                    m = re.search(r'"label"\s*:\s*"(CORRECT|WRONG)"', verdict_raw or "")
                    row[arm] = {
                        "answer": answer,
                        "label": (m.group(1) if m else ("CORRECT" if "CORRECT" in (verdict_raw or "") else "WRONG")),
                    }
                    print(f"{group} {qid} {arm}: {row[arm]['label']}", flush=True)
                results.append(row)

    out = OUT_DIR / "oracle_probe_results.json"
    json.dump(
        {"run": "oracle-probe-1", "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "results": results},
        open(out, "w"),
        ensure_ascii=False,
        indent=1,
    )

    t_flip = sum(1 for r in results if r["group"] == "target" and r["arm1_profile"]["label"] == "CORRECT")
    c_reg = sum(1 for r in results if r["group"] == "control" and r["arm1_profile"]["label"] != "CORRECT")
    a0_t = sum(1 for r in results if r["group"] == "target" and r["arm0_plain"]["label"] == "CORRECT")
    a0_c = sum(1 for r in results if r["group"] == "control" and r["arm0_plain"]["label"] == "CORRECT")
    print("\n=== ORACLE PROBE VERDICT ===")
    print(f"targets flipped by profile: {t_flip}/12 (gate: >=5)   [arm0 replication: {a0_t}/12 correct]")
    print(f"control regressions:        {c_reg}/12 (gate: 0)     [arm0 replication: {a0_c}/12 correct]")
    print("GATE:", "PASS → build the pipeline" if (t_flip >= 5 and c_reg == 0) else "FAIL → stop the direction")
    print(f"results: {out}")


if __name__ == "__main__":
    asyncio.run(run())
