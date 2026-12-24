"""Unit tests for the kitchen voice command interpreter (Phase 2).

Pure in-memory menus; no database, no network.
Run: .\\.venv\\Scripts\\python.exe -m pytest tests/test_kitchen_commands.py -q
"""
import asyncio
import inspect
import statistics
import time

import pytest

from app.services import kitchen_commands as kc
from app.services.kitchen_commands import RestaurantContext, interpret_kitchen_command as interpret


def item(i, name, dept="Main Course", available=True):
    return {"id": i, "name": name, "department": dept, "available": available}


MENU_A = [
    item(80, "Chicken Souo", "Soup"),          # real menu typo; alias configured for slug 'pari'
    item(85, "Tomato Soup", "Soup"),
    item(97, "Paneer Tikka"),
    item(84, "Paneer Chilly", "Starters"),
    item(105, "Paneer Butter Masala"),
    item(70, "Medu wada", "Breakfast"),
    item(113, "Mac n Cheese"),
    item(87, "Lollypop", "Starters"),
    item(123, "Duck Adobo", available=False),
    item(124, "Yaki Onigiri with Grilled Tofu & Pineapple", "Grill"),
    item(200, "Chicken 65", "Starters"),
    item(301, "Biryani Half"),
    item(302, "Biryani Full"),
    item(303, "Dal Makhani (Half)"),
    item(304, "Kadai Paneer"),
    item(305, "Kadai Paneer - Half"),
    item(400, "Tea", "Breakfast"),
    item(401, "Tea", "Bar"),
    item(73, "Sheera", "Breakfast"),
    item(119, "Gosht Pulao"),
    item(108, "Bombay Tawa Pulao"),
    item(82, "Pahadi Kabab", "Tandoor"),
]
A = RestaurantContext(id=1, slug="pari", menu_items=MENU_A)
B = RestaurantContext(id=2, slug="other", menu_items=[item(900, "Chicken Soup", "Soup"), item(901, "Veg Biryani")])
C = RestaurantContext(id=3, slug="third", menu_items=[item(990, "Chicken Souo", "Soup")])
IDS_A = {m["id"] for m in MENU_A}


def ok(text, ctx=A, dept=None):
    r = interpret(text, ctx, dept)
    assert r["status"] == "VALID", (text, r)
    return r


def bad(text, status, reason, ctx=A, dept=None):
    r = interpret(text, ctx, dept)
    assert (r["status"], r["reason"]) == (status, reason), (text, r)
    assert r["dishId"] is None
    assert r["message"] and "_" not in r["message"]          # staff-friendly text
    return r


# ── Spec examples (English, Hindi-English, Marathi-English, word order) ─────

@pytest.mark.parametrize("text,qty,action", [
    ("2 Chicken Soup ready", 2, "MARK_READY"),
    ("Chicken Soup 2 ready", 2, "MARK_READY"),
    ("Ready 2 Chicken Soup", 2, "MARK_READY"),
    ("Do Chicken Soup ready", 2, "MARK_READY"),
    ("Chicken Soup do ban gaye", 2, "MARK_READY"),
    ("Two Chicken Soup start", 2, "START_PREPARING"),
    ("Chicken Soup do chalu karo", 2, "START_PREPARING"),
    ("Don Chicken Soup tayar", 2, "MARK_READY"),
    # Forms seen from gpt-transcribe in Phase 1 testing
    ("Two chicken soup ready.", 2, "MARK_READY"),
    ("Chicken soup, do ban gaye.", 2, "MARK_READY"),
    ("Dawn chicken soup tayar.", 2, "MARK_READY"),
    ("Daan chicken soup tayar.", 2, "MARK_READY"),
    ("दान चिकन सूप तैयार।", 2, "MARK_READY"),
    ("चिकन सूप दो बन गए।", 2, "MARK_READY"),
    ("२ चिकन सूप तैयार", 2, "MARK_READY"),
    # More phrasing
    ("teen chicken soup shuru karo", 3, "START_PREPARING"),
    ("chicken soup char tayaar ho gaye", 4, "MARK_READY"),
    ("paanch chicken soup tayar zala", 5, "MARK_READY"),
    ("don chicken soup chalu zala", 2, "START_PREPARING"),
    ("2 chicken soup shuru ho gaya", 2, "START_PREPARING"),
    ("banana shuru karo 2 chicken soup", 2, "START_PREPARING"),
    ("chicken soup do chalu kar do", 2, "START_PREPARING"),
    ("bhai 2 plate chicken soup ready please", 2, "MARK_READY"),
    ("mark 2 chicken soup as ready", 2, "MARK_READY"),
    ("2 chicken soup preparing", 2, "START_PREPARING"),
])
def test_spec_examples(text, qty, action):
    r = ok(text)
    assert (r["dishId"], r["dishName"], r["quantity"], r["action"]) == (80, "Chicken Souo", qty, action)
    assert r["source"] == "rules"


