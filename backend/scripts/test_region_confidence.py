"""用假依据验证地区置信。不访问飞书、OpenAI 或 SerpAPI。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.judge.country_fingerprint import (  # noqa: E402
    assess_region,
    collect_fingerprint_hits,
    region_fields_if_allowed,
    resolve_country_fingerprints,
    turkish_mark_country,
)

# 域名国家沿用现有后缀表的结果：.tr / .com.tr → Turkey，.de → Germany，.eu → 欧洲。
TR_MARKS = ("veteriner", "türkiye", "medikal", "anestezi")


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def test_phone_and_tr_domain_high():
    html = '<html lang="en"><a href="tel:+90 212 000 00 00">call</a></html>'
    hits = collect_fingerprint_hits(html, "https://vet.com.tr/")
    check("page phone is Turkey", hits["phone"] == "Turkey")
    result = assess_region(hits, domain="Turkey")
    check("phone and .tr choose Turkey", result["chosen"] == "Turkey")
    check("phone and .tr are high", result["confidence"] == "高")


def test_footer_and_meta_are_one_path():
    html = (
        '<html lang="en"><head><meta name="geo.region" content="TR"></head>'
        "<footer>Clinic in Turkey</footer></html>"
    )
    hits = collect_fingerprint_hits(html, "https://example.com/about")
    check("en does not map", hits["lang"] == "")
    check("meta is Turkey", hits["meta"] == "Turkey")
    check("footer is Turkey", hits["footer"] == "Turkey")
    check("no other hard hit", hits["phone"] == "" and hits["path"] == "")
    result = assess_region(hits)
    check("footer and meta choose Turkey", result["chosen"] == "Turkey")
    check("footer and meta stay medium", result["confidence"] == "中")


def test_domain_only_medium():
    result = assess_region(domain="Turkey")
    check("only .tr chooses Turkey", result["chosen"] == "Turkey")
    check("only .tr is medium", result["confidence"] == "中")


def test_lang_only_low():
    hits = collect_fingerprint_hits(
        '<html lang="tr"><body>Clinic</body></html>', "https://example.com/")
    check("lang tr is Turkey", hits["lang"] == "Turkey")
    result = assess_region(hits)
    check("lang tr chooses Turkey", result["chosen"] == "Turkey")
    check("lang tr is low", result["confidence"] == "低")
    check("en-US does not map", collect_fingerprint_hits(
        '<html lang="en-US">', "https://example.com/")["lang"] == "")


def test_turkish_words_only_low():
    hit = turkish_mark_country("Medikal anestezi", TR_MARKS)
    check("turkish words hit Turkey", hit == "Turkey")
    result = assess_region(tr_mark=hit)
    check("turkish words choose Turkey", result["chosen"] == "Turkey")
    check("turkish words are low", result["confidence"] == "低")


def test_no_evidence_none():
    result = assess_region()
    check("no evidence has no country", result["chosen"] == "")
    check("no evidence is none", result["confidence"] == "无")
    europe = assess_region(domain="欧洲")
    check("europe stays europe", europe["chosen"] == "欧洲")
    check("europe is none", europe["confidence"] == "无")


def test_phone_turkey_domain_germany_not_high():
    result = assess_region(lead_phone="Turkey", domain="Germany")
    check("phone still beats domain", result["chosen"] == "Turkey")
    check("other country does not raise confidence", result["confidence"] == "中")


def test_same_path_counts_once():
    result = assess_region(hits={"phone": "Turkey"}, lead_phone="Turkey")
    check("two phones are still medium", result["confidence"] == "中")
    soft = assess_region(hits={"lang": "Turkey", "footer": "Turkey"})
    check("soft evidence does not raise medium", soft["confidence"] == "中")


def test_manual_confirm_not_overwritten():
    fields = region_fields_if_allowed("人工确认", True, "Turkey", "高", True)
    check("manual confirm writes nothing", fields == {})
    kept = region_fields_if_allowed("人工确认", True, "Germany", "中", True)
    check("manual confirm keeps region and confidence", "地区" not in kept and "地区置信" not in kept)


def test_confidence_only_when_collected():
    fields = region_fields_if_allowed("", True, "Turkey", "高", False)
    check("uncollected run skips confidence", fields == {"地区": "Turkey"})
    written = region_fields_if_allowed("无", True, "Turkey", "高", True)
    check("collected run writes confidence", written["地区置信"] == "高" and written["地区"] == "Turkey")


def test_spanish_language_does_not_pick_spain():
    for html in ('<html lang="es"><body>equipo</body></html>', '<html lang="es-ES">'):
        hits = collect_fingerprint_hits(html, "https://example.com/")
        check("es lang writes no country", hits["lang"] == "")
        result = assess_region(hits)
        check("es lang leaves country empty", result["chosen"] == "" and result["confidence"] == "无")
    locale = collect_fingerprint_hits(
        '<html lang="en"><meta property="og:locale" content="es_ES"></html>',
        "https://example.com/")
    check("og locale es-ES writes no country", locale["meta"] == "")
    mx = collect_fingerprint_hits('<html lang="es-MX">', "https://example.com/")
    check("es-MX is still Mexico", mx["lang"] == "Mexico")
    path_hits = collect_fingerprint_hits(
        '<html lang="en">', "https://example.com/contacto")
    check("contacto writes no country", path_hits["path"] == "")
    empty = assess_region(path_hits)
    check("contacto leaves country empty", empty["chosen"] == "" and empty["confidence"] == "无")
    spain = collect_fingerprint_hits(
        '<html lang="es"><footer>Madrid, Spain</footer></html>',
        "https://example.com/contacto")
    check("footer Spain is still Spain", spain["footer"] == "Spain" and spain["lang"] == "" and spain["path"] == "")
    phone = collect_fingerprint_hits(
        '<html lang="es"><a href="tel:+34 91 000 00 00">x</a></html>')
    check("+34 is still Spain", phone["phone"] == "Spain")


def test_fingerprint_order_unchanged():
    html = '<html lang="tr"><a href="tel:+49 30 111 22 33">x</a></html>'
    country, source = resolve_country_fingerprints(html, "https://example.de/")
    check("phone still beats conflicting lang", country == "Germany" and source == "phone")


if __name__ == "__main__":
    test_phone_and_tr_domain_high()
    test_footer_and_meta_are_one_path()
    test_domain_only_medium()
    test_lang_only_low()
    test_turkish_words_only_low()
    test_no_evidence_none()
    test_phone_turkey_domain_germany_not_high()
    test_same_path_counts_once()
    test_manual_confirm_not_overwritten()
    test_confidence_only_when_collected()
    test_spanish_language_does_not_pick_spain()
    test_fingerprint_order_unchanged()
    print("ALL PASS")
