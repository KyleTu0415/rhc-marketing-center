# -*- coding: utf-8 -*-
"""墨西哥市场配置。只读本地文件，不访问网络。"""

import ast
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.judge.config_builder import MARKET_PATH as PREVIEW_MARKET_PATH
from app.judge.country_fingerprint import (
    _calling_country,
    _from_footer,
    _from_lang,
    assess_region,
    collect_fingerprint_hits,
    resolve_country_fingerprints,
)
from app.judge.judge_v30 import Judge
import inspect

from app.judge.markets import (
    SearchMarketError,
    UnknownMarketError,
    configured_market_codes,
    configured_markets,
    domain_rows,
    keyword_rows,
    load_market,
    market_config_view,
    market_path,
    normalize_market_code,
    plan_search_markets,
    planned_search_terms,
    search_params,
    search_selection_key,
    serp_query_params,
    view_market_code,
)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MAIN_PATH = os.path.join(ROOT, "backend", "app", "main.py")

TURKISH_TOKENS = (
    "turkey", "türkiye", "turkiye", "istanbul", "ankara", "izmir",
    "veteriner", "hayvan", "anestezi", "cerrahi",
)
COPIED_LISTS = (
    "brand_domains",
    "china_vendor_domains",
    "directories",
)
KEPT_MX_TERMS = (
    "veterinario máquina de anestesia distribuidor",
    "veterinario máquina de anestesia importador",
    "veterinario equipo de anestesia distribuidor",
    "veterinario sistema de anestesia distribuidor",
    "veterinario monitor distribuidor",
    # round2（2026-12-24）实测新增
    "equipos médicos veterinarios distribuidor",
    "equipamiento veterinario distribuidor",
    "suministros veterinarios distribuidor",
    "material veterinario distribuidor",
    "instrumental veterinario distribuidor",
    "venta de máquinas de anestesia veterinaria",
    "monitor de signos vitales veterinario distribuidor",
    "mesa quirúrgica veterinaria distribuidor",
    "lámpara quirúrgica veterinaria distribuidor",
    "distribuidor de equipo veterinario Monterrey",
    "distribuidor de equipo veterinario Guadalajara",
    "equipo de anestesia para ganado distribuidor",
)
DROPPED_ENGLISH = (
    "Mexico veterinary anesthesia equipment distributor",
    "Mexico anaesthesia equipment supplier",
    "Mexico veterinary anesthesia machine manufacturer",
    "Mexico isoflurane vaporizer",
    "Mexico veterinary anesthesia ventilator",
    "Mexico veterinary gas anesthesia system",
    "Mexico laboratory anesthesia machine",
    "veterinary anesthesia equipment supplier Mexico",
)
MX_ONLY_BLACKLIST = (
    "hergom-medical.com",
    "leonvet.es",
    "albet.es",
    "bbraun-vetcare.es",
    "ideantveterinaria.com",
    "agrovetmarket.com",
    "oxichile.cl",
    "zootecniasl.com",
    # round2（2026-12-24）非墨西哥西语站与海外内容站
    "difarvet.com",
    "disprovef.com",
    "equipamed.net",
    "datavetchile.cl",
    "topmedic.cl",
    "wirevet.cl",
    "laleo.com",
    "allevet.pl",
    "vetgirlontherun.com",
    "tiktok",
)
JUDGE_KEYS = (
    "vet_marker", "device", "accessory", "consumable", "pharma",
    "livestock", "clinic", "platform", "china_overseas",
    "manufacturer_hard", "manufacturer_soft",
)


def _blob(*parts):
    return "\n".join(str(part) for part in parts).casefold()


def test_default_market_is_turkey():
    market = load_market(None)
    params = search_params(market)
    assert market["market"] == "TR"
    assert params["gl"] == "tr"
    assert params["hl"] == "tr"
    assert params["google_domain"] == "google.com.tr"
    assert market_path(None).endswith("tr_market.yaml")
    assert market_path("").endswith("tr_market.yaml")
    assert market_path("未知").endswith("tr_market.yaml")
    planned = planned_search_terms(None)
    assert planned
    assert len(planned) <= 25
    assert any("turkey" in text.casefold() for _source, text in planned)
    fields = serp_query_params("veterinary", params)
    assert fields["gl"] == "tr"
    assert fields["google_domain"] == "google.com.tr"
    assert "api_key" not in fields
    fallback = search_params({"search": {"gl": "mx", "hl": "es"}})
    assert fallback["google_domain"] == "google.com.tr"


