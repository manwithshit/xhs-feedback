#!/usr/bin/env python3
"""
小红书内容表现数据采集与更新脚本
功能：登录创作者中心 → 采集全部笔记 metrics → 匹配本地文件 → 更新 YAML frontmatter → 生成复盘报告

使用方式：
  python3 xhs_feedback.py                  # 正常运行（有 cookies 自动登录，无则弹出扫码）
  python3 xhs_feedback.py --report-only    # 仅用已有数据生成报告（不采集）
  python3 xhs_feedback.py --scrape-only    # 仅采集数据（不更新本地文件）
  python3 xhs_feedback.py --headless       # 无头模式（定时任务用，cookie 过期则退出）
  python3 xhs_feedback.py --config /path/to/config.json  # 指定配置文件路径

GitHub: https://github.com/manwithshit/xhs-feedback
License: MIT
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from datetime import datetime, timedelta


# ======== 配置加载 ========

def load_config(config_path=None):
    """
    加载配置文件。优先级：
    1. 命令行 --config 指定的路径
    2. 脚本同目录下的 config.json
    3. 环境变量 XHS_FEEDBACK_CONFIG
    """
    if config_path and Path(config_path).exists():
        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)

    # 尝试脚本同目录
    script_dir = Path(__file__).parent
    local_config = script_dir / "config.json"
    if local_config.exists():
        with open(local_config, 'r', encoding='utf-8') as f:
            return json.load(f)

    # 尝试环境变量
    env_config = os.environ.get("XHS_FEEDBACK_CONFIG")
    if env_config and Path(env_config).exists():
        with open(env_config, 'r', encoding='utf-8') as f:
            return json.load(f)

    print("❌ 未找到配置文件！请创建 config.json（参考 config.example.json）")
    print("   或通过 --config 指定路径，或设置环境变量 XHS_FEEDBACK_CONFIG")
    sys.exit(1)


def setup_paths(config):
    """根据配置文件设置所有路径"""
    obsidian_root = Path(config["obsidian_root"])

    if not obsidian_root.exists():
        print(f"❌ Obsidian 笔记库路径不存在: {obsidian_root}")
        sys.exit(1)

    paths = {
        "obsidian_root": obsidian_root,
        "published_dir": obsidian_root / config.get("published_dir", "60_Published/xiaohongshu"),
        "drafts_dir": obsidian_root / config.get("drafts_dir", "50_Temp/drafts"),
        "report_dir": obsidian_root / config.get("report_dir", "40_Reference/performance"),
        "stealth_js": Path(config.get("stealth_js_path", str(Path(__file__).parent / "stealth.min.js"))),
        "cookies": Path(config.get("cookies_path", str(Path(__file__).parent / "creator_cookies.json"))),
        "data_dir": Path(config.get("data_dir", "/tmp/xhs_metrics")),
    }

    return paths


CREATOR_URL = "https://creator.xiaohongshu.com/statistics/data-analysis"


# =====================================================================
# 第一部分：数据采集（Playwright）
# =====================================================================

def save_cookies(context, cookies_path):
    cookies = context.cookies()
    with open(cookies_path, 'w', encoding='utf-8') as f:
        json.dump(cookies, f, ensure_ascii=False, indent=2)
    print(f"🍪 Cookies 已保存")


def load_saved_cookies(cookies_path):
    if not cookies_path.exists():
        return None
    try:
        with open(cookies_path, 'r') as f:
            return json.load(f)
    except:
        return None


def is_login_page(page):
    try:
        return page.evaluate("""
            () => {
                const text = document.body.innerText || '';
                const hasLoginForm = !!document.querySelector('input[placeholder*="手机号"], input[placeholder*="验证码"]');
                const hasLoginText = text.includes('短信登录') || text.includes('加入我们') || text.includes('解锁创作者');
                const urlHasLogin = window.location.href.includes('login');
                return hasLoginForm || hasLoginText || urlHasLogin;
            }
        """)
    except:
        return False


def switch_to_qr_login(page):
    try:
        return page.evaluate("""
            () => {
                const qrBtns = document.querySelectorAll('[class*="qrcode"], [class*="scan"], [class*="qr"], img[alt*="二维码"], svg');
                for (const btn of qrBtns) {
                    const rect = btn.getBoundingClientRect();
                    if (rect.width > 10 && rect.height > 10 && rect.right > 600) { btn.click(); return true; }
                }
                const allElements = document.querySelectorAll('span, div, a, button');
                for (const el of allElements) {
                    if (el.innerText && (el.innerText.includes('扫码') || el.innerText.includes('二维码'))) { el.click(); return true; }
                }
                return false;
            }
        """)
    except:
        return False


def wait_for_login(page, timeout=180):
    print("\n" + "=" * 50)
    print("📱 请打开小红书 App，扫描屏幕上的二维码登录")
    print(f"⏰ 等待登录（最多 {timeout} 秒）...")
    print("=" * 50 + "\n")
    start = time.time()
    while time.time() - start < timeout:
        if not is_login_page(page):
            print("✅ 登录成功！")
            return True
        time.sleep(3)
        elapsed = int(time.time() - start)
        if elapsed % 15 == 0:
            print(f"  ⏳ 已等待 {elapsed} 秒...")
    print("❌ 登录超时")
    return False


def extract_page_data(page):
    return page.evaluate("""
        () => {
            const result = { headers: [], rows: [] };
            const tables = document.querySelectorAll('table');
            const table = tables[0];
            if (!table) return result;
            table.querySelectorAll('thead th').forEach(th => {
                const t = th.innerText.trim().split('\\n')[0].trim();
                if (t) result.headers.push(t);
            });
            table.querySelectorAll('tbody tr').forEach(tr => {
                const row = [];
                tr.querySelectorAll('td').forEach(c => row.push(c.innerText.trim()));
                if (row.length) result.rows.push(row);
            });
            return result;
        }
    """)


def get_pagination_info(page):
    return page.evaluate("""
        () => {
            const result = { currentPage: null, totalPages: null, pageNumbers: [] };
            const c = document.querySelector('.d-pagination, [class*="pagination"]');
            if (!c) return result;
            const seen = new Set();
            c.querySelectorAll('span, a, button, li').forEach(el => {
                const t = (el.innerText || '').trim();
                if (/^\\d+$/.test(t) && parseInt(t) <= 50) {
                    const n = parseInt(t);
                    if (!seen.has(n)) {
                        seen.add(n);
                        const pc = (el.parentElement?.className || '') + ' ' + (el.className || '');
                        const active = pc.includes('active') || pc.includes('current') || pc.includes('selected');
                        result.pageNumbers.push({ num: n, active: active });
                    }
                }
            });
            result.pageNumbers.sort((a, b) => a.num - b.num);
            if (result.pageNumbers.length) {
                result.totalPages = Math.max(...result.pageNumbers.map(p => p.num));
                const a = result.pageNumbers.find(p => p.active);
                result.currentPage = a ? a.num : 1;
            }
            return result;
        }
    """)


def click_page(page, num):
    result = page.evaluate("""
        (n) => {
            const c = document.querySelector('.d-pagination, [class*="pagination"]');
            if (!c) return { ok: false };
            for (const el of c.querySelectorAll('span, a, button, li')) {
                if ((el.innerText || '').trim() === String(n)) { el.click(); return { ok: true }; }
            }
            for (const btn of c.querySelectorAll('[class*="next"]:not([class*="disabled"])')) {
                btn.click(); return { ok: true, method: 'next' };
            }
            return { ok: false };
        }
    """, num)
    return result.get('ok', False)


def scrape_metrics(paths, headless=False):
    """采集小红书创作者中心的笔记数据"""
    from playwright.sync_api import sync_playwright

    paths["data_dir"].mkdir(exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=['--window-size=1280,900'])
        ctx = browser.new_context(
            viewport={'width': 1280, 'height': 900},
            user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
        )
        if paths["stealth_js"].exists():
            ctx.add_init_script(path=str(paths["stealth_js"]))
            print("🛡️ stealth.js 已注入")

        cookies = load_saved_cookies(paths["cookies"])
        if cookies:
            ctx.add_cookies(cookies)
            print(f"🍪 加载 {len(cookies)} 个 cookies")

        page = ctx.new_page()
        print(f"🌐 访问创作者中心...")
        page.goto(CREATOR_URL, wait_until="domcontentloaded")
        time.sleep(5)

        if is_login_page(page):
            if headless:
                print("🔐 Cookie 过期，需要登录（headless 模式无法扫码）")
                browser.close()
                return None
            print("🔐 需要登录")
            switch_to_qr_login(page)
            time.sleep(2)
            if not wait_for_login(page):
                browser.close()
                sys.exit(1)
            time.sleep(3)
            save_cookies(ctx, paths["cookies"])
            if 'data-analysis' not in page.url:
                page.goto(CREATOR_URL, wait_until="domcontentloaded")
                time.sleep(5)

        print("✅ 已进入创作者中心")
        time.sleep(5)

        # 采集所有页
        pag = get_pagination_info(page)
        total = pag.get('totalPages', 1) or 1
        print(f"📖 共 {total} 页")

        all_notes, headers = [], []
        for pn in range(1, total + 1):
            if pn > 1:
                print(f"  ➡️ 第 {pn} 页...")
                click_page(page, pn)
                time.sleep(4)

            data = extract_page_data(page)
            if pn == 1:
                headers = data.get('headers', [])

            rows = data.get('rows', [])
            print(f"  📊 第 {pn}/{total} 页: {len(rows)} 条")
            all_notes.extend(rows)

        result = {
            'headers': headers, 'notes': all_notes,
            'total_count': len(all_notes),
            'fetch_time': time.strftime('%Y-%m-%d %H:%M:%S')
        }
        out = paths["data_dir"] / "xhs_metrics_raw.json"
        with open(out, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

        print(f"✅ 采集完成！共 {len(all_notes)} 条 → {out}")
        save_cookies(ctx, paths["cookies"])
        browser.close()

    return out


# =====================================================================
# 第二部分：数据匹配与 YAML 更新
# =====================================================================

def parse_note(row):
    title_info = row[0] if row else ""
    lines = title_info.split('\n')
    title = lines[0].strip()
    pub_date = None
    for l in lines[1:]:
        m = re.search(r'(\d{4}-\d{2}-\d{2})', l)
        if m:
            pub_date = m.group(1)

    def pi(i):
        if i >= len(row): return 0
        v = row[i]
        if not v or v == '-': return 0
        c = re.sub(r'[^\d]', '', v)
        return int(c) if c else 0

    def ps(i):
        if i >= len(row): return None
        v = row[i]
        return v if v and v != '-' else None

    return {
        'title': title, 'published_date': pub_date,
        'metrics': {
            'impressions': pi(1), 'views': pi(2), 'cover_ctr': ps(3),
            'likes': pi(4), 'comments': pi(5), 'collected': pi(6),
            'followers': pi(7), 'shares': pi(8), 'avg_view_duration': ps(9),
        }
    }


def read_file_info(md_file):
    try:
        with open(md_file, 'r', encoding='utf-8') as f:
            content = f.read()
    except:
        return {}, ''
    fm, body = {}, content
    if content.startswith('---'):
        try:
            end = content.index('---', 3)
            for line in content[3:end].strip().split('\n'):
                if ':' in line and not line.startswith('  '):
                    k, v = line.split(':', 1)
                    fm[k.strip()] = v.strip().strip('"').strip("'")
            body = content[end + 3:].strip()
        except:
            pass
    return fm, body


def extract_keywords(title):
    cleaned = re.sub(r'[！!？?，,。.、：:；;""''「」【】（）()\[\]{}|｜~～@#$%^&*+=<>《》/\\…—–\-\s]', ' ', title)
    cleaned = re.sub(r'[\U00010000-\U0010ffff]', '', cleaned)
    words = [w.strip() for w in cleaned.split() if len(w.strip()) >= 2]
    stop = {'这个', '一个', '什么', '怎么', '如何', '就是', '可以', '真的', '已经', '还是', '不是'}
    return [w for w in words if w not in stop]


def match_note_to_file(note, dir_index, matched_set):
    """三层匹配：YAML title → 正文关键词 → 日期+目录名"""
    title = note['title']
    pub_date = note['published_date']
    keywords = extract_keywords(title)

    date_prefixes = set()
    if pub_date:
        dt = datetime.strptime(pub_date, '%Y-%m-%d')
        for d in [-1, 0, 1]:
            date_prefixes.add((dt + timedelta(days=d)).strftime('%y%m%d'))

    best, best_score = None, 0

    for info in dir_index:
        for md in info['md_files']:
            fpath = str(md['file'])
            if fpath in matched_set:
                continue

            fm, body = md['frontmatter'], md['body']
            yaml_title = fm.get('title', '')
            yaml_pub = fm.get('published_at', '')

            # 1. Title score
            ts = 0
            if yaml_title and (title in yaml_title or yaml_title in title):
                ts = 20
            elif yaml_title:
                kw1, kw2 = set(keywords), set(extract_keywords(yaml_title))
                if kw1 and kw2:
                    r = len(kw1 & kw2) / max(len(kw1), 1)
                    ts = 15 if r >= 0.6 else (10 if r >= 0.4 else (5 if r >= 0.2 else 0))

            # 2. Body score
            bs = 0
            if body and keywords:
                head = body[:500]
                hits = sum(1 for kw in keywords if kw in head)
                r = hits / len(keywords)
                bs = 12 if r >= 0.5 else (8 if r >= 0.3 else (4 if r >= 0.15 else 0))

            # 3. Date score
            ds = 0
            if pub_date and yaml_pub and pub_date in yaml_pub:
                ds = 10
            for pfx in date_prefixes:
                if info['dir_path'].name.startswith(pfx):
                    ds = max(ds, 10 if pfx == (dt.strftime('%y%m%d') if pub_date else '') else 8)

            total = ts + bs + ds
            has_fm = bool(fm) and md['has_fm_markers']

            if total > best_score or (total == best_score and has_fm):
                best_score = total
                best = {
                    'dir': info['dir_path'], 'file': md['file'],
                    'total': total, 'ts': ts, 'bs': bs, 'ds': ds,
                    'has_fm': has_fm, 'yaml_title': yaml_title,
                }

    if best and best_score >= 15:
        return best
    return None


def update_yaml(file_path, metrics, now_str):
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()
    if not content.startswith('---'):
        return False
    try:
        end = content.index('---', 3)
    except:
        return False

    fm_text = content[3:end].strip()
    body = content[end:]

    lines, in_m = [], False
    metrics_found = False

    def append_metrics_block(_lines):
        _lines.append('metrics:')
        _lines.append(f'  impressions: {metrics["impressions"]}')
        _lines.append(f'  views: {metrics["views"]}')
        if metrics.get('cover_ctr'):
            _lines.append(f'  cover_ctr: "{metrics["cover_ctr"]}"')
        _lines.append(f'  likes: {metrics["likes"]}')
        _lines.append(f'  comments: {metrics["comments"]}')
        _lines.append(f'  collected: {metrics["collected"]}')
        _lines.append(f'  followers: {metrics["followers"]}')
        _lines.append(f'  shares: {metrics["shares"]}')
        if metrics.get('avg_view_duration'):
            _lines.append(f'  avg_view_duration: "{metrics["avg_view_duration"]}"')

    for line in fm_text.split('\n'):
        if line.strip() == 'metrics:':
            in_m = True
            metrics_found = True
            append_metrics_block(lines)
            continue
        if in_m:
            if line.startswith('  ') and ':' in line:
                continue
            in_m = False
        lines.append(line)

    if not metrics_found:
        append_metrics_block(lines)

    final = []
    found = False
    for line in lines:
        if line.startswith('metrics_updated_at:'):
            final.append(f'metrics_updated_at: {now_str}')
            found = True
        else:
            final.append(line)
    if not found:
        final.append(f'metrics_updated_at: {now_str}')

    with open(file_path, 'w', encoding='utf-8') as f:
        f.write(f'---\n' + '\n'.join(final) + '\n' + body)
    return True


def find_main_file(d):
    """按优先级查找目录中的主文件（用于 metrics 写入）
    优先级：index.md → *终稿* → *final* → *视频脚本* → 01_*.md → 任意有 YAML 的 .md
    """
    # 1. 标准 index.md
    idx = d / 'index.md'
    if idx.exists():
        return idx

    md_files = sorted(d.glob('*.md'))
    if not md_files:
        return None

    # 2. 终稿 / final
    for pattern in ['*终稿*', '*final*', '*Final*']:
        matches = list(d.glob(pattern + '.md'))
        if matches:
            return matches[0]

    # 3. 视频脚本
    for f in md_files:
        if '视频脚本' in f.name:
            return f

    # 4. 编号开头（01_*.md）
    for f in md_files:
        if re.match(r'^\d{2}_', f.name):
            return f

    # 5. 任意有 YAML frontmatter 的 .md
    for f in md_files:
        try:
            with open(f, 'r', encoding='utf-8') as fh:
                if fh.read(4).startswith('---'):
                    return f
        except:
            pass

    # 6. 兜底：第一个 .md
    return md_files[0] if md_files else None


def build_index(dirs):
    index = []
    for d in dirs:
        mds = []
        main_file = find_main_file(d)
        files = sorted(d.glob('*.md'))

        # 主文件排在第一位
        if main_file:
            files = [main_file] + [f for f in files if f != main_file]

        for f in files:
            fm, body = read_file_info(f)
            with open(f, 'r') as fh:
                has_fm = fh.read(4).startswith('---')
            mds.append({'file': f, 'frontmatter': fm, 'body': body, 'has_fm_markers': has_fm})
        index.append({'dir_path': d, 'md_files': mds})
    return index


def update_all_metrics(paths, data_path=None):
    """读取采集数据，匹配并更新所有本地文件"""
    path = data_path or paths["data_dir"] / "xhs_metrics_raw.json"
    with open(path, 'r', encoding='utf-8') as f:
        raw = json.load(f)

    notes = [parse_note(r) for r in raw.get('notes', [])]
    print(f"📊 {len(notes)} 条笔记数据")

    all_dirs = []
    if paths["published_dir"].exists():
        for d in paths["published_dir"].iterdir():
            if d.is_dir() and not d.name.startswith('.'):
                all_dirs.append(d)
    if paths["drafts_dir"].exists():
        for d in paths["drafts_dir"].iterdir():
            if d.is_dir() and not d.name.startswith('.') and '小红书' in d.name:
                all_dirs.append(d)
    all_dirs.sort()

    print(f"📂 {len(all_dirs)} 个目录")
    print("📇 建立索引...")
    idx = build_index(all_dirs)

    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    ok, fail, matched = 0, 0, set()
    results = []

    for note in notes:
        title, metrics = note['title'], note['metrics']
        m = match_note_to_file(note, idx, matched)

        if m:
            src = "Published" if "Published" in str(m['dir']) else "Drafts"
            print(f"  ✅ [{src}] {title[:30]}... → {m['file'].name} (t={m['ts']} b={m['bs']} d={m['ds']}={m['total']})")
            if m['has_fm'] and update_yaml(m['file'], metrics, now):
                ok += 1
                matched.add(str(m['file']))
                results.append({
                    'title': title, 'file': str(m['file'].relative_to(paths["obsidian_root"])),
                    'status': 'updated', 'metrics': metrics,
                })
            else:
                fail += 1
                results.append({'title': title, 'status': 'no_frontmatter'})
        else:
            print(f"  ❌ {title[:40]}... (未匹配)")
            fail += 1
            results.append({'title': title, 'status': 'no_match', 'date': note['published_date']})

    print(f"\n✅ 更新: {ok}  ❌ 失败: {fail}")

    return {'update_time': now, 'updated': ok, 'failed': fail, 'results': results, 'notes': notes}


# =====================================================================
# 第三部分：生成复盘报告
# =====================================================================

def generate_report(paths, report_data, notes):
    """生成 Markdown 格式的表现分析报告"""
    paths["report_dir"].mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    filename = f"小红书表现分析_{now.strftime('%y%m%d')}.md"

    sorted_notes = sorted(notes, key=lambda n: n['metrics']['impressions'], reverse=True)

    lines = [
        f"# 📊 小红书内容表现分析报告\n",
        f"> 数据采集时间：{report_data['update_time']}",
        f"> 笔记总数：{len(notes)} 篇  |  成功更新：{report_data['updated']}  |  未匹配：{report_data['failed']}\n",
        "---\n",
        "## 一、核心数据排行\n",
        "| # | 标题 | 曝光 | 观看 | CTR | 👍 | 💬 | ⭐ | 📤 | 👥 |",
        "|---|------|-----:|-----:|----:|---:|---:|---:|---:|---:|",
    ]

    for i, n in enumerate(sorted_notes, 1):
        m = n['metrics']
        title_short = n['title'][:25] + ('...' if len(n['title']) > 25 else '')
        lines.append(
            f"| {i} | {title_short} | {m['impressions']:,} | {m['views']:,} | "
            f"{m.get('cover_ctr', '-')} | {m['likes']} | {m['comments']} | "
            f"{m['collected']} | {m['shares']} | {m['followers']} |"
        )

    # CTR 分析
    ctr_notes = [(n, float(n['metrics']['cover_ctr'].replace('%', '')))
                 for n in sorted_notes if n['metrics'].get('cover_ctr')]

    if ctr_notes:
        avg_ctr = sum(c for _, c in ctr_notes) / len(ctr_notes)
        high_ctr = [(n, c) for n, c in ctr_notes if c >= 20]
        low_ctr = [(n, c) for n, c in ctr_notes if c < 12]

        lines.extend([
            "\n---\n",
            "## 二、封面点击率 (CTR) 分析\n",
            f"- **平均 CTR**: {avg_ctr:.1f}%",
            f"- **优秀 (≥20%)**: {len(high_ctr)} 篇",
            f"- **需优化 (<12%)**: {len(low_ctr)} 篇\n",
        ])

        if high_ctr:
            lines.append("### ✅ 高 CTR 标题（值得复用的模式）\n")
            for n, c in sorted(high_ctr, key=lambda x: -x[1]):
                lines.append(f"- **{c}%** — {n['title']}")

        if low_ctr:
            lines.append("\n### ⚠️ 低 CTR 标题（需要优化封面/标题）\n")
            for n, c in sorted(low_ctr, key=lambda x: x[1]):
                lines.append(f"- **{c}%** — {n['title']}")

    # 收藏率分析
    save_rates = []
    for n in sorted_notes:
        m = n['metrics']
        if m['views'] > 50:
            save_rates.append((n, m['collected'] / m['views'] * 100))

    if save_rates:
        save_rates.sort(key=lambda x: -x[1])
        lines.extend([
            "\n---\n",
            "## 三、收藏率排行（内容价值指标）\n",
            "| 标题 | 收藏率 | 收藏 | 观看 |",
            "|------|-------:|-----:|-----:|",
        ])
        for n, r in save_rates[:10]:
            lines.append(f"| {n['title'][:30]} | {r:.1f}% | {n['metrics']['collected']} | {n['metrics']['views']:,} |")

    # 未匹配的笔记
    no_match = [r for r in report_data['results'] if r['status'] == 'no_match']
    if no_match:
        lines.extend([
            "\n---\n",
            "## 四、未匹配笔记\n",
            "> 以下笔记在本地 Published/Drafts 目录中没有找到对应文件\n",
        ])
        for r in no_match:
            lines.append(f"- {r['title']} ({r.get('date', '?')})")

    # 覆盖率检查：扫描 Published 目录，找出没有 metrics 的子目录
    uncovered = []
    if paths["published_dir"].exists():
        for sub in sorted(paths["published_dir"].iterdir()):
            if not sub.is_dir() or sub.name.startswith('.'):
                continue
            main = find_main_file(sub)
            if not main:
                uncovered.append((sub.name, '无 .md 文件'))
                continue
            fm, _ = read_file_info(main)
            if 'metrics' not in open(main, 'r', encoding='utf-8').read():
                uncovered.append((sub.name, f'主文件 {main.name} 无 metrics'))

    if uncovered:
        lines.extend([
            "\n---\n",
            "## 五、覆盖率检查\n",
            "> 以下 Published 目录尚未写入 metrics 数据\n",
            "| 目录 | 问题 |",
            "|------|------|",
        ])
        for name, issue in uncovered:
            lines.append(f"| {name} | {issue} |")
        print(f"⚠️  {len(uncovered)} 个目录尚未覆盖 metrics")

    lines.extend([
        "\n---\n",
        f"*本报告由 xhs-feedback 自动生成 — {report_data['update_time']}*\n",
    ])

    report_content = '\n'.join(lines)
    report_path = paths["report_dir"] / filename
    with open(report_path, 'w', encoding='utf-8') as f:
        f.write(report_content)

    print(f"📄 报告已保存: {report_path}")
    return report_path


# =====================================================================
# 主入口
# =====================================================================

def main():
    args = sys.argv[1:]
    report_only = '--report-only' in args
    scrape_only = '--scrape-only' in args
    headless = '--headless' in args

    # 解析 --config 参数
    config_path = None
    if '--config' in args:
        idx = args.index('--config')
        if idx + 1 < len(args):
            config_path = args[idx + 1]

    # 加载配置
    config = load_config(config_path)
    paths = setup_paths(config)

    if not report_only:
        print("🚀 步骤 1/3：采集数据...")
        data_path = scrape_metrics(paths, headless=headless)
        if data_path is None:
            print("❌ Cookie 过期，需要手动运行脚本重新扫码")
            sys.exit(2)
    else:
        data_path = paths["data_dir"] / "xhs_metrics_raw.json"
        if not data_path.exists():
            print("❌ 没有已采集的数据，请先运行一次完整采集")
            sys.exit(1)

    if scrape_only:
        print("✅ 仅采集模式，跳过更新和报告")
        return

    print("\n🚀 步骤 2/3：匹配并更新本地文件...")
    result = update_all_metrics(paths, data_path)

    print("\n🚀 步骤 3/3：生成复盘报告...")
    report_path = generate_report(paths, result, result['notes'])

    print(f"\n{'=' * 50}")
    print(f"🎉 Feedback 工作流执行完毕！")
    print(f"   📊 更新: {result['updated']} 篇")
    print(f"   📄 报告: {report_path}")
    print(f"{'=' * 50}")


if __name__ == '__main__':
    main()