def test_structure():
    r = ok("2 Tomato Soup ready")
    for key in ("dishId", "dishName", "quantity", "portion", "action", "status", "reason",
                "message", "department", "matchType", "interpretMs", "source"):
        assert key in r
    assert (r["dishId"], r["portion"], r["department"], r["matchType"]) == (85, None, "Soup", "exact")


# ── Menu-aware matching ────────────────────────────────────────────────────

def test_similar_names_are_not_mixed_up():
    assert ok("2 tomato soup ready")["dishId"] == 85
    assert ok("2 paneer tikka ready")["dishId"] == 97
    assert ok("2 paneer chilly ready")["dishId"] == 84
    assert ok("2 paneer butter masala start")["dishId"] == 105


def test_controlled_fuzzy_spelling():
    assert ok("2 chicken shoup ready")["dishId"] == 80
    assert ok("2 medu vada ready")["dishId"] == 70
    assert ok("teen lollipop chalu kar do")["dishId"] == 87
    assert ok("do mac and cheese tayar")["dishId"] == 113


def test_different_first_sound_is_not_fuzzy_matched():
    bad("2 potato soup start", "INVALID", "DISH_NOT_FOUND")


def test_short_name_only_when_unique():
    r = ok("ek onigiri ready")
    assert (r["dishId"], r["matchType"]) == (124, "partial")
    r = bad("2 paneer ready", "AMBIGUOUS", "DISH_AMBIGUOUS")
    assert set(r["candidates"]) <= {"Paneer Tikka", "Paneer Chilly", "Paneer Butter Masala", "Kadai Paneer"}
    assert len(r["candidates"]) >= 2
    bad("soup 2 ready", "AMBIGUOUS", "DISH_AMBIGUOUS")
    bad("2 chicken ready", "AMBIGUOUS", "DISH_AMBIGUOUS")


def test_short_name_plus_unknown_word_is_rejected():
    bad("2 prawn onigiri ready", "INVALID", "DISH_NOT_FOUND")


def test_unknown_dish():
    bad("2 pizza ready", "INVALID", "DISH_NOT_FOUND")           # not "Pulao"/"Pahadi"
    bad("2 xyz abc tayar", "INVALID", "DISH_NOT_FOUND")


def test_one_word_dishes_need_exact_or_same_sound():
    bad("2 tamatar shorba ready", "INVALID", "DISH_NOT_FOUND")  # was wrongly "Sheera"
    bad("2 shorba ready", "INVALID", "DISH_NOT_FOUND")
    assert ok("2 sheera ready")["dishId"] == 73
    assert ok("2 sheeraa ready")["dishId"] == 73                # same sound


def test_spelling_fix_rejected_when_other_words_unexplained():
    assert ok("2 chicken shoup ready")["dishId"] == 80
    assert ok("2 gosht pulav ready")["dishId"] == 119
    bad("2 mutton gosht pulav ready", "INVALID", "DISH_NOT_FOUND")


def test_unavailable_dish_is_never_matched():
    bad("Duck adobo 2 ready", "INVALID", "DISH_UNAVAILABLE")


def test_digits_inside_dish_name():
    r = ok("2 chicken 65 ready")
    assert (r["dishId"], r["quantity"]) == (200, 2)
    assert ok("Chicken 65 3 start")["quantity"] == 3
    bad("chicken 65 ready", "AMBIGUOUS", "QUANTITY_REQUIRED")