def test_mexico_search_plan():
    market = load_market("MX")
    params = search_params(market)
    assert market["market"] == "MX"
    assert market["name"] == "墨西哥"
    assert market["language"] == "es"
    assert market["currency"] == "MXN"
    assert params["gl"] == "mx"
    assert params["hl"] == "es"
    assert params["google_domain"] == "google.com.mx"
    fields = serp_query_params("anestesia veterinaria", params)
    assert fields["gl"] == "mx"
    assert fields["hl"] == "es"
    assert fields["google_domain"] == "google.com.mx"

    turkey = load_market("TR")
    for key in COPIED_LISTS:
        assert market.get(key) == turkey.get(key)
    blacklist = market.get("content_blacklist") or []
    turkey_blacklist = turkey.get("content_blacklist") or []
    assert blacklist[:len(turkey_blacklist)] == turkey_blacklist
    assert blacklist[len(turkey_blacklist):] == list(MX_ONLY_BLACKLIST)
    assert "hergom-medical.com" in blacklist
    assert "hergom-medical.com" not in turkey_blacklist
    assert market.get("local_domains") == [
        "beracahmedica.mx",
        "veteris.mx",
        "catalogomedico.mx",
        "xrgmed.com.mx",
        "laciudadmedica.com",
        "proansa.com.mx",
        "equipamientohospitalario.com.mx",
        # round2（2026-12-24）实测新渠道
        "desego.com",
        "distritovet.com",
        "vetta.com.mx",
        "e-vet.com.mx",
        "invett.com",
        "agrovetmarket.com.mx",
        "petmarkt.com.mx",
        "veterinariamed.com.mx",
        "navetsa.mx",
        "redimedicmexico.com",
        "padisa.mx",
        "eypro.com.mx",
        "blesmed.com.mx",
        "hermed.com.mx",
        "dechra.mx",
        "dinavet.mx",
        "urvet.mx",
        "veterinaria.kabla.mx",
        "elcrisol.com.mx",
        "gestionveterinaria.mx",
    ]
    assert "medikal veteriner" not in (market.get("deprecated_terms") or [])

    terms = market["terms"]
    assert terms["english"] == []
    assert terms["competitor_model"] == []
    assert terms["handwritten"] == []
    assert terms["native"] == list(KEPT_MX_TERMS)
    structure = market["term_structure"]
    assert structure["prefix"] == []
    assert structure["product"] == []
    assert structure["role"] == []
    deprecated = [str(item).casefold() for item in market.get("deprecated_terms") or []]
    for line in DROPPED_ENGLISH:
        assert line.casefold() in deprecated
    for line in KEPT_MX_TERMS:
        assert line.casefold() not in deprecated

    own = _blob(
        terms, structure, market["local_company"], market["judge_keywords"],
    )
    for token in TURKISH_TOKENS:
        assert token not in own

    planned = planned_search_terms("MX")
    texts = [text.casefold() for _source, text in planned]
    assert texts
    assert len(texts) == 17
    assert set(texts) == {line.casefold() for line in KEPT_MX_TERMS}
    joined = "\n".join(texts)
    for token in ("mexico", "am70", "ark7", "mayorista", "proveedor", "concesionario"):
        assert token not in joined
    keywords = market["judge_keywords"]
    assert "local_company" not in keywords
    for key in JUDGE_KEYS:
        assert keywords.get(key)


def test_empty_local_company_does_not_use_turkey():
    market = load_market("MX")
    blank = dict(market)
    blank["local_company"] = {
        "local_suffix": [],
        "origin_marks": [],
        "dept_words": [],
        "china_subdomain": [],
    }
    judge = Judge(market=blank)
    assert judge.local_suffix == ()
    assert judge.origin_marks == ()
    assert judge.dept_words == ()
    assert judge.china_subdomain == ()
    joined = " ".join(
        judge.local_suffix + judge.origin_marks
        + judge.dept_words + judge.china_subdomain
    ).casefold()
    for token in ("istanbul", ".tr", "türkiye", "turkiye", "ankara"):
        assert token not in joined

    loaded = Judge(market_path=market_path("MX"))
    assert loaded.local_suffix == (".mx",)
    marks = " ".join(loaded.origin_marks).casefold()
    assert "+52" in loaded.origin_marks
    assert "méxico" in marks
    assert "istanbul" not in marks
    assert ".tr" not in loaded.local_suffix


