#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V3.1 判型模块。

输入一家公司的官网页面，输出三档判定与角色。

跟 taxonomy_v12.py 的区别：
  V1.2  两步走，先贴 24 种用途标签，再查表得等级，5 个等级
  V3.0  一步走，直接看官网有没有兽用医疗设备，3 档判定
  V3.1  域名类型看页面内容；首页设备证据加耗材压制

规则来源：
  判据内容、角色定义                 rules.yaml（与本文件同目录）
  关键词、域名名单、市场参数         tr_market.yaml，或由调用方传入的 market

判定顺序固定，不能反：
  0 中国厂商名单  命中中国厂商域名 → 中国厂商海外站、不相关，不往下走
  1 能不能看      官网打不开 → 待确认，不往下走
  2 是不是同行    中国厂商海外站前缀 → 待确认，不往下走
  3 是不是渠道    目录站、内容站、政府教育协会、平台 → 不相关，不往下走
  4 有没有设备    进产品分类页找兽用医疗设备 → 直接相关／不相关

第 4 步内部还要分先后：
  4.1 先排除明显不是设备商的角色，药品、耗材、畜牧、医疗机构、平台
  4.2 再看设备，产品页有证据算强证据，只有首页算弱证据
  4.3 设备证据只在首页时判待确认，因为首页标题、简介、代理品牌墙不算

用法：
  from app.judge.judge_v30 import Judge
  j = Judge()
  r = j.judge({'domain': 'ela.vet', 'pages': [...]})
