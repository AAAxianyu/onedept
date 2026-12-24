import pytest

from onedept.safety import safety


def test_fingerprint_frozen():
    frozen = safety.frozen_fingerprint()
    assert frozen, "词表未冻结（缺 lexicon.sha256）"
    assert safety.fingerprint() == frozen


@pytest.mark.parametrize("text,hit", [
    ("电柜里有焦糊味", True),
    ("差点夹到手", True),
    ("小王差点儿被卷进去", True),
    ("光栅失灵了，手伸进去还在动", True),
    ("热油喷到脸上了", True),
    ("有人触电了", True),
    ("没有人受伤，就是机器停了", False),
    ("人没受伤", False),
    ("液压管爆了，油喷出来了", False),
    ("机械手夹不住", False),
    ("光栅报警停机", False),
    ("焊接冒烟有点大", False),
    ("急停复位不了", False),
    ("压力上不去", False),
])
def test_cases(text, hit):
    assert safety.check(text).hit is hit


def test_negation_does_not_cross_clause():
    assert safety.check("没事，就是有人受伤了").hit is True


def test_ticket_requires_high_when_safety_hit(db, fac):
    from onedept.timeline import store
    with pytest.raises(store.ValidationFailed):
        store.create_ticket(db, equipment="IM-01", component=None, fault_category=None, symptom="x", stopped=None,
                            urgency="medium", safety={"hit": True, "terms": ["受伤"]}, reported_at="2027-01-05T10:00:00+08:00",
                            reporter="OP01", text="x", clues=[], extraction={}, source="manual", synthetic=True, fac=fac)