def test_preview_stays_on_turkey():
    assert PREVIEW_MARKET_PATH.endswith("tr_market.yaml")


def test_country_marks():
    assert _from_lang('<html lang="es-MX">') == "Mexico"
    assert _from_lang("<html lang='es-mx'>") == "Mexico"
    assert _from_lang('<html lang="es">') == ""
    assert _from_lang('<html lang="es-ES">') == ""
    for html in ('<html lang="es">', '<html lang="es-ES">'):
        bare = assess_region(collect_fingerprint_hits(html, "https://laciudadmedica.com/"))
        assert bare["chosen"] == ""
        assert bare["confidence"] == "无"

    footer = '<html lang="en"><footer>Av. Reforma, Ciudad de México</footer></html>'
    assert _from_footer(footer, whole_if_bare=False) == "Mexico"
    country, source = resolve_country_fingerprints(footer)
    assert country == "Mexico"
    assert source == "footer"

    address = '<html lang="en"><address>México, CDMX</address></html>'
    assert _from_footer(address, whole_if_bare=False) == "Mexico"

    assert _calling_country("+52 55 1234 5678") == "Mexico"
    phone_html = '<html lang="en"><footer>tel:+525512345678</footer></html>'
    country, source = resolve_country_fingerprints(phone_html)
    assert country == "Mexico"
    assert source == "phone"

    contacto_html = '<html lang="es"><body>contacto</body></html>'
    country, source = resolve_country_fingerprints(
        contacto_html, "https://laciudadmedica.com/contacto")
    assert country == ""
    assert source == ""
    contacto = assess_region(collect_fingerprint_hits(
        contacto_html, "https://laciudadmedica.com/contacto"))
    assert contacto["chosen"] == ""
    assert contacto["confidence"] == "无"

    tr_hits = collect_fingerprint_hits(
        '<html lang="tr"><body>Clinic</body></html>', "https://example.com/")
    tr_only = assess_region(tr_hits)
    assert tr_hits["lang"] == "Turkey"
    assert tr_only["chosen"] == "Turkey"
    assert tr_only["confidence"] == "低"

    country_fn = _load_tld_country()
    assert country_fn("https://vet.mx") == "Mexico"
    assert country_fn("https://clinic.com.mx") == "Mexico"
    assert country_fn("https://clinic.com.tr") == "Turkey"