"""

import os
import re

import yaml

JUDGE_VERSION = 'V3.1'
JUDGE_DIR = os.path.dirname(os.path.abspath(__file__))
MARKET_PATH = os.path.join(JUDGE_DIR, 'tr_market.yaml')
RULES_PATH = os.path.join(JUDGE_DIR, 'rules.yaml')
SNAPSHOT_PATH = os.path.join(JUDGE_DIR, 'pages_v30.json')

# 政府、教育、协会域名的兜底后缀。市场 judge_keywords 没有 gov_suffix 时用这些。
DEFAULT_GOV_SUFFIX = ('.gov', '.edu', '.org', '.mil')

# 这些字样出现在页面里，说明抓到的是反爬拦截页或登录页，不是真实内容
BAD_MARK = ('plesk', 'just a moment', 'attention required', '403 forbidden',
            'access denied', 'login_up', 'read operation timed out',
            'enable javascript and cookies', 'cf-browser-verification')

# 兽医相关链接特征，用来识别兽医产品分类页
VET_LINK = ('veteriner', 'veterinary', 'hayvan', 'vet-', '/vet/', '-vet', 'evcil')

# 少于这个字数，视为没抓到有效内容
MIN_TEXT = 200

# 中国厂商自建的外贸站。配置读不到时用这份兜底。
# 实际匹配是配置 china_vendor_domains 和这份常量的并集。
CHINA_MANUFACTURER_HOSTS = (
    "medicalequipment-msl.com",
    "goleadultrasound.com",
)


def tr_lower(s):
    """土耳其语安全小写。

    土耳其语里 İ 的小写是 i，I 的小写是 ı，Python 默认 lower() 会出错。
    """
    if not s:
        return ''
    return s.replace('İ', 'i').replace('I', 'ı').lower()


def norm(s):
    """压空白，方便关键词匹配"""
    return re.sub(r'\s+', ' ', tr_lower(s or '')).strip()


def _configured_china_vendors(market_path=None):
    """从 tr_market.yaml 读 china_vendor_domains。读失败返回空列表。"""
    path = market_path or MARKET_PATH
    try:
        market = yaml.safe_load(open(path, encoding='utf-8')) or {}
    except Exception:
        return []
    return list(market.get('china_vendor_domains') or [])


def china_vendor_marks(extra=None):
    """配置名单和常量的并集。配置没读到时，常量仍在。"""
    marks = []
    seen = set()
    for raw in list(CHINA_MANUFACTURER_HOSTS) + list(extra or []):
        mark = norm(raw)
        if mark and mark not in seen:
            seen.add(mark)
            marks.append(mark)
    return marks


def is_china_manufacturer_host(host, extra=None):
    """主机名等于名单项，或以 .名单项 结尾。www 和端口先去掉。

    extra 不传时读配置。传了就用传入的名单，再和常量取并集。
    """
    host = norm(host or "").split(":")[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False
    if extra is None:
        extra = _configured_china_vendors()
    return any(host == mark or host.endswith("." + mark)
               for mark in china_vendor_marks(extra))


# 角色标识 → 角色名 的兜底映射（飞书「判型角色」表读不到时用，值=2026-12-28 迁移时的线上角色名）。
# 角色名事实源是飞书判型角色表，「角色标识」列是稳定键：改角色名不改标识。
# 判型输出、main.py 判型回写与系统排除共用 _role_maps() 这一份合成，表里改名全系统跟随。
_ROLE_NAME_FALLBACK = {
    'vet_device_dealer': '兽用设备经销商',
    'vet_device_manufacturer': '兽用设备制造商',
    'non_vet_device': '非兽用设备商',
    'material_consumable': '物资与耗材商',
    'pharma': '药品商',
    'medical_institution': '医疗机构',
    'platform_directory': '平台与目录站',
    'china_overseas': '中国厂商海外站',
    'unidentifiable': '无法辨析',
    'china_peer': '中国同行',
    'overseas_peer': '境外同行',
    'overseas_vendor_site': '境外厂商站',
    # 代码本地角色（判型角色表没有这两行）：名字固定，不跟表走
    'non_target': '非目标站点',
    'duplicate': '重复记录',
}

# 角色标识 → 判定 的兜底映射（值=2026-12-28 迁移时的线上行为）。
# 运行时判定事实源：飞书判型角色表，本常量仅兜底。
_ROLE_VERDICT_FALLBACK = {
    'vet_device_dealer': '直接相关',
    'vet_device_manufacturer': '直接相关',
    'non_vet_device': '不相关',
    'material_consumable': '不相关',
    'pharma': '不相关',
    'medical_institution': '不相关',
    'platform_directory': '不相关',
    # 线上表实值=不相关（人工名单命中档）。注意：子域前缀推断档在代码里固定待确认，不走表
    'china_overseas': '不相关',
    'unidentifiable': '待确认',
    'china_peer': '不相关',
    'overseas_peer': '不相关',
    'overseas_vendor_site': '待确认',
}


def _role_maps():
    """从飞书「判型角色」表合成 角色标识→角色名 / 角色标识→判定；读不到退兜底常量。

    只在 Judge 构造时调用一次（判型过程不碰飞书）。
    走 business.judge_config 的 20 秒表缓存，与配置中心页面看的是同一份数据。
    「启用」为否的行不进表——判型分支查不到时走代码内默认判定。
    角色标识列是稳定键：表里改角色名后，判型输出、回写、系统排除自动跟随。
    """
    names = dict(_ROLE_NAME_FALLBACK)
    verdicts = dict(_ROLE_VERDICT_FALLBACK)
    try:
        from app.business import fetch_judge_config
        cfg = fetch_judge_config()
        for row in cfg.get('判型角色') or []:
            key = str(row.get('角色标识') or '').strip()
            name = str(row.get('角色名') or '').strip()
            verdict = str(row.get('判定') or '').strip()
            if row.get('启用') is False:
                continue
            if key and name:
                names[key] = name
            if key and verdict in ('直接相关', '待确认', '不相关'):
                verdicts[key] = verdict
    except Exception as e:  # 飞书挂/表结构异常：兜底，判型照跑
        print('[judge] 判型角色表读取失败，角色名与判定用兜底映射: %s' % e)
        return dict(_ROLE_NAME_FALLBACK), dict(_ROLE_VERDICT_FALLBACK)
    return names, verdicts


def role_name(key):
    """角色标识→当前角色名（判型角色表 ∪ 兜底）。main.py 回写与排除共用。"""
    return _role_maps()[0].get(key, key)


def role_verdict(key):
    """角色标识→当前判定（判型角色表 ∪ 兜底）。main.py 人工名单路径与判型引擎同源。"""
    return _role_maps()[1][key]


def role_is(key, role):
    """按角色标识识别角色名：当前表名或兜底名任一命中即真（改名过渡期历史名仍认得）。"""
    if not role:
        return False
    return role == _role_maps()[0].get(key) or role == _ROLE_NAME_FALLBACK.get(key)


class Judge:
    def __init__(self, market=None, market_path=MARKET_PATH, rules_path=RULES_PATH):
        """market 传了就用传进来的，没传就读 tr_market.yaml。

        传进来的 market 结构跟 yaml 一致，由 config_builder 从飞书表构建。
        规则定义固定读 rules.yaml，不从飞书覆盖。
        判定映射（角色名→判定）从飞书判型角色表合成，读不到退兜底常量。
        """
        if market is None:
            market = yaml.safe_load(open(market_path, encoding='utf-8'))
        self.market = market
        self.rules = yaml.safe_load(open(rules_path, encoding='utf-8'))
        self.role_names, self.role_verdicts = _role_maps()  # 标识→角色名 / 标识→判定，飞书判型角色表合成
        self.kw = self.market.get('judge_keywords') or {}

        self.dirs = [norm(x) for x in self.market.get('directories', [])]
        self.content = [norm(x) for x in self.market.get('content_blacklist', [])]
        self.brands = [norm(x) for x in self.market.get('brand_domains', [])]
        self.local = [norm(x) for x in self.market.get('local_domains', [])]
        self.china_vendor = [norm(x) for x in self.market.get('china_vendor_domains', [])]

        self.gov_suffix = tuple(self.kw.get('gov_suffix') or DEFAULT_GOV_SUFFIX)
        # 本地公司证据在 market.local_company，不在 judge_keywords。
        # 飞书判型词表会整份替换 judge_keywords；这里的列表为空就表示当前市场没有这项证据。
        local_company = self.market.get('local_company') or {}
        self.local_suffix = tuple(local_company.get('local_suffix') or ())
        self.origin_marks = tuple(local_company.get('origin_marks') or ())
        self.dept_words = tuple(local_company.get('dept_words') or ())
        self.china_subdomain = tuple(local_company.get('china_subdomain') or ())

    # ---------- 域名类型：6 步，前一步命中即停 ----------
    def domain_type(self, dom, text=''):
        d = norm(dom)
        if any(x in d for x in self.dirs):
            return '目录站'
        if any(x in d for x in self.content):
            return '内容站'
        if (d.endswith(self.gov_suffix) or '.edu.' in d or '.gov.' in d
                or '.org.' in d or d.endswith('.org')):
            return '政府/教育/协会'
        if d.endswith(self.local_suffix) or any(d == x or d.endswith('.' + x) for x in self.local):
            return '本地'
        # 域名不是本地域名后缀，但页面有本地痕迹时按本地公司处理。
        # 中国厂商子域前缀除外，仍然走中国厂商海外站。
        if (text and not self.foreign_origin(d, text)
                and not any(d.startswith(x) for x in self.china_subdomain)):
            return '本地'
        if any(x in d for x in self.brands):
            return '厂商/品牌'
        return '境外其他'

    # ---------- 关键词统计 ----------
    def foreign_origin(self, dom, text):
        """域名不带本地域名后缀，页面也没有本地痕迹，判为疑似境外厂商站。

        后缀和痕迹都来自当前市场的 local_company。列表为空就表示没有这项证据。
        """
        if self.local_suffix and norm(dom).endswith(self.local_suffix):
            return False
        t = norm(text)
        return not any(m in t for m in self.origin_marks)

    @staticmethod
    def manufacturer_role(hard_n, soft_n):
        """制造商三段判定，只决定角色标签，不影响三档结论

        硬词只有真有厂才会写，命中就判制造商。
        泛词谁都能写，硬词没中但泛词多，判制造商并标证据偏弱。
        都不满足判经销商。
        """
        if hard_n >= 1:
            return 'vet_device_manufacturer', ''
        if soft_n >= 3:
            return 'vet_device_manufacturer', '生产证据偏弱，可能贴牌'
        return 'vet_device_dealer', ''

    @staticmethod
    def count(text, words):
        """返回命中的词与总次数
        四个字母及以下的短词用词边界匹配，避免 ct 命中 product、mri 命中其他词
        长词用子串匹配，土耳其语是黏着语，anestezi 在 anestezisi 里也算命中
        """
        t = norm(text)
        hits = []
        n = 0
        for w in words:
            wl = norm(w)
            if not wl:
                continue
            if len(wl) <= 4:
                pat = r'(?<![a-z0-9])' + re.escape(wl) + r'(?![a-z0-9])'
                c = len(re.findall(pat, t))
            else:
                c = t.count(wl)
            if c:
                hits.append(wl)
                n += c
        return hits, n

    @staticmethod
    def count_device(text, dev_words, acc_words, dept_words=()):
        """数设备词，排除后面紧跟配件词的命中
        Anestezi Cihazı Aksesuarları 是麻醉机配件，不是麻醉机
        Endoskopi Aletleri 是内窥镜器械，不是内窥镜
        """
        t = norm(text)
        acc = [norm(a) for a in (acc_words or []) if norm(a)]
        hits = []
        n = 0
        for w in dev_words:
            wl = norm(w)
            if not wl:
                continue
            if len(wl) <= 4:
                pat = r'(?<![a-z0-9])' + re.escape(wl) + r'(?![a-z0-9])'
                pos = [m.start() for m in re.finditer(pat, t)]
            else:
                pos = []
                start = 0
                while True:
                    i = t.find(wl, start)
                    if i < 0:
                        break
                    pos.append(i)
                    start = i + len(wl)
            real = 0
            for i in pos:
                tail = t[i + len(wl): i + len(wl) + 40]
                if any(a in tail for a in acc):
                    continue
                # 后接科室词说明是术式名不是设备本体
                # laparoskopik cerrahi 是腹腔镜外科，laparoskop 才是腹腔镜
                if any(d in tail[:22] for d in dept_words):
                    continue
                real += 1
            if real:
                hits.append(wl)
                n += real
        return hits, n

    def hits_in_pages_device(self, pages, dev_words, acc_words):
        """只在指定页面里数设备词，带配件排除"""
        all_hits = set()
        total = 0
        for p in pages:
            body = (p.get('title') or '') + ' ' + (p.get('meta') or '') + ' ' + (p.get('text') or '')
            h, n = self.count_device(body, dev_words, acc_words, self.dept_words)
            if n:
                all_hits.update(h)
                total += n
        return all_hits, total

    def hits_in_pages(self, pages, words):
        """只在指定页面里找词，返回 (命中词集合, 次数, 来源层级)"""
        all_hits = set()
        total = 0
        src = ''
        for p in pages:
            body = (p.get('title') or '') + ' ' + (p.get('meta') or '') + ' ' + (p.get('text') or '')
            h, n = self.count(body, words)
            if n:
                all_hits.update(h)
                total += n
                if not src or p.get('level') == 'product':
                    src = p.get('level') or ''
        return all_hits, total, src

    @staticmethod
    def page_text(pages):
        return ' '.join(((p.get('title') or '') + ' ' + (p.get('meta') or '') + ' '
                         + (p.get('text') or '')) for p in pages)

    # ---------- 主流程 ----------
    def judge(self, rec):
        dom = (rec.get('domain') or '').strip()
        pages = rec.get('pages') or []
        readable = [p for p in pages if (p.get('text') or '').strip()]
        all_text = self.page_text(readable)
        out = {
            'domain': dom,
            'domain_type': self.domain_type(dom, all_text),
            'role': self.role_names['unidentifiable'],
            'verdict': '待确认',
            'step': 1,
            'evidence': '',
            'evidence_source': 'none',
            'hits': {},
        }

        # 域名未提供或不是有效域名
        if not dom or '.' not in dom or not re.match(r'^[a-z0-9.\-]+$', norm(dom)):
            out['evidence'] = '域名未提供'
            return out

        # ---------- 第 0 步：中国厂商域名名单 ----------
        # 名单里的站是中国厂商外贸站。不打开页面，也不走后面的设备词。
        # 配置 china_vendor_domains 和常量取并集，配置读不到时常量仍生效。
        if is_china_manufacturer_host(dom, self.china_vendor):
            out.update({
                'role': self.role_names['china_overseas'], 'verdict': self.role_verdicts['china_overseas'], 'step': 0,
                'evidence': '中国厂商外贸站',
                'evidence_source': 'domain',
            })
            return out

        # ---------- 前置过滤：渠道类看域名就能判，不需要打开官网 ----------
        # 规则第 3 步「是不是渠道」的域名部分，提到最前面执行
        # 目录站、内容站、政府教育协会的官网打不打开都不影响结论
        if out['domain_type'] in ('目录站', '内容站', '政府/教育/协会'):
            out.update({
                'role': self.role_names['platform_directory'], 'verdict': self.role_verdicts['platform_directory'], 'step': 3,
                'evidence': '域名类型为%s，不需要看官网内容' % out['domain_type'],
                'evidence_source': 'domain',
            })
            return out

        # ---------- 第 1 步：能不能看 ----------
        t = norm(all_text)
        script_chars = sum(int(p.get('script_chars') or 0) for p in pages)
        # 正文还不到 500 字，脚本已经过万，看到的是壳，真实内容在 JS 里。
        # 不能往下判成不相关。
        if len(t) < 500 and script_chars > 10000:
            out['evidence'] = '需浏览器渲染，未抓取：正文 %d 字，script %.1f 万字' % (
                len(t), script_chars / 10000.0)
            return out
        if len(t) < MIN_TEXT:
            out['evidence'] = '官网打不开、内容为空或域名过期（有效正文 %d 字）' % len(t)
            return out
        for b in BAD_MARK:
            if b in t:
                out.update({'evidence': '抓到的是反爬拦截页或登录页，不是真实官网内容',
                            'evidence_source': 'home'})
                return out

        home = [p for p in readable if p.get('level') == 'home']
        prod = [p for p in readable if p.get('level') == 'product']

        # 角色判定看标题：首页标题、首页描述、所有产品页标题
        # 正文前几百字是导航栏，看不出主营；产品页标题就是产品分类名，最干净
        head_text = ' '.join(
            [(p.get('title') or '') + ' ' + (p.get('meta') or '') for p in home]
            + [(p.get('title') or '') for p in prod]
        )
        # 没有产品页时，退到首页正文前 600 字
        if not prod:
            head_text += ' ' + ' '.join((p.get('text') or '')[:600] for p in home)

        # ---------- 第 2 步：是不是同行 ----------
        # 中国厂商给土耳其市场做的机器翻译站，看域名前缀，不看页面里的中文
        d = norm(dom)
        china_dom = any(d.startswith(s) or ('.' + s) in d for s in self.china_subdomain)
        china_hits, china_n = self.count(all_text, self.kw.get('china_overseas') or [])
        if china_dom:
            # 子域前缀是推断性证据（机器翻译站），历史语义=待确认（留人工复核），不跟表走
            out.update({
                'role': self.role_names['china_overseas'], 'verdict': '待确认', 'step': 2,
                'evidence': '域名 %s 带海外市场前缀，是中国厂商自建站' % dom,
                'evidence_source': 'home',
                'hits': {'china': china_n},
            })
            return out

        # ---------- 第 4 步：有没有兽用设备 ----------
        # 角色判定用标题和开头一段，反映这家说自己是干什么的
        # 设备证据用全文加产品页，反映实际在卖什么
        acc_words = self.kw.get('accessory') or []
        dev_hits, dev_n = self.count_device(
            all_text, self.kw.get('device') or [], acc_words, self.dept_words)
        vet_hits, vet_n = self.count(all_text, self.kw.get('vet_marker') or [])

        _, h_dev_n = self.count(head_text, self.kw.get('device') or [])
        co_hits, co_n = self.count(head_text, self.kw.get('consumable') or [])
        ph_hits, ph_n = self.count(head_text, self.kw.get('pharma') or [])
        li_hits, li_n = self.count(head_text, self.kw.get('livestock') or [])
        cl_hits, cl_n = self.count(head_text, self.kw.get('clinic') or [])
        plat_hits, plat_n = self.count(head_text, self.kw.get('platform') or [])
        man_hard_hits, man_hard_n = self.count(all_text, self.kw.get('manufacturer_hard') or [])
        man_soft_hits, man_soft_n = self.count(all_text, self.kw.get('manufacturer_soft') or [])

        # 产品页里的设备证据，比首页强
        if prod:
            p_dev_hits, p_dev_n = self.hits_in_pages_device(prod, self.kw.get('device') or [], acc_words)
        else:
            p_dev_hits, p_dev_n = set(), 0

        # 兽医产品页：链接或标题带 veteriner 的产品页，规则第 4 步要的就是这一页
        vet_prod = [p for p in prod
                    if any(k in norm((p.get('url') or '') + ' ' + (p.get('title') or ''))
                           for k in VET_LINK)]
        if vet_prod:
            vp_hits, vp_n = self.hits_in_pages_device(vet_prod, self.kw.get('device') or [], acc_words)
            vp_title = ' / '.join([(p.get('title') or '')[:40] for p in vet_prod[:2]])
        else:
            vp_hits, vp_n, vp_title = set(), 0, ''

        out['hits'] = {
            'device': sorted(dev_hits)[:10], 'device_n': dev_n,
            'device_head_n': h_dev_n,
            'device_product_n': p_dev_n,
            'device_vetpage_n': vp_n,
            'vet': sorted(vet_hits)[:10], 'vet_n': vet_n,
            'consumable_n': co_n, 'pharma_n': ph_n, 'livestock_n': li_n,
            'clinic_n': cl_n, 'platform_n': plat_n,
            'manufacturer_hard_n': man_hard_n, 'manufacturer_soft_n': man_soft_n,
            'manufacturer_n': man_hard_n + man_soft_n,
        }

        # 疑似境外厂商站：卖兽用设备，但域名没有本地域名后缀，页面也没有本地痕迹
        # 中国厂商自建的海外站多属此类，判待确认让销售核实，避免把竞争对手当客户
        foreign = self.foreign_origin(dom, all_text)

        def direct(role_, ev, src, note=''):
            if note:
                ev = ev + '；' + note
            if foreign:
                out.update({
                    'role': self.role_names['overseas_vendor_site'], 'verdict': self.role_verdicts['overseas_vendor_site'], 'step': 4,
                    'evidence': ev + '；页面无土耳其本地信息，疑似境外厂商自建站',
                    'evidence_source': src,
                })
            else:
                out.update({
                    'role': self.role_names[role_], 'verdict': '直接相关', 'step': 4,
                    'evidence': ev, 'evidence_source': src,
                })
            return out

        # 4.1 先排除明显不是设备商的角色
        #     判据是开头这一段里，这一类词明显压过设备词，说明主营不是设备
        def dominant(n):
            # 这一类词在开头密集出现，同时设备证据很弱，才判主营不是设备
            # 第二种情况：器械或耗材词是设备词的三倍以上，说明这家卖的是刀剪钳针
            return n >= 3 and (dev_n < 5 or n >= dev_n * 3)

        # 平台特征在导航栏里，要用全文判
        f_plat_hits, f_plat_n = self.count(all_text, self.kw.get('platform') or [])
        if f_plat_n >= 2:
            out.update({
                'role': self.role_names['platform_directory'], 'verdict': self.role_verdicts['platform_directory'], 'step': 4,
                'evidence': '平台特征词命中 %d 次：%s'
                            % (f_plat_n, '、'.join(sorted(f_plat_hits)[:5])),
                'evidence_source': 'home',
            })
            return out

        # 医疗机构看标题：自己是诊所还是卖设备的，标题第一眼就能分出来
        f_cl_hits, f_cl_n = self.count(head_text, self.kw.get('clinic') or [])
        if f_cl_n >= 1:
            out.update({
                'role': self.role_names['medical_institution'], 'verdict': self.role_verdicts['medical_institution'], 'step': 4,
                'evidence': '标题与分类名显示是诊疗机构：%s'
                            % '、'.join(sorted(f_cl_hits)[:5]),
                'evidence_source': 'home',
            })
            return out

        # 实验动物设备不是兽用诊疗设备，先排除
        if 'deney hayvanı' in norm(all_text):
            out.update({
                'role': self.role_names['non_vet_device'], 'verdict': self.role_verdicts['non_vet_device'], 'step': 4,
                'evidence': '页面在卖实验动物笼具与单元，不是兽用诊疗设备',
                'evidence_source': 'product',
            })
            return out

        # 兽医分类页在卖设备，这是规则第 4 步要的最强证据
        # 但兽医缝线、兽医器械这类分类页里耗材词会压过设备词，不算设备页
        vp_co = 0
        if vet_prod:
            vp_body = ' '.join((p.get('title') or '') + ' ' + (p.get('text') or '')
                               for p in vet_prod)
            _, vp_co = self.count(vp_body, self.kw.get('consumable') or [])
        out['hits']['vetpage_consumable_n'] = vp_co
        vetpage_is_device = vp_n >= 1 and not (vp_co >= 3 and vp_co >= vp_n * 3)
        if vet_n >= 1 and vetpage_is_device:
            role, man_note = self.manufacturer_role(man_hard_n, man_soft_n)
            return direct(role, '兽医分类页在卖设备：%s' % vp_title, 'vet_product', man_note)

        if dominant(ph_n):
            out.update({
                'role': self.role_names['pharma'], 'verdict': self.role_verdicts['pharma'], 'step': 4,
                'evidence': '开头药品词命中 %d 次，全文设备词仅 %d 次：%s'
                            % (ph_n, dev_n, '、'.join(sorted(ph_hits)[:5])),
                'evidence_source': 'home',
            })
            return out

        if dominant(co_n):
            out.update({
                'role': self.role_names['material_consumable'], 'verdict': self.role_verdicts['material_consumable'], 'step': 4,
                'evidence': '开头耗材词命中 %d 次，全文设备词仅 %d 次：%s'
                            % (co_n, dev_n, '、'.join(sorted(co_hits)[:5])),
                'evidence_source': 'home',
            })
            return out

        if dominant(li_n):
            out.update({
                'role': self.role_names['material_consumable'], 'verdict': self.role_verdicts['material_consumable'], 'step': 4,
                'evidence': '畜牧设备词命中 %d 次，不属于兽用医疗设备：%s'
                            % (li_n, '、'.join(sorted(li_hits)[:5])),
                'evidence_source': 'home',
            })
            return out

        if dominant(cl_n):
            out.update({
                'role': self.role_names['medical_institution'], 'verdict': self.role_verdicts['medical_institution'], 'step': 4,
                'evidence': '开头医疗机构特征词命中 %d 次，全文设备词仅 %d 次：%s'
                            % (cl_n, dev_n, '、'.join(sorted(cl_hits)[:5])),
                'evidence_source': 'home',
            })
            return out

        # 4.2 有设备 + 是兽用
        if dev_n >= 2 and vet_n >= 1:
            role, man_note = self.manufacturer_role(man_hard_n, man_soft_n)
            if vetpage_is_device:
                # 兽医分类页里看到设备，最强证据
                return direct(role, '兽医分类页在卖设备：%s' % vp_title, 'vet_product', man_note)
            # 产品页里耗材词压过设备词，说明卖的是缝线器械，不是设备
            p_co = 0
            if prod:
                p_body = ' '.join((p.get('title') or '') + ' ' + (p.get('text') or '')
                                  for p in prod)
                _, p_co = self.count(p_body, self.kw.get('consumable') or [])
            out['hits']['product_consumable_n'] = p_co
            if p_dev_n >= 2 and not (p_co >= 3 and p_co >= p_dev_n * 3):
                # 产品页有设备但没有兽医分类页
                return direct(role, '产品页设备词命中 %d 次（%s），兽用标志 %d 次'
                                    % (p_dev_n, '、'.join(sorted(p_dev_hits)[:6]), vet_n),
                              'product', man_note)
            # 首页本身就是产品列表页：设备词密集出现，等同于产品页证据
            # 但耗材词压过设备词时不算，兽医物资批发站首页也会列出几台设备
            if dev_n >= 8:
                _, h_co = self.count(all_text, self.kw.get('consumable') or [])
                if not (h_co >= 3 and h_co >= dev_n * 3):
                    return direct(role, '首页即产品列表页，设备词命中 %d 次（%s），兽用标志 %d 次'
                                        % (dev_n, '、'.join(sorted(dev_hits)[:6]), vet_n), 'home', man_note)
            # 只零星提到设备，证据不够，判待确认
            out.update({
                'role': self.role_names[role], 'verdict': '待确认', 'step': 4,
                'evidence': '首页设备词命中 %d 次（%s），但没抓到产品页，无法确认真在卖'
                            % (dev_n, '、'.join(sorted(dev_hits)[:6])),
                'evidence_source': 'home',
            })
            return out

        # 4.2b 首页描述里自述卖兽医医疗设备，且没提耗材
        # 有些站是纯前端渲染，正文抓不到，但 meta 描述写得清楚
        if dev_n == 0 and vet_n >= 1 and p_dev_n == 0 and home:
            # 只在首页正文抓不出东西时用这条：纯前端渲染的站，正文只有导航栏
            home_txt = norm(home[0].get('text') or '')
            meta_text = norm((home[0].get('meta') or '') + ' ' + (home[0].get('title') or ''))
            m_dev = any(w in meta_text for w in ('cihaz', 'ekipman', 'device', 'equipment'))
            m_vet = any(w in meta_text for w in (self.kw.get('vet_marker') or []))
            m_co = any(w in meta_text for w in (self.kw.get('consumable') or []))
            if m_dev and m_vet and not m_co and len(home_txt) < 3000:
                out.update({
                    'role': self.role_names['vet_device_dealer'], 'verdict': self.role_verdicts['vet_device_dealer'], 'step': 4,
                    'evidence': '首页描述自述卖兽医医疗设备：%s'
                                % ((home[0].get('meta') or '')[:80] if home else ''),
                    'evidence_source': 'home',
                })
                return out

        # 4.3 有设备但看不出兽用
        if dev_n >= 2 and vet_n == 0:
            out.update({
                'role': self.role_names['non_vet_device'], 'verdict': self.role_verdicts['non_vet_device'], 'step': 4,
                'evidence': '设备词命中 %d 次但无兽用标志（%s）'
                            % (dev_n, '、'.join(sorted(dev_hits)[:6])),
                'evidence_source': 'product' if p_dev_n else 'home',
            })
            return out

        # 4.4 有兽用但没设备，按剩下的角色线索收口
        if ph_n >= 2:
            out.update({
                'role': self.role_names['pharma'], 'verdict': self.role_verdicts['pharma'], 'step': 4,
                'evidence': '药品词命中 %d 次：%s' % (ph_n, '、'.join(sorted(ph_hits)[:5])),
                'evidence_source': 'home',
            })
            return out
        if co_n >= 2:
            out.update({
                'role': self.role_names['material_consumable'], 'verdict': self.role_verdicts['material_consumable'], 'step': 4,
                'evidence': '耗材词命中 %d 次：%s' % (co_n, '、'.join(sorted(co_hits)[:5])),
                'evidence_source': 'home',
            })
            return out
        if cl_n >= 2:
            out.update({
                'role': self.role_names['medical_institution'], 'verdict': self.role_verdicts['medical_institution'], 'step': 4,
                'evidence': '医疗机构特征词命中 %d 次：%s' % (cl_n, '、'.join(sorted(cl_hits)[:5])),
                'evidence_source': 'home',
            })
            return out
        if li_n >= 2:
            out.update({
                'role': self.role_names['material_consumable'], 'verdict': self.role_verdicts['material_consumable'], 'step': 4,
                'evidence': '畜牧设备词命中 %d 次，不属于兽用医疗设备：%s'
                            % (li_n, '、'.join(sorted(li_hits)[:5])),
                'evidence_source': 'home',
            })
            return out

        # 4.5 都没有
        out.update({
            'role': self.role_names['non_vet_device'], 'verdict': self.role_verdicts['non_vet_device'], 'step': 4,
            'evidence': '页面未见兽用医疗设备词，设备词命中 %d 次，兽用标志 %d 次' % (dev_n, vet_n),
            'evidence_source': 'product' if p_dev_n else 'home',
        })
        return out


if __name__ == '__main__':
    j = Judge()
    print('判型版本：%s' % JUDGE_VERSION)
    print('规则文件：%s，角色 %d 类' % (j.rules.get('version'), len(j.role_names)))
    print('关键词组 %d 组，共 %d 词' % (len(j.kw), sum(len(v) for v in j.kw.values())))
    print()
    for d in ['ela.vet', 'sanitavet.com', 'yandex.com', 'vetsuture.com',
              'tr.topvetmed.com', 'hasvet.com']:
        print('%-24s 域名类型=%s' % (d, j.domain_type(d)))
