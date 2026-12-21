"""认领后自动搜集的写回规则。不访问 OpenAI、飞书、IMAP 或官网。"""

import ast
from pathlib import Path

MAIN_PATH = Path(__file__).resolve().parents[1] / "app" / "main.py"


def _main_function(name):
    source = MAIN_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(name)


def check(name, ok):
    if not ok:
        raise SystemExit("FAIL " + name)
    print("PASS", name)


def main():
    claim = _main_function("_run_claim_enrich")
    contacts = _main_function("_claim_enrich_contacts")
    update = _main_function("_claim_contact_update")
    auto = _main_function("_auto_enrich_one")
    check("claim-fetches-full-site", "contact_only=False" in contacts)
    check("claim-no-early-email-return", "联系邮箱" not in contacts or "return True" not in contacts)
    check("claim-writes-email-phone-linkedin", all(key in update for key in ("联系邮箱", "电话", "LinkedIn")))
    check("claim-keeps-existing", "existing_email" in update and "existing_phone" in update and "existing_linkedin" in update)
    check("claim-skips-decision-maker", 'update["决策人"]' not in update and 'update["决策人"]' not in contacts)
    mock_block = claim.split("CLAIM_ENRICH_MOCK", 1)[-1].split("fields = _load_lead_fields", 1)[0]
    check("claim-mock-skips-decision-maker", "Mock Buyer" not in mock_block and '"决策人"' not in mock_block)
    check("claim-keeps-email-on-fail", "补搜失败" in claim and "existing_email" in claim)
    check("claim-uses-new-path", "_claim_enrich_contacts" in claim and "_auto_enrich_one" not in claim)
    check("manual-auto-path-unchanged", "contact_only=True" in auto and 'fields.get("联系邮箱")' in auto)
    print("ALL PASS")


if __name__ == "__main__":
    main()