def test_duplicate_names_need_department():
    bad("2 tea ready", "AMBIGUOUS", "DISH_AMBIGUOUS")
    assert ok("2 tea ready", dept="Bar")["dishId"] == 401
    assert ok("2 tea ready", dept="breakfast")["dishId"] == 400


def test_valid_ids_always_come_from_the_menu():
    for text in ["2 chicken soup ready", "2 half biryani ready", "2 tea ready", "ek onigiri ready",
                 "2 chicken 65 ready", "2 full kadai paneer ready"]:
        r = interpret(text, A, "Bar" if "tea" in text else None)
        if r["status"] == "VALID":
            assert r["dishId"] in IDS_A


# ── Department context ─────────────────────────────────────────────────────

def test_department_filters_candidates():
    r = ok("2 chicken ready", dept="Soup")            # only one chicken dish in Soup
    assert (r["dishId"], r["department"]) == (80, "Soup")
    bad("2 paneer tikka ready", "INVALID", "DISH_NOT_IN_DEPARTMENT", dept="Soup")
    assert ok("2 paneer ready", dept="Starters")["dishId"] == 84


# ── Cross-restaurant isolation ─────────────────────────────────────────────

def test_restaurants_are_isolated():
    assert ok("2 chicken soup ready", ctx=A)["dishId"] == 80
    assert ok("2 chicken soup ready", ctx=B)["dishId"] == 900
    bad("2 tomato soup ready", "INVALID", "DISH_NOT_FOUND", ctx=B)
    bad("2 paneer tikka ready", "INVALID", "DISH_NOT_FOUND", ctx=B)


def test_aliases_apply_only_to_their_restaurant():
    assert ok("चिकन सूप दो तैयार", ctx=A)["dishId"] == 80                 # alias for slug 'pari'
    bad("चिकन सूप दो तैयार", "INVALID", "DISH_NOT_FOUND", ctx=C)         # same menu name, no alias
    assert ok("2 chicken soup ready", ctx=C)["dishId"] == 990             # Latin still fuzzy-matches


# ── Half / Full portions ───────────────────────────────────────────────────

def test_portions():
    r = ok("2 half biryani ready")
    assert (r["dishId"], r["portion"], r["dishName"]) == (301, "HALF", "Biryani Half")
    r = ok("full biryani 3 start")
    assert (r["dishId"], r["portion"], r["action"]) == (302, "FULL", "START_PREPARING")
    assert ok("do aadha biryani tayar")["dishId"] == 301
    assert ok("don ardha biryani tayar zala")["dishId"] == 301
    assert ok("दो हाफ बिरयानी तैयार")["dishId"] == 301
    assert ok("2 poora biryani ready")["dishId"] == 302


def test_portion_required_when_both_exist():
    r = bad("2 biryani ready", "AMBIGUOUS", "PORTION_REQUIRED")
    assert r["message"] == "Please specify Half or Full."
    bad("2 kadai paneer ready", "AMBIGUOUS", "PORTION_REQUIRED")


def test_single_portion_uses_menu_definition():
    r = ok("2 dal makhani ready")
    assert (r["dishId"], r["portion"]) == (303, "HALF")      # only a Half exists on the menu
    r = ok("Full chicken soup 2 start")
    assert (r["dishId"], r["portion"]) == (80, None)         # one portion; not relabelled FULL
    assert ok("2 chicken soup ready")["portion"] is None     # FULL never assumed


def test_portion_mismatch_and_conflicts():
    bad("2 full dal makhani ready", "INVALID", "PORTION_NOT_AVAILABLE")
    bad("2 half chicken soup ready", "INVALID", "PORTION_NOT_AVAILABLE")
    bad("2 half full biryani ready", "AMBIGUOUS", "CONFLICTING_PORTIONS")


def test_unlabeled_plus_half_variant():
    assert ok("2 half kadai paneer ready")["dishId"] == 305
    r = ok("2 full kadai paneer ready")
    assert (r["dishId"], r["portion"]) == (304, None)


def test_half_quantity_is_not_converted():
    r = ok("4 half biryani ready")
    assert (r["quantity"], r["portion"], r["dishId"]) == (4, "HALF", 301)


# ── Quantities ─────────────────────────────────────────────────────────────

def test_missing_quantity_is_not_assumed():
    bad("chicken soup ready", "AMBIGUOUS", "QUANTITY_REQUIRED")
    bad("Chicken soup bhi ban gaye.", "AMBIGUOUS", "QUANTITY_REQUIRED")


