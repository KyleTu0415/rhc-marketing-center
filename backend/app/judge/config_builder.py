# -*- coding: utf-8 -*-
"""从飞书配置表构建判型所需的 market 配置。

只读两张表：判型词表、域名名单。
其余市场参数继续用 tr_market.yaml。飞书读失败时整份退回 yaml。
"""

import os
import yaml

JUDGE_DIR = os.path.dirname(os.path.abspath(__file__))
MARKET_PATH = os.path.join(JUDGE_DIR, 'tr_market.yaml')

# 判型词表的「词类」到 judge_keywords 键名的映射
WORD_CLASS_MAP = {
    '兽医标记': 'vet_marker',
    '设备': 'device',
    '配件': 'accessory',
    '耗材': 'consumable',
    '药品': 'pharma',
    '畜牧': 'livestock',
    '诊所': 'clinic',
    '平台': 'platform',
    '中国海外': 'china_overseas',
    '制造商': 'manufacturer',
}

# 域名名单的「名单类型」到 market 键名的映射
DOMAIN_TYPE_MAP = {
    '本地域名': 'local_domains',
    '品牌域名': 'brand_domains',
    '内容黑名单': 'content_blacklist',
    '目录站': 'directories',
}


def build_market_config():
    """构建完整的 market 配置。

    先用 tr_market.yaml 打底，再用飞书的判型词表、域名名单覆盖。
    fetch_judge_market_tables() 只返回这两张表。
    """
    market = yaml.safe_load(open(MARKET_PATH, encoding='utf-8'))
    try:
        from app.business import fetch_judge_market_tables
        config = fetch_judge_market_tables()
    except Exception as e:
        print(f"[judge] 飞书配置读取失败，改用 tr_market.yaml: {e}")
        return market
    if not isinstance(config, dict):
        return market

    kw = {v: [] for v in WORD_CLASS_MAP.values()}
    for row in config.get('判型词表') or []:
        if not row.get('启用'):
            continue
        key = WORD_CLASS_MAP.get((row.get('词类') or '').strip())
        word = (row.get('词条') or '').strip()
        if key and word:
            kw[key].append(word)
    # 判型词表整份替换 judge_keywords。local_company 不在词类映射里，留在 yaml 打底上。
    market['judge_keywords'] = kw

    lists = {v: [] for v in DOMAIN_TYPE_MAP.values()}
    for row in config.get('域名名单') or []:
        if not row.get('启用'):
            continue
        key = DOMAIN_TYPE_MAP.get((row.get('名单类型') or '').strip())
        dom = (row.get('域名') or '').strip()
        if key and dom:
            lists[key].append(dom)
    market.update(lists)

    return market