def _function_source(name):
    source = open(MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(name)


def test_search_markets_do_not_fall_back_to_turkey():
    assert normalize_market_code("") == "TR"
    assert normalize_market_code("未知") == "TR"
    for selected in (None, [], "", [""]):
        try:
            plan_search_markets(selected)
        except SearchMarketError as exc:
            assert "土耳其" not in str(exc)
        else:
            raise AssertionError(repr(selected))
    assert plan_search_markets(["MX", "TR"]) == ["TR", "MX"]
    assert search_selection_key(["MX", "TR"]) == "TR,MX"
    assert search_selection_key(["TR"]) == "TR"
    assert search_selection_key(["MX", "TR"]) != search_selection_key(["TR"])
    for selected in (["ZZ"], ["MX", "ZZ"], ["MX", ""]):
        try:
            plan_search_markets(selected)
        except SearchMarketError as exc:
            assert "本次搜索已取消" in str(exc)
        else:
            raise AssertionError(repr(selected))
    codes = configured_market_codes()
    assert codes[:2] == ["TR", "MX"]
    listed = configured_markets()
    assert [item["code"] for item in listed][:2] == ["TR", "MX"]
    assert listed[0]["name"] == "土耳其"
    assert listed[1]["name"] == "墨西哥"
    search_src = _function_source("api_leads_search")
    assert "plan_search_markets" in search_src
    assert "markets_key" in search_src
    assert "normalize_market_code(_search_results_cache" not in search_src
    job_src = _function_source("_run_lead_search_job")
    assert "for code in codes" in job_src
    assert "market_codes" in job_src
    store_src = _function_source("_store_searched_leads")
    assert "prior_leads" in store_src
    assert "market_code=market_code" in store_src


def test_market_config_view_reads_the_selected_file():
    mexico = market_config_view("MX")
    planned = [text for _source, text in planned_search_terms("MX")]
    shown = [row["词条"] for row in mexico["search_terms"]]
    assert set(shown) == set(planned)
    assert {text.casefold() for text in shown} == {line.casefold() for line in KEPT_MX_TERMS}
    assert len(shown) == 17
    assert {row["词类"] for row in mexico["search_terms"]} == {"本地词"}
    for row in mexico["search_terms"]:
        assert row["启用"] is True
    joined = "\n".join(text.casefold() for text in shown)
    for token in ("mexico", "am70", "ark7"):
        assert token not in joined

    raw = load_market("MX")
    keyword_text = {row["词条"] for row in mexico["keywords"]}
    assert "veteriner" not in keyword_text
    assert "anestezi" not in keyword_text
    assert "anestesia" in keyword_text
    by_class = {}
    for row in mexico["keywords"]:
        by_class.setdefault(row["词类"], []).append(row["词条"])
    assert by_class["兽医标记"] == list(raw["judge_keywords"]["vet_marker"])
    assert by_class["设备"] == [" ".join(str(word).split()) for word in raw["judge_keywords"]["device"]]
    empty = keyword_rows({"device": [], "vet_marker": ["anestesia"]})
    assert [row["词条"] for row in empty] == ["anestesia"]
    assert keyword_rows({"device": [], "clinic": []}) == []
    turkey_device = set(load_market("TR")["judge_keywords"]["device"])
    assert "anestezi" in turkey_device
    assert "anestezi" not in {row["词条"] for row in keyword_rows({"device": []})}

    domains = [row["域名"] for row in mexico["domains"]]
    assert domains[:len(raw["local_domains"])] == raw["local_domains"]
    assert "hergom-medical.com" in domains
    assert "medicalequipment-msl.com" not in domains
    assert domain_rows({
        "local_domains": [],
        "brand_domains": [],
        "content_blacklist": [],
        "directories": [],
        "china_vendor_domains": ["medicalequipment-msl.com"],
    }) == []

    turkey = market_config_view(None)
    assert turkey["code"] == "TR"
    assert turkey["name"] == "土耳其"
    assert 1 <= len(turkey["search_terms"]) <= 25
    assert market_config_view("")["code"] == "TR"
    assert market_config_view("土耳其")["code"] == "TR"
    assert [item["code"] for item in mexico["markets"]][:2] == ["TR", "MX"]
    for code in ("ZZ", "未知", "西班牙"):
        try:
            market_config_view(code)
        except UnknownMarketError as exc:
            assert str(exc) == "无法识别的市场"
        else:
            raise AssertionError(code)
    assert view_market_code(None) == "TR"
    assert "normalize_market_code" not in inspect.getsource(view_market_code)
    assert "normalize_market_code" not in inspect.getsource(market_config_view)
    api_src = _function_source("api_judge_market_config")
    assert "market_config_view" in api_src
    assert "normalize_market_code" not in api_src
    assert "fetch_judge_config" not in api_src
    assert "build_market_config" in _function_source("judge_preview")


def test_scheduled_search_omits_market_list():
    source = open(MAIN_PATH, encoding="utf-8").read()
    tree = ast.parse(source)
    fn = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_scheduled_leads_search":
            fn = node
    assert fn is not None
    found = False
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
        if name != "to_thread":
            continue
        assert node.args and isinstance(node.args[0], ast.Name)
        assert node.args[0].id == "_run_lead_search"
        assert len(node.args) == 2
        assert isinstance(node.args[1], ast.Constant) and node.args[1].value == 30
        assert node.keywords == []
        found = True
    assert found


def _load_tld_country():
    """只取出 main.py 里的后缀表和识别函数，不导入 main。"""
    tree = ast.parse(open(MAIN_PATH, encoding="utf-8").read())
    picked = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if "_TLD_COUNTRY_MAP" in names:
                picked.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name == "_country_from_tld":
            picked.append(node)
    assert len(picked) == 2
    namespace = {"re": re}
    module = ast.Module(body=picked, type_ignores=[])
    exec(compile(module, "<tld>", "exec"), namespace)
    return namespace["_country_from_tld"]


if __name__ == "__main__":
    test_default_market_is_turkey()
    test_mexico_search_plan()
    test_empty_local_company_does_not_use_turkey()
    test_preview_stays_on_turkey()
    test_country_marks()
    test_search_markets_do_not_fall_back_to_turkey()
    test_market_config_view_reads_the_selected_file()
    test_scheduled_search_omits_market_list()
    print("ok")