def test_invalid_quantities():
    bad("0 chicken soup ready", "INVALID", "INVALID_QUANTITY")
    bad("2.5 chicken soup ready", "INVALID", "INVALID_QUANTITY")
    bad("1/2 chicken soup ready", "INVALID", "INVALID_QUANTITY")
    bad("500 chicken soup ready", "INVALID", "QUANTITY_TOO_LARGE")
    bad("2 3 chicken soup ready", "AMBIGUOUS", "MULTIPLE_QUANTITIES")


def test_repeated_same_quantity_is_fine():
    assert ok("two 2 chicken soup ready")["quantity"] == 2


@pytest.mark.parametrize("word,val", [("one", 1), ("ek", 1), ("ekta", 1), ("two", 2), ("do", 2), ("don", 2),
                                      ("three", 3), ("teen", 3), ("tin", 3), ("four", 4), ("char", 4),
                                      ("chaar", 4), ("five", 5), ("paanch", 5), ("pach", 5), ("das", 10)])
def test_quantity_words(word, val):
    assert ok(f"{word} tomato soup ready")["quantity"] == val


# ── Actions ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["2 chicken soup served", "2 chicken soup cancel", "cancel 2 chicken soup",
                                  "2 chicken soup delete", "2 chicken soup bill", "2 chicken soup ready nahi",
                                  "2 chicken soup not ready", "add 2 chicken soup", "chicken soup 2 hatao"])
def test_unsupported_actions(text):
    bad(text, "UNSUPPORTED", "UNSUPPORTED_ACTION")


def test_missing_or_conflicting_action():
    bad("2 chicken soup", "INVALID", "ACTION_REQUIRED")
    bad("2 chicken soup start ready", "AMBIGUOUS", "CONFLICTING_ACTIONS")


# ── Multiple commands ──────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "2 chicken soup and 3 tomato soup ready",
    "2 chicken soup aur tomato soup ready",
    "chicken soup 2 ready tomato soup 2 ready",
    "2 chicken soup aani 2 lollypop tayar",
    "2 chicken soup and fries ready",
    "2 chicken soup ready and 3 start",
])
def test_multiple_commands_unsupported(text):
    bad(text, "UNSUPPORTED", "MULTIPLE_COMMANDS")


def test_connector_inside_dish_name_is_fine():
    assert ok("ek yaki onigiri with grilled tofu and pineapple ready")["dishId"] == 124


# ── Input edge cases ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["", "   ", "!!!", "...", None])
def test_empty(text):
    bad(text, "INVALID", "EMPTY_TRANSCRIPT")


def test_special_characters():
    assert ok("2× Chicken-Soup!!! ready :)")["dishId"] == 80
    assert ok('"2" <Chicken Soup> ready?')["dishId"] == 80


def test_large_transcripts():
    bad("chicken soup " * 20 + "2 ready", "UNSUPPORTED", "TOO_LONG")
    bad(" ".join(["a"] * 30), "UNSUPPORTED", "TOO_LONG")


# ── Safety, caching, performance ───────────────────────────────────────────

def test_interpreter_has_no_data_access():
    src = inspect.getsource(kc)
    for forbidden in ("sqlalchemy", "app.db", "repository", "AsyncSession", "realtime", "UPDATE ", "INSERT "):
        assert forbidden not in src, forbidden


def test_index_cache_follows_menu_list():
    ctx = RestaurantContext(id=77, slug=None, menu_items=[item(1, "Tomato Soup")])
    ok("2 tomato soup ready", ctx=ctx)
    idx1 = kc._INDEX_CACHE[77][2]
    ok("2 tomato soup ready", ctx=ctx)
    assert kc._INDEX_CACHE[77][2] is idx1                 # same menu list -> reused
    # Menu edit: repo cache returns a new list -> index rebuilt.
    ctx2 = RestaurantContext(id=77, slug=None, menu_items=[item(1, "Tomato Soup", available=False)])
    bad("2 tomato soup ready", "INVALID", "DISH_UNAVAILABLE", ctx=ctx2)
    assert kc._INDEX_CACHE[77][2] is not idx1


def test_latency():
    phrases = ["2 Chicken Soup ready", "Chicken Soup do ban gaye", "दान चिकन सूप तैयार।", "2 paneer ready",
               "2 half biryani ready", "2 pizza ready", "2 chicken soup and 3 tomato soup ready"]
    interpret(phrases[0], A)                              # warm index
    samples = []
    for _ in range(200):
        for p in phrases:
            t0 = time.perf_counter()
            interpret(p, A)
            samples.append((time.perf_counter() - t0) * 1000)
    samples.sort()
    p95 = samples[int(len(samples) * 0.95)]
    print(f"\ninterpret p50={statistics.median(samples):.3f}ms p95={p95:.3f}ms n={len(samples)}")
    assert p95 < 20


# ── Optional AI fallback (mocked; never calls the network here) ────────────

def run(coro):
    return asyncio.run(coro)


def test_ai_disabled_by_default(monkeypatch):
    called = []
    async def fake(t, c):
        called.append(1); return 85
    monkeypatch.setattr(kc, "_ai_pick_dish", fake)
    r = run(kc.interpret_kitchen_command_async("2 tamatar shorba ready", A, ai_enabled=False))
    assert r["reason"] == "DISH_NOT_FOUND" and not called


def test_ai_can_only_pick_a_dish(monkeypatch):
    async def fake(t, c):
        assert all(set(x) == {"id", "name"} for x in c)
        assert 123 not in {x["id"] for x in c}          # unavailable dish never offered
        return 85
    monkeypatch.setattr(kc, "_ai_pick_dish", fake)
    r = run(kc.interpret_kitchen_command_async("2 tamatar shorba ready", A, ai_enabled=True))
    assert (r["status"], r["source"], r["dishId"], r["quantity"], r["action"]) == ("VALID", "ai", 85, 2, "MARK_READY")


def test_ai_invented_id_is_rejected(monkeypatch):
    async def fake(t, c):
        return 99999
    monkeypatch.setattr(kc, "_ai_pick_dish", fake)
    r = run(kc.interpret_kitchen_command_async("2 tamatar shorba ready", A, ai_enabled=True))
    assert (r["status"], r["reason"], r["source"]) == ("INVALID", "DISH_NOT_FOUND", "rules")


def test_ai_result_still_validated_by_rules(monkeypatch):
    picks = {}
    async def fake(t, c):
        return picks["id"]
    monkeypatch.setattr(kc, "_ai_pick_dish", fake)
    # AI names the Full biryani, but the cook said "half": the portion comes
    # from the rules, so the Half item is resolved.
    picks["id"] = 302
    r = run(kc.interpret_kitchen_command_async("2 half handi chawal ready", A, ai_enabled=True))
    assert (r["status"], r["source"], r["dishId"], r["portion"]) == ("VALID", "ai", 301, "HALF")
    # AI picks a dish with no half portion -> rules reject, original answer kept.
    picks["id"] = 80
    r = run(kc.interpret_kitchen_command_async("2 half handi chawal ready", A, ai_enabled=True))
    assert (r["status"], r["reason"], r["source"]) == ("INVALID", "DISH_NOT_FOUND", "rules")


def test_ai_not_called_for_valid_or_missing_quantity(monkeypatch):
    called = []
    async def fake(t, c):
        called.append(t); return 85
    monkeypatch.setattr(kc, "_ai_pick_dish", fake)
    run(kc.interpret_kitchen_command_async("2 tomato soup ready", A, ai_enabled=True))
    run(kc.interpret_kitchen_command_async("tamatar shorba ready", A, ai_enabled=True))   # no quantity
    run(kc.interpret_kitchen_command_async("2 tamatar shorba", A, ai_enabled=True))       # no action
    run(kc.interpret_kitchen_command_async("2 chicken soup cancel", A, ai_enabled=True))  # unsupported
    assert called == []


def test_ai_errors_fall_back_to_rules(monkeypatch):
    async def boom(t, c):
        raise RuntimeError("network down")
    monkeypatch.setattr(kc, "_ai_pick_dish", boom)
    r = run(kc.interpret_kitchen_command_async("2 tamatar shorba ready", A, ai_enabled=True))
    assert r["reason"] == "DISH_NOT_FOUND"
